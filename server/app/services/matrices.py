"""Cross-paper matrix generation: cells, difference groups and carry-over.

This module owns the multi-document matrix pipeline. Evidence validation and
persistence follow the same rules as the single-paper card pipeline; shared
session helpers live in :mod:`app.services.analysis_shared`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import Database
from ..errors import CoScienceError
from ..ids import new_id
from ..llm.gateway import ModelGateway
from ..models import (
    Claim,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    PaperCard,
    Project,
    Template,
)
from ..parsing.pdf import PARSER_VERSION
from .analysis_shared import current_card, evidence_with_kinds, project_profile_hash, source_kind_for
from .evidence import AliasMap, clean_and_validate
from .keywords import keywords_for
from .retrieval import candidates_for_document, negative_check
from .templates import EXTRACTION_SEMANTICS_VERSION, content_hash, field_hash, resolve_template, template_fields
from .validity import matrix_validity_key, request_model_id

MATRIX_SCHEMA = """matrix 任务必须严格按以下结构返回单个 JSON 对象（字段名完全一致，否则会被拒绝）：
- "cells": 数组，每篇论文 × 每个维度一个单元格，每个单元格含：
  {"document_id": "<论文id>", "dimension_key": "<维度key>", "text": "该论文在该维度的具体观点（中文）", "stance": "reported", "evidence_ids": ["E1"]}
  stance 只能是 reported / not_reported / insufficient_evidence；未报告时 text 为空、evidence_ids 为空数组、stance 用 not_reported。
- "difference_groups": 数组，记录跨论文的真实观点差异，每组含：
  {"dimension_key": "<维度key>", "relation": "consistent|complementary|genuine_difference|conflict|incomparable", "comparability": "comparable|limited|not_directly_comparable", "rationale": "分歧维度与原因（中文）", "sides": [
    {"document_id": "<论文A>", "position": "该论文的具体观点（中文）", "evidence_ids": ["E1"]},
    {"document_id": "<论文B>", "position": "另一论文的具体观点（中文）", "evidence_ids": ["E2"]}
  ]}
  每组 sides 必须来自不同论文且各自有证据；不要把研究对象不同直接判定为结论冲突。
