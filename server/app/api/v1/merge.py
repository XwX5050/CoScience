"""Duplicate merge routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ...errors import CoScienceError
from ...services import merge as merge_service
from .common import db_for

router = APIRouter()


@router.post("/projects/{project_id}/merge-preview")
async def merge_preview(request: Request, project_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"groups": merge_service.merge_preview(session, project_id)}


@router.post("/projects/{project_id}/merge")
async def merge_documents(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    master_id = payload.get("master_document_id")
    if not isinstance(master_id, str) or not master_id.strip():
        raise CoScienceError("VALIDATION_FAILED", message="master_document_id 必须是非空字符串。")
    merged_ids = payload.get("merged_ids")
    if not isinstance(merged_ids, list) or not merged_ids:
        raise CoScienceError("VALIDATION_FAILED", message="需要主文献与被合并文献。")
    if any(not isinstance(document_id, str) or not document_id.strip() for document_id in merged_ids):
        raise CoScienceError("VALIDATION_FAILED", message="merged_ids 必须是非空字符串数组。")
    with db_for(request).session() as session:
        return merge_service.merge_documents(
            session, project_id, master_document_id=master_id, merged_ids=merged_ids
        )


@router.post("/projects/{project_id}/merge/{operation_id}/undo")
async def undo_merge(request: Request, project_id: str, operation_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return merge_service.undo_merge(session, project_id, operation_id)
