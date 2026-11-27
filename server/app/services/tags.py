"""Tag service: project-scoped names, colors, and document links.

Rules (round 14):
- names are non-empty and length-bounded; duplicates within the SAME project
  are an explicit conflict (never a silent second row);
- document_ids are deduped and must ALL belong to the current project; any
  violation aborts the whole write (no partial rows);
- colors come from a fixed enum;
- tag-based document filtering stays usable after version merges (links on
  merged versions are carried by the merge service).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import CoScienceError
from ..ids import new_id
from ..models import Document, DocumentTag, Tag
from .projects import get_project

TAG_COLORS = {"slate", "blue", "green", "amber", "red", "violet"}
MAX_NAME_CHARS = 40


def list_tags(session: Session, project_id: str) -> list[dict[str, Any]]:
    tags = list(session.execute(select(Tag).where(Tag.project_id == project_id)).scalars())
    if not tags:
        return []
    links = list(
        session.execute(select(DocumentTag).where(DocumentTag.tag_id.in_([t.id for t in tags]))).scalars()
    )
    by_tag: dict[str, list[str]] = {}
    for link in links:
        by_tag.setdefault(link.tag_id, []).append(link.document_id)
    return [
        {"id": t.id, "name": t.name, "color": t.color, "document_ids": by_tag.get(t.id, [])}
        for t in sorted(tags, key=lambda row: row.name)
    ]


def create_tag(session: Session, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    get_project(session, project_id)
    raw_name = payload.get("name")
    if not isinstance(raw_name, str):
        raise CoScienceError("VALIDATION_FAILED", message="标签名称必须是字符串。")
    name = raw_name.strip()
    if not name:
        raise CoScienceError("VALIDATION_FAILED", message="标签名称不能为空。")
    if len(name) > MAX_NAME_CHARS:
        raise CoScienceError("VALIDATION_FAILED", message=f"标签名称不能超过 {MAX_NAME_CHARS} 字。")
    color = str(payload.get("color") or "slate")
    if color not in TAG_COLORS:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"标签颜色仅支持 {'/'.join(sorted(TAG_COLORS))}。",
        )
    duplicate = session.execute(
        select(Tag).where(Tag.project_id == project_id, Tag.name == name)
    ).scalars().first()
    if duplicate is not None:
        raise CoScienceError(
            "CONFLICT",
            message=f"已存在同名标签：{name}",
            scope={"tag_id": duplicate.id, "name": name},
        )

    # dedupe while preserving order; empty input accepted, illegal items are not
    raw_document_ids = payload.get("document_ids")
    if raw_document_ids is None:
        raw_document_ids = []
    if not isinstance(raw_document_ids, (list, tuple)):
        raise CoScienceError("VALIDATION_FAILED", message="document_ids 必须是字符串数组。")
    requested: list[str] = []
    for item in raw_document_ids:
        if not isinstance(item, str) or not item.strip():
            raise CoScienceError("VALIDATION_FAILED", message="document_ids 必须是非空字符串数组。")
        requested.append(item)
    deduped = list(dict.fromkeys(requested))
    for document_id in deduped:
        document = session.get(Document, document_id)
        if document is None or document.project_id != project_id:
            raise CoScienceError(
                "VALIDATION_FAILED",
                message=f"文献不属于当前项目：{document_id}",
                scope={"document_id": document_id, "project_id": project_id},
            )
        if document.deleted_at is not None:
            raise CoScienceError(
                "VALIDATION_FAILED",
                message="文献已被删除或合并，不能添加标签。",
                scope={"document_id": document_id, "project_id": project_id},
            )

    tag = Tag(id=new_id("tag"), project_id=project_id, name=name, color=color)
    session.add(tag)
    session.flush()
    for document_id in deduped:
        session.add(DocumentTag(id=new_id("dt"), document_id=document_id, tag_id=tag.id))
    return {"id": tag.id, "name": tag.name, "color": tag.color, "document_ids": deduped}
