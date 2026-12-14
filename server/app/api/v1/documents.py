"""Document reading, progress, annotation and report routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from ...errors import CoScienceError
from ...models import Document
from ...services import chat as chat_service
from ...services import documents as documents_service
from ...services import materials as materials_service
from ...services import userdata as userdata_service
from ...services.materials_reports.request_scope import generation_scope
from .common import (
    MAX_DEADLINE_SECONDS,
    MAX_PAGE_INDEX,
    db_for,
    gateway_for,
    optional_int,
    optional_string,
    page_index_value,
    settings_for,
    task_payload,
    trace_id_for,
)

router = APIRouter()


@router.get("/documents/{document_id}")
async def get_document(request: Request, document_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return documents_service.document_detail(session, document_id)


@router.delete("/documents/{document_id}")
async def delete_document(request: Request, document_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return documents_service.soft_delete(session, document_id, True)


@router.post("/documents/{document_id}/restore")
async def restore_document(request: Request, document_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return documents_service.soft_delete(session, document_id, False)


@router.get("/documents/{document_id}/file")
async def get_document_file(request: Request, document_id: str) -> Response:
    db = db_for(request)
    with db.session() as session:
        path = documents_service.document_path(session, settings_for(request), document_id)
    size = path.stat().st_size
    range_header = request.headers.get("range")
    if not range_header:
        return FileResponse(path, media_type="application/pdf", headers={"Accept-Ranges": "bytes", "Content-Length": str(size)})
    try:
        unit, _, spec = range_header.partition("=")
        start_s, _, end_s = spec.partition("-")
        start = int(start_s or 0)
        end = int(end_s) if end_s else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            raise ValueError
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def iterator():
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        iterator(),
        status_code=206,
        media_type="application/pdf",
        headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
        },
    )


@router.get("/documents/{document_id}/pages/{page_index}")
async def get_page(request: Request, document_id: str, page_index: int) -> dict[str, Any]:
    page_index = page_index_value(page_index)
    with db_for(request).session() as session:
        return documents_service.page_payload(session, document_id, page_index)


@router.post("/documents/{document_id}/reprocess", status_code=202)
async def reprocess_document(request: Request, document_id: str, payload: dict[str, Any]) -> JSONResponse:
    stage = payload.get("stage", "parse")
    if not isinstance(stage, str) or stage not in {"parse", "card"}:
        raise CoScienceError("VALIDATION_FAILED", message="仅支持按 parse/card 阶段局部重跑。")
    with db_for(request).session() as session:
        document = session.get(Document, document_id)
        if document is None:
            raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
        if document.deleted_at is not None or document.status == "deleted":
            # Archived documents must be restored first: reprocessing a hidden
            # document would resurrect stale pages/evidence in the background.
            raise CoScienceError(
                "CONFLICT",
                message="论文已归档，请先恢复后再重新解析。",
                scope={"document_id": document_id},
            )
        project_id = document.project_id
    task = request.app.state.runner.enqueue(
        project_id=project_id,
        kind="reprocess",
        scope={"document_ids": [document_id], "stage": stage},
    )
    return JSONResponse(status_code=202, content=task_payload(task))


@router.post("/documents/{document_id}/annotations", status_code=201)
async def create_annotation(request: Request, document_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with db_for(request).session() as session:
        document = session.get(Document, document_id)
        if document is None:
            raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
        kind = payload.get("kind")
        if kind is not None and not isinstance(kind, str):
            raise CoScienceError("VALIDATION_FAILED", message="批注类型必须是字符串。")
        quote = payload.get("quote")
        if quote is not None and not isinstance(quote, str):
            raise CoScienceError("VALIDATION_FAILED", message="引文必须是字符串。")
        locator = payload.get("locator")
        if locator is not None and not isinstance(locator, dict):
            raise CoScienceError("VALIDATION_FAILED", message="locator 必须是对象。")
        if isinstance(locator, dict) and locator.get("page_index") is not None:
            locator = {
                **locator,
                "page_index": page_index_value(locator["page_index"], "locator.page_index"),
            }
        comment = optional_string(payload.get("comment"), "comment")
        evidence_id = optional_string(payload.get("evidence_id"), "evidence_id")
        changes = {**payload, "comment": comment or ""}
        if isinstance(locator, dict):
            changes["locator"] = locator
        if "evidence_id" in payload:
            changes["evidence_id"] = evidence_id or None
        return userdata_service.create_annotation(session, document.project_id, document_id, changes)


@router.get("/projects/{project_id}/annotations")
async def list_annotations(request: Request, project_id: str, document_id: str | None = None) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"items": userdata_service.list_annotations(session, project_id, document_id)}


@router.post("/documents/{document_id}/side-conversation")
async def resolve_side_conversation(request: Request, document_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        conversation, created = chat_service.get_or_create_side_conversation(session, document_id)
        return {
            "id": conversation.id,
            "project_id": conversation.project_id,
            "document_id": conversation.document_id,
            "title": conversation.title,
            "created": created,
        }


@router.get("/documents/{document_id}/progress")
async def get_progress(request: Request, document_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return documents_service.get_progress(session, document_id)


@router.put("/documents/{document_id}/progress")
async def put_progress(request: Request, document_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    page_index = optional_int(
        payload.get("page_index", 0),
        "page_index",
        minimum=0,
        maximum=MAX_PAGE_INDEX,
    )
    with db_for(request).session() as session:
        return documents_service.put_progress(session, document_id, page_index or 0)


@router.post("/documents/{document_id}/reports")
async def create_report(request: Request, document_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    focus = optional_string(payload.get("focus"), "focus") or ""
    with db_for(request).session() as session:
        document = session.get(Document, document_id)
        if document is None:
            raise CoScienceError("NOT_FOUND", scope={"document_id": document_id})
        project_id = document.project_id
    settings = settings_for(request)
    deadline_seconds = min(max(1, settings.task_deadline_seconds), MAX_DEADLINE_SECONDS)
    async with generation_scope(
        deadline_seconds=deadline_seconds,
        is_disconnected=request.is_disconnected,
    ) as scope:
        return await materials_service.generate_report(
            db_for(request),
            gateway_for(request),
            settings,
            project_id=project_id,
            document_id=document_id,
            focus=focus,
            run_id=trace_id_for(request),
            deadline_at=scope.deadline_at,
            cancel_event=scope.cancel_event,
        )


@router.get("/documents/{document_id}/reports/current")
async def get_current_report(request: Request, document_id: str, focus: str = "") -> dict[str, Any]:
    with db_for(request).session() as session:
        return materials_service.current_report(session, document_id, focus=focus, model_id=settings_for(request).llm_model)
