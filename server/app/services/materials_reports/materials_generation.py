"""Materials generation: profile/scope resolution, cache reuse and persistence."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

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
    "allowed_values": ["high", "medium", "low"],
    "fallback": "unrated",
    "instruction": (
        "每张卡片的 relevance_level 必须是 high、medium、low 之一，"
        "表示该文献对当前研究问题的相关程度；无法判断时省略该字段，由服务端记为 unrated。"
    ),
}


def _normalized_content(content: dict[str, Any]) -> dict[str, Any]:
    """Serve a stable rating shape: a missing/null rating is unrated, not low."""
    cards: list[Any] = []
    for card in content.get("cards") or []:
        if isinstance(card, dict):
            card = {**card}
            if card.get("relevance_level") is None:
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
) -> dict[str, Any]:
    if relevance is not None and relevance not in RELEVANCE_LEVELS:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"相关度仅支持 {'/'.join(RELEVANCE_LEVELS)}。",
        )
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
        docs_payload = []
        evidence_digest_parts: list[str] = []
        for document in documents:
            rows = candidates_for_document(session, project_id, document.id, limit=4)
            if not rows:
                continue
            docs_payload.append(
                {
                    "document_id": document.id,
                    "paper_no": document.paper_no,
                    "title": document.title,
                    "evidence": [
                        {"alias": alias_map.add(e.id), "page_index": e.page_index, "text": e.quote_raw} for e in rows
                    ],
                }
            )
            # evidence content/version: quote hash + id per row keeps the cache
            # identity sensitive to the current actual evidence content.
            evidence_digest_parts.append(
                sha("\x1f".join(f"{e.id}:{e.quote_raw}:{e.page_index}" for e in rows))
            )
        if not docs_payload:
            raise CoScienceError("VALIDATION_FAILED", message="文献尚未解析出可引用文本。")
        payload = {
            "research_direction": direction or project.research_direction,
            "research_question": question or project.research_question,
            "purpose": purpose or project.purpose,
            "documents": docs_payload,
            "relevance_level_contract": MATERIALS_RELEVANCE_CONTRACT,
        }
        allowed_docs = {d["document_id"] for d in docs_payload}
        effective = (
            direction or project.research_direction,
            question or project.research_question,
            purpose or project.purpose,
        )
        identity = materials_identity(
            direction=effective[0],
            question=effective[1],
            purpose=effective[2],
            document_ids=[d["document_id"] for d in docs_payload],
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

    raw = await gateway.complete_json(
        stage="materials",
        payload=payload,
        alias_map=alias_map.as_dict(),
        project_id=project_id,
        run_id=run_id,
        task_step_id=task_step_id,
    )
    raw = validate_materials_payload(raw, allowed_document_ids=allowed_docs)
    meta = raw.pop("_meta", {})
    if not isinstance(meta, dict):
        meta = {}
    artifact_path: str | None = None
    committed = False
    try:
        with db.session() as session:
            evidence_rows = {
                e.id: e
                for e in session.execute(select(Evidence).where(Evidence.project_id == project_id)).scalars().all()
            }
            cleaned, report = clean_and_validate(
                raw,
                alias_map=alias_map,
                evidence_by_id=evidence_rows,
                project_id=project_id,
                allowed_document_ids=allowed_docs,
            )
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
            for card in cleaned.get("cards") or []:
                # the request's relevance is a response filter; the artifact keeps
                # the model's own rating and only defaults a missing/null one to
                # unrated (never low).
                if card.get("relevance_level") is None:
                    card["relevance_level"] = "unrated"
            artifact_path, digest, name = write_artifact(settings, project_id, "materials", cleaned)
            input_key = materials_input_key(
                effective[0],
                effective[1],
                effective[2],
                [d["document_id"] for d in docs_payload],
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
                    "documents": len(docs_payload),
                    "provider_mode": meta.get("provider_mode"),
                },
            )
            session.add(artifact)
            session.flush()
            result = {
                "artifact_id": artifact.id,
                "reused": False,
                "content": _content_for_relevance(cleaned, relevance),
                "provider_mode": meta.get("provider_mode"),
                "model_call_id": meta.get("model_call_id"),
                "document_count": len(docs_payload),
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
        rows = candidates_for_document(session, project_id, document.id, limit=4)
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
