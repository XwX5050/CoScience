"""Read-side selection of exportable project data.

Only currently valid products enter an export:
- documents must be active (not soft-deleted and not merged away);
- evidence references stay exactly as the product stored them, so the
  pre-flight check can report manually invalidated / superseded / out-of-scope
  references instead of the product silently disappearing;
- the current complete matrix, materials and ready reports must be current
  artifacts. A product is historical only when it predates the latest parse
  artifact that actually invalidated evidence (``metadata.superseded > 0``); a
  no-op reparse never turns products built afterwards into history.

Historical rows stay in the database for reading and undo. Products or items
omitted because a product became history, its artifact is missing or corrupt,
a matrix cell/difference group belongs to an archived paper, a material item
belongs to an archived paper, or a note still points at archived evidence are
reported as non-blocking omissions in the export checks. A permission or
transient read failure raises ``INTERNAL_ERROR`` through the shared artifact
reader instead of pretending the artifact is missing. The remaining content
and links of active documents stay exportable.

User-authored history travels with the project: questions and their links,
project conversations with ``parent_id``/``fork_from_message_id`` and ordered
messages, message evidence links, and body annotations on active documents.
Evidence citations of archived papers are dropped per link with an omission;
the owning question/message text is kept. Message ``content`` is copied and
sanitised too: archived evidence is removed from citation blocks, cited/
unverified ids and understanding omissions, and archived document ids are
removed from every nested document-id field. The removed references are kept
as explicit message metadata and omissions, never as dangling UI chips.
Selection never reads settings, provider credentials or another project's
rows.
"""

from __future__ import annotations

import copy
import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..models import (
    Annotation,
    Artifact,
    Claim,
    Conversation,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    Message,
    MessageEvidenceLink,
    Note,
    NoteLink,
    PaperCard,
    Project,
    Question,
    QuestionLink,
    Report,
)
from .materials_reports.artifacts import artifact_content


def matrix_dimensions(session: Session, matrix: Matrix | None) -> list[dict[str, Any]]:
    """Dimensions from the matrix's own template snapshot (order = columns)."""
    if matrix is None:
        return []
    from ..models import Template
    from .templates import template_fields

    template = session.get(Template, matrix.template_id) if matrix.template_id else None
    return template_fields(template)


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _parse_superseded_count(metadata: Any) -> int:
    if not isinstance(metadata, dict):
        return 0
    value = metadata.get("superseded")
    if isinstance(value, bool):
        return 0
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(count, 0)


def latest_invalidation_times(session: Session, project_id: str) -> dict[str, dt.datetime]:
    """Most recent parse per document that actually superseded evidence.

    The parse artifact records how many previously active evidence rows became
    history. A reparse that reused every quote records ``superseded == 0`` and
    therefore is not an invalidation event for products built after the last
    real one.
    """
    latest: dict[str, dt.datetime] = {}
    rows = session.execute(
        select(Artifact.key, Artifact.created_at, Artifact.metadata_json).where(
            Artifact.project_id == project_id, Artifact.kind == "parse"
        )
    ).all()
    for key, created_at, metadata in rows:
        if not key or _parse_superseded_count(metadata) <= 0:
            continue
        stamp = _naive_utc(created_at)
        if stamp is None:
            continue
        if key not in latest or stamp > latest[key]:
            latest[key] = stamp
    return latest


def _historical_after_invalidation(
    created_at: dt.datetime | None,
    document_id: str,
    invalidations: dict[str, dt.datetime],
) -> bool:
    created = _naive_utc(created_at)
    invalidated = invalidations.get(document_id)
    if created is None or invalidated is None:
        return False
    return created < invalidated


def _omission(product: str, reason: str, **detail: Any) -> dict[str, Any]:
    return {"product": product, "reason": reason, **detail}


def _evidence_ids_of(item: Any) -> list[str]:
    if not isinstance(item, dict):
        return []
    return [evidence_id for evidence_id in item.get("evidence_ids") or [] if isinstance(evidence_id, str)]


