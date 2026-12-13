"""Materials generation: profile/scope resolution, cache reuse and persistence.

Generation follows the versioned materials contract: documents are processed in
bounded batches (one card per paper) and a separate summary call combines the
card heads with the global evidence alias table. Every batch is an independent
runtime request; a truncated batch is bisected before the whole generation is
failed. Cancellation and deadlines are checked before any artifact is written
and again before the database commit, so an aborted run never leaves a current
artifact behind.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...ai.grouping import GroupPlan, plan_materials_card_groups, plan_materials_summary_group
from ...config import Settings
from ...db import Database
from ...errors import CoScienceError
from ...ids import new_id
from ...llm.gateway import ModelGateway
from ...models import Artifact, Document, Evidence, Project
from ..datetimes import isoformat_utc
from ..evidence import AliasMap, clean_and_validate
from ..retrieval import candidates_for_document
from .artifacts import demote_current, discard_artifact_file, load_artifact_json, write_artifact
from .identity import RELEVANCE_LEVELS, materials_identity, materials_input_key, sha
from .schema import materials_shape_violations, validate_materials_payload

# Live model payload instruction: the rating is a model output, so the request
# must name the field and its enum explicitly. ``unrated`` is a server-side
# fallback for legacy/missing ratings, never a value the model is asked to pick.
MATERIALS_RELEVANCE_CONTRACT = {
    "field": "cards[].relevance_level",
    "allowed_values": ["high", "medium", "low", ""],
    "fallback": "unrated",
    "instruction": (
        "每张卡片的 relevance_level 必须是 high、medium、low 或空字符串之一，"
        "表示该文献对当前研究问题的相关程度；无法判断时使用空字符串，由服务端记为 unrated。"
    ),
}

_CANCELLED = "CANCELLED"
_DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"


def _as_aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _raise_if_stopped(cancel_event: asyncio.Event | None, deadline_at: dt.datetime | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CoScienceError(_CANCELLED)
    if deadline_at is not None and _as_aware(deadline_at) <= dt.datetime.now(dt.UTC):
        raise CoScienceError(_DEADLINE_EXCEEDED)


def _normalized_content(content: dict[str, Any]) -> dict[str, Any]:
    """Serve a stable rating shape: a missing/empty rating is unrated, not low."""
    cards: list[Any] = []
    for card in content.get("cards") or []:
        if isinstance(card, dict):
            card = {**card}
            if card.get("relevance_level") in (None, ""):
                card["relevance_level"] = "unrated"
        cards.append(card)
    return {**content, "cards": cards}


def _content_for_relevance(content: dict[str, Any], relevance: str | None) -> dict[str, Any]:
    """Filter a response copy; the stored artifact always keeps model ratings."""
    normalized = _normalized_content(content)
    if relevance is None:
        return normalized
    cards = [card for card in normalized["cards"] if card.get("relevance_level") == relevance]
    return {**normalized, "cards": cards}


def _batch_alias_map(alias_map: AliasMap, document_ids: tuple[str, ...], docs_by_id: dict[str, dict[str, Any]]) -> dict[str, str]:
    evidence_ids = {
        item["evidence_id"]
        for document_id in document_ids
        for item in docs_by_id[document_id]["evidence"]
    }
    return {alias: evidence_id for alias, evidence_id in alias_map.mapping.items() if evidence_id in evidence_ids}


def _cards_payload(
    common: dict[str, Any],
    plan: GroupPlan,
    docs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return {
        **common,
        "documents": [
            {
                "document_id": document_id,
                "paper_no": docs_by_id[document_id]["paper_no"],
                "title": docs_by_id[document_id]["title"],
                "evidence": [
                    {"alias": item["alias"], "page_index": item["page_index"], "text": item["text"]}
                    for item in docs_by_id[document_id]["evidence"]
                ],
            }
            for document_id in plan.document_ids
        ],
        "relevance_level_contract": MATERIALS_RELEVANCE_CONTRACT,
        "group": plan.descriptor(),
    }


def _summary_payload(
    common: dict[str, Any],
    plan: GroupPlan,
    cards: list[dict[str, Any]],
    docs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    evidence = [
        {
            "alias": item["alias"],
            "document_id": document_id,
            "page_index": item["page_index"],
            "text": item["text"],
        }
        for document_id in plan.document_ids
        for item in docs_by_id[document_id]["evidence"]
    ]
    return {
        **common,
        "cards": [
            {
                "document_id": card.get("document_id"),
                "paper_no": card.get("paper_no"),
                "relevance": card.get("relevance"),
                "relevance_level": card.get("relevance_level"),
            }
            for card in cards
        ],
        "evidence": evidence,
        "group": plan.descriptor(),
    }


async def _run_card_group(
    gateway: ModelGateway,
    plan: GroupPlan,
    *,
    common: dict[str, Any],
    docs_by_id: dict[str, dict[str, Any]],
    alias_map: AliasMap,
    project_id: str,
    run_id: str | None,
    task_step_id: str | None,
    deadline_at: dt.datetime | None,
    cancel_event: asyncio.Event | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """One card batch, bisecting only on an exhausted output budget."""
    try:
        raw = await gateway.complete_structured(
            "materials",
            _cards_payload(common, plan, docs_by_id),
            alias_map=_batch_alias_map(alias_map, plan.document_ids, docs_by_id),
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            group_key=plan.group_key,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            length_recovery=plan.length_recovery,
        )
    except CoScienceError as exc:
        if exc.code != "MODEL_OUTPUT_TRUNCATED" or len(plan.document_ids) <= 1:
            raise
        middle = len(plan.document_ids) // 2
        cards: list[dict[str, Any]] = []
        meta: dict[str, Any] = {}
        for index, document_ids in enumerate((plan.document_ids[:middle], plan.document_ids[middle:])):
            sub_plan = replace(
                plan,
                group_key=f"{plan.group_key}~{index}",
                document_ids=document_ids,
                length_recovery=len(document_ids) == 1,
            )
            sub_cards, meta = await _run_card_group(
                gateway,
                sub_plan,
                common=common,
                docs_by_id=docs_by_id,
                alias_map=alias_map,
                project_id=project_id,
                run_id=run_id,
                task_step_id=task_step_id,
                deadline_at=deadline_at,
                cancel_event=cancel_event,
            )
            cards.extend(sub_cards)
        return cards, meta
    meta = raw.pop("_meta", {})
    return list(raw.get("cards") or []), meta if isinstance(meta, dict) else {}


async def extract_materials(
    db: Database,
    gateway: ModelGateway,
    settings: Settings,
    *,
    project_id: str,
    direction: str | None = None,
    question: str | None = None,
    purpose: str | None = None,
    document_ids: list[str] | None = None,
    relevance: str | None = None,
    run_id: str | None = None,
    task_step_id: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    if relevance is not None and relevance not in RELEVANCE_LEVELS:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"相关度仅支持 {'/'.join(RELEVANCE_LEVELS)}。",
        )
    _raise_if_stopped(cancel_event, deadline_at)
    model_id = settings.llm_model
    with db.session() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
        stmt = select(Document).where(Document.project_id == project_id, Document.deleted_at.is_(None)).order_by(Document.paper_no)
        documents = list(session.execute(stmt).scalars())
        if document_ids:
            documents = [d for d in documents if d.id in set(document_ids)]
        if not documents:
            raise CoScienceError("VALIDATION_FAILED", message="当前项目没有可提炼的文献。")
        alias_map = AliasMap()
        docs_by_id: dict[str, dict[str, Any]] = {}
        evidence_digest_parts: list[str] = []
        for document in documents:
            rows = candidates_for_document(
                session,
                project_id,
                document.id,
                limit=4,
                run_id=run_id,
                record_trace=run_id is not None,
            )
            if not rows:
                continue
            docs_by_id[document.id] = {
                "document_id": document.id,
                "paper_no": document.paper_no,
                "title": document.title,
                "evidence": [
                    {
                        "alias": alias_map.add(e.id),
                        "evidence_id": e.id,
                        "page_index": e.page_index,
                        "text": e.quote_raw,
                    }
                    for e in rows
                ],
            }
            # evidence content/version: quote hash + id per row keeps the cache
            # identity sensitive to the current actual evidence content.
            evidence_digest_parts.append(
                sha("\x1f".join(f"{e.id}:{e.quote_raw}:{e.page_index}" for e in rows))
            )
        if not docs_by_id:
            raise CoScienceError("VALIDATION_FAILED", message="文献尚未解析出可引用文本。")
        common = {
            "research_direction": direction or project.research_direction,
            "research_question": question or project.research_question,
            "purpose": purpose or project.purpose,
        }
        allowed_docs = set(docs_by_id)
        ordered_document_ids = [
            document.id for document in documents if document.id in docs_by_id
        ]
        effective = (
            common["research_direction"],
            common["research_question"],
            common["purpose"],
        )
        identity = materials_identity(
            direction=effective[0],
            question=effective[1],
            purpose=effective[2],
            document_ids=ordered_document_ids,
            evidence_digest=sha("\x1e".join(evidence_digest_parts)),
            model_id=model_id,
        )

    # reuse: same valid inputs -> same artifact, no model call. Multiple input
    # groups each keep their own current artifact, so match by identity, not by
    # "the one current row". Relevance is a response filter and is never part of
    # the identity: a cached artifact must still honour a new filter.
    with db.session() as session:
        candidates = list(
            session.execute(
                select(Artifact).where(
                    Artifact.project_id == project_id,
                    Artifact.kind == "materials",
                    Artifact.is_current.is_(True),
                )
            ).scalars()
        )
        cached = next((row for row in candidates if row.validity_key == identity), None)
        if cached is not None:
            content = load_artifact_json(session, cached, project_id=project_id, kind="materials")
            if content is not None and not materials_shape_violations(content, allowed_document_ids=allowed_docs):
                return {
                    "artifact_id": cached.id,
                    "reused": True,
                    "content": _content_for_relevance(content, relevance),
                    "provider_mode": (cached.metadata_json or {}).get("provider_mode"),
                    "model_call_id": None,
                    "document_count": (cached.metadata_json or {}).get("documents"),
                    "generated_at": isoformat_utc(cached.created_at),
                }

    _raise_if_stopped(cancel_event, deadline_at)
    card_plans = plan_materials_card_groups(
        document_ids=ordered_document_ids,
        model_max_output_tokens=settings.llm_max_output_tokens,
        max_tokens=4000,
    )
    cards: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    for plan in card_plans:
        group_cards, meta = await _run_card_group(
            gateway,
            plan,
            common=common,
            docs_by_id=docs_by_id,
            alias_map=alias_map,
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
        )
        cards.extend(group_cards)

    _raise_if_stopped(cancel_event, deadline_at)
    summary_plan = plan_materials_summary_group(document_ids=tuple(ordered_document_ids))
    summary_raw = await gateway.complete_structured(
        "materials",
        _summary_payload(common, summary_plan, cards, docs_by_id),
        alias_map=alias_map.as_dict(),
        project_id=project_id,
        run_id=run_id,
        task_step_id=task_step_id,
        group_key=summary_plan.group_key,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
    )
    summary_meta = summary_raw.pop("_meta", {})
    meta = summary_meta if isinstance(summary_meta, dict) else meta

    merged = {
        "cards": cards,
        "summary": summary_raw.get("summary"),
        "challenges": summary_raw.get("challenges"),
    }
    merged = validate_materials_payload(merged, allowed_document_ids=allowed_docs)
    artifact_path: str | None = None
    committed = False
    try:
        with db.session() as session:
            evidence_rows = {
                e.id: e
                for e in session.execute(select(Evidence).where(Evidence.project_id == project_id)).scalars().all()
            }
            cleaned, report = clean_and_validate(
                merged,
                alias_map=alias_map,
                evidence_by_id=evidence_rows,
                project_id=project_id,
                allowed_document_ids=allowed_docs,
            )
            cleaned = _normalized_content(cleaned)
            # every materials card may only cite evidence from its OWN paper;
            # cross-document links are dropped and rejected, not rendered.
            doc_by_evidence = {evidence_id: evidence.document_id for evidence_id, evidence in evidence_rows.items()}
            for card in cleaned.get("cards") or []:
                card_document = card.get("document_id")
                for item in card.get("usable_content") or []:
                    for evidence_id in list(item.get("evidence_ids") or []):
                        if doc_by_evidence.get(evidence_id) != card_document:
                            report.add(
                                "EVIDENCE_OUT_OF_SCOPE",
                                evidence_id=evidence_id,
                                document_id=card_document,
                            )
                            item["evidence_ids"].remove(evidence_id)
            violations = report.violations
            if violations:
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    message="研究材料引用校验失败。",
                    detail={"violations": violations[:8]},
                    scope={"stage": "materials"},
                )
            shape_violations = materials_shape_violations(cleaned, allowed_document_ids=allowed_docs)
            if shape_violations:
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    message="研究材料结构校验失败。",
                    detail={"violations": shape_violations[:8]},
                    scope={"stage": "materials"},
                )
            _raise_if_stopped(cancel_event, deadline_at)
            artifact_path, digest, name = write_artifact(settings, project_id, "materials", cleaned)
            input_key = materials_input_key(
                effective[0],
                effective[1],
                effective[2],
                ordered_document_ids,
            )
            demote_current(session, project_id, "materials", input_key)
            artifact = Artifact(
                id=new_id("art"),
                project_id=project_id,
                kind="materials",
                key=input_key,
                path=artifact_path,
                content_hash=digest,
                validity_key=identity,
                validated_at=dt.datetime.now(dt.UTC),
                is_current=True,
                metadata_json={
                    "file": name,
                    "documents": len(ordered_document_ids),
                    "provider_mode": meta.get("provider_mode"),
                },
            )
            session.add(artifact)
            session.flush()
            _raise_if_stopped(cancel_event, deadline_at)
            result = {
                "artifact_id": artifact.id,
                "reused": False,
                "content": _content_for_relevance(cleaned, relevance),
                "provider_mode": meta.get("provider_mode"),
                "model_call_id": meta.get("model_call_id"),
                "document_count": len(ordered_document_ids),
                "generated_at": isoformat_utc(artifact.created_at),
            }
        committed = True
        return result
    except BaseException:
        if not committed:
            discard_artifact_file(artifact_path)
        raise


def current_materials(
    session: Session,
    project_id: str,
    *,
    direction: str | None = None,
    question: str | None = None,
    purpose: str | None = None,
    document_ids: list[str] | None = None,
    model_id: str = "",
) -> dict[str, Any]:
    """Restore the current materials without any model call or reparse.

    Accepts the same valid inputs as POST; the match follows the full cache
    identity (profile + selected documents + current evidence content), so a
    stale artifact for different inputs is a clean NOT_FOUND instead of a
    silent reuse.
    """
    project = session.get(Project, project_id)
    if project is None:
        raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
    effective_direction = direction or project.research_direction
    effective_question = question or project.research_question
    effective_purpose = purpose or project.purpose
    documents = list(
        session.execute(
            select(Document).where(Document.project_id == project_id, Document.deleted_at.is_(None)).order_by(Document.paper_no)
        ).scalars()
    )
    if document_ids:
        wanted = set(document_ids)
        documents = [document for document in documents if document.id in wanted]
    docs_payload: list[str] = []
    digest_parts: list[str] = []
    for document in documents:
        rows = candidates_for_document(
            session,
            project_id,
            document.id,
            limit=4,
            record_trace=False,
        )
        if not rows:
            continue
        docs_payload.append(document.id)
        digest_parts.append(sha("\x1f".join(f"{e.id}:{e.quote_raw}:{e.page_index}" for e in rows)))
    identity = materials_identity(
        direction=effective_direction,
        question=effective_question,
        purpose=effective_purpose,
        document_ids=docs_payload,
        evidence_digest=sha("\x1e".join(digest_parts)) if digest_parts else "",
        model_id=model_id,
    )
    artifacts = list(
        session.execute(
            select(Artifact).where(Artifact.project_id == project_id, Artifact.kind == "materials", Artifact.is_current.is_(True))
        ).scalars()
    )
    artifact = next((row for row in artifacts if row.validity_key == identity), None)
    if artifact is None:
        raise CoScienceError(
            "NOT_FOUND",
            message="尚未生成研究材料；材料只在用户主动请求时生成。",
            scope={"project_id": project_id},
        )
    content = load_artifact_json(session, artifact, project_id=project_id, kind="materials")
    if content is None or materials_shape_violations(content, allowed_document_ids=set(docs_payload)):
        raise CoScienceError(
            "NOT_FOUND",
            message="研究材料产物缺失、已失效或结构不符合契约，请重新生成。",
            scope={"project_id": project_id},
        )
    return {
        "artifact_id": artifact.id,
        "reused": True,
        "content": _normalized_content(content),
        "provider_mode": (artifact.metadata_json or {}).get("provider_mode"),
        "model_call_id": None,
        "document_count": (artifact.metadata_json or {}).get("documents"),
        "generated_at": isoformat_utc(artifact.created_at),
    }
