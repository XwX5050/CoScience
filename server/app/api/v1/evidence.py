"""Evidence browsing, search and verification routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from ...errors import CoScienceError
from ...models import Document, Evidence, Project
from ...services import userdata as userdata_service
from ...services import views
from ...services.retrieval import search_rrf
from ...services.vector_index import vector_rank
from .common import db_for, settings_for

router = APIRouter()


@router.get("/evidence")
async def list_evidence(
    request: Request,
    project_id: str,
    query: str = "",
    document_id: str | None = None,
    limit: int = Query(default=20, ge=0, le=100),
) -> dict[str, Any]:
    if query.strip():
        # Independent local search NEVER calls the model: keywords come from
        # the local bilingual expansion; the optional local vector enhancement
        # still applies. Model-based rewriting stays an Agent chat behaviour
        # (and would require an explicit user choice for cloud rewriting).
        from ...services.query_expansion import expand_local

        local_keywords = expand_local(query.strip())
        with db_for(request).session() as session:
            project = session.get(Project, project_id)
            if project is None:
                raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
            if limit == 0:
                return {
                    "strategy": "rrf",
                    "results": [],
                    "keywords": local_keywords,
                    "original_query": query.strip(),
                    "rewrite_source": "local",
                    "degraded_reason": None,
                    "routes": [],
                    "vector_ready": False,
                    "vector_reason": None,
                    "trace_id": None,
                }
            scoped = bool(document_id)
            stmt = select(Document).where(Document.project_id == project_id, Document.deleted_at.is_(None))
            if document_id:
                stmt = stmt.where(Document.id == document_id)
            documents = list(session.execute(stmt).scalars())
            document_ids = [d.id for d in documents]
        if scoped and not document_ids:
            # A filter that resolves to nothing (unknown, cross-project or
            # soft-deleted paper) must stay empty; never widen to the project.
            return {
                "strategy": "rrf",
                "results": [],
                "keywords": local_keywords,
                "original_query": query.strip(),
                "rewrite_source": "local",
                "degraded_reason": None,
                "routes": [],
                "vector_ready": False,
                "vector_reason": None,
                "trace_id": None,
            }
        scope_ids = document_ids if scoped else None
        database = db_for(request)
        # vector_rank can embed hundreds of evidence rows on first use; run it
        # on a worker thread with its own short-lived Database session so the
        # event loop stays responsive and no Session crosses threads.
        vector = await asyncio.to_thread(
            vector_rank,
            database,
            settings_for(request),
            project_id=project_id,
            question=query,
            document_ids=scope_ids,
        )
        with database.session() as session:
            return search_rrf(
                session,
                project_id=project_id,
                question=query,
                keywords=local_keywords,
                document_ids=scope_ids,
                limit=limit,
                per_document=limit,
                rewrite_source="local",
                degraded_reason=None,
                vector_ids=vector.get("ids") or None,
                vector_ready=bool(vector.get("ready")),
                vector_reason=vector.get("reason"),
            )
    with db_for(request).session() as session:
        stmt = (
            select(Evidence)
            .join(Document, Document.id == Evidence.document_id)
            .where(
                Evidence.project_id == project_id,
                Evidence.state == "active",
                Document.deleted_at.is_(None),
            )
        )
        if document_id:
            stmt = stmt.where(Evidence.document_id == document_id)
        rows = session.execute(stmt.order_by(Evidence.page_index).limit(limit)).scalars().all()
        documents = {
            d.id: d for d in session.execute(select(Document).where(Document.project_id == project_id)).scalars().all()
        }
        return {
            "strategy": "browse",
            "results": [
                {
                    "evidence_id": e.id,
                    "document_id": e.document_id,
                    "paper_no": documents[e.document_id].paper_no if e.document_id in documents else "",
                    "page_index": e.page_index,
                    "page_number": e.page_index + 1,
                    "bbox": e.bbox_json,
                    "quote": e.quote_raw,
                }
                for e in rows
            ],
        }


@router.get("/evidence/{evidence_id}")
async def get_evidence(request: Request, evidence_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return views.evidence_view(session, evidence_id)


@router.post("/evidence/{evidence_id}/verify")
async def verify_evidence(request: Request, evidence_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db_for(request).session() as session:
        return userdata_service.record_correction(session, evidence_id, payload)