CONTENT_EVIDENCE_FIELDS = frozenset({"cited_evidence_ids", "unverified_evidence_ids", "evidence_ids"})
CONTENT_EVIDENCE_ID_FIELDS = frozenset({"evidence_id"})
CONTENT_DOCUMENT_FIELDS = frozenset(
    {
        "used_document_ids",
        "retrieved_not_used_document_ids",
        "not_retrieved_document_ids",
        "scope_document_ids",
        "document_ids",
    }
)
CONTENT_DOCUMENT_ID_FIELDS = frozenset({"document_id"})


def _content_evidence_ids(content: Any) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(evidence_id: Any) -> None:
        if isinstance(evidence_id, str) and evidence_id not in seen:
            seen.add(evidence_id)
            ordered.append(evidence_id)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in CONTENT_EVIDENCE_FIELDS and isinstance(value, list):
                    for item in value:
                        add(item)
                elif key in CONTENT_EVIDENCE_ID_FIELDS and isinstance(value, str):
                    add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(content)
    return ordered


def _filter_document_ids(values: Any, document_ids: set[str]) -> tuple[list[Any], list[str]]:
    kept: list[Any] = []
    omitted: list[str] = []
    for value in values or []:
        if isinstance(value, str) and value not in document_ids:
            omitted.append(value)
            continue
        kept.append(value)
    return kept, omitted


def _sanitize_message_content(
    content: Any,
    document_ids: set[str],
    active_paper_nos: set[str],
    all_evidence: dict[str, Evidence],
) -> tuple[dict[str, Any], set[str], set[str]]:
    """Copy message content without references to archived documents.

    The original row is never mutated. Evidence of an archived paper is
    removed from every nested evidence-id field so ``Thread`` cannot render a
    dead chip after restore; the removed ids are returned for explicit
    message metadata and non-blocking omissions. Missing/stale evidence of an
    active paper is intentionally kept so the pre-flight check can block it.
    """
    sanitized = copy.deepcopy(content) if isinstance(content, dict) else {}
    archived_evidence: set[str] = set()
    omitted_documents: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in list(node.items()):
                if key in CONTENT_EVIDENCE_FIELDS and isinstance(value, list):
                    kept_evidence: list[Any] = []
                    for item in value:
                        row = all_evidence.get(item) if isinstance(item, str) else None
                        if row is not None and row.document_id not in document_ids:
                            archived_evidence.add(item)
                            continue
                        kept_evidence.append(item)
                    node[key] = kept_evidence
                elif key in CONTENT_EVIDENCE_ID_FIELDS and isinstance(value, str):
                    row = all_evidence.get(value)
                    if row is not None and row.document_id not in document_ids:
                        archived_evidence.add(value)
                        node[key] = None
                elif key in CONTENT_DOCUMENT_FIELDS and isinstance(value, list):
                    kept_documents: list[Any] = []
                    for item in value:
                        if isinstance(item, str) and item not in document_ids:
                            omitted_documents.add(item)
                            continue
                        kept_documents.append(item)
                    node[key] = kept_documents
                elif key in CONTENT_DOCUMENT_ID_FIELDS and isinstance(value, str):
                    if value not in document_ids:
                        omitted_documents.add(value)
                        node[key] = None
                elif key == "used_paper_nos" and isinstance(value, list):
                    node[key] = [
                        item for item in value if not isinstance(item, str) or item in active_paper_nos
                    ]
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(sanitized)
    return sanitized, archived_evidence, omitted_documents


def _archived_evidence_records(
    evidence_ids: set[str], all_evidence: dict[str, Evidence]
) -> list[dict[str, Any]]:
    records = []
    for evidence_id in sorted(evidence_ids):
        row = all_evidence.get(evidence_id)
        records.append(
            {
                "evidence_id": evidence_id,
                "document_id": row.document_id if row is not None else None,
                "state": row.state if row is not None else "missing",
                "reason": "documents_archived",
            }
        )
    return records


