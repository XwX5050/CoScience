"""Shared request accessors, payload builders and validators for /api/v1."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request

from ...config import Settings
from ...db import Database
from ...errors import CoScienceError
from ...llm.gateway import ModelGateway
from ...models import Task
from ...observability import TRACE_ID


def trace_id_for(request: Request) -> str | None:
    return getattr(request.state, "trace_id", None) or TRACE_ID.get()


def db_for(request: Request) -> Database:
    return request.app.state.db


def settings_for(request: Request) -> Settings:
    return request.app.state.settings


def gateway_for(request: Request) -> ModelGateway:
    return request.app.state.gateway


def spawn_task(request: Request, coro) -> None:
    task = asyncio.create_task(coro)
    request.app.state.bg_tasks.add(task)
    task.add_done_callback(request.app.state.bg_tasks.discard)


def events_url(project_id: str | None) -> str:
    if project_id:
        return f"/api/v1/events?project_id={project_id}&cursor=0"
    return "/api/v1/events?cursor=0"


def task_payload(task: Task) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "state": task.state,
        "units_total": task.units_total,
        "units_completed": task.units_completed,
        "provider_mode": task.provider_mode,
        "events_url": events_url(task.project_id),
    }


MAX_DEADLINE_SECONDS = 24 * 60 * 60
MAX_PAGE_INDEX = 100_000


def required_string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是字符串。")
    return value


def optional_string(value: Any, field: str, *, default: str | None = None) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是字符串。")
    return value


def strict_bool(payload: dict[str, Any], field: str, *, default: bool = False) -> bool:
    """JSON booleans only: "false" and 0 must never silently become True."""
    if field not in payload:
        return default
    value = payload[field]
    if not isinstance(value, bool):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是布尔值。")
    return value


def page_index_value(value: Any, field: str = "page_index") -> int:
    """Bound page indexes before they reach SQLite's signed 64-bit bindings."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是整数。")
    if value < -MAX_PAGE_INDEX or value > MAX_PAGE_INDEX:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"{field} 超出允许范围（-{MAX_PAGE_INDEX}..{MAX_PAGE_INDEX}）。",
        )
    return value


def string_list(value: Any, field: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是字符串数组。")
    return list(value)


def optional_int(
    value: Any, field: str, *, minimum: int | None = None, maximum: int | None = None
) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (
        isinstance(value, float) and not value.is_integer()
    ):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是整数。")
    parsed = int(value)
    if minimum is not None and parsed < minimum:
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 不能小于 {minimum}。")
    if maximum is not None and parsed > maximum:
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 不能大于 {maximum}。")
    return parsed


def optional_mapping(value: Any, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CoScienceError("VALIDATION_FAILED", message=f"{field} 必须是对象。")
    return value


def faults_mapping(value: Any, field: str = "faults") -> dict[str, Any]:
    """Fault injection values are header strings, never nested structures."""
    faults = optional_mapping(value, field)
    for fault in faults.values():
        if fault is not None and not isinstance(fault, str):
            raise CoScienceError("VALIDATION_FAILED", message=f"{field} 的值必须是字符串。")
    return faults


def acceptance_mapping(value: Any, field: str = "acceptance") -> dict[str, Any]:
    acceptance = optional_mapping(value, field)
    if "require_genuine_differences" not in acceptance:
        return acceptance
    raw = acceptance["require_genuine_differences"]
    if raw in (None, ""):
        return acceptance
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or (isinstance(raw, float) and not raw.is_integer())
        or int(raw) < 0
    ):
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"{field}.require_genuine_differences 必须是非负整数。",
        )
    acceptance["require_genuine_differences"] = int(raw)
    return acceptance