硬性要求：
1. 文本一律用 "text"，证据引用一律用 "evidence_ids"（数组，只含证据目录中的别名 E1、E2…），不要用 value/content/evidence/evidence_aliases 等其他字段名。
2. cells 必须覆盖全部论文 × 全部维度；未报告的维度用 not_reported 而不是留空或编造。
3. 没有真实差异时不要伪造 conflict；证据不足的维度用 not_reported。
"""

DIMENSIONS = [
    {"key": "research_question", "label": "研究问题"},
    {"key": "core_claim", "label": "核心论点"},
    {"key": "theory_method", "label": "理论与方法"},
    {"key": "sample_data", "label": "样本与数据"},
    {"key": "key_evidence", "label": "关键证据"},
    {"key": "main_conclusion", "label": "主要结论"},
    {"key": "applicability", "label": "适用边界"},
    {"key": "limitation", "label": "局限"},
]

DIMENSION_KEYS = [d["key"] for d in DIMENSIONS]

ALLOWED_RELATIONS = {"consistent", "complementary", "genuine_difference", "conflict", "incomparable", "insufficient_evidence"}
STANCES = {"reported", "not_reported", "insufficient_evidence"}
# legacy model output (and legacy rows) used the comparability wording for the
# relation field; it is accepted as a synonym of ``incomparable``.
RELATION_ALIASES = {"not_directly_comparable": "incomparable"}


def normalize_relation(value: Any) -> str:
    relation = RELATION_ALIASES.get(str(value or ""), str(value or ""))
    return relation if relation in ALLOWED_RELATIONS else "insufficient_evidence"


def normalize_stance(value: Any) -> str:
    stance = str(value or "")
    return stance if stance in STANCES else "insufficient_evidence"


def _utc_naive(value: dt.datetime) -> dt.datetime:
    return value.astimezone(dt.UTC).replace(tzinfo=None) if value.tzinfo is not None else value


def paper_no_sort_key(paper_no: str) -> tuple[int, int, str]:
    """Display order for P1..P10: numeric suffix first, never string order."""
    text = str(paper_no or "")
    match = re.search(r"\d+", text)
    return (0, int(match.group()), text) if match else (1, 0, text)


def _card_history(session: Session, document_id: str) -> list[PaperCard] | None:
    """Cards of one document, newest first, or None when ordering is impossible.

    A card without a timestamp cannot be ordered against the matrix, so callers
    must stay conservative for that document.
    """
    candidates = list(
        session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == document_id)
            .order_by(PaperCard.created_at.desc(), PaperCard.artifact_version.desc())
        ).scalars()
    )
    if any(candidate.created_at is None for candidate in candidates):
        return None
    return candidates


def _card_at_or_before(history: list[PaperCard], matrix_time: dt.datetime) -> PaperCard | None:
    for candidate in history:
        if _utc_naive(candidate.created_at) <= matrix_time:
            return candidate
    return None


def _card_semantics_version(card_json: dict[str, Any]) -> str:
    return str(((card_json or {}).get("template") or {}).get("extraction_semantics_version") or "0")


def _card_field_signature(card_json: dict[str, Any], key: str) -> tuple[tuple[str, tuple[str, ...], str], ...]:
    items = (card_json.get("template_fields") or {}).get(key) or []
    signature: list[tuple[str, tuple[str, ...], str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        signature.append(
            (
                str(item.get("text") or ""),
                tuple(
                    str(evidence_id)
                    for evidence_id in (item.get("evidence_ids") or [])
                    if isinstance(evidence_id, str)
                ),
                str(item.get("statement_type") or "direct"),
            )
        )
    return tuple(signature)


def _matrix_card_snapshots(
    session: Session, previous_matrix: Matrix, previous_cells: list[MatrixCell]
) -> dict[str, tuple[PaperCard, PaperCard]]:
    """Per previous-matrix document: (current card, card the matrix was built from).

    A matrix only stores a hashed validity key, so the snapshot is the latest
    card version created no later than the matrix itself. Carry-over compares
    the current card with that snapshot: a field re-extracted after the matrix
    (different text/evidence/statement type) or a card written under legacy
    extraction semantics is never carried, so old source results cannot
    resurrect through the matrix.
    """
    if previous_matrix.created_at is None:
        return {}
    matrix_time = _utc_naive(previous_matrix.created_at)
    snapshots: dict[str, tuple[PaperCard, PaperCard]] = {}
    for document_id in sorted({cell.document_id for cell in previous_cells}):
        current = current_card(session, document_id)
        if current is None or _card_semantics_version(current.fields_json) != EXTRACTION_SEMANTICS_VERSION:
            continue
        # A card without a timestamp cannot be ordered against the matrix. It
        # may be the version the matrix was built from, so no snapshot is
        # trusted for this document.
        history = _card_history(session, document_id)
        if history is None:
            continue
        snapshot = _card_at_or_before(history, matrix_time)
        if snapshot is None or _card_semantics_version(snapshot.fields_json) != EXTRACTION_SEMANTICS_VERSION:
            continue
        snapshots[document_id] = (current, snapshot)
    return snapshots


def _matrix_previous_card_versions(
    session: Session, previous_matrix: Matrix, previous_cells: list[MatrixCell]
) -> dict[str, int]:
    """Card versions the previous matrix was actually built from.

    ``Matrix.validity_key`` is the only persisted identity of the inputs, so a
    reuse decision has to rebuild its ``cards`` input from history: the latest
    card at or before the matrix timestamp per document. Unknown timestamps
    return no versions, which makes the caller conservative.
    """
    if previous_matrix.created_at is None:
        return {}
    matrix_time = _utc_naive(previous_matrix.created_at)
    versions: dict[str, int] = {}
    for document_id in sorted({cell.document_id for cell in previous_cells}):
        history = _card_history(session, document_id)
        if history is None:
            return {}
        snapshot = _card_at_or_before(history, matrix_time)
        if snapshot is None:
            return {}
        versions[document_id] = snapshot.artifact_version
    return versions


def _carried_difference_groups(
    session: Session,
    previous_matrix: Matrix,
    *,
    allowed_document_ids: set[str],
    dimension_keys: set[str],
) -> list[dict[str, Any]]:
    """Copy difference groups that are still valid for the current template.

    Carried groups keep their persisted Evidence IDs (trusted rows validated
    here), never the model-facing alias map: the model only sees aliases that
    actually appeared in its own payload. Groups outside the template or with
    stale/cross-paper evidence are dropped instead of being rendered.
    """
    groups = list(
        session.execute(
            select(DifferenceGroup)
            .where(DifferenceGroup.matrix_id == previous_matrix.id)
            .order_by(DifferenceGroup.created_at, DifferenceGroup.id)
        ).scalars()
    )
    if not groups:
        return []
    sides = list(
        session.execute(select(DifferenceSide).where(DifferenceSide.group_id.in_([g.id for g in groups]))).scalars()
    )
    sides_by_group: dict[str, list[DifferenceSide]] = {}
    for side in sides:
        sides_by_group.setdefault(side.group_id, []).append(side)
    evidence_cache: dict[str, Evidence | None] = {}
    carried: list[dict[str, Any]] = []
    for group in groups:
        if group.dimension_key not in dimension_keys:
            continue
        carried_sides: list[dict[str, Any]] = []
        for side in sorted(sides_by_group.get(group.id, []), key=lambda row: row.side):
            if side.document_id not in allowed_document_ids:
                continue
            evidence_ids: list[str] = []
            for evidence_id in side.evidence_ids_json:
                if evidence_id not in evidence_cache:
                    evidence_cache[evidence_id] = session.get(Evidence, evidence_id)
                evidence = evidence_cache[evidence_id]
                if evidence is None or evidence.state != "active" or evidence.document_id != side.document_id:
                    continue
                evidence_ids.append(evidence.id)
            if not evidence_ids:
                continue
            carried_sides.append({"document_id": side.document_id, "position": side.position, "evidence_ids": evidence_ids})
        if not carried_sides:
            continue
        carried.append(
            {
                "dimension_key": group.dimension_key,
                "relation": normalize_relation(group.relation),
                "comparability": group.comparability,
                "rationale": group.rationale,
                "sides": carried_sides,
            }
        )
    return carried

def _carried_cells_with_active_evidence(
    session: Session,
    project_id: str,
    carried: dict[tuple[str, str], MatrixCell],
) -> dict[tuple[str, str], MatrixCell]:
    """Keep only carried cells whose persisted evidence still backs them.

    A reported cell must have at least one EvidenceLink and every linked
    Evidence row must be active and owned by the cell's own paper. Otherwise
    the cell goes back to the model instead of producing a ``complete`` matrix
    that the export pre-flight would reject.
    """
    if not carried:
        return {}
    claim_ids = {cell.claim_id for cell in carried.values() if cell.claim_id}
    links_by_claim: dict[str, list[EvidenceLink]] = {}
    if claim_ids:
        for link in session.execute(
            select(EvidenceLink).where(EvidenceLink.claim_id.in_(claim_ids))
        ).scalars():
            links_by_claim.setdefault(link.claim_id, []).append(link)
    evidence_ids = {link.evidence_id for links in links_by_claim.values() for link in links}
    evidence_by_id = {
        evidence.id: evidence
        for evidence in (
            session.execute(select(Evidence).where(Evidence.id.in_(evidence_ids))).scalars()
            if evidence_ids
            else []
        )
    }
    valid: dict[tuple[str, str], MatrixCell] = {}
    for key, cell in carried.items():
        if cell.project_id != project_id:
            continue
        links = links_by_claim.get(cell.claim_id or "", [])
        if (cell.stance == "reported" or cell.evidence_count > 0) and not links:
            continue
        if any(
            (evidence := evidence_by_id.get(link.evidence_id)) is None
            or evidence.state != "active"
            or evidence.project_id != project_id
            or evidence.document_id != cell.document_id
            for link in links
        ):
            continue
        valid[key] = cell
    return valid


def _matrix_shape_violations(data: dict[str, Any]) -> list[str]:
    """Central shape validation for model cells and difference groups.

    Types are checked here so malformed model output becomes one uniform
    ``MODEL_SCHEMA_VIOLATION`` instead of a silently skipped row or a database
    error. Semantic cleanup (unknown dimensions, duplicate sides, empty groups)
    stays in the persistence loop.
    """
    violations: list[str] = []
    cells = data.get("cells")
    if cells is None:
        cells = []
    if not isinstance(cells, list):
        return ["cells 必须是数组。"]
    for index, cell in enumerate(cells):
        if not isinstance(cell, dict):
            violations.append(f"cells[{index}] 必须是对象。")
            continue
        if not isinstance(cell.get("document_id"), str):
            violations.append(f"cells[{index}].document_id 必须是字符串。")
        if not isinstance(cell.get("dimension_key"), str):
            violations.append(f"cells[{index}].dimension_key 必须是字符串。")
        text = cell.get("text")
        if text is not None and not isinstance(text, str):
            violations.append(f"cells[{index}].text 必须是字符串。")
    groups = data.get("difference_groups")
    if groups is None:
        groups = []
    if not isinstance(groups, list):
        violations.append("difference_groups 必须是数组。")
        return violations
    for index, group in enumerate(groups):
        if not isinstance(group, dict):
            violations.append(f"difference_groups[{index}] 必须是对象。")
            continue
        dimension_key = group.get("dimension_key")
        if not isinstance(dimension_key, str):
            violations.append(f"difference_groups[{index}].dimension_key 必须是字符串。")
        rationale = group.get("rationale")
        if rationale is not None and not isinstance(rationale, str):
            violations.append(f"difference_groups[{index}].rationale 必须是字符串。")
        comparability = group.get("comparability")
        if comparability is not None and not isinstance(comparability, str):
            violations.append(f"difference_groups[{index}].comparability 必须是字符串。")
        sides = group.get("sides")
        if sides is None:
            sides = []
        if not isinstance(sides, list):
            violations.append(f"difference_groups[{index}].sides 必须是数组。")
            continue
        for side_index, side in enumerate(sides):
            if not isinstance(side, dict):
                violations.append(f"difference_groups[{index}].sides[{side_index}] 必须是对象。")
                continue
            if not isinstance(side.get("document_id"), str):
                violations.append(f"difference_groups[{index}].sides[{side_index}].document_id 必须是字符串。")
            position = side.get("position")
            if position is not None and not isinstance(position, str):
                violations.append(f"difference_groups[{index}].sides[{side_index}].position 必须是字符串。")
    return violations


def _matrix_payload(
    session: Session,
    project: Project,
    documents: list[Document],
    cards: dict[str, dict[str, Any]],
    alias_map: AliasMap,
    dimensions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Per-document payload for matrix generation.

    Besides the summary and generic candidates, each document carries its
    template_fields values together with the SOURCE-MATCHED evidence aliases
    (even when those are outside the generic top-6 candidates), so matrix
    columns are driven by the structured extraction rather than re-derived
    from the summary.
    """
    dimension_keys = [field["key"] for field in dimensions]
    source_by_key = {field["key"]: field.get("source", "body") for field in dimensions}
    docs_payload = []
    for document in documents:
        evidence_rows = candidates_for_document(session, project.id, document.id, limit=6)
        card_json = cards.get(document.id, {})
        wanted_kinds = {source_kind_for(source) for source in source_by_key.values() if source in ("table", "figure_caption")}
        # source-matched evidence for the affected columns, beyond the generic set
        extra_evidence: list[Evidence] = []
        kind_by_evidence_id = {
            evidence.id: kind or "text"
            for evidence, kind in evidence_with_kinds(session, project.id, document.id)
        }
        for evidence, kind in evidence_with_kinds(session, project.id, document.id):
            if kind in wanted_kinds:
                extra_evidence.append(evidence)
        extra_evidence.sort(key=lambda row: (row.page_index, row.char_start))
        seen_ids = {row.id for row in evidence_rows}
        evidence_payload = [
            {"alias": alias_map.add(e.id), "page_index": e.page_index, "text": e.quote_raw, "source": kind_by_evidence_id.get(e.id, "text")} for e in evidence_rows
        ]
        for evidence in extra_evidence[:6]:
            if evidence.id not in seen_ids:
                evidence_payload.append(
                    {"alias": alias_map.add(evidence.id), "page_index": evidence.page_index, "text": evidence.quote_raw, "source": kind_by_evidence_id.get(evidence.id, "text")}
                )
                seen_ids.add(evidence.id)
        # per-field structured values with their evidence expressed as aliases
        # so the model may cite them through the same alias whitelist. Only
        # evidence that is appended to the catalog may enter the whitelist:
        # the model must never receive an alias for text it cannot read.
        template_fields: dict[str, list[dict[str, Any]]] = {}
        stored_fields = card_json.get("template_fields") or {}
        for key in dimension_keys:
            items = stored_fields.get(key) or []
            converted: list[dict[str, Any]] = []
            for item in items if isinstance(items, list) else []:
                cited_aliases: list[str] = []
                for evidence_id in item.get("evidence_ids") or []:
                    if not isinstance(evidence_id, str):
                        continue
                    evidence = session.get(Evidence, evidence_id)
                    if evidence is None or evidence.document_id != document.id or evidence.state != "active":
                        continue
                    if evidence.id not in seen_ids:
                        evidence_payload.append(
                            {"alias": alias_map.add(evidence.id), "page_index": evidence.page_index, "text": evidence.quote_raw, "source": kind_by_evidence_id.get(evidence.id, "text")}
                        )
                        seen_ids.add(evidence.id)
                    alias = alias_map.add(evidence.id)
                    if alias not in cited_aliases:
                        cited_aliases.append(alias)
                entry = {
                    "text": item.get("text", ""),
                    "evidence_ids": cited_aliases,
                    "statement_type": item.get("statement_type", "direct"),
                }
                if item.get("verification_note"):
                    entry["verification_note"] = item["verification_note"]
                converted.append(entry)
            template_fields[key] = converted
        docs_payload.append(
            {
                "document_id": document.id,
                "paper_no": document.paper_no,
                "title": document.title,
                "summary": [s.get("text") for s in card_json.get("summary_sentences", [])],
                "template_fields": template_fields,
                "evidence": evidence_payload,
            }
        )
    return {
        "research_direction": project.research_direction,
        "research_question": project.research_question,
        "dimensions": dimensions,
        "documents": docs_payload,
    }