def _unresolved_evidence_records(
    evidence_ids: list[str], all_evidence: dict[str, Evidence]
) -> list[dict[str, Any]]:
    records = []
    for evidence_id in evidence_ids:
        row = all_evidence.get(evidence_id)
        if row is None:
            records.append(
                {
                    "evidence_id": evidence_id,
                    "missing": True,
                    "state": "missing",
                    "reason": "missing",
                }
            )
        elif row.state != "active":
            records.append(
                {
                    "evidence_id": evidence_id,
                    "document_id": row.document_id,
                    "missing": False,
                    "state": row.state,
                    "reason": "stale",
                }
            )
    return records


def _material_item_reason(
    item: Any,
    created_at: dt.datetime | None,
    document_ids: set[str],
    invalidations: dict[str, dt.datetime],
    all_evidence: dict[str, Evidence],
) -> str | None:
    """Reason a whole summary/challenge item belongs to archived or stale data."""
    if not isinstance(item, dict):
        return None
    archived = False
    historical = False
    for evidence_id in _evidence_ids_of(item):
        row = all_evidence.get(evidence_id)
        if row is None:
            continue
        if row.document_id not in document_ids:
            archived = True
        elif _historical_after_invalidation(created_at, row.document_id, invalidations):
            historical = True
    if archived:
        return "documents_archived"
    if historical:
        return "superseded_evidence"
    return None


