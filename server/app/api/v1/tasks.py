"""Task, export and event-stream routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import select

from ...errors import CoScienceError
from ...models import Task
from ...services import exports as exports_service
from ...services.datetimes import isoformat_utc
from ...services.events import event_to_sse, list_events
from ...services.tasks import task_detail
from .common import db_for, optional_mapping, optional_string, settings_for, strict_bool

router = APIRouter()


@router.get("/tasks")
async def list_tasks(request: Request, project_id: str | None = None, state: str | None = None) -> dict[str, Any]:
    with db_for(request).session() as session:
        stmt = select(Task)
        if project_id:
            stmt = stmt.where(Task.project_id == project_id)
        if state:
            stmt = stmt.where(Task.state == state)
        rows = session.execute(stmt.order_by(Task.created_at.desc()).limit(50)).scalars().all()
        return {
            "items": [
                {
                    "id": t.id,
                    "project_id": t.project_id,
                    "kind": t.kind,
                    "state": t.state,
                    "units_completed": t.units_completed,
                    "units_total": t.units_total,
                    "provider_mode": t.provider_mode,
                    "error_code": t.error_code,
                    "created_at": isoformat_utc(t.created_at),
                }
                for t in rows
            ]
        }


@router.get("/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return task_detail(session, task_id)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(request: Request, task_id: str) -> dict[str, Any]:
    return request.app.state.runner.cancel(task_id)


@router.post("/tasks/{task_id}/resume")
async def resume_task(request: Request, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    clear_faults = strict_bool(payload, "clear_faults")
    return request.app.state.runner.resume(task_id, clear_faults=clear_faults)


@router.get("/projects/{project_id}/export-counts")
async def export_counts(request: Request, project_id: str) -> dict[str, int]:
    with db_for(request).session() as session:
        return exports_service.export_counts(session, project_id)


@router.post("/exports", status_code=201)
async def create_export(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    project_id = optional_string(payload.get("project_id"), "project_id") or ""
    scope = optional_mapping(payload.get("scope"), "scope")
    if "allow_unverified" in scope:
        scope["allow_unverified"] = strict_bool(scope, "allow_unverified")
    kind = payload.get("kind", "markdown")
    if not isinstance(kind, str):
        raise CoScienceError("VALIDATION_FAILED", message="导出格式仅支持 markdown/csv/json。")
    with db_for(request).session() as session:
        return exports_service.create_export(
            settings_for(request),
            session,
            project_id,
            kind,
            {**scope, "provider_mode": settings_for(request).mode},
        )


@router.get("/exports/{export_id}/download")
async def download_export(request: Request, export_id: str) -> Response:
    with db_for(request).session() as session:
        path, checksum = exports_service.export_path(session, settings_for(request), export_id)
    return FileResponse(path, filename=path.name, headers={"X-Checksum-Sha256": checksum})


@router.get("/events")
async def events(request: Request, project_id: str | None = None, cursor: int = 0) -> StreamingResponse:
    db = db_for(request)
    # An empty query value means "global", same as an omitted parameter.
    project_id = project_id or None

    async def generator():
        last = cursor
        idle_ticks = 0
        while True:
            if await request.is_disconnected():
                break
            with db.session() as session:
                rows = list_events(session, project_id, last, 100)
                payloads = [event_to_sse(e) for e in rows]
            for payload in payloads:
                last = payload["id"]
                yield f"id: {payload['id']}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if payloads:
                idle_ticks = 0
            else:
                idle_ticks += 1
                yield ": keep-alive\n\n"
                await asyncio.sleep(0.4 if idle_ticks < 25 else 2.0)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
