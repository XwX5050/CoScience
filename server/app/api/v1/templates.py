"""Analysis template routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import select

from ...models import Template
from .common import db_for

router = APIRouter()


@router.get("/projects/{project_id}/templates")
async def list_templates(request: Request, project_id: str) -> dict[str, Any]:
    from ...services.templates import content_hash, template_depends_on, template_fields

    with db_for(request).session() as session:
        rows = session.execute(select(Template).where(Template.project_id == project_id, Template.is_active.is_(True))).scalars().all()
        return {
            "items": [
                {
                    "id": t.id,
                    "name": t.name,
                    "version": t.version,
                    "fields": template_fields(t),
                    "depends_on": template_depends_on(),
                    "content_hash": content_hash(template_fields(t)),
                }
                for t in rows
            ]
        }


@router.post("/projects/{project_id}/templates", status_code=201)
async def create_template(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from ...services.templates import create_template as create_template_service

    with db_for(request).session() as session:
        template = create_template_service(session, project_id, name=payload.get("name", "自定义模板"), fields=payload.get("fields"))
        return {
            "id": template.id,
            "name": template.name,
            "version": template.version,
            "fields": template.fields_json,
        }


@router.patch("/templates/{template_id}")
async def patch_template(request: Request, template_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from ...services.templates import patch_template as patch_template_service

    with db_for(request).session() as session:
        return patch_template_service(session, template_id, name=payload.get("name"), fields=payload.get("fields"))