def _select_materials(
    session: Session,
    project_id: str,
    document_ids: set[str],
    invalidations: dict[str, dt.datetime],
    all_evidence: dict[str, Evidence],
    omissions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    artifacts = list(
        session.execute(
            select(Artifact)
            .where(Artifact.project_id == project_id, Artifact.kind == "materials", Artifact.is_current.is_(True))
            .order_by(Artifact.created_at)
        ).scalars()
    )
    entries: list[dict[str, Any]] = []
    for artifact in artifacts:
        content = artifact_content(artifact)
        if content is None:
            omissions.append(_omission("material", "artifact_unavailable", artifact_id=artifact.id))
            continue
        cards: list[dict[str, Any]] = []
        for index, card in enumerate(content.get("cards") or []):
            if not isinstance(card, dict):
                continue
            document_id = card.get("document_id")
            if document_id not in document_ids:
                omissions.append(
                    _omission(
                        "material",
                        "documents_archived",
                        artifact_id=artifact.id,
                        document_id=document_id,
                        item="card",
                        index=index,
                    )
                )
                continue
            if _historical_after_invalidation(artifact.created_at, document_id, invalidations):
                omissions.append(
                    _omission(
                        "material",
                        "superseded_evidence",
                        artifact_id=artifact.id,
                        document_id=document_id,
                        item="card",
                        index=index,
                    )
                )
                continue
            # Keep every original evidence reference: the pre-flight check
            # decides whether it is still valid, never this selector.
            cards.append(card)
        if not cards:
            continue
        selected = {**content, "cards": cards}
        summary = selected.get("summary")
        summary_reason = _material_item_reason(
            summary, artifact.created_at, document_ids, invalidations, all_evidence
        )
        if summary_reason:
            selected.pop("summary", None)
            omissions.append(
                _omission(
                    "material",
                    summary_reason,
                    artifact_id=artifact.id,
                    item="summary",
                    evidence_ids=_evidence_ids_of(summary),
                )
            )
        challenges = selected.get("challenges")
        if isinstance(challenges, list):
            kept_challenges: list[Any] = []
            for index, item in enumerate(challenges):
                reason = _material_item_reason(
                    item, artifact.created_at, document_ids, invalidations, all_evidence
                )
                if reason:
                    omissions.append(
                        _omission(
                            "material",
                            reason,
                            artifact_id=artifact.id,
                            item="challenge",
                            index=index,
                            evidence_ids=_evidence_ids_of(item),
                        )
                    )
                    continue
                kept_challenges.append(item)
            selected["challenges"] = kept_challenges
        entries.append({"artifact": artifact, "content": selected})
    return entries


def _select_reports(
    session: Session,
    project_id: str,
    document_ids: set[str],
    invalidations: dict[str, dt.datetime],
    omissions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    artifacts = {
        artifact.id: artifact
        for artifact in session.execute(
            select(Artifact).where(Artifact.project_id == project_id, Artifact.kind == "report")
        ).scalars()
    }
    rows = list(
        session.execute(
            select(Report)
            .where(Report.project_id == project_id, Report.status == "ready")
            .order_by(Report.created_at.desc(), Report.id.desc())
        ).scalars()
    )
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for report in rows:
        document_id = report.document_id
        if document_id not in document_ids:
            # Merged/deleted papers are an ordinary archive exclusion.
            continue
        key = (document_id, (report.focus or "").strip())
        if key in seen:
            continue
        # The newest ready row owns this focus. If its artifact is missing or
        # tampered it is omitted; an older ready row must never stand in for it.
        seen.add(key)
        artifact: Artifact | None = None
        if report.artifact_id:
            artifact = artifacts.get(report.artifact_id)
            if artifact is None:
                omissions.append(
                    _omission("report", "artifact_missing", report_id=report.id, artifact_id=report.artifact_id)
                )
                continue
            if not artifact.is_current:
                # A regenerated report replaced this row: ordinary history.
                continue
            if artifact.kind != "report" or artifact.project_id != project_id:
                omissions.append(
                    _omission("report", "artifact_unavailable", report_id=report.id, artifact_id=artifact.id)
                )
                continue
            if _historical_after_invalidation(artifact.created_at, document_id, invalidations):
                omissions.append(
                    _omission("report", "superseded_evidence", report_id=report.id, artifact_id=artifact.id)
                )
                continue
            content = artifact_content(artifact)
            if content is None:
                omissions.append(
                    _omission("report", "artifact_unavailable", report_id=report.id, artifact_id=artifact.id)
                )
                continue
        else:
            # Legacy ready rows created before report artifacts existed still
            # export their stored content and participate in pre-flight.
            raw = report.content_json or {}
            content = raw if isinstance(raw, dict) else {}
            if _historical_after_invalidation(report.created_at, document_id, invalidations):
                omissions.append(_omission("report", "superseded_evidence", report_id=report.id))
                continue
        entries.append({"report": report, "artifact": artifact, "content": content})
    entries.reverse()
    return entries


def _select_matrix(
    session: Session,
    project_id: str,
    document_ids: set[str],
    invalidations: dict[str, dt.datetime],
    omissions: list[dict[str, Any]],
) -> tuple[Matrix | None, list[MatrixCell], dict[str, list[str]], list[DifferenceGroup], list[DifferenceSide]]:
    matrix = (
        session.execute(select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True)))
        .scalars()
        .first()
    )
    if matrix is None:
        return None, [], {}, [], []
    if matrix.status == "stale":
        omissions.append(_omission("matrix", "stale", matrix_id=matrix.id))
        return None, [], {}, [], []
    if matrix.status in {"draft", "partial"}:
        # A matrix still being generated, or one that knowingly misses papers
        # or columns, must not be exported as a complete product.
        omissions.append(_omission("matrix", matrix.status, matrix_id=matrix.id, status=matrix.status))
        return None, [], {}, [], []
    all_cells = list(
        session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix.id)).scalars()
    )
    archived_cell_documents = {
        cell.document_id for cell in all_cells if cell.document_id not in document_ids
    }
    cells = []
    for cell in all_cells:
        if cell.document_id not in document_ids:
            # A current complete matrix can predate a soft delete. Its archived
            # cells are trimmed from the payload, but never silently: every
            # removed (document, dimension) pair is an explicit omission.
            omissions.append(
                _omission(
                    "matrix",
                    "documents_archived",
                    matrix_id=matrix.id,
                    item="cell",
                    document_id=cell.document_id,
                    dimension_key=cell.dimension_key,
                )
            )
            continue
        cells.append(cell)
    cell_claim_ids = [cell.claim_id for cell in cells if cell.claim_id]
    links_by_claim: dict[str, list[str]] = {}
    if cell_claim_ids:
        for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id.in_(cell_claim_ids))).scalars():
            links_by_claim.setdefault(link.claim_id, []).append(link.evidence_id)
    groups = list(
        session.execute(
            select(DifferenceGroup)
            .where(DifferenceGroup.matrix_id == matrix.id)
            .order_by(DifferenceGroup.created_at, DifferenceGroup.id)
        ).scalars()
    )
    sides = (
        list(
            session.execute(
                select(DifferenceSide).where(DifferenceSide.group_id.in_([group.id for group in groups] or [""]))
            ).scalars()
        )
        if groups
        else []
    )

    sides_by_group: dict[str, list[DifferenceSide]] = {}
    for side in sides:
        sides_by_group.setdefault(side.group_id, []).append(side)
    # A group is only meaningful while all of its papers are still active.
    kept_groups: list[DifferenceGroup] = []
    kept_sides: list[DifferenceSide] = []
    for group in groups:
        group_sides = sides_by_group.get(group.id, [])
        archived_document_ids = sorted(
            {side.document_id for side in group_sides if side.document_id not in document_ids}
        )
        if archived_document_ids:
            # A comparison is only meaningful while all of its papers are
            # active; report the whole group instead of dropping it silently.
            omissions.append(
                _omission(
                    "matrix",
                    "documents_archived",
                    matrix_id=matrix.id,
                    item="difference_group",
                    group_id=group.id,
                    dimension_key=group.dimension_key,
                    document_ids=archived_document_ids,
                )
            )
            continue
        kept_groups.append(group)
        kept_sides.extend(group_sides)

    if all_cells and not cells:
        # Nothing exportable remains: omit the whole matrix instead of emitting
        # an empty grid, after reporting every trimmed cell/group above.
        omissions.append(
            _omission(
                "matrix",
                "documents_archived",
                matrix_id=matrix.id,
                item="matrix",
                document_ids=sorted(archived_cell_documents),
            )
        )
        return None, [], {}, [], []

    matrix_documents = {cell.document_id for cell in cells} | {side.document_id for side in kept_sides}
    historical = any(
        _historical_after_invalidation(matrix.created_at, document_id, invalidations)
        for document_id in matrix_documents
    )
    if historical:
        omissions.append(_omission("matrix", "superseded_evidence", matrix_id=matrix.id))
        return None, [], {}, [], []

    return matrix, cells, links_by_claim, kept_groups, kept_sides


