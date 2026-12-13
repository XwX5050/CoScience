"""Candidate retrieval for local evidence search.

FTS5 trigram is attempted first and a bounded LIKE scan is the fallback for
short or hyphenated queries. An explicit empty document scope is a real scope:
it must never be widened to the whole project.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..models import Block, Document, Evidence, Page
from ..observability import log
from .page_filters import PagePosition


def fts_query(query: str) -> str:
    return '"' + query.replace('"', '""') + '"'


def like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def empty_scope(document_ids: list[str] | None) -> bool:
    return document_ids is not None and not document_ids


@dataclass(frozen=True)
class CandidateRows:
    strategy: str
    rows: tuple[tuple[str, float], ...] = ()


def collect_candidates(
    session: Session,
    *,
    project_id: str,
    query: str,
    document_ids: list[str] | None = None,
    limit: int = 12,
    offset: int = 0,
) -> CandidateRows:
    query = (query or "").strip()
    if not query or empty_scope(document_ids):
        return CandidateRows("none")

    strategy = "fts5_trigram" if len(query) >= 3 else "like_fallback"
    rows: list[tuple[str, float]] = []

    if strategy == "fts5_trigram":
        try:
            sql = (
                "SELECT evidence_fts.evidence_id, bm25(evidence_fts) AS score FROM evidence_fts "
                "JOIN documents ON documents.id = evidence_fts.document_id "
                "JOIN evidence ON evidence.id = evidence_fts.evidence_id "
                "WHERE evidence_fts MATCH :q AND evidence_fts.project_id = :pid "
                "AND documents.project_id = :pid AND documents.deleted_at IS NULL "
                "AND evidence.project_id = :pid AND evidence.state = 'active'"
            )
            params: dict[str, Any] = {"q": fts_query(query), "pid": project_id}
            if document_ids:
                placeholders = ",".join(f":d{i}" for i in range(len(document_ids)))
                sql += f" AND evidence_fts.document_id IN ({placeholders})"
                params.update({f"d{i}": d for i, d in enumerate(document_ids)})
            sql += " ORDER BY score LIMIT :lim OFFSET :off"
            params["lim"] = limit
            params["off"] = offset
            rows = [(row[0], float(row[1])) for row in session.execute(text(sql), params).all()]
        except Exception as exc:  # noqa: BLE001 - fall back rather than fail the turn
            # Keep the turn alive, but never hide the failure. Log only the
            # error type and query/scope shape: no query text or document ids.
            log(
                "retrieval.fts_fallback",
                level="warning",
                error_type=type(exc).__name__,
                query_len=len(query),
                scope_size=len(document_ids) if document_ids is not None else None,
            )
            strategy = "like_fallback"

    if not rows and strategy == "fts5_trigram":
        # Trigram tokenisation can miss hyphenated/rare terms even when the
        # substring exists; use the bounded LIKE route as a fallback.
        strategy = "like_fallback"

    if strategy == "like_fallback":
        stmt = (
            select(Evidence)
            .join(Document, Document.id == Evidence.document_id)
            .where(
                Evidence.project_id == project_id,
                Evidence.state == "active",
                Document.project_id == project_id,
                Document.deleted_at.is_(None),
                Evidence.quote_norm.like(like_pattern(query.lower()), escape="\\"),
            )
        )
        if document_ids:
            stmt = stmt.where(Evidence.document_id.in_(document_ids))
        found = session.execute(stmt.offset(offset).limit(limit)).scalars().all()
        rows = [(evidence.id, 0.0) for evidence in found]

    return CandidateRows(strategy, tuple(rows))


@dataclass
class EvidenceContext:
    evidence: dict[str, Evidence]
    documents: dict[str, Document]
    sections: dict[str, str | None]
    active_document_ids: set[str]
    blocks: dict[str, Block]
    page_texts: dict[str, str]
    positions: dict[str, PagePosition]


def load_evidence_context(session: Session, *, project_id: str, evidence_ids: list[str]) -> EvidenceContext:
    evidence_rows = {
        evidence.id: evidence
        for evidence in session.execute(select(Evidence).where(Evidence.id.in_(evidence_ids))).scalars().all()
    }
    documents = {
        document.id: document
        for document in session.execute(select(Document).where(Document.project_id == project_id)).scalars().all()
    }
    block_ids = [evidence.block_id for evidence in evidence_rows.values()]
    blocks = {
        block.id: block
        for block in session.execute(select(Block).where(Block.id.in_(block_ids))).scalars().all()
    }
    page_ids = {block.page_id for block in blocks.values()}
    pages = {
        page.id: page
        for page in session.execute(select(Page).where(Page.id.in_(page_ids))).scalars().all()
    }
    positions = {
        block_id: PagePosition(
            block.page_index,
            block.text or "",
            tuple(block.bbox_json) if block.bbox_json else None,
            pages[block.page_id].height if block.page_id in pages else None,
            (pages[block.page_id].text or "") if block.page_id in pages else "",
            block.document_id,
        )
        for block_id, block in blocks.items()
    }
    page_texts = {
        evidence.page_id: pages[evidence.page_id].text or ""
        for evidence in evidence_rows.values()
        if evidence.page_id in pages
    }
    sections = {block_id: block.section for block_id, block in blocks.items()}
    active_document_ids = {
        document_id
        for document_id in session.execute(
            select(Document.id).where(Document.project_id == project_id, Document.deleted_at.is_(None))
        ).scalars()
    }
    return EvidenceContext(
        evidence=evidence_rows,
        documents=documents,
        sections=sections,
        active_document_ids=active_document_ids,
        blocks=blocks,
        page_texts=page_texts,
        positions=positions,
    )


def apply_per_document_quota(
    scored: list[tuple[Any, Evidence]],
    *,
    per_document: int,
    limit: int,
) -> list[Evidence]:
    per_doc_count: dict[str, int] = {}
    selected: list[Evidence] = []
    for _, evidence in scored:
        if per_doc_count.get(evidence.document_id, 0) >= per_document:
            continue
        per_doc_count[evidence.document_id] = per_doc_count.get(evidence.document_id, 0) + 1
        selected.append(evidence)
        if len(selected) >= limit:
            break
    return selected
