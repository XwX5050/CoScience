"""Persistent task scheduler with leases, heartbeats, checkpoints and recovery.

Long-running work never uses FastAPI BackgroundTasks. Tasks live in SQLite, are
claimed with a lease, and each stage writes a checkpoint so a crash or restart
re-runs only what is missing. Model calls are globally bounded by the gateway
semaphore (default 4) and parsing by a separate bounded pool.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
import os
import re
import socket
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import Database
from ..errors import CoScienceError
from ..ids import new_id
from ..llm.gateway import ModelGateway
from ..models import (
    Artifact,
    Document,
    Matrix,
    Message,
    ModelCall,
    PaperCard,
    ParseRun,
    Project,
    Report,
    Task,
    TaskStep,
    Turn,
)
from ..observability import TRACE_ID, log
from ..parsing.pdf import PARSER_VERSION
from ..parsing.pool import parse_in_pool
from . import documents as documents_service
from . import documents_persist
from .analysis import generate_matrix, generate_paper_card
from .cancellation import cancellations
from .datetimes import isoformat_utc
from .documents import document_path
from .events import emit
from .task_verify import build_verification
from .templates import content_hash, resolve_template, template_fields
from .validity import card_validity_key, current_profile_hash, matrix_validity_key, request_model_id

PARSE_CONCURRENCY = 4
TERMINAL_TASK_STATES = frozenset({"complete", "partial", "failed", "cancelled"})
_TRACE_SCOPE_KEY = "_trace_id"
STAGE_LABELS = {
    "parse": "本地解析",
    "card": "单篇精读",
    "matrix": "观点矩阵",
    "verify": "校验",
}


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


# A failed step may keep a diagnostic copy of ``CoScienceError.detail``. The
# rules mirror the AI runtime sanitizer (``app.ai.errors``, M17): only
# whitelisted keys survive, strings and nested values are redacted, and every
# list/dict/text is bounded before it reaches SQLite. Prompts, provider bodies,
# evidence text and credentials must never be persisted.
_FAILURE_DETAIL_KEYS: tuple[str, ...] = (
    "stage",
    "group_key",
    "finish_reason",
    "attempts",
    "recovery_attempted",
    "reason",
    "runtime_code",
    "provider_status",
    "retry_after_ms",
    "cancel_reason",
    "outcome",
    "reconciliation",
    "tool_name",
    "tool_calls",
    "protocol_version",
    "has_reasoning_content",
    "violations",
    "errors",
    "status",
    "truncated",
)
_MAX_FAILURE_DETAIL_BYTES = 4096
_MAX_FAILURE_ITEMS = 8
_MAX_FAILURE_DEPTH = 4
_MAX_FAILURE_DICT_KEYS = 16
_MAX_FAILURE_TEXT = 300
_FAILURE_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_FAILURE_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,40}$")
_FAILURE_STAGE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_FAILURE_SECRET_MARKERS: tuple[str, ...] = (
    "sk-",
    "canary",
    "bearer",
    "authorization",
    "api_key",
    "x-api-key",
    "secret",
)
_FAILURE_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(api[_-]?key|x[_-]?api[_-]?key|authorization|x[_-]?coscience[a-z_-]*token|"
    r"access[_-]?token|refresh[_-]?token|token|secret|password)\s*[:=]\s*\S+"
)
_FAILURE_SENSITIVE_KEYS = frozenset(
    {
        "apikey",
        "xapikey",
        "authorization",
        "xcosciencetoken",
        "xcoscienceaitoken",
        "token",
        "accesstoken",
        "refreshtoken",
        "secret",
        "clientsecret",
        "apisecret",
        "password",
        "passwd",
        "privatekey",
        "credential",
        "credentials",
    }
)
_FAILURE_CONTENT_KEYS = frozenset(
    {
        "text",
        "quote",
        "quoteraw",
        "content",
        "prompt",
        "prompttext",
        "providermessage",
        "body",
        "response",
        "messages",
    }
)
_FAILURE_KEY_SEPARATORS = re.compile(r"[^a-z0-9]+")
_VERIFICATION_DETAIL_KEYS: tuple[str, ...] = (
    "stage",
    "attempts",
    "documents",
    "summaries",
    "summaries_ok",
    "matrix_id",
    "matrix_status",
    "matrix_cells",
    "matrix_complete",
    "genuine_difference_groups",
    "required_genuine_differences",
    "required_genuine_differences_source",
    "acceptance_requirement_met",
    "structure_ok",
    "requires_matrix",
    "verified",
)
_FAILURE_DIAGNOSTIC_KEYS = frozenset(_FAILURE_DETAIL_KEYS) | frozenset(_VERIFICATION_DETAIL_KEYS)


def _failure_text(value: Any) -> str:
    try:
        return str(value)
    except (ValueError, OverflowError):
        return "[truncated]"


def _failure_key(value: Any) -> str:
    return _FAILURE_KEY_SEPARATORS.sub("", _failure_text(value).lower())


def _redact_failure_text(value: Any) -> str:
    text = _failure_text(value)
    if _FAILURE_CREDENTIAL_ASSIGNMENT.search(text):
        return "[redacted]"
    lowered = text.lower()
    if any(marker in lowered for marker in _FAILURE_SECRET_MARKERS):
        return "[redacted]"
    return text[:_MAX_FAILURE_TEXT]


def _sanitize_failure_value(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_FAILURE_DEPTH:
        return "[truncated]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return max(-(2**31), min(2**31 - 1, value))
    if isinstance(value, float):
        return value if value == value and value not in {float("inf"), float("-inf")} else None
    if isinstance(value, str):
        return _redact_failure_text(value)
    if isinstance(value, list):
        return [_sanitize_failure_value(item, depth + 1) for item in value[:_MAX_FAILURE_ITEMS]]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_FAILURE_DICT_KEYS:
                break
            safe_key = _redact_failure_text(key) or "key"
            normalized = _failure_key(key)
            if normalized in _FAILURE_SENSITIVE_KEYS or normalized in _FAILURE_CONTENT_KEYS:
                cleaned[safe_key] = "[redacted]"
            else:
                cleaned[safe_key] = _sanitize_failure_value(item, depth + 1)
        return cleaned
    return "[truncated]"


def _sanitize_failure_entries(value: Any) -> list[Any] | None:
    if not isinstance(value, list):
        return None
    entries: list[Any] = []
    for item in value[:_MAX_FAILURE_ITEMS]:
        if isinstance(item, dict):
            entries.append(_sanitize_failure_value(item))
        elif isinstance(item, str):
            entries.append(_redact_failure_text(item))
    return entries


def _bounded_failure_int(value: Any, *, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if 0 <= parsed <= maximum else None


def _sanitize_failure_field(key: str, value: Any) -> Any:
    if key == "reason":
        text = _redact_failure_text(value) if isinstance(value, str) else None
        return text if text and _FAILURE_REASON_PATTERN.fullmatch(text) else "runtime_error"
    if key == "stage":
        text = _redact_failure_text(value) if isinstance(value, str) else None
        return text if text and _FAILURE_STAGE_PATTERN.fullmatch(text) else None
    if key == "runtime_code":
        text = _redact_failure_text(value) if isinstance(value, str) else None
        return text if text and _FAILURE_CODE_PATTERN.fullmatch(text) else None
    if key in {"group_key", "tool_name"}:
        text = _redact_failure_text(value) if isinstance(value, str) else ""
        return text[:120] or None
    if key == "finish_reason":
        text = _redact_failure_text(value) if isinstance(value, str) else ""
        return text or None
    if key in {"violations", "errors"}:
        return _sanitize_failure_entries(value)
    if key in {"attempts", "tool_calls", "protocol_version"}:
        return _bounded_failure_int(value, maximum=1_000_000)
    if key == "retry_after_ms":
        return _bounded_failure_int(value, maximum=600_000)
    if key == "provider_status":
        parsed = _bounded_failure_int(value, maximum=599)
        return parsed if parsed is not None and parsed >= 100 else None
    if key in {"has_reasoning_content", "recovery_attempted", "truncated"}:
        return value if isinstance(value, bool) else None
    if key == "outcome":
        return value if value in {"unknown", "cancelled"} else None
    if key == "reconciliation":
        return (
            value
            if value
            in {
                "running",
                "unknown",
                "completed_no_payload",
                "completed",
                "failed",
                "cancelled",
                "http_error",
                "state_lost",
            }
            else None
        )
    if key == "cancel_reason":
        return value if value in {"user", "deadline", "shutdown"} else None
    if key == "status":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 100 <= value <= 599 else None
        if isinstance(value, str):
            text = _redact_failure_text(value)
            return text[:120] or None
        return None
    return _sanitize_failure_value(value)


def _failure_detail(
    exc: CoScienceError,
    *,
    stage: str,
    attempts: int,
    group_key: str | None = None,
) -> dict[str, Any]:
    raw = exc.detail if isinstance(exc.detail, dict) else {}
    detail: dict[str, Any] = {}
    for key in _FAILURE_DETAIL_KEYS:
        if key not in raw:
            continue
        value = _sanitize_failure_field(key, raw[key])
        if value is not None:
            detail[key] = value
    if "stage" not in detail:
        scope = exc.scope if isinstance(exc.scope, dict) else {}
        stage_value = _sanitize_failure_field("stage", scope.get("stage") or stage)
        if stage_value is not None:
            detail["stage"] = stage_value
    if "group_key" not in detail and group_key:
        group_value = _sanitize_failure_field("group_key", group_key)
        if group_value is not None:
            detail["group_key"] = group_value
    if "attempts" not in detail and attempts > 0:
        detail["attempts"] = min(int(attempts), 1_000_000)
    return _bound_failure_detail(detail)


def _verification_failure_detail(detail: dict[str, Any], *, attempts: int) -> dict[str, Any]:
    payload = {"stage": "verify", "attempts": attempts, **detail}
    cleaned: dict[str, Any] = {}
    for key in _VERIFICATION_DETAIL_KEYS:
        if key not in payload:
            continue
        value = _sanitize_failure_field(key, payload[key])
        if value is not None:
            cleaned[key] = value
    return _bound_failure_detail(cleaned)


def _failure_detail_size(detail: dict[str, Any]) -> int:
    return len(
        json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    )


def _bound_failure_detail(detail: dict[str, Any]) -> dict[str, Any]:
    if _failure_detail_size(detail) <= _MAX_FAILURE_DETAIL_BYTES:
        return detail
    bounded = dict(detail)
    bounded["truncated"] = True
    for limit in (4, 2, 1, 0):
        for key in ("violations", "errors", "summaries"):
            value = bounded.get(key)
            if isinstance(value, list) and len(value) > limit:
                bounded[key] = value[:limit]
        if _failure_detail_size(bounded) <= _MAX_FAILURE_DETAIL_BYTES:
            return bounded
    for key in (
        "tool_calls",
        "protocol_version",
        "tool_name",
        "has_reasoning_content",
        "recovery_attempted",
        "retry_after_ms",
        "cancel_reason",
        "outcome",
        "reconciliation",
        "runtime_code",
        "provider_status",
        "finish_reason",
        "matrix_id",
        "matrix_status",
        "matrix_cells",
        "matrix_complete",
        "summaries",
        "summaries_ok",
        "documents",
        "requires_matrix",
        "required_genuine_differences_source",
        "status",
    ):
        bounded.pop(key, None)
        if _failure_detail_size(bounded) <= _MAX_FAILURE_DETAIL_BYTES:
            return bounded
    minimal: dict[str, Any] = {"truncated": True}
    for key in ("stage", "group_key", "reason", "attempts", "violations", "errors", "verified", "structure_ok"):
        if key in bounded:
            minimal[key] = bounded[key]
    if _failure_detail_size(minimal) <= _MAX_FAILURE_DETAIL_BYTES:
        return minimal
    return {"stage": "unknown", "reason": "runtime_error", "truncated": True}


def _parse_validity_key(file_sha256: str, parser_version: str) -> str:
    """Checkpoint identity for a parse result: the file it came from and the parser."""
    return f"{file_sha256}:{parser_version}"


def _verification_artifact_matches(
    *,
    task_id: str,
    artifact_id: str | None,
    artifact_key: str,
    step_artifact_id: str | None,
    metadata: dict[str, Any],
    current_matrix_id: str | None,
) -> bool:
    """A verify artifact may short-circuit a resume only for this task and matrix."""
    if not artifact_id or not step_artifact_id or artifact_id != step_artifact_id:
        return False
    if artifact_key != task_id:
        return False
    return (metadata.get("matrix_id") or None) == (current_matrix_id or None)


def _scope_identity(scope: dict[str, Any], default_deadline: int | float | None = None) -> tuple[Any, ...]:
    """Fields that make two enqueue requests the same piece of work.

    Tasks written before the round budget was stored in ``scope_json`` have no
    ``deadline_seconds``; they used the settings default at enqueue time. Treat
    that missing value as the default so a retry still dedupes instead of
    creating a second identical task.
    """
    deadline = scope.get("deadline_seconds")
    if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
        deadline = default_deadline
    return (
        tuple(sorted(str(item) for item in scope.get("document_ids") or [])),
        json.dumps(scope.get("acceptance") or {}, sort_keys=True, ensure_ascii=False),
        scope.get("template_id") or None,
        scope.get("stage") or None,
        json.dumps(scope.get("faults") or {}, sort_keys=True, ensure_ascii=False),
        deadline,
    )


class TaskRunner:
    def __init__(self, db: Database, settings: Settings, gateway: ModelGateway) -> None:
        self.db = db
        self.settings = settings
        self.gateway = gateway
        self._loop_task: asyncio.Task | None = None
        self._exec_tasks: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self._running: set[str] = set()
        self._parse_semaphore = asyncio.Semaphore(PARSE_CONCURRENCY)
        self.owner = f"{socket.gethostname()}:{os.getpid()}"

    # -- lifecycle -------------------------------------------------------
    def recover(self) -> dict[str, int]:
        """Called once at startup: mark orphaned work and possibly-billed calls."""
        interrupted = 0
        unknown_calls = 0
        interrupted_reports = 0
        with self.db.session() as session:
            rows = session.execute(select(Task).where(Task.state == "running")).scalars().all()
            for task in rows:
                task.state = "interrupted"
                task.error_code = "SIDECAR_RESTARTED"
                task.error_message = "本地服务重启，任务已中断，可从检查点恢复。"
                interrupted += 1
                session.execute(
                    update(TaskStep)
                    .where(TaskStep.task_id == task.id, TaskStep.state == "running")
                    .values(state="interrupted", error_code="SIDECAR_RESTARTED")
                )
            calls = session.execute(select(ModelCall).where(ModelCall.state == "intent")).scalars().all()
            for call in calls:
                call.state = "unknown"
                call.error_code = "PROCESS_CRASHED"
                unknown_calls += 1

            # Orphaned streaming messages must never keep a spinner forever.
            for message in session.execute(select(Message).where(Message.status == "streaming")).scalars().all():
                message.status = "interrupted"
                content = dict(message.content_json or {})
                content["blocks"] = [
                    {"type": "run_status", "state": "interrupted", "label": "上次运行被中断"},
                    {"type": "text", "text": "上次运行因本地服务重启而中断，请重新提问。"},
                ]
                content["text"] = "上次运行因本地服务重启而中断。"
                message.content_json = content
            for turn in session.execute(select(Turn).where(Turn.status == "running")).scalars().all():
                turn.status = "interrupted"
                turn.error_code = "SIDECAR_RESTARTED"
            # A report is created as ``running`` before its model call. After a
            # restart nobody will ever finish that row: readers only accept
            # ``ready``, so it must become a diagnosable failure, not a spinner.
            for report in session.execute(select(Report).where(Report.status == "running")).scalars().all():
                report.status = "failed"
                report.error_json = {
                    "error": "SIDECAR_RESTARTED",
                    "message": "本地服务重启，报告生成已中断，请重新生成。",
                }
                interrupted_reports += 1
        if interrupted or unknown_calls:
            log("task.recovered", interrupted=interrupted, unknown_model_calls=unknown_calls)
        if interrupted_reports:
            log("report.recovered", interrupted=interrupted_reports)
        return {
            "interrupted_tasks": interrupted,
            "unknown_model_calls": unknown_calls,
            "interrupted_reports": interrupted_reports,
        }

    async def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop(), name="coscience-task-loop")

    async def stop(self) -> None:
        """Stop claiming work, then cancel and await every in-flight execution.

        Cancelling only the scheduler loop leaves sibling ``_execute`` tasks
        writing steps and events while the app shuts the database down. Stop
        the loop first so no new child can appear, then drain the tracked ones.
        """
        loop_task = self._loop_task
        self._loop_task = None
        if loop_task is not None:
            loop_task.cancel()
            try:
                await loop_task
            except asyncio.CancelledError:
                pass
        pending = [task for task in self._exec_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._exec_tasks.clear()

    # -- queue -----------------------------------------------------------
    def _notify(self, project_id: str | None, type: str, payload: dict[str, Any]) -> None:
        """Best-effort SSE notification outside the business transaction.

        Losing a progress/terminal notification must never roll back a step or
        task result that is already committed.
        """
        try:
            with self.db.session() as session:
                emit(session, project_id, type, payload)
        except Exception as exc:  # noqa: BLE001 - notifications are best effort
            log("task.notify_failed", level="warning", type=type, error=str(exc)[:200])

    def enqueue(self, *, project_id: str, kind: str, scope: dict[str, Any], deadline_seconds: int | None = None) -> Task:
        round_seconds = deadline_seconds or self.settings.task_deadline_seconds
        deadline = _utcnow() + dt.timedelta(seconds=round_seconds)
        with self.db.session() as session:
            project = session.get(Project, project_id)
            if project is None:
                raise CoScienceError("NOT_FOUND", scope={"project_id": project_id})
            document_ids = scope.get("document_ids") or []
            documents = list(
                session.execute(select(Document).where(Document.project_id == project_id, Document.id.in_(document_ids))).scalars()
            )
            if kind in ("literature_review", "matrix", "reprocess"):
                # Soft-deleted papers are not part of analysis work: they must
                # not satisfy the two-paper matrix precondition or receive steps.
                documents = [d for d in documents if d.deleted_at is None and d.status != "deleted"]
            if kind == "literature_review" and not documents:
                raise CoScienceError("VALIDATION_FAILED", message="请先导入至少一篇 PDF。")
            if kind == "reprocess" and not documents:
                # An empty reprocess task has no steps and would otherwise be
                # finalized as a fake completion.
                raise CoScienceError("VALIDATION_FAILED", message="论文已删除，无法重跑该阶段。")
            if kind == "matrix" and len(documents) < 2:
                raise CoScienceError("VALIDATION_FAILED", message="观点矩阵至少需要两篇已导入论文。")
            if kind == "literature_review":
                units = len(documents) * 2 + (2 if len(documents) >= 2 else 1)
            else:
                units = 2 if kind == "matrix" else 1
            trace_id = TRACE_ID.get()
            stored_scope = {**scope, "document_ids": [d.id for d in documents], "deadline_seconds": round_seconds}
            if trace_id:
                stored_scope[_TRACE_SCOPE_KEY] = trace_id
            default_deadline = self.settings.task_deadline_seconds
            incoming_identity = _scope_identity(stored_scope, default_deadline)
            for existing in session.execute(
                select(Task)
                .where(Task.project_id == project_id, Task.kind == kind, Task.state.in_(["pending", "running"]))
                .order_by(Task.created_at.desc())
            ).scalars():
                if _scope_identity(dict(existing.scope_json or {}), default_deadline) == incoming_identity:
                    if trace_id:
                        existing_scope = dict(existing.scope_json or {})
                        if existing_scope.get(_TRACE_SCOPE_KEY) != trace_id:
                            existing_scope[_TRACE_SCOPE_KEY] = trace_id
                            existing.scope_json = existing_scope
                    return existing
            task = Task(
                id=new_id("task"),
                project_id=project_id,
                kind=kind,
                scope_json=stored_scope,
                state="pending",
                deadline_at=deadline,
                provider_mode=self.settings.mode,
                units_total=units,
            )
            session.add(task)
            session.flush()
            if kind == "literature_review":
                for document in documents:
                    session.add(
                        TaskStep(
                            id=new_id("stp"),
                            task_id=task.id,
                            project_id=project_id,
                            document_id=document.id,
                            stage="parse",
                            state="pending",
                        )
                    )
                    session.add(
                        TaskStep(
                            id=new_id("stp"),
                            task_id=task.id,
                            project_id=project_id,
                            document_id=document.id,
                            stage="card",
                            state="pending",
                        )
                    )
                if len(documents) >= 2:
                    session.add(TaskStep(id=new_id("stp"), task_id=task.id, project_id=project_id, stage="matrix", state="pending"))
                session.add(TaskStep(id=new_id("stp"), task_id=task.id, project_id=project_id, stage="verify", state="pending"))
            elif kind == "matrix":
                if len(documents) >= 2:
                    session.add(TaskStep(id=new_id("stp"), task_id=task.id, project_id=project_id, stage="matrix", state="pending"))
                session.add(TaskStep(id=new_id("stp"), task_id=task.id, project_id=project_id, stage="verify", state="pending"))
            else:
                stage = scope.get("stage", "parse")
                for document in documents:
                    session.add(
                        TaskStep(
                            id=new_id("stp"),
                            task_id=task.id,
                            project_id=project_id,
                            document_id=document.id,
                            stage=stage,
                            state="pending",
                        )
                    )
        self._notify(project_id, "task.created", {"task_id": task.id, "kind": kind, "units_total": task.units_total})
        self._wake.set()
        return task

    def resume(self, task_id: str, clear_faults: bool = False) -> dict[str, Any]:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None:
                raise CoScienceError("NOT_FOUND", scope={"task_id": task_id})
            if task.state in ("running", "pending"):
                return {"task_id": task.id, "state": task.state}
            if task.state == "cancelled":
                raise CoScienceError("CANCELLED", message="已取消的任务不会自动恢复，请重新发起。")
            scope = dict(task.scope_json or {})
            task.state = "pending"
            task.error_code = None
            task.error_message = None
            task.finished_at = None
            budget = scope.get("deadline_seconds")
            if not isinstance(budget, (int, float)) or isinstance(budget, bool):
                budget = self.settings.task_deadline_seconds
            task.deadline_at = _utcnow() + dt.timedelta(seconds=float(budget))
            if clear_faults:
                scope.pop("faults", None)
                task.scope_json = scope
            retry_steps = list(
                session.execute(
                    select(TaskStep).where(
                        TaskStep.task_id == task.id,
                        TaskStep.state.in_(["failed", "interrupted", "cancelled"]),
                    )
                ).scalars()
            )
            for step in retry_steps:
                # Keep the per-group AI checkpoint so a resumed task can reuse
                # already-paid groups; only the step outcome metadata resets.
                detail = dict(step.detail_json or {})
                ai = detail.get("ai")
                step.detail_json = {"ai": ai} if isinstance(ai, dict) else {}
                step.state = "pending"
                step.error_code = None
                step.error_message = None
                step.started_at = None
                step.finished_at = None
                step.artifact_id = None
            succeeded = int(
                session.execute(
                    select(func.count()).select_from(TaskStep).where(TaskStep.task_id == task.id, TaskStep.state == "succeeded")
                ).scalar_one()
            )
            task.units_completed = min(task.units_total, succeeded)
            project_id = task.project_id
        self._notify(project_id, "task.resumed", {"task_id": task_id})
        self._wake.set()
        return {"task_id": task_id, "state": "pending"}

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None:
                raise CoScienceError("NOT_FOUND", scope={"task_id": task_id})
            if task.state in ("complete", "partial", "failed", "cancelled"):
                return {"task_id": task.id, "state": task.state}
            task.state = "cancelled"
            task.finished_at = _utcnow()
            cancellations.cancel(task_id)
            session.execute(
                update(TaskStep)
                .where(TaskStep.task_id == task.id, TaskStep.state.in_(["pending", "running"]))
                .values(state="cancelled")
            )
            project_id = task.project_id
        self._notify(project_id, "task.cancelled", {"task_id": task_id})
        return {"task_id": task_id, "state": "cancelled"}

    # -- scheduler loop ---------------------------------------------------
    async def _loop(self) -> None:
        while True:
            try:
                claimed = self._claim_next()
                if claimed:
                    self._spawn_execute(claimed)
                else:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=0.4)
                    except TimeoutError:
                        pass
                    self._wake.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                log("task.loop_error", level="error", error=str(exc)[:200])
                await asyncio.sleep(1.0)

    def _claim_next(self) -> str | None:
        running_ids = set(self._running)
        with self.db.session() as session:
            # Writing tasks of one project are serialized: a second card/matrix
            # task would otherwise regenerate the same artifacts concurrently.
            busy_projects = set(session.execute(select(Task.project_id).where(Task.state == "running")).scalars())
            if running_ids:
                busy_projects.update(
                    session.execute(
                        select(Task.project_id).where(
                            Task.id.in_(running_ids),
                            Task.state.not_in(TERMINAL_TASK_STATES),
                        )
                    ).scalars()
                )
            stmt = select(Task).where(Task.state == "pending")
            if running_ids:
                stmt = stmt.where(Task.id.not_in(running_ids))
            if busy_projects:
                stmt = stmt.where(Task.project_id.not_in(busy_projects))
            task = session.execute(stmt.order_by(Task.priority.desc(), Task.created_at).limit(1)).scalars().first()
            if task is None:
                return None
            trace_token = None
            trace_id = (task.scope_json or {}).get(_TRACE_SCOPE_KEY)
            if isinstance(trace_id, str) and trace_id:
                trace_token = TRACE_ID.set(trace_id)
            try:
                task.state = "running"
                task.lease_owner = self.owner
                task.heartbeat_at = _utcnow()
                emit(session, task.project_id, "task.started", {"task_id": task.id, "lease_owner": self.owner})
                claimed_id = task.id
            finally:
                if trace_token is not None:
                    TRACE_ID.reset(trace_token)
        # Only a committed claim owns a running slot; a failed event/commit
        # must leave the task pending and claimable instead of a phantom id.
        self._running.add(claimed_id)
        return claimed_id

    # -- execution --------------------------------------------------------
    def _spawn_execute(self, task_id: str) -> asyncio.Task:
        """Schedule ``_execute`` and guarantee the running slot is released.

        A coroutine cancelled before its first step never enters ``_execute``,
        so its ``finally`` block cannot clean up. The done callback owns that
        cleanup for every spawned execution; a cancelled child also has to
        persist an explicit interrupted state, otherwise the task stays
        ``running`` in SQLite and blocks its project forever.
        """
        child = asyncio.create_task(self._execute(task_id), name=f"coscience-task-{task_id}")
        self._exec_tasks.add(child)
        child.add_done_callback(self._exec_tasks.discard)
        child.add_done_callback(lambda task: self._handle_exec_done(task_id, task))
        return child

    def _handle_exec_done(self, task_id: str, child: asyncio.Task) -> None:
        if child.cancelled():
            self._interrupt(task_id)
        self._release_execution(task_id)

    def _release_execution(self, task_id: str) -> None:
        self._running.discard(task_id)
        cancellations.remove(task_id)

    async def _execute(self, task_id: str) -> None:
        trace_token = None
        try:
            try:
                with self.db.session() as session:
                    task = session.get(Task, task_id)
                    if task is None:
                        return
                    project_id = task.project_id
                    scope = dict(task.scope_json or {})
                    deadline_at = task.deadline_at
                    document_ids = scope.get("document_ids", [])
                    faults = scope.get("faults") or {}
                    trace_id = scope.get(_TRACE_SCOPE_KEY)
                    # the template driving card/matrix generation is resolved once
                    # per task; an unknown or cross-project template fails cleanly.
                    template = resolve_template(session, project_id, scope.get("template_id") or None)
                    template_id = template.id
            except asyncio.CancelledError:
                self._interrupt(task_id)
                raise
            except CoScienceError as exc:
                # Setup failures happen before the execution guard below. They
                # still belong to this task: finalize or the row stays running
                # and its project is never claimable again.
                self._finalize(task_id, error=exc)
                return
            except Exception as exc:  # noqa: BLE001 - setup must never leak a running row
                log("task.execute_setup_error", level="error", task_id=task_id, error=str(exc)[:200])
                self._finalize(task_id, error=CoScienceError("INTERNAL_ERROR", detail={"reason": str(exc)[:120]}))
                return

            if isinstance(trace_id, str) and trace_id:
                # The request that enqueued the task is gone; carry its trace
                # through every step, model call and SSE event of this run.
                trace_token = TRACE_ID.set(trace_id)

            try:
                steps = self._steps(task_id)
                active_ids = set(self._active_document_ids(project_id, document_ids))
                for step in steps:
                    if step["stage"] in ("parse", "card") and step["document_id"] not in active_ids:
                        # Deleted between enqueue and execution: no hidden parse
                        # or model call, and the step stays visibly cancelled.
                        self._skip_deleted_step(step["id"])
                parse_steps = [
                    s for s in steps if s["stage"] == "parse" and s["document_id"] in active_ids
                ]
                card_steps = [s for s in steps if s["stage"] == "card" and s["document_id"] in active_ids]
                cancel_event = cancellations.create(task_id)

                await self._run_children(
                    [self._run_parse(task_id, step, deadline_at, faults, cancel_event) for step in parse_steps]
                )
                await self._run_children(
                    [
                        self._run_card(task_id, step, deadline_at, faults, cancel_event, template_id)
                        for step in card_steps
                    ]
                )
                await self._run_matrix(task_id, project_id, document_ids, deadline_at, faults, cancel_event, template_id)
                await self._run_verify(task_id, project_id, document_ids, template_id)
            except asyncio.CancelledError:
                # stop() cancels in-flight executions. A cancelled task must be
                # persisted as interrupted instead of staying "running" until
                # the next restart recovery.
                self._interrupt(task_id)
                raise
            except CoScienceError as exc:
                self._finalize(task_id, error=exc)
                return
            except Exception as exc:  # noqa: BLE001
                log("task.execute_error", level="error", task_id=task_id, error=str(exc)[:200])
                self._finalize(task_id, error=CoScienceError("INTERNAL_ERROR", detail={"reason": str(exc)[:120]}))
                return
            self._finalize(task_id)
        finally:
            self._release_execution(task_id)
            if trace_token is not None:
                TRACE_ID.reset(trace_token)

    async def _run_children(self, coros: list[Any]) -> None:
        """Run sibling coroutines to completion, even when one of them crashes.

        A plain ``gather`` propagates the first unexpected exception while the
        remaining coroutines keep writing steps/progress/events. Cancel and await
        them first so ``_finalize`` is the last writer.
        """
        children = [asyncio.create_task(coro) for coro in coros]
        if not children:
            return
        try:
            await asyncio.gather(*children)
        except BaseException:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            raise

    def _steps(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.session() as session:
            rows = session.execute(select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.stage)).scalars().all()
            return [
                {
                    "id": r.id,
                    "stage": r.stage,
                    "document_id": r.document_id,
                    "state": r.state,
                    "validity_key": r.validity_key,
                    "attempt": r.attempt,
                }
                for r in rows
            ]

    def _set_step(
        self,
        step_id: str,
        *,
        detail_updates: dict[str, Any] | None = None,
        failure_detail: dict[str, Any] | None = None,
        **fields: Any,
    ) -> bool:
        with self.db.session() as session:
            step = session.get(TaskStep, step_id)
            if step is None:
                return False
            task = session.get(Task, step.task_id)
            if task is None or task.state in TERMINAL_TASK_STATES:
                # Once a task reached a terminal state no late coroutine may
                # resurrect a step (or any of its metadata).
                return False
            if task.state == "cancelled" and fields.get("state") == "running":
                # A late coroutine must not resurrect a running step after cancel.
                return False
            if detail_updates or failure_detail is not None:
                # Read-merge-write: the per-group AI checkpoints and any other
                # producer's keys must survive a terminal step update. A new
                # failure replaces the previous failure's diagnostics instead
                # of leaving a stale reason or violation list behind.
                detail = copy.deepcopy(step.detail_json or {})
                if failure_detail is not None:
                    for key in _FAILURE_DIAGNOSTIC_KEYS:
                        detail.pop(key, None)
                    detail.update(failure_detail)
                if detail_updates:
                    detail.update(detail_updates)
                step.detail_json = detail
            for key, value in fields.items():
                setattr(step, key, value)
            return True

    def _failed_group_key(self, step_id: str, ai_stage: str) -> str | None:
        """The single failed AI group recorded on this step, when unambiguous.

        A group-level schema rejection records its own ``state=failed`` entry
        before the exception reaches the runner. Final card validation marks
        every group failed, so more than one entry is not a usable group name.
        """
        with self.db.session() as session:
            step = session.get(TaskStep, step_id)
            if step is None:
                return None
            ai = (step.detail_json or {}).get("ai")
            stage_detail = ai.get(ai_stage) if isinstance(ai, dict) else None
            groups = stage_detail.get("groups") if isinstance(stage_detail, dict) else None
            if not isinstance(groups, dict):
                return None
            failed = [
                str(key)
                for key, record in groups.items()
                if isinstance(record, dict) and record.get("state") == "failed"
            ]
        return failed[0] if len(failed) == 1 else None

    def _bump(self, task_id: str) -> None:
        project_id: str | None = None
        payload: dict[str, Any] | None = None
        try:
            with self.db.session() as session:
                task = session.get(Task, task_id)
                if task is None or task.state in TERMINAL_TASK_STATES:
                    return
                succeeded = int(
                    session.execute(
                        select(func.count()).select_from(TaskStep).where(TaskStep.task_id == task_id, TaskStep.state == "succeeded")
                    ).scalar_one()
                )
                value = min(task.units_total, max(task.units_completed, succeeded))
                task.heartbeat_at = _utcnow()
                if value == task.units_completed:
                    return
                task.units_completed = value
                project_id = task.project_id
                payload = {
                    "task_id": task.id,
                    "units_completed": task.units_completed,
                    "units_total": task.units_total,
                }
        except Exception as exc:  # noqa: BLE001 - progress is bookkeeping
            log("task.progress_failed", level="warning", task_id=task_id, error=str(exc)[:200])
            return
        if project_id is not None and payload is not None:
            self._notify(project_id, "task.progress", payload)

    def _cancelled(self, task_id: str) -> bool:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            return task is None or task.state == "cancelled"

    def _task_active(self, task_id: str) -> bool:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            return task is not None and task.state not in TERMINAL_TASK_STATES

    def _deadline_passed(self, deadline_at: dt.datetime | None) -> bool:
        if deadline_at is None:
            return False
        if deadline_at.tzinfo is None:
            deadline_at = deadline_at.replace(tzinfo=dt.UTC)
        return _utcnow() >= deadline_at

    def _task_deadline(self, task_id: str, fallback: dt.datetime | None) -> dt.datetime | None:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            return task.deadline_at if task is not None else fallback

    def _force_card(self, task_id: str) -> bool:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None:
                return False
            return task.kind == "reprocess" and (task.scope_json or {}).get("stage") == "card"

    def _force_reparse(self, task_id: str) -> bool:
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None:
                return False
            return task.kind == "reprocess" and (task.scope_json or {}).get("stage") == "parse"

    def _parse_reusable(self, task_id: str, document_id: str) -> str | None:
        if self._force_reparse(task_id):
            return None
        with self.db.session() as session:
            document = session.get(Document, document_id)
            if document is None or document.status not in ("parsed", "parsed_degraded", "analyzed"):
                return None
            latest = session.execute(
                select(ParseRun)
                .where(ParseRun.document_id == document_id, ParseRun.status == "succeeded")
                .order_by(ParseRun.started_at.desc(), ParseRun.id.desc())
            ).scalars().first()
            if latest is None or latest.parser_version != PARSER_VERSION:
                return None
            return _parse_validity_key(document.file_sha256, PARSER_VERSION)

    def _legacy_parse_key(self, step_key: str, reusable_key: str) -> bool:
        """True when ``step_key`` is a ``<file hash>:<quality>`` legacy checkpoint.

        The suffix is deliberately not enumerated: historical runs recorded
        ``low`` and ``no_text_layer`` as well as the better-known labels. The
        caller only reaches this check after a current successful ParseRun
        proves the file hash and parser version, so the suffix itself is not an
        authority. A real parser change makes ``reusable_key`` unavailable and
        therefore still reparses.
        """
        if not step_key or not reusable_key:
            return False
        current_hash, current_separator, current_version = reusable_key.rpartition(":")
        legacy_hash, legacy_separator, suffix = step_key.rpartition(":")
        return bool(
            current_separator
            and legacy_separator
            and legacy_hash == current_hash
            and suffix
            and suffix != current_version
        )

    def _card_reusable(self, document_id: str, template_id: str | None = None) -> tuple[bool, str]:
        with self.db.session() as session:
            document = session.get(Document, document_id)
            if document is None:
                return False, ""
            try:
                template = resolve_template(session, document.project_id, template_id)
            except CoScienceError:
                return False, ""
            template_digest = content_hash(template_fields(template))
            profile_hash = current_profile_hash(session, document.project_id)
            card = session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            ).scalars().first()
            if card is None:
                return False, ""
            # Compare against the CURRENT stage fingerprint, configured request
            # model and live profile. Using the card's own stored prompt/model
            # made validity a self-consistent tautology, so stale cards were
            # reused forever after the schema or provider changed.
            expected = card_validity_key(
                file_hash=document.file_sha256,
                parser_version=PARSER_VERSION,
                model_id=request_model_id(self.settings),
                profile_hash=profile_hash,
                template_hash=template_digest,
            )
            return card.validity_key == expected, expected

    def _current_card_id(self, document_id: str) -> str | None:
        with self.db.session() as session:
            card = session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            ).scalars().first()
            return card.id if card is not None else None

    def _current_parse_artifact_id(self, document_id: str) -> str | None:
        with self.db.session() as session:
            artifact = session.execute(
                select(Artifact)
                .where(Artifact.kind == "parse", Artifact.key == document_id, Artifact.is_current.is_(True))
                .order_by(Artifact.created_at.desc())
            ).scalars().first()
            return artifact.id if artifact is not None else None

    def _mark_parse_failed(self, document_id: str, error: CoScienceError) -> None:
        """Synchronize Document.status/quality through the persistence helper."""
        try:
            with self.db.session() as session:
                documents_persist.mark_parse_failed(session, document_id, error_code=error.code)
        except Exception as exc:  # noqa: BLE001 - the step failure is still reported
            log("task.parse_failed_sync", level="warning", document_id=document_id, error=str(exc)[:200])

    def _document_active(self, document_id: str | None) -> bool:
        """True only when the document still exists and was not soft-deleted."""
        if not document_id:
            return False
        with self.db.session() as session:
            document = session.get(Document, document_id)
            return document is not None and document.deleted_at is None and document.status != "deleted"

    def _skip_deleted_step(self, step_id: str) -> None:
        self._set_step(
            step_id,
            state="cancelled",
            finished_at=_utcnow(),
            error_code="DOCUMENT_DELETED",
            error_message="论文已删除，跳过该阶段。",
        )

    def _active_document_ids(self, project_id: str, document_ids: list[str]) -> list[str]:
        """Requested documents that still exist and were not explicitly deleted."""
        if not document_ids:
            return []
        with self.db.session() as session:
            active = set(
                session.execute(
                    select(Document.id).where(
                        Document.project_id == project_id,
                        Document.id.in_(document_ids),
                        Document.deleted_at.is_(None),
                        Document.status != "deleted",
                    )
                ).scalars()
            )
        return [document_id for document_id in document_ids if document_id in active]

    def _matrix_reusable(self, project_id: str, document_ids: list[str], template_id: str | None = None) -> tuple[bool, str]:
        document_ids = self._active_document_ids(project_id, document_ids)
        if len(document_ids) < 2:
            return False, ""
        with self.db.session() as session:
            matrix = session.execute(
                select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
            ).scalars().first()
            if matrix is None or matrix.status != "complete":
                # A partial matrix is not a product: it never short-circuits a
                # resume, even when its stored validity key happens to match.
                return False, ""
            try:
                template = resolve_template(session, project_id, template_id)
            except CoScienceError:
                return False, ""
            template_digest = content_hash(template_fields(template))
            profile_hash = current_profile_hash(session, project_id)
            versions: dict[str, int] = {}
            for document_id in document_ids:
                card = session.execute(
                    select(PaperCard)
                    .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                    .order_by(PaperCard.artifact_version.desc())
                ).scalars().first()
                if card is None:
                    return False, ""
                versions[document_id] = card.artifact_version
            expected = matrix_validity_key(
                parser_version=PARSER_VERSION,
                model_id=request_model_id(self.settings),
                profile_hash=profile_hash,
                template_hash=template_digest,
                document_ids=document_ids,
                card_versions=versions,
            )
            return matrix.validity_key == expected, expected

    async def _run_parse(
        self,
        task_id: str,
        step: dict[str, Any],
        deadline_at: dt.datetime | None,
        faults: dict[str, str],
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        if self._cancelled(task_id):
            return
        if not self._document_active(step["document_id"]):
            self._skip_deleted_step(step["id"])
            return
        reusable_parse = self._parse_reusable(task_id, step["document_id"])
        stale_success = False
        if step["state"] == "succeeded":
            if reusable_parse and step.get("validity_key") == reusable_parse:
                if not step.get("artifact_id"):
                    artifact_id = self._current_parse_artifact_id(step["document_id"])
                    if artifact_id:
                        self._set_step(step["id"], artifact_id=artifact_id)
                return
            if reusable_parse and self._legacy_parse_key(step.get("validity_key") or "", reusable_parse):
                # Same file and same parser, only the checkpoint key format is
                # old. Upgrade the key in place; reparsing would rebuild pages
                # and invalidate otherwise reusable cards.
                self._set_step(
                    step["id"],
                    validity_key=reusable_parse,
                    artifact_id=self._current_parse_artifact_id(step["document_id"]),
                )
                return
            # A recorded success is not proof: the file hash or parser version
            # may have changed since the checkpoint was written.
            if not self._set_step(
                step["id"],
                state="pending",
                validity_key="",
                finished_at=None,
                error_code=None,
                error_message=None,
                detail_json={},
            ):
                return
            step = {**step, "state": "pending", "validity_key": ""}
            stale_success = True
        if reusable_parse and not stale_success:
            self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=reusable_parse,
                artifact_id=self._current_parse_artifact_id(step["document_id"]),
                detail_json={"reused": True, "reason": "same file hash and parser version"},
            )
            self._bump(task_id)
            return
        if self._deadline_passed(deadline_at):
            self._set_step(step["id"], state="failed", error_code="DEADLINE_EXCEEDED", error_message="超出本轮时间预算。")
            return
        attempt = int(step.get("attempt") or 0) + 1
        if not self._set_step(
            step["id"],
            state="running",
            started_at=_utcnow(),
            finished_at=None,
            attempt=attempt,
            error_code=None,
            error_message=None,
        ):
            return
        try:
            async with self._parse_semaphore:
                if (cancel_event is not None and cancel_event.is_set()) or self._cancelled(task_id):
                    self._set_step(step["id"], state="cancelled", finished_at=_utcnow())
                    return
                if self._deadline_passed(self._task_deadline(task_id, deadline_at)):
                    self._set_step(
                        step["id"],
                        state="failed",
                        finished_at=_utcnow(),
                        error_code="DEADLINE_EXCEEDED",
                        error_message="超出本轮时间预算。",
                    )
                    return
                if not self._document_active(step["document_id"]):
                    # Deleted while queued for a parse slot: no reading, no write.
                    self._skip_deleted_step(step["id"])
                    return
                with self.db.session() as session:
                    document = session.get(Document, step["document_id"])
                    if document is None or document.deleted_at is not None or document.status == "deleted":
                        path = None
                        file_hash = ""
                    else:
                        path = document_path(session, self.settings, step["document_id"])
                        file_hash = document.file_sha256
                if path is None:
                    self._skip_deleted_step(step["id"])
                    return
                try:
                    parsed = await parse_in_pool(path)
                except PermissionError as exc:
                    raise CoScienceError("PDF_ENCRYPTED", scope={"document_id": step["document_id"]}) from exc
                except ValueError as exc:
                    raise CoScienceError("PDF_CORRUPTED", detail={"reason": str(exc)[:120]}, scope={"document_id": step["document_id"]}) from exc
                if (cancel_event is not None and cancel_event.is_set()) or self._cancelled(task_id):
                    self._set_step(step["id"], state="cancelled", finished_at=_utcnow())
                    return
                deleted = False
                with self.db.session() as session:
                    # The document may be deleted while the worker runs; a
                    # deleted paper must never receive a parse run or pages.
                    document = session.get(Document, step["document_id"])
                    if document is None or document.deleted_at is not None or document.status == "deleted":
                        deleted = True
                    else:
                        result = documents_service.persist_parse(session, self.settings, step["document_id"], parsed, run_id=task_id)
                        validity = _parse_validity_key(file_hash, PARSER_VERSION)
                if deleted:
                    self._skip_deleted_step(step["id"])
                    return
            if (cancel_event is not None and cancel_event.is_set()) or self._cancelled(task_id):
                self._set_step(step["id"], state="cancelled", finished_at=_utcnow())
                return
            if not self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=validity,
                artifact_id=result.get("artifact_id"),
                detail_json=result,
            ):
                return
            with self.db.session() as session:
                task = session.get(Task, task_id)
                project_id = task.project_id if task is not None else None
            if project_id is not None:
                self._notify(project_id, "document.parsed", {"document_id": step["document_id"], **result})
            self._bump(task_id)
        except CoScienceError as exc:
            diagnostics = _failure_detail(exc, stage="parse", attempts=attempt)
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                error_code=exc.code,
                error_message=exc.message,
                failure_detail=diagnostics,
            )
            if exc.code in ("PDF_ENCRYPTED", "PDF_CORRUPTED"):
                self._mark_parse_failed(step["document_id"], exc)
            log(
                "task.parse_failed",
                level="warning",
                task_id=task_id,
                document_id=step["document_id"],
                error_code=exc.code,
                detail=diagnostics,
            )
        except Exception as exc:  # noqa: BLE001 - never leave a step silently running
            import traceback

            error = CoScienceError("INTERNAL_ERROR", detail={"reason": "runtime_error"})
            diagnostics = _failure_detail(error, stage="parse", attempts=attempt)
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                error_code=error.code,
                error_message=_redact_failure_text(exc)[:200],
                failure_detail=diagnostics,
            )
            log(
                "task.parse_crashed",
                level="error",
                task_id=task_id,
                document_id=step["document_id"],
                error=traceback.format_exc()[-1500:],
                detail=diagnostics,
            )

    async def _run_card(
        self,
        task_id: str,
        step: dict[str, Any],
        deadline_at: dt.datetime | None,
        faults: dict[str, str],
        cancel_event: asyncio.Event | None = None,
        template_id: str | None = None,
    ) -> None:
        document_id = step["document_id"]
        if self._cancelled(task_id):
            return
        if not self._document_active(document_id):
            self._skip_deleted_step(step["id"])
            return
        # Reuse is decided by the CURRENT stage fingerprint, request model and
        # profile -- never by the previous checkpoint's self-consistent key. A
        # succeeded step may only short-circuit once that fresh check passes.
        reusable_card, expected_key = (False, "") if self._force_card(task_id) else self._card_reusable(document_id, template_id)
        if step["state"] == "succeeded" and reusable_card:
            fields: dict[str, Any] = {}
            if step.get("validity_key") != expected_key:
                fields["validity_key"] = expected_key
            if not step.get("artifact_id"):
                card_id = self._current_card_id(document_id)
                if card_id:
                    fields["artifact_id"] = card_id
            if fields:
                self._set_step(step["id"], **fields)
            return
        if self._deadline_passed(deadline_at):
            self._set_step(step["id"], state="failed", error_code="DEADLINE_EXCEEDED", error_message="超出本轮时间预算。")
            return
        if reusable_card:
            self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=expected_key,
                artifact_id=self._current_card_id(document_id),
                detail_updates={"reused": True, "reason": "card validity key unchanged"},
            )
            self._bump(task_id)
            return
        with self.db.session() as session:
            document = session.get(Document, document_id)
            if document is None or document.status in ("failed", "imported"):
                self._set_step(step["id"], state="failed", error_code="PDF_CORRUPTED", error_message="该论文解析未成功，跳过精读。")
                return
            # validity_key (including the current research profile) is computed inside generate_paper_card
            project_id = document.project_id
        fault = faults.get(document_id) or faults.get(f"card:{document_id}")
        attempt = int(step.get("attempt") or 0) + 1
        if not self._set_step(
            step["id"],
            state="running",
            started_at=_utcnow(),
            finished_at=None,
            attempt=attempt,
            error_code=None,
            error_message=None,
        ):
            return
        try:
            result = await generate_paper_card(
                self.db,
                self.gateway,
                project_id=project_id,
                document_id=document_id,
                run_id=task_id,
                task_step_id=step["id"],
                fault=fault,
                deadline_at=deadline_at,
                cancel_event=cancel_event,
                template_id=template_id,
            )
            if (cancel_event is not None and cancel_event.is_set()) or self._cancelled(task_id):
                self._set_step(step["id"], state="cancelled", finished_at=_utcnow())
                return
            with self.db.session() as session:
                card = session.execute(
                    select(PaperCard)
                    .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                    .order_by(PaperCard.artifact_version.desc())
                ).scalars().first()
                validity = card.validity_key if card else ""
                card_id = card.id if card else None
            if not self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=validity,
                artifact_id=card_id,
                detail_updates={
                    "artifact_version": result.get("artifact_version"),
                    "model_call_id": result.get("model_call_id"),
                },
            ):
                return
            self._notify(
                project_id,
                "document.analyzed",
                {"document_id": document_id, "artifact_version": result.get("artifact_version")},
            )
            self._bump(task_id)
        except CoScienceError as exc:
            state = "cancelled" if exc.code == "CANCELLED" else "failed"
            diagnostics = (
                _failure_detail(
                    exc,
                    stage="card",
                    attempts=attempt,
                    group_key=self._failed_group_key(step["id"], "paper_card"),
                )
                if state == "failed"
                else {}
            )
            self._set_step(
                step["id"],
                state=state,
                finished_at=_utcnow(),
                error_code=exc.code,
                error_message=exc.message,
                failure_detail=diagnostics,
            )
            log(
                "task.card_failed",
                level="warning",
                task_id=task_id,
                document_id=document_id,
                error_code=exc.code,
                detail=diagnostics,
            )

    async def _run_matrix(
        self,
        task_id: str,
        project_id: str,
        document_ids: list[str],
        deadline_at: dt.datetime | None,
        faults: dict[str, str],
        cancel_event: asyncio.Event | None = None,
        template_id: str | None = None,
    ) -> None:
        if self._cancelled(task_id):
            return
        step = self._step(task_id, "matrix")
        if step is None:
            return
        document_ids = self._active_document_ids(project_id, document_ids)
        if len(document_ids) < 2:
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                error_code="VALIDATION_FAILED",
                error_message="观点矩阵至少需要两篇未删除论文。",
            )
            return
        reusable_matrix, expected_key = self._matrix_reusable(project_id, document_ids, template_id)
        if step["state"] == "succeeded" and reusable_matrix and step.get("validity_key") == expected_key:
            return
        if reusable_matrix:
            self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=expected_key,
                detail_updates={"reused": True, "reason": "matrix covers current cards"},
            )
            self._bump(task_id)
            return
        if step["state"] == "succeeded":
            self._set_step(step["id"], state="pending", error_code=None, error_message=None)
        if self._deadline_passed(deadline_at):
            self._set_step(step["id"], state="failed", error_code="DEADLINE_EXCEEDED", error_message="超出本轮时间预算。")
            return
        attempt = int(step.get("attempt") or 0) + 1
        if not self._set_step(
            step["id"],
            state="running",
            started_at=_utcnow(),
            finished_at=None,
            attempt=attempt,
            error_code=None,
            error_message=None,
        ):
            return
        try:
            result = await generate_matrix(
                self.db,
                self.gateway,
                project_id=project_id,
                document_ids=document_ids,
                run_id=task_id,
                task_step_id=step["id"],
                fault=faults.get("matrix"),
                deadline_at=deadline_at,
                cancel_event=cancel_event,
                template_id=template_id,
            )
            if (cancel_event is not None and cancel_event.is_set()) or self._cancelled(task_id):
                self._set_step(step["id"], state="cancelled", finished_at=_utcnow())
                return
            with self.db.session() as session:
                matrix = session.get(Matrix, result["matrix_id"])
                validity = matrix.validity_key if matrix else ""
            if result["status"] != "complete":
                # Grouped generation only returns after full document×dimension
                # coverage; an incomplete product is a contract failure with
                # the concrete reason, never a generic incomplete-matrix failure code.
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    message="矩阵未覆盖全部论文与维度，未发布当前矩阵。",
                    detail={"reason": "matrix_coverage", "status": result["status"]},
                    scope={"stage": "matrix"},
                )
            if not self._set_step(
                step["id"],
                state="succeeded",
                finished_at=_utcnow(),
                validity_key=validity,
                artifact_id=result["matrix_id"],
                error_code=None,
                error_message=None,
                detail_updates={
                    "status": result["status"],
                    "difference_groups": result["difference_groups"],
                    "genuine_difference_groups": result.get("genuine_difference_groups", result["difference_groups"]),
                },
            ):
                return
            self._notify(
                project_id,
                "matrix.generated",
                {"matrix_id": result["matrix_id"], "status": result["status"]},
            )
            self._bump(task_id)
        except CoScienceError as exc:
            state = "cancelled" if exc.code == "CANCELLED" else "failed"
            diagnostics = (
                _failure_detail(
                    exc,
                    stage="matrix",
                    attempts=attempt,
                    group_key=self._failed_group_key(step["id"], "matrix"),
                )
                if state == "failed"
                else {}
            )
            self._set_step(
                step["id"],
                state=state,
                finished_at=_utcnow(),
                error_code=exc.code,
                error_message=exc.message,
                failure_detail=diagnostics,
            )
            log(
                "task.matrix_failed",
                level="warning",
                task_id=task_id,
                error_code=exc.code,
                detail=diagnostics,
            )

    async def _run_verify(self, task_id: str, project_id: str, document_ids: list[str], template_id: str | None = None) -> None:
        step = self._step(task_id, "verify")
        if step is None or not self._task_active(task_id):
            return
        document_ids = self._active_document_ids(project_id, document_ids)
        if not document_ids:
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                error_code="VALIDATION_FAILED",
                error_message="没有可校验的未删除论文。",
            )
            return
        if step["state"] == "succeeded":
            matched = False
            with self.db.session() as session:
                matrix = session.execute(
                    select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
                ).scalars().first()
                # The shortcut belongs to THIS task: match its own key and the
                # artifact recorded on the step, not whichever verification is
                # newest in the project.
                artifact = session.execute(
                    select(Artifact).where(
                        Artifact.project_id == project_id,
                        Artifact.kind == "verify",
                        Artifact.key == task_id,
                        Artifact.id == (step.get("artifact_id") or ""),
                        Artifact.is_current.is_(True),
                    )
                ).scalars().first()
                matched = _verification_artifact_matches(
                    task_id=task_id,
                    artifact_id=artifact.id if artifact is not None else None,
                    artifact_key=artifact.key if artifact is not None else "",
                    step_artifact_id=step.get("artifact_id"),
                    metadata=dict(artifact.metadata_json or {}) if artifact is not None else {},
                    current_matrix_id=matrix.id if matrix is not None else None,
                )
                if matched and artifact is not None:
                    # Legacy databases may contain several current rows with
                    # this task key; keep only the one the step points to.
                    session.execute(
                        update(Artifact)
                        .where(
                            Artifact.project_id == project_id,
                            Artifact.kind == "verify",
                            Artifact.key == task_id,
                            Artifact.id != artifact.id,
                            Artifact.is_current.is_(True),
                        )
                        .values(is_current=False)
                        .execution_options(synchronize_session=False)
                    )
            if matched:
                return
            self._set_step(
                step["id"],
                state="pending",
                finished_at=None,
                artifact_id=None,
                error_code=None,
                error_message=None,
                detail_json={},
            )
            step = {**step, "state": "pending", "artifact_id": None}
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None or task.state in TERMINAL_TASK_STATES:
                return
            deadline_at = task.deadline_at
            acceptance = dict((task.scope_json or {}).get("acceptance") or {})
        required_genuine = int(acceptance.get("require_genuine_differences") or 0)
        if self._deadline_passed(deadline_at):
            self._set_step(step["id"], state="failed", error_code="DEADLINE_EXCEEDED", error_message="超出本轮时间预算，未执行校验。", finished_at=_utcnow())
            return
        attempt = int(step.get("attempt") or 0) + 1
        if not self._set_step(
            step["id"],
            state="running",
            started_at=_utcnow(),
            finished_at=None,
            attempt=attempt,
            error_code=None,
            error_message=None,
        ):
            return

        try:
            with self.db.session() as session:
                task = session.get(Task, task_id)
                if task is None or task.state in TERMINAL_TASK_STATES:
                    return
                detail = build_verification(
                    session,
                    project_id=project_id,
                    document_ids=document_ids,
                    template_id=template_id,
                    required_genuine=required_genuine,
                )
                if not self._task_active(task_id):
                    return
                # Exactly one current verification per task: demote earlier
                # artifacts with this task key before inserting the new one.
                session.execute(
                    update(Artifact)
                    .where(
                        Artifact.project_id == project_id,
                        Artifact.kind == "verify",
                        Artifact.key == task_id,
                        Artifact.is_current.is_(True),
                    )
                    .values(is_current=False)
                    .execution_options(synchronize_session=False)
                )
                artifact = Artifact(
                    id=new_id("art"),
                    project_id=project_id,
                    kind="verify",
                    key=task_id,
                    content_hash=hashlib.sha256(json.dumps(detail, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                    validated_at=_utcnow(),
                    is_current=True,
                    metadata_json=detail,
                )
                session.add(artifact)
                session.flush()
                artifact_id = artifact.id
        except CoScienceError as exc:
            diagnostics = _failure_detail(exc, stage="verify", attempts=attempt)
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                error_code=exc.code,
                error_message=exc.message,
                failure_detail=diagnostics,
            )
            log(
                "task.verify_failed",
                level="warning",
                task_id=task_id,
                error_code=exc.code,
                detail=diagnostics,
            )
            return

        if detail["verified"]:
            if self._set_step(step["id"], state="succeeded", finished_at=_utcnow(), artifact_id=artifact_id, detail_json=detail):
                self._bump(task_id)
        else:
            code = "DIFFERENCE_ACCEPTANCE_UNMET" if detail["structure_ok"] and not detail["acceptance_requirement_met"] else "VERIFICATION_FAILED"
            message = (
                f"示例包差异验收未满足：要求 {required_genuine} 组真实差异，实际 {detail['genuine_difference_groups']} 组；未伪造冲突。"
                if code == "DIFFERENCE_ACCEPTANCE_UNMET"
                else "摘要结构、矩阵覆盖或引用完整性未通过校验；结果不视为完整成功。"
            )
            diagnostics = _verification_failure_detail(detail, attempts=attempt)
            self._set_step(
                step["id"],
                state="failed",
                finished_at=_utcnow(),
                artifact_id=artifact_id,
                error_code=code,
                error_message=message,
                failure_detail=diagnostics,
            )
            log(
                "task.verify_failed",
                level="warning",
                task_id=task_id,
                error_code=code,
                detail=diagnostics,
            )

    def _step(self, task_id: str, stage: str) -> dict[str, Any] | None:
        with self.db.session() as session:
            row = session.execute(
                select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.stage == stage)
            ).scalars().first()
            if row is None:
                return None
            return {
                "id": row.id,
                "stage": row.stage,
                "document_id": row.document_id,
                "state": row.state,
                "validity_key": row.validity_key,
                "attempt": row.attempt,
                "artifact_id": row.artifact_id,
            }

    def _interrupt(self, task_id: str) -> None:
        """Persist an explicit interrupted state for a cancelled execution.

        Only a claimed (``running``) task is changed: an execution cancelled
        before it ever started leaves its task pending and claimable, and a
        task already terminal or user-cancelled keeps its recorded outcome.
        """
        try:
            with self.db.session() as session:
                task = session.get(Task, task_id)
                if task is None or task.state != "running":
                    return
                now = _utcnow()
                steps = session.execute(select(TaskStep).where(TaskStep.task_id == task_id)).scalars().all()
                for step in steps:
                    if step.state in ("pending", "running"):
                        step.state = "interrupted"
                        step.error_code = "TASK_INTERRUPTED"
                        step.error_message = "任务已被中断，可从检查点恢复。"
                        step.finished_at = now
                task.state = "interrupted"
                task.error_code = "TASK_INTERRUPTED"
                task.error_message = "任务已被中断，可从检查点恢复。"
                task.finished_at = now
            log("task.interrupted", task_id=task_id)
        except Exception as exc:  # noqa: BLE001 - cancellation still has to propagate
            log("task.interrupt_failed", level="error", task_id=task_id, error=str(exc)[:200])

    def _finalize(self, task_id: str, error: CoScienceError | None = None) -> None:
        try:
            self._finalize_state(task_id, error)
        except Exception as exc:  # noqa: BLE001 - finalization is the last writer
            log("task.finalize_failed", level="error", task_id=task_id, error=str(exc)[:200])
            self._force_final_failure(task_id, error)

    def _finalize_state(self, task_id: str, error: CoScienceError | None = None) -> None:
        """Commit the terminal task/step state and only then notify observers."""
        project_id: str | None = None
        payload: dict[str, Any] | None = None
        final_state: str | None = None
        failed_count = 0
        succeeded_count = 0
        with self.db.session() as session:
            task = session.get(Task, task_id)
            if task is None:
                return
            if task.state in TERMINAL_TASK_STATES and task.state != "cancelled":
                return
            steps = session.execute(select(TaskStep).where(TaskStep.task_id == task_id)).scalars().all()
            if task.state == "cancelled":
                # Cancellation normally closes steps itself; a late or direct
                # terminal write must not leave queued/running steps behind.
                for step in steps:
                    if step.state in ("pending", "running"):
                        step.state = "cancelled"
                        step.finished_at = _utcnow()
                return
            for step in steps:
                if step.state not in ("pending", "running"):
                    continue
                # A terminal task must never leave a step that looks queued or
                # in flight: callers would wait for work nobody will run.
                previous = step.state
                step.state = "failed"
                if error is not None:
                    step.error_code = error.code
                    step.error_message = error.message
                else:
                    step.error_code = "STEP_NOT_EXECUTED" if previous == "pending" else "INTERNAL_ERROR"
                    step.error_message = "任务已终止，该阶段未执行。" if previous == "pending" else "任务异常终止。"
                step.finished_at = _utcnow()
            failed = [s for s in steps if s.state == "failed"]
            succeeded = [s for s in steps if s.state == "succeeded"]
            deadline_hit = any(s.error_code == "DEADLINE_EXCEEDED" for s in failed)
            no_product = not any(s.state == "succeeded" and s.stage in {"card", "matrix"} for s in steps)
            if error is not None:
                task.state = "failed"
                task.error_code = error.code
                task.error_message = error.message
            elif any(step.error_code == "VERIFICATION_FAILED" for step in failed):
                task.state = "partial"
                task.error_code = "VERIFICATION_FAILED"
                task.error_message = "校验未通过（摘要/矩阵/真实差异），部分结果不计为完整成功。"
            elif deadline_hit and no_product:
                task.state = "failed"
                task.error_code = "DEADLINE_EXCEEDED"
                task.error_message = "本轮时间预算已耗尽，未能产出任何论文卡片或矩阵。"
            elif not failed and len(succeeded) == len(steps):
                task.state = "complete"
            elif failed and len(failed) == len(steps):
                task.state = "failed"
                task.error_code = failed[0].error_code or "INTERNAL_ERROR"
                task.error_message = failed[0].error_message or "全部阶段失败。"
            else:
                task.state = "partial"
                task.error_code = failed[0].error_code if failed else "PARTIAL"
                task.error_message = "部分论文或阶段未完成；部分结果不计为完整成功。"
            task.finished_at = _utcnow()
            project_id = task.project_id
            final_state = task.state
            failed_count = len(failed)
            succeeded_count = len(succeeded)
            payload = {
                "task_id": task.id,
                "state": task.state,
                "failed_steps": [{"stage": s.stage, "document_id": s.document_id, "code": s.error_code} for s in failed],
            }
        if project_id is not None and payload is not None:
            self._notify(project_id, "task.finished", payload)
        log("task.finished", task_id=task_id, state=final_state, failed=failed_count, succeeded=succeeded_count)

    def _force_final_failure(self, task_id: str, error: CoScienceError | None) -> None:
        """Guarantee a terminal failed state when normal finalization crashes."""
        project_id: str | None = None
        try:
            with self.db.session() as session:
                task = session.get(Task, task_id)
                if task is None or task.state in TERMINAL_TASK_STATES:
                    return
                now = _utcnow()
                code = error.code if error is not None else "INTERNAL_ERROR"
                message = error.message if error is not None else "任务状态落库失败，已标记为失败。"
                task.state = "failed"
                task.error_code = code
                task.error_message = message
                task.finished_at = now
                session.execute(
                    update(TaskStep)
                    .where(TaskStep.task_id == task_id, TaskStep.state.in_(["pending", "running"]))
                    .values(state="failed", error_code=code, error_message=message, finished_at=now)
                    .execution_options(synchronize_session=False)
                )
                project_id = task.project_id
            self._notify(project_id, "task.finished", {"task_id": task_id, "state": "failed", "failed_steps": []})
            log("task.finished", task_id=task_id, state="failed", fallback=True)
        except Exception as exc:  # noqa: BLE001 - nothing else can be written
            log("task.finalize_fallback_failed", level="error", task_id=task_id, error=str(exc)[:200])


def task_detail(session: Session, task_id: str) -> dict[str, Any]:
    task = session.get(Task, task_id)
    if task is None:
        raise CoScienceError("NOT_FOUND", scope={"task_id": task_id})
    steps = session.execute(
        select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.stage, TaskStep.document_id)
    ).scalars().all()
    documents = {
        d.id: d.paper_no
        for d in session.execute(select(Document).where(Document.project_id == task.project_id)).scalars().all()
    }
    return {
        "id": task.id,
        "project_id": task.project_id,
        "kind": task.kind,
        "state": task.state,
        "provider_mode": task.provider_mode,
        "units_total": task.units_total,
        "units_completed": task.units_completed,
        "error_code": task.error_code,
        "error_message": task.error_message,
        "deadline_at": isoformat_utc(task.deadline_at),
        "created_at": isoformat_utc(task.created_at),
        "finished_at": isoformat_utc(task.finished_at),
        "steps": [
            {
                "id": s.id,
                "stage": s.stage,
                "stage_label": STAGE_LABELS.get(s.stage, s.stage),
                "document_id": s.document_id,
                "paper_no": documents.get(s.document_id or "", None),
                "state": s.state,
                "attempt": s.attempt,
                "error_code": s.error_code,
                "error_message": s.error_message,
                "started_at": isoformat_utc(s.started_at),
                "finished_at": isoformat_utc(s.finished_at),
                "detail": s.detail_json,
            }
            for s in steps
        ],
    }
