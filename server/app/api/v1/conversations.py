"""Conversation, message and turn routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ...errors import CoScienceError
from ...ids import new_id
from ...models import Conversation, Message, Turn
from ...services import chat as chat_service
from ...services import projects as projects_service
from ...services.datetimes import isoformat_utc
from .common import (
    db_for,
    events_url,
    gateway_for,
    optional_string,
    settings_for,
    spawn_task,
    strict_bool,
)

router = APIRouter()


@router.get("/conversations")
async def list_conversations(request: Request) -> dict[str, Any]:
    with db_for(request).session() as session:
        rows = (
            session.execute(
                select(Conversation)
                .where(Conversation.document_id.is_(None))
                .order_by(Conversation.updated_at.desc())
                .limit(20)
            )
            .scalars()
            .all()
        )
        return {
            "items": [
                {
                    "id": c.id,
                    "title": c.title,
                    "project_id": c.project_id,
                    "document_id": c.document_id,
                    "parent_id": c.parent_id,
                    "updated_at": isoformat_utc(c.updated_at),
                    "has_messages": session.execute(
                        select(Message.id).where(Message.conversation_id == c.id).limit(1)
                    ).first() is not None,
                }
                for c in rows
            ]
        }


@router.post("/conversations", status_code=201)
async def create_conversation(request: Request, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    project_id = optional_string(payload.get("project_id"), "project_id") or None
    parent_id = optional_string(payload.get("parent_id"), "parent_id") or None
    fork_message_id = optional_string(payload.get("fork_from_message_id"), "fork_from_message_id") or None
    raw_title = payload.get("title")
    if raw_title is None:
        title = "分支会话" if parent_id else "新任务"
    elif not isinstance(raw_title, str):
        raise CoScienceError("VALIDATION_FAILED", message="title 必须是字符串。")
    else:
        title = raw_title
    use_global = strict_bool(payload, "global")
    with db_for(request).session() as session:
        if project_id:
            projects_service.get_project(session, project_id)
        if parent_id:
            parent = session.get(Conversation, parent_id)
            if parent is None:
                raise CoScienceError(
                    "NOT_FOUND",
                    message="父会话不存在。",
                    scope={"conversation_id": parent_id},
                )
            if parent.document_id is not None:
                raise CoScienceError(
                    "CONFLICT",
                    message="侧聊会话不支持分支。",
                    scope={"conversation_id": parent_id},
                )
            if project_id and project_id != parent.project_id:
                raise CoScienceError("CONFLICT", message="分支必须继承父会话的文献项目。")
            conversation = chat_service.create_branch(
                session,
                parent_id=parent_id,
                message_id=fork_message_id,
                title=title,
            )
        elif use_global:
            conversation = chat_service.get_or_create_conversation(session, project_id)
        else:
            conversation = Conversation(
                id=new_id("cnv"),
                project_id=project_id,
                title=title,
                scope_json={"project_id": project_id},
            )
            session.add(conversation)
            session.flush()
        return {
            "id": conversation.id,
            "title": conversation.title,
            "project_id": conversation.project_id,
            "document_id": conversation.document_id,
            "parent_id": conversation.parent_id,
            "fork_from_message_id": conversation.fork_from_message_id,
        }


@router.get("/conversations/{conversation_id}")
async def get_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        conversation = session.get(Conversation, conversation_id)
        if conversation is None:
            raise CoScienceError("NOT_FOUND", message="会话不存在或已失效。", scope={"conversation_id": conversation_id})
        return {
            "id": conversation.id,
            "title": conversation.title,
            "project_id": conversation.project_id,
            "document_id": conversation.document_id,
            "parent_id": conversation.parent_id,
            "fork_from_message_id": conversation.fork_from_message_id,
        }


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    request: Request,
    conversation_id: str,
    limit: int = Query(default=100, ge=0, le=300),
    before_seq: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    with db_for(request).session() as session:
        if session.get(Conversation, conversation_id) is None:
            raise CoScienceError("NOT_FOUND", scope={"conversation_id": conversation_id})
        return chat_service.list_message_page(session, conversation_id, limit, before_seq)


@router.get("/conversations/{conversation_id}/turns")
async def list_turns(request: Request, conversation_id: str, status: str | None = None) -> dict[str, Any]:
    with db_for(request).session() as session:
        if session.get(Conversation, conversation_id) is None:
            raise CoScienceError("NOT_FOUND", scope={"conversation_id": conversation_id})
        stmt = select(Turn).where(Turn.conversation_id == conversation_id)
        if status:
            stmt = stmt.where(Turn.status == ("running" if status == "active" else status))
        rows = session.execute(stmt.order_by(Turn.created_at.desc()).limit(50)).scalars().all()
        return {
            "items": [
                {
                    "id": turn.id,
                    "run_id": turn.run_id,
                    "kind": turn.kind,
                    "status": turn.status,
                    "created_at": isoformat_utc(turn.created_at),
                }
                for turn in rows
            ]
        }


@router.post("/conversations/{conversation_id}/turns", status_code=202)
async def create_turn(request: Request, conversation_id: str, payload: dict[str, Any]) -> JSONResponse:
    kind = payload.get("kind", "question")
    if not isinstance(kind, str) or kind not in {"question", "understanding"}:
        raise CoScienceError("VALIDATION_FAILED", message="turn 类型仅支持 question/understanding。")
    project_id = optional_string(payload.get("project_id"), "project_id") or None
    question_id = optional_string(payload.get("question_id"), "question_id") or None
    turn = chat_service.create_turn(
        db_for(request),
        conversation_id=conversation_id,
        question=payload.get("question", ""),
        kind=kind,
        project_id=project_id,
        scope=payload.get("scope"),
        question_id=question_id,
    )
    spawn_task(request, chat_service.run_turn(db_for(request), gateway_for(request), settings_for(request), turn["turn_id"]))
    project_id = turn.pop("project_id")
    return JSONResponse(
        status_code=202,
        content={
            **turn,
            "events_url": events_url(project_id),
        },
    )


@router.post("/turns/{turn_id}/cancel")
async def cancel_turn(request: Request, turn_id: str) -> dict[str, Any]:
    return chat_service.cancel_turn(db_for(request), turn_id)