async def generate_matrix(
    db: Database,
    gateway: ModelGateway,
    *,
    project_id: str,
    document_ids: list[str],
    run_id: str | None = None,
    task_step_id: str | None = None,
    fault: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
    template_id: str | None = None,
) -> dict[str, Any]:
    with db.session() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
        template = resolve_template(session, project_id, template_id)
        dimensions = template_fields(template)
        dimension_keys = [field["key"] for field in dimensions]
        template_digest = content_hash(dimensions)
        # previous matrix + its template snapshot decide which columns can
        # carry over; card regeneration may already have marked it stale, so
        # pick the latest matrix regardless of its is_current flag.
        previous_matrix = (
            session.execute(
                select(Matrix).where(Matrix.project_id == project_id).order_by(Matrix.artifact_version.desc(), Matrix.created_at.desc())
            )
            .scalars()
            .first()
        )
        previous_template = session.get(Template, previous_matrix.template_id) if previous_matrix is not None and previous_matrix.template_id else None
        previous_template_digest = content_hash(template_fields(previous_template))
        previous_field_hashes = {field["key"]: field_hash(field) for field in template_fields(previous_template)}
        current_hashes = {field["key"]: field_hash(field) for field in dimensions}
        documents = list(
            session.execute(
                select(Document).where(
                    Document.project_id == project_id,
                    Document.deleted_at.is_(None),
                    Document.status != "deleted",
                    Document.merged_into.is_(None),
                    Document.id.in_(document_ids),
                )
            ).scalars()
        )
        documents.sort(key=lambda document: paper_no_sort_key(document.paper_no))
        if len(documents) < 2:
            raise CoScienceError("VALIDATION_FAILED", message="生成观点矩阵至少需要两篇文献。")
        valid_doc_ids = {document.id for document in documents}
        cards: dict[str, dict[str, Any]] = {}
        card_versions: dict[str, int] = {}
        for document in documents:
            card = current_card(session, document.id)
            if card:
                cards[document.id] = card.fields_json
                card_versions[document.id] = card.artifact_version
        if not cards:
            raise CoScienceError("VALIDATION_FAILED", message="尚未生成任何论文卡片，无法汇总矩阵。")
        request_model = request_model_id(
            getattr(gateway, "settings", None),
            fallback=previous_matrix.model_id if previous_matrix is not None else "",
        )
        profile_hash = project_profile_hash(session, project_id)
        previous_cells: list[MatrixCell] = []
        previous_cell_versions: dict[str, int] = {}
        contract_unchanged = False
        carried: dict[tuple[str, str], MatrixCell] = {}
        if previous_matrix is not None:
            previous_cells = list(
                session.execute(select(MatrixCell).where(MatrixCell.matrix_id == previous_matrix.id)).scalars()
            )
            previous_cell_versions = _matrix_previous_card_versions(session, previous_matrix, previous_cells)
            # The stored validity key is the only persisted identity of the
            # inputs that produced the old cells. Rebuild it with the template
            # snapshot the matrix used and the current model/stage/profile and
            # the card versions it was built from. If that contract moved, no
            # old cell may be stamped as valid for the current model.
            if previous_cell_versions:
                contract_unchanged = previous_matrix.validity_key == matrix_validity_key(
                    parser_version=PARSER_VERSION,
                    model_id=request_model,
                    profile_hash=profile_hash,
                    template_hash=previous_template_digest,
                    document_ids=set(previous_cell_versions),
                    card_versions=previous_cell_versions,
                )
            if contract_unchanged:
                # A stale card (field re-extracted after the matrix, or legacy
                # extraction semantics) makes the affected old cells unusable:
                # carrying them would resurrect evidence the current card no
                # longer supports.
                card_snapshots = _matrix_card_snapshots(session, previous_matrix, previous_cells)
                for cell in previous_cells:
                    # A cell outside the current active document set (for
                    # example a soft-deleted paper) is never carried and never
                    # counted: the new matrix owns only active documents.
                    if cell.document_id not in valid_doc_ids:
                        continue
                    snapshot_pair = card_snapshots.get(cell.document_id)
                    if snapshot_pair is None:
                        continue
                    current_card_row, snapshot_card_row = snapshot_pair
                    dimension_key = cell.dimension_key
                    if (
                        dimension_key not in current_hashes
                        or previous_field_hashes.get(dimension_key) != current_hashes[dimension_key]
                    ):
                        continue
                    if _card_field_signature(current_card_row.fields_json, dimension_key) != _card_field_signature(
                        snapshot_card_row.fields_json, dimension_key
                    ):
                        continue
                    carried[(cell.document_id, dimension_key)] = cell
            carried = _carried_cells_with_active_evidence(session, project_id, carried)
        # Pure local reuse is allowed when the stored validity key proves every
        # non-template input is unchanged (current model, stage fingerprint and
        # profile, parser version, plus the template snapshot and card versions
        # the old matrix was built from) and every current active
        # (document, dimension) pair still has a signature-identical carried
        # cell. ``stale`` qualifies because card regeneration marks the old
        # matrix stale before its identical-signature replacement is rebuilt;
        # ``partial`` never does, so an incomplete old product stays
        # model-backed.
        all_pairs_carried = (
            previous_matrix is not None
            and bool(previous_cell_versions)
            and all((document.id, dimension) in carried for document in documents for dimension in dimension_keys)
        )
        reuse_previous = bool(
            contract_unchanged
            and previous_matrix is not None
            and previous_matrix.status in ("complete", "stale")
            and all_pairs_carried
        )
        # Only added/modified dimensions and (paper, dimension) pairs without a
        # valid carried cell go to the model; unchanged cells are carried.
        if previous_matrix is None:
            affected_dimensions = list(dimensions)
        else:
            affected_dimensions = [
                field
                for field in dimensions
                if previous_field_hashes.get(field["key"]) != current_hashes[field["key"]]
                or any((document.id, field["key"]) not in carried for document in documents)
            ]
        if not affected_dimensions and not reuse_previous:
            # Every pair is covered but the old record may not be reused as a
            # whole (for example it was manually marked partial). Regenerate
            # all columns and do not mix in the old cells, so the model result
            # is actually used instead of a full request whose output would be
            # discarded for every pair.
            affected_dimensions = list(dimensions)
            carried = {}
        alias_map = AliasMap()
        allowed_docs = valid_doc_ids
        # difference groups for unchanged dimensions are carried from the
        # previous matrix; changed dimensions come from the model call below.
        unchanged_keys = {field["key"] for field in dimensions} - {field["key"] for field in affected_dimensions}
        carried_groups = (
            _carried_difference_groups(
                session,
                previous_matrix,
                allowed_document_ids=allowed_docs,
                dimension_keys=unchanged_keys,
            )
            if previous_matrix is not None and unchanged_keys and contract_unchanged
            else []
        )
        # Build the model payload while the short-lived session is still open:
        # the gateway await below must never run with a connection checked out.
        payload = (
            None
            if reuse_previous
            else _matrix_payload(session, project, documents, cards, alias_map, affected_dimensions)
        )

    if reuse_previous:
        # Fully carried rebuild (pure reorder, identical-signature card
        # version upgrade, active-document subset): rebuild the matrix from
        # the carried cells without calling the model again.
        raw = {
            "schema_version": "1.0",
            "dimensions": dimension_keys,
            "cells": [],
            "difference_groups": [],
        }
        meta = {
            "model_id": previous_matrix.model_id,
            "prompt_hash": previous_matrix.prompt_hash,
            "provider_mode": previous_matrix.provider_mode,
        }
    else:
        assert payload is not None
        raw = await gateway.complete_json(
            stage="matrix",
            payload=payload,
            alias_map=alias_map.as_dict(),
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            fault=fault,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            extra_system=MATRIX_SCHEMA,
        )
        if not isinstance(raw, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", message="矩阵模型必须返回 JSON 对象。", scope={"stage": "matrix"})
        meta = raw.pop("_meta", {})
        if not isinstance(meta, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", message="矩阵模型的 _meta 必须是对象。", scope={"stage": "matrix"})

    request_model = request_model_id(getattr(gateway, "settings", None), fallback=meta.get("model_id", ""))
    with db.session() as session:
        # The model may run for a while: never publish a matrix for documents
        # that were deleted or merged in the meantime.
        still_active = set(
            session.execute(
                select(Document.id).where(
                    Document.project_id == project_id,
                    Document.id.in_(allowed_docs),
                    Document.deleted_at.is_(None),
                    Document.status != "deleted",
                    Document.merged_into.is_(None),
                )
            ).scalars()
        )
        if still_active != allowed_docs:
            raise CoScienceError(
                "CONFLICT",
                message="矩阵生成期间文献已被删除或合并，未发布当前矩阵。",
                scope={"stage": "matrix", "missing_document_ids": sorted(allowed_docs - still_active)},
            )
        evidence_ids = {
            e.id: e
            for e in session.execute(
                select(Evidence).where(
                    Evidence.project_id == project_id,
                    Evidence.document_id.in_(allowed_docs),
                    Evidence.state == "active",
                )
            ).scalars().all()
        }
        cleaned, report = clean_and_validate(
            raw, alias_map=alias_map, evidence_by_id=evidence_ids, project_id=project_id, allowed_document_ids=allowed_docs
        )
        if not report.ok:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="矩阵引用校验失败，已拒绝写入。",
                detail={"violations": report.violations[:8]},
                scope={"stage": "matrix"},
            )

        shape_violations = _matrix_shape_violations(cleaned)
        if shape_violations:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="矩阵模型返回的结构不合法，已拒绝写入。",
                detail={"violations": shape_violations[:8]},
                scope={"stage": "matrix"},
            )
        cells = cleaned.get("cells") or []
        # A cell may only cite evidence of its own paper. Cross-paper evidence
        # inside the same matrix request is a model error, not something to
        # silently render under the wrong column.
        cell_document_violations = [
            f"单元格 {cell.get('document_id')}/{cell.get('dimension_key')} 引用了其他论文的证据：{evidence_id}"
            for cell in cells
            if isinstance(cell, dict)
            for evidence_id in (cell.get("evidence_ids") or [])
            if evidence_id in evidence_ids and evidence_ids[evidence_id].document_id != cell.get("document_id")
        ]
        if cell_document_violations:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="矩阵单元格引用了其他论文的证据，已拒绝写入。",
                detail={"violations": cell_document_violations[:8]},
                scope={"stage": "matrix"},
            )
        kind_by_evidence_id = {
            evidence.id: kind or "text"
            for document in documents
            for evidence, kind in evidence_with_kinds(session, project_id, document.id)
        }
        source_by_dimension = {field["key"]: source_kind_for(field.get("source", "body")) for field in dimensions}
        source_violations: list[str] = []

        def check_source(dimension: str, evidence_id: str, owner: str) -> None:
            expected = source_by_dimension.get(dimension)
            if expected is None:
                return
            actual = kind_by_evidence_id.get(evidence_id)
            if actual != expected:
                source_violations.append(f"{owner} 的 {dimension} 需要 {expected} 证据，实际为 {actual or '缺失'}：{evidence_id}")

        for cell in cells:
            if isinstance(cell, dict):
                for evidence_id in cell.get("evidence_ids") or []:
                    check_source(str(cell.get("dimension_key", "")), evidence_id, str(cell.get("document_id", "")))
        for group in cleaned.get("difference_groups") or []:
            if not isinstance(group, dict):
                continue
            for side in group.get("sides") or []:
                for evidence_id in side.get("evidence_ids") or []:
                    check_source(str(group.get("dimension_key", "")), evidence_id, str(side.get("document_id", "")))
        if source_violations:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="矩阵引用的来源类型与模板字段不匹配，已拒绝写入。",
                detail={"violations": source_violations[:8]},
                scope={"stage": "matrix"},
            )
        valid_doc_ids = {d.id for d in documents}
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for cell in cells:
            if not isinstance(cell, dict):
                continue
            document_id = cell.get("document_id")
            dimension = cell.get("dimension_key")
            if document_id not in valid_doc_ids or dimension not in dimension_keys:
                continue
            by_key[(document_id, dimension)] = cell

        matrix_version = (
            session.execute(select(func.max(Matrix.artifact_version)).where(Matrix.project_id == project_id)).scalar() or 0
        ) + 1
        session.execute(Matrix.__table__.update().where(Matrix.project_id == project_id).values(is_current=False))
        matrix = Matrix(
            id=new_id("mtx"),
            project_id=project_id,
            template_id=template.id,
            template_version=template.version,
            status="draft",
            artifact_version=matrix_version,
            provider_mode=meta.get("provider_mode", ""),
            model_id=meta.get("model_id", ""),
            prompt_hash=meta.get("prompt_hash", ""),
            validity_key=matrix_validity_key(
                parser_version=PARSER_VERSION,
                model_id=request_model,
                profile_hash=profile_hash,
                template_hash=template_digest,
                document_ids=valid_doc_ids,
                card_versions=card_versions,
            ),
            is_current=True,
            run_id=run_id,
        )
        session.add(matrix)
        session.flush()

        missing_docs = valid_doc_ids - set(cards)
        claim_ordinal = 1
        for document in documents:
            for dimension in dimension_keys:
                carried_cell = carried.get((document.id, dimension))
                if carried_cell is not None:
                    # unchanged template field: keep the previous column value,
                    # its claim, evidence links and human review state.
                    session.add(
                        MatrixCell(
                            id=new_id("cell"),
                            matrix_id=matrix.id,
                            project_id=project_id,
                            document_id=document.id,
                            dimension_key=dimension,
                            text=carried_cell.text,
                            stance=normalize_stance(carried_cell.stance),
                            review_state=carried_cell.review_state,
                            evidence_count=carried_cell.evidence_count,
                            claim_id=carried_cell.claim_id,
                        )
                    )
                    claim_ordinal += 1
                    continue
                cell = by_key.get((document.id, dimension))
                if cell is None:
                    stance = "insufficient_evidence"
                    cell_text = ""
                    evidence_list: list[str] = []
                    check = negative_check(session, project_id, document.id, keywords_for(dimension))
                    if check["hit_count"] > 0:
                        cell_text = f"检索命中 {check['hit_count']} 条相关证据，不能声称未报告。"

                else:
                    stance = normalize_stance(cell.get("stance"))
                    cell_text = str(cell.get("text") or "")
                    evidence_list = [
                        evidence_id
                        for evidence_id in (cell.get("evidence_ids") or [])
                        if isinstance(evidence_id, str)
                    ]
                    if stance == "reported" and not evidence_list:
                        stance = "insufficient_evidence"
                    if stance == "not_reported":
                        # an explicit not_reported cell must not keep a
                        # fabricated excerpt or citations
                        cell_text = ""
                        evidence_list = []
                    if stance in ("not_reported", "insufficient_evidence"):
                        check = negative_check(session, project_id, document.id, keywords_for(dimension))
                        if check["hit_count"] > 0:
                            stance = "insufficient_evidence"
                            cell_text = f"检索命中 {check['hit_count']} 条相关证据，不能声称未报告。"

                cell_claim = Claim(
                    id=new_id("clm"),
                    project_id=project_id,
                    document_id=document.id,
                    kind="matrix_cell",
                    ordinal=claim_ordinal,
                    slot=dimension,
                    text=cell_text,
                    statement_type="direct" if stance == "reported" else stance,
                    status="ok" if stance == "reported" else stance,
                    artifact_id=matrix.id,
                    run_id=run_id,
                )
                session.add(cell_claim)
                session.flush()
                if stance in ("not_reported", "insufficient_evidence"):
                    check = negative_check(session, project_id, document.id, keywords_for(dimension), claim_id=cell_claim.id)
                    if check["hit_count"] > 0:
                        stance = "insufficient_evidence"
                        cell_text = f"检索命中 {check['hit_count']} 条相关证据，不能声称未报告。"
                        cell_claim.text = cell_text
                        cell_claim.statement_type = "insufficient_evidence"
                        cell_claim.status = "needs_review"
                for evidence_id in evidence_list:
                    session.add(
                        EvidenceLink(
                            id=new_id("el"),
                            claim_id=cell_claim.id,
                            evidence_id=evidence_id,
                            relation="supports",
                            origin="model",
                            support_level="unverified",
                        )
                    )
                session.add(
                    MatrixCell(
                        id=new_id("cell"),
                        matrix_id=matrix.id,
                        project_id=project_id,
                        document_id=document.id,
                        dimension_key=dimension,
                        text=cell_text,
                        stance=stance,
                        review_state="unreviewed" if stance == "reported" else "needs_attention",
                        evidence_count=len(evidence_list),
                        claim_id=cell_claim.id,
                    )
                )
                claim_ordinal += 1

        # Carried groups for unchanged dimensions win over model duplicates: a
        # model that re-emits a dimension it was not asked to re-reason about
        # must not replace or duplicate the persisted human-visible group.
        carried_group_keys = {
            group["dimension_key"] for group in carried_groups if isinstance(group, dict)
        }
        model_groups = [
            group
            for group in (cleaned.get("difference_groups") or [])
            if not (isinstance(group, dict) and group.get("dimension_key") in carried_group_keys)
        ]
        groups = [*carried_groups, *model_groups]
        total_groups = 0
        real_groups = 0
        for group in groups:
            if not isinstance(group, dict):
                continue
            # a difference whose dimension is outside the current template is
            # dropped instead of being carried over from an older layout.
            if group.get("dimension_key") not in dimension_keys:
                report.add("DIFFERENCE_DIMENSION_OUTSIDE_TEMPLATE", dimension_key=str(group.get("dimension_key"))[:60])
                continue
            relation = normalize_relation(group.get("relation"))
            sides = group.get("sides") or []
            usable_sides: list[dict[str, Any]] = []
            seen_documents: set[str] = set()
            for side in sides:
                if not isinstance(side, dict) or side.get("document_id") not in valid_doc_ids:
                    continue
                # Evidence must belong to the side's own paper; cross-paper links
                # are dropped and recorded instead of being rendered as a difference.
                allowed_for_side = [
                    evidence_id
                    for evidence_id in side.get("evidence_ids", [])
                    if evidence_id in evidence_ids and evidence_ids[evidence_id].document_id == side["document_id"]
                ]
                if len(allowed_for_side) != len(side.get("evidence_ids", [])):
                    report.add("DIFFERENCE_SIDE_DOCUMENT_MISMATCH", document_id=side["document_id"])
                if not allowed_for_side:
                    continue
                # Two sides of a real difference must be two different papers:
                # A/A/B must become A/B, never A/A.
                if side["document_id"] in seen_documents:
                    continue
                seen_documents.add(side["document_id"])
                usable_sides.append({**side, "evidence_ids": allowed_for_side})
            if not usable_sides:
                # a group without any renderable side carries no meaning
                continue
            if len(seen_documents) < 2 and relation != "insufficient_evidence":
                relation = "insufficient_evidence"
            group_row = DifferenceGroup(
                id=new_id("dg"),
                matrix_id=matrix.id,
                project_id=project_id,
                dimension_key=group.get("dimension_key", ""),
                relation=relation,
                comparability=group.get("comparability", "partially_comparable"),
                rationale=group.get("rationale", ""),
            )
            session.add(group_row)
            session.flush()
            for index, side in enumerate(usable_sides[:2], start=1):
                session.add(
                    DifferenceSide(
                        id=new_id("ds"),
                        group_id=group_row.id,
                        document_id=side["document_id"],
                        claim_id=None,
                        side=index,
                        position=side.get("position", ""),
                        evidence_ids_json=side["evidence_ids"],
                    )
                )
            total_groups += 1
            # Only genuine disagreement counts towards the acceptance requirement.
            if relation in ("genuine_difference", "conflict") and len(seen_documents) >= 2:
                real_groups += 1

        covered = set(by_key) | set(carried)
        complete = not missing_docs and all(
            (d.id, dim) in covered for d in documents for dim in dimension_keys
        )
        matrix.status = "complete" if complete and documents else "partial"

    return {
        "matrix_id": matrix.id,
        "artifact_version": matrix_version,
        "status": matrix.status,
        "template_id": template.id,
        "template_version": template.version,
        "cells": len(documents) * len(dimension_keys),
        "carried_cells": len(carried),
        "difference_groups": real_groups,
        "genuine_difference_groups": real_groups,
        "total_difference_groups": total_groups,
        "missing_documents": sorted(missing_docs),
        "violations": report.violations,
        "model_call_id": meta.get("model_call_id"),
    }