def collect_export_data(session: Session, project_id: str) -> dict[str, Any]:
    project = session.get(Project, project_id)
    if project is None:
        raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
    documents = list(
        session.execute(
            select(Document)
            .where(Document.project_id == project_id, Document.deleted_at.is_(None))
            .order_by(Document.paper_no)
        ).scalars()
    )
    document_ids = {document.id for document in documents}

    cards = {
        card.document_id: card
        for card in session.execute(
            select(PaperCard).where(
                PaperCard.project_id == project_id,
                PaperCard.document_id.in_(document_ids or {""}),
                PaperCard.is_current.is_(True),
            )
        ).scalars()
    }
    claims = list(
        session.execute(
            select(Claim)
            .where(
                Claim.project_id == project_id,
                Claim.kind == "summary",
                Claim.artifact_id.in_([card.id for card in cards.values()] or [""]),
            )
            .order_by(Claim.ordinal)
        ).scalars()
    )
    links = list(
        session.execute(select(EvidenceLink).where(EvidenceLink.claim_id.in_([claim.id for claim in claims] or [""]))).scalars()
    )
    evidence = {
        row.id: row
        for row in session.execute(
            select(Evidence).where(
                Evidence.project_id == project_id,
                Evidence.document_id.in_(document_ids or {""}),
                Evidence.state == "active",
            )
        ).scalars()
    }
    all_evidence = {
        row.id: row
        for row in session.execute(select(Evidence).where(Evidence.project_id == project_id)).scalars()
    }
    invalidations = latest_invalidation_times(session, project_id)
    omissions: list[dict[str, Any]] = []
    matrix, cells, cell_links, difference_groups, difference_sides = _select_matrix(
        session, project_id, document_ids, invalidations, omissions
    )
    materials = _select_materials(
        session, project_id, document_ids, invalidations, all_evidence, omissions
    )
    reports = _select_reports(session, project_id, document_ids, invalidations, omissions)
    notes = list(
        session.execute(select(Note).where(Note.project_id == project_id).order_by(Note.created_at)).scalars()
    )
    note_links: list[NoteLink] = []
    if notes:
        note_links = list(
            session.execute(select(NoteLink).where(NoteLink.note_id.in_([note.id for note in notes]))).scalars()
        )
    kept_note_links: list[NoteLink] = []
    for link in note_links:
        if link.target_type != "evidence":
            kept_note_links.append(link)
            continue
        row = all_evidence.get(link.target_id)
        if row is not None and row.document_id not in document_ids:
            # Evidence of a merged/deleted paper is history: keep the note but
            # drop the dead link instead of blocking every later export.
            omissions.append(
                _omission(
                    "note",
                    "documents_archived",
                    note_id=link.note_id,
                    evidence_id=link.target_id,
                    document_id=row.document_id,
                )
            )
            continue
        kept_note_links.append(link)
    note_links = kept_note_links

    questions = list(
        session.execute(
            select(Question)
            .where(Question.project_id == project_id)
            .order_by(Question.created_at, Question.id)
        ).scalars()
    )
    question_links: list[QuestionLink] = []
    if questions:
        candidate_links = list(
            session.execute(
                select(QuestionLink)
                .where(QuestionLink.question_id.in_([question.id for question in questions]))
                .order_by(QuestionLink.created_at, QuestionLink.id)
            ).scalars()
        )
        for link in candidate_links:
            if link.target_type == "evidence":
                row = all_evidence.get(link.target_id)
                if row is not None and row.document_id not in document_ids:
                    # A question keeps its text and answer note; only the
                    # citation of an archived paper's evidence is history.
                    omissions.append(
                        _omission(
                            "question",
                            "documents_archived",
                            item="evidence_link",
                            question_id=link.question_id,
                            evidence_id=link.target_id,
                            document_id=row.document_id,
                        )
                    )
                    continue
            question_links.append(link)

    all_conversations = list(
        session.execute(
            select(Conversation)
            .where(Conversation.project_id == project_id)
            .order_by(Conversation.created_at, Conversation.id)
        ).scalars()
    )
    conversations: list[Conversation] = []
    for conversation in all_conversations:
        if conversation.document_id is not None and conversation.document_id not in document_ids:
            omissions.append(
                _omission(
                    "conversation",
                    "documents_archived",
                    conversation_id=conversation.id,
                    document_id=conversation.document_id,
                )
            )
            continue
        conversations.append(conversation)
    messages: list[Message] = []
    if conversations:
        conversation_messages = list(
            session.execute(
                select(Message)
                .where(Message.conversation_id.in_([conversation.id for conversation in conversations]))
                .order_by(Message.conversation_id, Message.seq)
            ).scalars()
        )
        for message in conversation_messages:
            if message.project_id not in (None, project_id):
                # A corrupted/legacy conversation must not drag another
                # project's message text into this archive.
                omissions.append(
                    _omission(
                        "message",
                        "cross_project",
                        message_id=message.id,
                        conversation_id=message.conversation_id,
                    )
                )
                continue
            messages.append(message)
    active_paper_nos = {document.paper_no for document in documents if document.paper_no}
    message_evidence_links: list[MessageEvidenceLink] = []
    archived_link_evidence: dict[str, set[str]] = {}
    if messages:
        candidate_message_links = list(
            session.execute(
                select(MessageEvidenceLink)
                .where(MessageEvidenceLink.message_id.in_([message.id for message in messages]))
                .order_by(MessageEvidenceLink.message_id, MessageEvidenceLink.id)
            ).scalars()
        )
        for link in candidate_message_links:
            row = all_evidence.get(link.evidence_id)
            if row is not None and row.document_id not in document_ids:
                archived_link_evidence.setdefault(link.message_id, set()).add(link.evidence_id)
                continue
            message_evidence_links.append(link)

    links_by_message: dict[str, list[MessageEvidenceLink]] = {}
    for link in message_evidence_links:
        links_by_message.setdefault(link.message_id, []).append(link)
    message_contents: dict[str, dict[str, Any]] = {}
    message_used_document_ids: dict[str, list[Any]] = {}
    message_references: dict[str, dict[str, Any]] = {}
    for message in messages:
        content, content_archived, content_omitted_documents = _sanitize_message_content(
            message.content_json or {},
            document_ids,
            active_paper_nos,
            all_evidence,
        )
        used_documents, column_omitted_documents = _filter_document_ids(
            message.used_document_ids_json, document_ids
        )
        omitted_documents = content_omitted_documents | set(column_omitted_documents)
        archived_evidence = content_archived | archived_link_evidence.get(message.id, set())
        referenced_evidence = list(
            dict.fromkeys(
                [
                    *_content_evidence_ids(content),
                    *[link.evidence_id for link in links_by_message.get(message.id, [])],
                ]
            )
        )
        omitted_evidence_records = _archived_evidence_records(archived_evidence, all_evidence)
        message_contents[message.id] = content
        message_used_document_ids[message.id] = used_documents
        message_references[message.id] = {
            "omitted_evidence": omitted_evidence_records,
            "unresolved_evidence": _unresolved_evidence_records(
                referenced_evidence, all_evidence
            ),
            "omitted_document_ids": sorted(omitted_documents),
        }
        for record in omitted_evidence_records:
            omissions.append(
                _omission(
                    "message",
                    "documents_archived",
                    item="evidence_link",
                    message_id=message.id,
                    evidence_id=record["evidence_id"],
                    document_id=record["document_id"],
                )
            )
        for document_id in sorted(omitted_documents):
            omissions.append(
                _omission(
                    "message",
                    "documents_archived",
                    item="document_link",
                    message_id=message.id,
                    document_id=document_id,
                )
            )

    annotations: list[Annotation] = []
    all_annotations = list(
        session.execute(
            select(Annotation)
            .where(Annotation.project_id == project_id)
            .order_by(Annotation.document_id, Annotation.created_at, Annotation.id)
        ).scalars()
    )
    for annotation in all_annotations:
        if annotation.document_id not in document_ids:
            omissions.append(
                _omission(
                    "annotation",
                    "documents_archived",
                    annotation_id=annotation.id,
                    document_id=annotation.document_id,
                )
            )
            continue
        annotations.append(annotation)

    return {
        "project": project,
        "documents": documents,
        "cards": cards,
        "claims": claims,
        "links": links,
        "evidence": evidence,
        "all_evidence": all_evidence,
        "matrix": matrix,
        "cells": cells,
        "cell_links": cell_links,
        "difference_groups": difference_groups,
        "difference_sides": difference_sides,
        "materials": materials,
        "reports": reports,
        "notes": notes,
        "note_links": note_links,
        "questions": questions,
        "question_links": question_links,
        "conversations": conversations,
        "messages": messages,
        "message_contents": message_contents,
        "message_used_document_ids": message_used_document_ids,
        "message_references": message_references,
        "message_evidence_links": message_evidence_links,
        "annotations": annotations,
        "omissions": omissions,
    }
