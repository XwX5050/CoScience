"""Tag routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ...errors import CoScienceError
from ...services import tags as tags_service
from .common import db_for, required_string

router = APIRouter()


@router.get("/projects/{project_id}/tags")
async def list_tags(request: Request, project_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"items": tags_service.list_tags(session, project_id)}


@router.post("/projects/{project_id}/tags", status_code=201)
async def create_tag(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    name = required_string(payload.get("name"), "name")
    raw_document_ids = payload.get("document_ids")
    if raw_document_ids is None:
        document_ids: list[str] = []
    elif not isinstance(raw_document_ids, list):
        raise CoScienceError("VALIDATION_FAILED", message="document_ids 必须是字符串数组。")
    else:
        if any(not isinstance(document_id, str) for document_id in raw_document_ids):
            raise CoScienceError("VALIDATION_FAILED", message="document_ids 必须是字符串数组。")
        document_ids = list(raw_document_ids)
    with db_for(request).session() as session:
        return tags_service.create_tag(session, project_id, {**payload, "name": name, "document_ids": document_ids})
