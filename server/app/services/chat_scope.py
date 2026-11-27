"""Document and evidence scope resolution for chat turns."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Document, Evidence
from .retrieval_text import PAPER_REF

# CJK-adjacent refs ("P1的", "比较P1和P3") need the ASCII-safe lookarounds from
# retrieval_text; \b treats Chinese characters as word characters and misses them.
PAPER_REFERENCE = PAPER_REF
MAX_EVIDENCE_PER_TURN = 12


def resolve_document_scope(
    session: Session,
    project_id: str | None,
    question: str,
    scope: dict[str, Any] | None,
) -> list[Document]:
    if not project_id:
        return []
    documents = list(
        session.execute(
            select(Document)
            .where(Document.project_id == project_id, Document.deleted_at.is_(None))
            .order_by(Document.paper_no)
        ).scalars()
    )
    # An explicit empty scope is a real scope: it must stay empty instead of
    # falling back to every document in the project.
    if scope is not None and scope.get("document_ids") is not None:
        allowed = set(scope["document_ids"])
        documents = [document for document in documents if document.id in allowed]
    refs = PAPER_REFERENCE.findall(question)
    if refs:
        # P01 and P1 name the same paper; paper_no is stored unpadded. An
        # explicit paper reference is a real scope: if it does not intersect
        # the selected documents, stay empty instead of widening to the
        # project or silently searching the selected documents anyway.
        wanted = {f"P{int(ref[1:])}" for ref in refs}
        return [document for document in documents if document.paper_no in wanted]
    return documents


def merge_evidence_results(
    session: Session,
    *,
    project_id: str,
    documents: list[Document],
    selected_ids: list[str],
    retrieved: list[dict[str, Any]],
    limit: int = MAX_EVIDENCE_PER_TURN,
) -> list[dict[str, Any]]:
    """Merge user-selected and retrieved evidence under one turn budget.

    Selected evidence only counts when it belongs to this project, is still
    active, and lives in a document the turn resolved from its scope; deleted
    documents therefore drop out together with their evidence.
    """
    documents_by_id = {document.id: document for document in documents}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    requested = [evidence_id for evidence_id in selected_ids or [] if isinstance(evidence_id, str) and evidence_id]
    if requested and documents_by_id:
        rows = session.execute(
            select(Evidence)
            .join(Document, Document.id == Evidence.document_id)
            .where(
                Evidence.id.in_(requested),
                Evidence.project_id == project_id,
                Evidence.state == "active",
                Evidence.document_id.in_(list(documents_by_id)),
                Document.project_id == project_id,
                Document.deleted_at.is_(None),
            )
        ).scalars().all()
        by_id = {row.id: row for row in rows}
        for evidence_id in requested:
            evidence = by_id.get(evidence_id)
            if evidence is None or evidence_id in seen:
                continue
            seen.add(evidence_id)
            document = documents_by_id[evidence.document_id]
            merged.append(
                {
                    "evidence_id": evidence.id,
                    "document_id": evidence.document_id,
                    "page_index": evidence.page_index,
                    "quote": evidence.quote_raw,
                    "paper_no": document.paper_no,
                }
            )
    for item in retrieved or []:
        evidence_id = item.get("evidence_id")
        if not evidence_id or evidence_id in seen:
            continue
        seen.add(evidence_id)
        merged.append(item)
    return merged[: max(0, limit)]
