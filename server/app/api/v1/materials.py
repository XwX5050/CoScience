"""Materials extraction routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from ...errors import CoScienceError
from ...services import materials as materials_service
from ...services.materials_reports import materials_generation
from ...services.materials_reports.request_scope import generation_scope
from .common import MAX_DEADLINE_SECONDS, db_for, gateway_for, settings_for, string_list, trace_id_for

router = APIRouter()


@router.get("/projects/{project_id}/materials/current")
async def current_materials(
    request: Request,
    project_id: str,
    research_direction: str | None = None,
    research_question: str | None = None,
    purpose: str | None = None,
    document_ids: list[str] | None = Query(default=None),
    relevance: str | None = None,
) -> dict[str, Any]:
    payload = await _materials_current(
        request,
        project_id,
        research_direction=research_direction,
        research_question=research_question,
        purpose=purpose,
        document_ids=document_ids,
    )
    if relevance is not None:
        from ...services.materials import RELEVANCE_LEVELS

        if relevance not in RELEVANCE_LEVELS:
            raise CoScienceError(
                "VALIDATION_FAILED",
                message=f"相关度仅支持 {'/'.join(RELEVANCE_LEVELS)}。",
            )
        cards = [
            card
            for card in (payload.get("content") or {}).get("cards", [])
            if (card.get("relevance_level") or "unrated") == relevance
        ]
        payload = {**payload, "content": {**(payload.get("content") or {}), "cards": cards}}
    return payload


async def _materials_current(
    request: Request,
    project_id: str,
    *,
    research_direction: str | None,
    research_question: str | None,
    purpose: str | None,
    document_ids: list[str] | None,
) -> dict[str, Any]:
    with db_for(request).session() as session:
        return materials_service.current_materials(
            session,
            project_id,
            direction=research_direction,
            question=research_question,
            purpose=purpose,
            document_ids=document_ids,
            model_id=settings_for(request).llm_model,
        )


@router.post("/projects/{project_id}/materials")
async def materials(request: Request, project_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    # Validate before generation: a malformed selector must never reach the
    # model call or leave an Artifact behind.
    document_ids = string_list(payload.get("document_ids"), "document_ids")
    settings = settings_for(request)
    deadline_seconds = min(max(1, settings.task_deadline_seconds), MAX_DEADLINE_SECONDS)
    async with generation_scope(
        deadline_seconds=deadline_seconds,
        is_disconnected=request.is_disconnected,
    ) as scope:
        return await materials_generation.extract_materials(
            db_for(request),
            gateway_for(request),
            settings,
            project_id=project_id,
            direction=payload.get("research_direction"),
            question=payload.get("research_question"),
            purpose=payload.get("purpose"),
            document_ids=document_ids or None,
            relevance=payload.get("relevance"),
            run_id=trace_id_for(request),
            deadline_at=scope.deadline_at,
            cancel_event=scope.cancel_event,
        )
