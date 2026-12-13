"""Document library queries, server-side filters and read payloads."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..models import (
    Annotation,
    Block,
    Claim,
    Document,
    DocumentTag,
    Evidence,
    Page,
    PaperCard,
    ParseRun,
    ReadingProgress,
    Tag,
)
from .datetimes import isoformat_utc

READING_STATUSES = {"unread", "reading", "in_progress", "finished"}
EVIDENCE_STATES = {"active", "stale", "invalid", "superseded"}
PARSE_STATUSES = {"imported", "parsed", "parsed_degraded", "analyzed", "duplicate", "failed", "deleted"}


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("not an int")
    return int(str(value))


def _paper_no_key(paper_no: str | None) -> tuple[int, int, str]:
    """Numeric order for display numbers: P2 < P10 < P12."""
    value = paper_no or ""
    digits = value[1:] if value.startswith("P") else ""
    if digits.isdigit():
        return (0, int(digits), "")
    return (1, 0, value)


def _sort_by_paper_no(documents: list[Document]) -> list[Document]:
    return sorted(documents, key=lambda document: _paper_no_key(document.paper_no))


def list_documents_filtered(
    session: Session,
    project_id: str,
    *,
    title: str | None = None,
    author: str | None = None,
    query: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    tag: str | None = None,
    tag_id: str | None = None,
    reading_status: str | None = None,
    parse_status: str | None = None,
    has_annotation: bool | None = None,
    evidence_state: str | None = None,
    include_deleted: bool = False,
) -> list[dict[str, Any]]:
    """Server-side document filtering with strict project isolation.

    Every filter below narrows REAL data (never front-end hiding); illegal
    values raise readable VALIDATION_FAILED errors instead of being ignored.
    """
    if reading_status is not None and reading_status not in READING_STATUSES:
        raise CoScienceError("VALIDATION_FAILED", message=f"阅读状态仅支持 {'/'.join(sorted(READING_STATUSES))}。")
    if parse_status is not None and parse_status not in PARSE_STATUSES:
        raise CoScienceError("VALIDATION_FAILED", message=f"解析状态仅支持 {'/'.join(sorted(PARSE_STATUSES))}。")
    if evidence_state is not None and evidence_state not in EVIDENCE_STATES:
        raise CoScienceError("VALIDATION_FAILED", message=f"证据状态仅支持 {'/'.join(sorted(EVIDENCE_STATES))}。")
    if year_from is not None and year_to is not None and year_from > year_to:
        raise CoScienceError("VALIDATION_FAILED", message="年份区间非法：起始大于结束。")

    statement = select(Document).where(Document.project_id == project_id)
    if not include_deleted:
        statement = statement.where(Document.deleted_at.is_(None))
    documents = _sort_by_paper_no(list(session.execute(statement).scalars()))

    if title:
        needle = title.strip().lower()
        documents = [d for d in documents if needle in (d.title or "").lower()]
    if query:
        # generic keyword across title / authors / DOI
        needle = query.strip().lower()
        documents = [
            d
            for d in documents
            if needle in (d.title or "").lower()
            or needle in " ".join(d.authors_json or []).lower()
            or needle in (d.doi or "").lower()
        ]
    if author:
        needle = author.strip().lower()
        documents = [
            d for d in documents if needle in " ".join(d.authors_json or []).lower() or any(needle in (a or "").lower() for a in (d.authors_json or []))
        ]
    if year_from is not None:
        documents = [d for d in documents if d.year is not None and d.year >= year_from]
    if year_to is not None:
        documents = [d for d in documents if d.year is not None and d.year <= year_to]

    if tag_id is not None:
        tag_row = session.get(Tag, tag_id)
        if tag_row is None or tag_row.project_id != project_id:
            documents = []
        else:
            tagged = {
                link.document_id
                for link in session.execute(select(DocumentTag).where(DocumentTag.tag_id == tag_row.id)).scalars()
            }
            documents = [d for d in documents if d.id in tagged]
    elif tag is not None:
        tag_name = tag.strip()
        tag_row = session.execute(select(Tag).where(Tag.project_id == project_id, Tag.name == tag_name)).scalars().first()
        if tag_row is None:
            documents = []
        else:
            tagged = {
                link.document_id
                for link in session.execute(select(DocumentTag).where(DocumentTag.tag_id == tag_row.id)).scalars()
            }
            documents = [d for d in documents if d.id in tagged]

    if reading_status is not None:
        statuses = {
            progress.document_id: progress.status
            for progress in session.execute(select(ReadingProgress).where(ReadingProgress.project_id == project_id)).scalars()
        }
        accepted_statuses = {"reading", "in_progress"} if reading_status == "reading" else {reading_status}
        documents = [d for d in documents if statuses.get(d.id, "unread") in accepted_statuses]

    if parse_status is not None:
        documents = [d for d in documents if d.status == parse_status]

    if has_annotation is not None:
        annotated = {
            row.document_id: True
            for row in session.execute(select(Annotation).where(Annotation.project_id == project_id)).scalars()
        }
        documents = [d for d in documents if bool(annotated.get(d.id)) is has_annotation]

    if evidence_state is not None:
        states: dict[str, set[str]] = {}
        for evidence in session.execute(select(Evidence).where(Evidence.project_id == project_id)).scalars():
            states.setdefault(evidence.document_id, set()).add(evidence.state)
        documents = [d for d in documents if evidence_state in states.get(d.id, set())]

    payload = list_documents(session, project_id, include_deleted=include_deleted or False)
    visible = {d.id for d in documents}
    return [item for item in payload if item["id"] in visible]


def list_documents(session: Session, project_id: str, include_deleted: bool = False) -> list[dict[str, Any]]:
    stmt = select(Document).where(Document.project_id == project_id)
    if not include_deleted:
        stmt = stmt.where(Document.deleted_at.is_(None))
    documents = _sort_by_paper_no(list(session.execute(stmt).scalars()))
    progress = {
        p.document_id: p
        for p in session.execute(select(ReadingProgress).where(ReadingProgress.project_id == project_id)).scalars().all()
    }
    cards = {
        c.document_id: c
        for c in session.execute(
            select(PaperCard).where(PaperCard.project_id == project_id, PaperCard.is_current.is_(True))
        ).scalars().all()
    }
    return [
        {
            "id": d.id,
            "paper_no": d.paper_no,
            "title": d.title,
            "authors": d.authors_json,
            "year": d.year,
            "doi": d.doi,
            "status": d.status,
            "quality": d.quality,
            "page_count": d.page_count,
            "file_sha256": d.file_sha256,
            "has_card": d.id in cards,
            "summary_ready": d.id in cards,
            "last_page_index": progress[d.id].last_page_index if d.id in progress else 0,
            "reading_status": progress[d.id].status if d.id in progress else "unread",
            "deleted": d.deleted_at is not None,
            "merged_into": d.merged_into,
        }
        for d in documents
    ]


def document_detail(session: Session, document_id: str) -> dict[str, Any]:
    document = session.get(Document, document_id)
    if document is None or document.deleted_at is not None:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
    card = session.execute(
        select(PaperCard)
        .where(PaperCard.document_id == document_id)
        .order_by(PaperCard.artifact_version.desc())
    ).scalars().first()
    claims = (
        session.execute(
            select(Claim)
            .where(Claim.document_id == document_id, Claim.kind == "summary", Claim.artifact_id == card.id)
            .order_by(Claim.ordinal)
        ).scalars().all()
        if card
        else []
    )
    return {
        "id": document.id,
        "project_id": document.project_id,
        "paper_no": document.paper_no,
        "title": document.title,
        "authors": document.authors_json,
        "year": document.year,
        "doi": document.doi,
        "status": document.status,
        "quality": document.quality,
        "page_count": document.page_count,
        "file_sha256": document.file_sha256,
        "card": card.fields_json if card else None,
        "card_meta": (
            {
                "artifact_version": card.artifact_version,
                "provider_mode": card.provider_mode,
                "model_id": card.model_id,
                "run_id": card.run_id,
                "validity_key": card.validity_key,
                "is_current": card.is_current,
                "stale": not card.is_current,
            }
            if card
            else None
        ),
        "summary": [
            {"slot": c.slot, "text": c.text, "statement_type": c.statement_type, "status": c.status} for c in claims
        ],
    }


def page_payload(session: Session, document_id: str, page_index: int) -> dict[str, Any]:
    document = session.get(Document, document_id)
    if document is None or document.deleted_at is not None:
        raise CoScienceError("NOT_FOUND", message="文献不存在。", scope={"document_id": document_id})
    latest_run = session.execute(
        select(ParseRun)
        .where(ParseRun.document_id == document_id, ParseRun.status == "succeeded")
        .order_by(ParseRun.started_at.desc(), ParseRun.id.desc())
    ).scalars().first()
    if latest_run is None:
        raise CoScienceError(
            "NOT_PARSED",
            message="该文献尚未解析；PDF 原件可阅读，但文本、选区和证据需要先解析。",
            scope={"document_id": document_id},
        )
    stmt = select(Page).where(
        Page.document_id == document_id, Page.pdf_page_index == page_index, Page.parse_run_id == latest_run.id
    )
    page = session.execute(stmt).scalars().first()
    if page is None:
        raise CoScienceError(
            "NOT_FOUND",
            message="页面索引超出该文献范围。",
            scope={"document_id": document_id, "page_index": page_index, "page_count": document.page_count},
        )
    blocks = session.execute(
        select(Block).where(Block.page_id == page.id).order_by(Block.reading_order)
    ).scalars().all()
    evidence = session.execute(
        select(Evidence).where(
            Evidence.document_id == document_id,
            Evidence.page_index == page_index,
            Evidence.state == "active",
        )
    ).scalars().all()
    return {
        "page_index": page.pdf_page_index,
        "width": page.width,
        "height": page.height,
        "rotation": page.rotation,
        "text": page.text,
        "text_source": page.text_source,
        "ocr_confidence": page.ocr_confidence,
        "blocks": [
            {
                "id": b.id,
                "block_no": b.block_no,
                "kind": b.kind,
                "block_type": b.block_type,
                "bbox": b.bbox_json,
                "text": b.text,
                "section": b.section,
                "indexed": b.indexed,
            }
            for b in blocks
        ],
        "evidence": [
            {"id": e.id, "block_id": e.block_id, "bbox": e.bbox_json, "quote": e.quote_raw, "state": e.state}
            for e in evidence
        ],
    }


def get_progress(session: Session, document_id: str) -> dict[str, Any]:
    row = session.get(ReadingProgress, document_id)
    if row is None:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
    return {
        "document_id": row.document_id,
        "last_page_index": row.last_page_index,
        "max_page_read": row.max_page_read,
        "status": row.status,
        "updated_at": isoformat_utc(row.updated_at),
    }


def put_progress(session: Session, document_id: str, page_index: int) -> dict[str, Any]:
    row = session.get(ReadingProgress, document_id)
    if row is None:
        raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
    row.last_page_index = max(0, page_index)
    row.max_page_read = max(row.max_page_read, row.last_page_index)
    row.status = "reading" if row.max_page_read == 0 else "in_progress"
    return get_progress(session, document_id)


def merge_preview(session: Session, project_id: str) -> list[dict[str, Any]]:
    """Delegate to the authoritative merge service without a module cycle."""
    from .merge import merge_preview as authoritative_preview

    return authoritative_preview(session, project_id)
