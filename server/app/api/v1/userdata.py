"""Question, note and runtime-settings routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ...errors import CoScienceError
from ...observability import log
from ...parsing.pdf import PARSER_NAME
from ...services import userdata as userdata_service
from ...services.settings_store import save_provider_runtime, save_runtime_settings, validate_mode
from .common import db_for, optional_string, required_string, settings_for

router = APIRouter()


@router.get("/questions")
async def list_questions(request: Request, project_id: str, status: str | None = None) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"items": userdata_service.list_questions(session, project_id, status)}


@router.get("/projects/{project_id}/questions")
async def list_project_questions(request: Request, project_id: str, status: str | None = None) -> dict[str, Any]:
    with db_for(request).session() as session:
        items = [
            userdata_service.question_payload_with_relations(session, question)
            for question in userdata_service.list_question_rows(session, project_id, status)
        ]
        return {"items": items}


@router.post("/projects/{project_id}/questions", status_code=201)
async def create_question(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = required_string(payload.get("body"), "body")
    document_id = optional_string(payload.get("document_id"), "document_id")
    changes = {**payload, "body": body, "document_id": document_id or None}
    with db_for(request).session() as session:
        question = userdata_service.create_question_row(session, project_id, changes)
        return userdata_service.question_payload_with_relations(session, question)


@router.patch("/questions/{question_id}")
async def patch_question(request: Request, question_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    changes = dict(payload)
    for field in ("status", "answer_note"):
        if changes.get(field) is not None:
            required_string(changes[field], field)
    reason = optional_string(changes.get("reason"), "reason")
    if reason is None:
        changes.pop("reason", None)
    else:
        changes["reason"] = reason
    with db_for(request).session() as session:
        return userdata_service.update_question(session, question_id, changes)


@router.get("/projects/{project_id}/notes")
async def list_notes(request: Request, project_id: str) -> dict[str, Any]:
    with db_for(request).session() as session:
        return {"items": userdata_service.list_notes(session, project_id)}


@router.post("/projects/{project_id}/notes", status_code=201)
async def create_note(request: Request, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = required_string(payload.get("body"), "body")
    title = optional_string(payload.get("title"), "title")
    raw_links = payload.get("links")
    if raw_links is None:
        links: list[dict[str, Any]] = []
    elif not isinstance(raw_links, list):
        raise CoScienceError("VALIDATION_FAILED", message="links 必须是对象数组。")
    else:
        links = []
        for link in raw_links:
            if not isinstance(link, dict):
                raise CoScienceError("VALIDATION_FAILED", message="每条笔记链接必须是对象。")
            if not isinstance(link.get("type"), str):
                raise CoScienceError("VALIDATION_FAILED", message="笔记链接 type 必须是字符串。")
            if not isinstance(link.get("id"), str):
                raise CoScienceError("VALIDATION_FAILED", message="笔记链接 id 必须是字符串。")
            links.append(link)
    changes = {**payload, "body": body, "title": title, "links": links}
    with db_for(request).session() as session:
        return userdata_service.create_note(session, project_id, changes)


@router.get("/settings")
async def get_settings_view(request: Request) -> dict[str, Any]:
    settings = settings_for(request)
    runtime = _runtime_snapshot(request)
    return {
        "mode": settings.mode,
        "live_configured": settings.live_configured,
        "key_configured": bool(runtime.get("key_configured")),
        "model_id": settings.llm_model,
        "llm_model": settings.llm_model,
        "llm_base_url": settings.llm_base_url,
        "base_url_host": settings.llm_base_url.split("/")[2] if "//" in settings.llm_base_url else "",
        "max_concurrency": settings.llm_max_concurrency,
        "data_dir": str(settings.data_dir),
        "parser": PARSER_NAME,
        "ai_runtime": runtime,
        "transmission": "仅发送当前任务所需文本片段与证据别名，不上传整本 PDF。密钥由桌面 AI runtime 管理，Python 不读取也不保存密钥。",
    }


def _runtime_snapshot(request: Request) -> dict[str, Any]:
    snapshot = getattr(request.app.state, "ai_runtime", None)
    return dict(snapshot) if isinstance(snapshot, dict) else {"status": "unavailable"}


@router.put("/settings/provider")
async def put_provider_settings(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    settings = settings_for(request)
    if "api_key" in payload or "headers" in payload:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="密钥/自定义 header 由桌面 AI runtime 管理，不能通过设置接口保存。",
        )
    with db_for(request).session() as session:
        saved = save_provider_runtime(
            session,
            settings,
            provider_id=payload.get("provider_id"),
            mode=payload.get("mode"),
            protocol=payload.get("protocol"),
            base_url=payload.get("base_url"),
            model=payload.get("model"),
            reasoning_effort=payload.get("reasoning_effort"),
            config_revision=payload.get("config_revision"),
        )
    await _sync_runtime(request)
    log("settings.provider_updated", mode=settings.mode, base_url_host=saved["base_url"].split("/")[2])
    return await get_settings_view(request)


async def _sync_runtime(request: Request) -> None:
    """Apply a mode/runtime change to the installed client and its snapshot.

    Every settings entry point funnels through here so a mock/live/replay
    switch replaces ``app.state.ai_client`` and ``gateway.ai_client`` together;
    a same-mode change only refreshes health/capabilities.
    """
    sync = getattr(request.app.state, "sync_ai_runtime", None)
    if sync is not None:
        request.app.state.ai_runtime = await sync()
        return
    gateway = getattr(request.app.state, "gateway", None)
    refresh = getattr(gateway, "refresh_runtime", None)
    if refresh is not None:
        request.app.state.ai_runtime = await refresh()


@router.put("/settings")
async def put_settings(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    settings = settings_for(request)
    if any(key == "api_key" or str(key).endswith("api_key") for key in payload):
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="API Key 不能通过设置接口保存；供应商密钥由桌面系统钥匙串与本地 AI runtime 管理。",
        )
    mode = payload.get("mode")
    base_url = payload.get("llm_base_url")
    model = payload.get("llm_model")
    if "mode" in payload:
        validate_mode(mode)
    with db_for(request).session() as session:
        saved = save_runtime_settings(session, settings, mode=mode, base_url=base_url, model=model)
    await _sync_runtime(request)
    log("settings.updated", mode=settings.mode, base_url_host=saved.get("base_url", "").split("/")[2] if saved.get("base_url") else "")
    return await get_settings_view(request)
