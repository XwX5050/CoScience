"""FastAPI application factory: middleware, lifespan, error mapping, static-free API."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import os
import secrets
import tempfile
import traceback
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException

from .ai.client import (
    PROTOCOL_VERSION,
    AiRequest,
    AiResult,
    AiRuntimeError,
    AiUsage,
    FakeAiRuntimeClient,
    HttpAiRuntimeClient,
    fake_structured_result,
    fake_text_result,
    sqlite_safe_int,
    sqlite_safe_status,
)
from .ai.errors import map_runtime_error
from .api.mock_stub import router as mock_router
from .api.v1.router import api_router
from .config import Settings, get_settings
from .db import Database, ensure_fts
from .errors import CoScienceError, catalog_for_frontend
from .llm import mock_responses
from .llm.gateway import ModelGateway, runtime_snapshot
from .models import ModelCall
from .observability import TRACE_ID, configure, log
from .parsing import pool as parse_pool
from .parsing.pool import shutdown_pool
from .security import HandshakeMiddleware, write_handshake
from .services.evidence import FORBIDDEN_MODEL_FIELDS
from .services.projects import bootstrap as bootstrap_service
from .services.tasks import TaskRunner

# Status-only HTTPException (404/405/413/...) -> stable problem code. Anything
# unexpected from the framework still falls back to INTERNAL_ERROR.
_HTTP_STATUS_CODES = {
    400: "VALIDATION_FAILED",
    401: "SIDECAR_UNAUTHORIZED",
    403: "INVALID_ORIGIN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_FAILED",
    429: "RATE_LIMITED",
}


def _request_trace(request: Request) -> str | None:
    return getattr(request.state, "trace_id", None) or TRACE_ID.get()


def _missing_default(schema: dict[str, Any]) -> Any:
    """A type-appropriate empty value, only for a truly missing field.

    Enum values are never invented to make an invalid answer pass: a missing
    required enum is filled with its first member only when the builder omitted
    the field entirely, while a non-None invalid value is always left for L2 to
    reject.
    """
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "array":
        return []
    if kind == "object":
        return {}
    if kind == "string":
        return ""
    if kind == "boolean":
        return False
    if kind in {"number", "integer"}:
        return 0
    return None


def _conform(value: Any, schema: dict[str, Any] | None) -> Any:
    """Shape a Mock payload like the contract schema the runtime would follow.

    Mock builders still carry harmless legacy keys (``schema_version`` and
    aggregate fields); they are adapted away so the offline runtime matches a
    real model's tool arguments. Two things are never adapted: a model-authored
    citation field (``quote``/``page``/``url`` …) is kept so L2 rejects it, and
    a non-None invalid value (bad enum/alias/number) is kept for validation.
    """
    if not isinstance(schema, dict):
        return value
    if isinstance(schema.get("enum"), list):
        return value
    kind = schema.get("type")
    if kind == "object" or isinstance(schema.get("properties"), dict):
        if not isinstance(value, dict):
            # A non-None wrong shape is a model error, not something this
            # adapter may reshape into a valid object.
            return value
        source = value
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        result: dict[str, Any] = {}
        for key, prop in properties.items():
            if key in source and source[key] is not None:
                result[key] = _conform(source[key], prop)
            elif key in required:
                result[key] = _missing_default(prop)
        for key, item in source.items():
            if key not in properties and key in FORBIDDEN_MODEL_FIELDS:
                # A fabricated citation field must reach L2 validation instead
                # of disappearing in this adapter.
                result[key] = item
        return result
    if kind == "array":
        if not isinstance(value, list):
            return value
        items = schema.get("items") or {}
        return [_conform(item, items) for item in value]
    if value is None:
        return _missing_default(schema)
    return value


def _mock_payload(request: AiRequest) -> dict[str, Any]:
    for message in request.messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        try:
            parsed = json.loads(content)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("payload"), dict):
            return parsed["payload"]
    payload = request.metadata.get("chat_text_payload")
    return payload if isinstance(payload, dict) else {}


async def _sleep_with_cancel(seconds: float, cancel_event: asyncio.Event | None) -> None:
    try:
        if cancel_event is None:
            await asyncio.sleep(seconds)
            return
        await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
    except TimeoutError:
        return
    raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True)


class MockAiRuntimeClient(FakeAiRuntimeClient):
    """Offline runtime for mock/replay (design §9.6).

    It returns the same ``AiResult``/``AiRuntimeError`` shapes as the HTTP
    client, backed by the deterministic Mock builders or replay fixtures, so
    unit tests, E2E and benchmarks keep working without a runtime process or a
    key. It is never selected in a live deployment.
    """

    def __init__(self, settings: Settings) -> None:
        super().__init__(
            mode=settings.mode,
            health={
                "status": "ready",
                "protocol_version": PROTOCOL_VERSION,
                "revision": settings.ai_runtime_config_revision or None,
                "model": settings.llm_model,
                "key_configured": True,
                "capabilities": {
                    "tools": True,
                    "strict_json_schema": False,
                    "reasoning": True,
                    "streaming": True,
                    "agent": True,
                    "max_concurrency": settings.llm_max_concurrency,
                },
                "limits": {"context_window": 128000, "max_output_tokens": settings.llm_max_output_tokens},
            },
        )
        self.settings = settings

    async def health(self) -> dict[str, Any]:
        # The offline runtime reports the live settings, so a provider
        # hot-apply is visible in /settings and /ready without a restart.
        health = dict(self._health)
        health["revision"] = self.settings.ai_runtime_config_revision or None
        health["model"] = self.settings.llm_model
        return health

    def _build(self, request: AiRequest, fault: str | None) -> dict[str, Any]:
        if self.mode == "replay":
            return self._replay(request)
        try:
            return mock_responses.build(request.stage, _mock_payload(request), fault)
        except mock_responses.UnknownMockStage as exc:
            raise AiRuntimeError("INVALID_REQUEST", detail={"reason": "unknown_mock_stage"}, request_attempted=True) from exc

    def _replay(self, request: AiRequest) -> dict[str, Any]:
        """Replay is a fixed-input authority: a missing or malformed fixture fails."""
        path = self.settings.data_dir / "replay" / f"{request.stage}.json"
        if not path.exists():
            raise AiRuntimeError(
                "INTERNAL",
                message=f"缺少回放 fixture: {path.name}",
                detail={"reason": "missing_replay_fixture"},
                request_attempted=False,
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AiRuntimeError(
                "INTERNAL",
                message=f"回放 fixture 不是合法 JSON: {path.name}",
                detail={"reason": "invalid_replay_fixture"},
                request_attempted=False,
            ) from exc
        if isinstance(loaded, dict):
            return loaded
        if isinstance(loaded, str):
            try:
                parsed = json.loads(loaded)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
            if request.mode == "text":
                return {"text": loaded}
        raise AiRuntimeError(
            "INTERNAL",
            message=f"回放 fixture 形状不正确: {path.name}",
            detail={"reason": "invalid_replay_fixture"},
            request_attempted=False,
        )

    async def generate(
        self,
        request: AiRequest,
        *,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        on_text_delta: Any = None,
        on_tool_delta: Any = None,
        on_reset: Any = None,
        on_start: Any = None,
    ) -> AiResult:
        self.requests.append(request)
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        fault = str(request.metadata.get("fault") or "")
        if fault == "timeout":
            await _sleep_with_cancel(3.0, cancel_event)
            raise AiRuntimeError("TIMEOUT", detail={}, request_attempted=True, attempts=1)
        if fault == "delay2x":
            await _sleep_with_cancel(0.5, cancel_event)
        if fault == "429":
            raise AiRuntimeError("RATE_LIMITED", detail={"retry_after_ms": 1000}, request_attempted=True, provider_status=429)
        if fault == "auth":
            raise AiRuntimeError("AUTH_FAILED", detail={}, request_attempted=False, provider_status=401)

        if on_start is not None:
            on_start(
                {
                    "request_id": request.request_id,
                    "stage": request.stage,
                    "mode": request.mode,
                    "effective_mode": request.mode,
                    "degraded": None,
                    "model": self.settings.llm_model,
                    "provider": self.settings.llm_provider or "local-mock",
                    "config_revision": self.settings.ai_runtime_config_revision,
                }
            )
        data = self._build(request, fault)
        usage_input = max(1, len(canonical_text(request)) // 4)
        if fault == "invalid_json" and request.mode in {"structured", "agent"}:
            # The runtime's structured/agent modes never hand malformed text to
            # Python: the provider's tool-call validation fails first.
            raise AiRuntimeError(
                "INVALID_JSON",
                message="模型没有返回合法 JSON。",
                detail={"reason": "mock_invalid_json"},
                request_attempted=True,
                attempts=1,
            )
        if request.mode == "text":
            text = str(data.get("text") or "")
            if fault == "empty_text":
                text = ""
            if on_text_delta is not None and text:
                on_text_delta(text)
            return fake_text_result(
                text,
                model=self.settings.llm_model,
                provider=self.settings.llm_provider or "local-mock",
                usage=_mock_usage(usage_input, len(text)),
            )

        schema = request.json_schema
        if schema is None and request.tools:
            schema = request.tools[0].get("parameters")
        arguments = _conform(data, schema if isinstance(schema, dict) else None)
        if request.mode == "json_text":
            text = (
                "这里是模型输出但不是 JSON {{{"
                if fault == "invalid_json"
                else json.dumps(arguments, ensure_ascii=False)
            )
            if on_text_delta is not None:
                on_text_delta(text)
            return dataclasses.replace(
                fake_text_result(
                    text,
                    model=self.settings.llm_model,
                    provider=self.settings.llm_provider or "local-mock",
                    usage=_mock_usage(usage_input, len(text)),
                ),
                degraded="json_text",
                json_valid=fault != "invalid_json",
            )

        tool_name = (request.agent or {}).get("finish_tool") or (request.tools[0]["name"] if request.tools else None)
        if on_tool_delta is not None:
            on_tool_delta(json.dumps(arguments, ensure_ascii=False))
        return fake_structured_result(
            arguments,
            tool_name=str(tool_name or ""),
            model=self.settings.llm_model,
            provider=self.settings.llm_provider or "local-mock",
            usage=_mock_usage(usage_input, len(json.dumps(arguments, ensure_ascii=False))),
            agent_steps=1 if request.mode == "agent" else 0,
        )


def canonical_text(request: AiRequest) -> str:
    return json.dumps([message.get("content") or "" for message in request.messages], ensure_ascii=False)


def _mock_usage(usage_input: int, output_chars: int) -> AiUsage:
    return AiUsage(input=usage_input, output=max(1, output_chars // 4), total_tokens=usage_input + max(1, output_chars // 4))


def build_ai_client(settings: Settings) -> FakeAiRuntimeClient | HttpAiRuntimeClient:
    """Select the one runtime for this process: live HTTP, or the offline fake."""
    if settings.mode in {"mock", "replay"}:
        return MockAiRuntimeClient(settings)
    return HttpAiRuntimeClient(settings.ai_runtime_base_url, settings.ai_runtime_token)




def _reconciled_ledger_fields(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Translate one runtime request-state into a terminal ledger update."""
    state = str(payload.get("state") or "")
    usage = AiUsage.from_payload(payload.get("usage"))
    common: dict[str, Any] = {
        "tokens_in": sqlite_safe_int(usage.input),
        "tokens_out": sqlite_safe_int(usage.output),
        "cache_read_tokens": sqlite_safe_int(usage.cache_read),
        "cache_write_tokens": sqlite_safe_int(usage.cache_write),
        "reasoning_tokens": sqlite_safe_int(usage.reasoning),
        "cost_usd": usage.cost_usd,
        "provider_status": sqlite_safe_status(payload.get("provider_status")),
        "attempt_count": sqlite_safe_int(payload.get("attempts")),
        "finished_at": dt.datetime.now(dt.UTC),
    }
    provider_request_id = payload.get("provider_request_id")
    if isinstance(provider_request_id, str) and provider_request_id:
        common["provider_request_id"] = provider_request_id[:120]
    if state == "completed":
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        model = payload.get("model")
        return {
            **common,
            "state": "succeeded",
            "request_attempted": True,
            "stop_reason": str(result.get("stop_reason") or payload.get("finish_reason") or "")[:20],
            "agent_steps": sqlite_safe_int(result.get("agent_steps") or payload.get("agent_steps")),
            **({"model_id": str(model)[:120]} if isinstance(model, str) and model else {}),
        }
    if state == "completed_no_payload":
        return {**common, "state": "unknown", "error_code": "SIDECAR_UNAVAILABLE", "request_attempted": True}
    if state == "cancelled":
        return {**common, "state": "cancelled", "error_code": "CANCELLED", "request_attempted": True}
    if state == "failed":
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        mapped = map_runtime_error(
            AiRuntimeError(
                str(error.get("code") or "INTERNAL"),
                detail=error.get("detail") if isinstance(error.get("detail"), dict) else {},
                request_attempted=True,
                provider_status=sqlite_safe_status(error.get("provider_status")),
            )
        )
        attempted = error.get("request_attempted", payload.get("request_attempted", True))
        return {**common, "state": "failed", "error_code": mapped.code, "request_attempted": bool(attempted)}
    return None


async def _reconcile_startup_calls(db: Database, client: Any, *, revision: str) -> int:
    """Best-effort GET reconciliation for intents from a previous process.

    Runs before ``TaskRunner.recover()`` so a request the runtime still knows
    about can be adopted instead of being marked ``unknown``. A missing or
    expired state leaves the row untouched for the normal recovery.
    """
    reconcile = getattr(client, "reconcile", None)
    if reconcile is None or not revision:
        return 0
    with db.session() as session:
        rows = (
            session.execute(select(ModelCall).where(ModelCall.state == "intent").order_by(ModelCall.id)).scalars().all()
        )
        calls = [
            (row.id, row.ai_request_id)
            for row in rows
            if row.ai_request_id and row.config_revision == revision
        ]
    reconciled = 0
    for call_id, request_id in calls:
        try:
            payload = await reconcile(request_id)
        except Exception:  # noqa: BLE001 - reconciliation is best effort
            continue
        fields = _reconciled_ledger_fields(payload)
        if not fields:
            continue
        with db.session() as session:
            row = session.get(ModelCall, call_id)
            if row is None or row.state != "intent":
                continue
            for key, value in fields.items():
                setattr(row, key, value)
        reconciled += 1
    return reconciled


def _runtime_client_matches(settings: Settings, client: Any) -> bool:
    """True when *client* is the one this mode/runtime configuration requires."""
    if client is None:
        return False
    if settings.mode == "live":
        return (
            isinstance(client, HttpAiRuntimeClient)
            and client.base_url == settings.ai_runtime_base_url.rstrip("/")
            and client.token == settings.ai_runtime_token
        )
    return isinstance(client, MockAiRuntimeClient) and client.mode == settings.mode


async def _ensure_runtime_client(
    app: FastAPI,
    settings: Settings,
    gateway: ModelGateway,
) -> dict[str, Any]:
    """Keep the installed runtime client in step with the active settings.

    A mode or runtime-address change installs a new client atomically; a
    same-mode call only refreshes the health/capability snapshot. The old
    client is closed by the gateway once its in-flight requests finish.
    """
    current = gateway.ai_client
    if _runtime_client_matches(settings, current):
        # Same client, new settings generation: bind the snapshot so the next
        # request sees the new provider/revision without closing the client.
        snapshot = await gateway.sync_runtime(current, settings)
    else:
        snapshot = await gateway.replace_runtime(build_ai_client(settings), settings)
        app.state.ai_client = gateway.ai_client
    app.state.ai_runtime = snapshot
    return snapshot


def create_app(settings: Settings | None = None, *, token: str | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.ensure_dirs()
    configure(settings.log_dir)
    handshake_token = token or os.environ.get("COSCIENCE_TOKEN") or secrets.token_urlsafe(32)
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    from .services.settings_store import load_runtime_settings

    with db.session() as session:
        load_runtime_settings(session, settings)
    if not settings.allow_mock:
        settings.mode = "live"
    if settings.mode == "mock" and not settings.mock_stub_enabled:
        raise RuntimeError(
            "mock 模式依赖本地 /mock/v1 端点，但 mock_stub_enabled=false 已将其关闭；"
            "请启用 COSCIENCE_MOCK_STUB_ENABLED 或将 COSCIENCE_MODE 改为 live/replay。"
        )
    ai_client = build_ai_client(settings)
    gateway = ModelGateway(settings, db, handshake_token, ai_client=ai_client)
    runner = TaskRunner(db, settings, gateway)
    bg_tasks: set[asyncio.Task] = set()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A process may restart the app in place (tests, desktop reload); a pool
        # closed by the previous lifespan must be reopened before tasks parse.
        parse_pool.start_pool()
        # Probe the runtime before recovery so a restarted sidecar reports the
        # real AI status and the gateway knows which provisional channel chat
        # must use. An unavailable runtime only degrades readiness.
        snapshot = await gateway.refresh_runtime()
        app.state.ai_runtime = snapshot
        reconciled_calls = 0
        if snapshot.get("status") == "ready":
            reconciled_calls = await _reconcile_startup_calls(
                db, ai_client, revision=str(snapshot.get("revision") or "")
            )
        recovery = runner.recover()
        write_handshake(settings, handshake_token)
        log(
            "sidecar.started",
            mode=settings.mode,
            port=settings.port,
            recovery=recovery,
            data_dir=str(settings.data_dir),
            mock_stub=settings.mock_stub_enabled,
            ai_runtime=snapshot.get("status"),
            reconciled_calls=reconciled_calls,
        )
        await runner.start()
        app.state.recovery = {**recovery, "reconciled_ai_calls": reconciled_calls}
        try:
            yield
        finally:
            # Shutdown order matters: HTTP background work may still touch the
            # runner/database, so drain it before stopping execution; the parse
            # pool closes before the engine is disposed.
            pending = [task for task in bg_tasks if not task.done()]
            if pending:
                # A task cancelled before its first loop turn never executes its
                # cleanup handler. Yield once, then cancel what is still live.
                await asyncio.sleep(0)
                pending = [task for task in bg_tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            bg_tasks.clear()
            try:
                await runner.stop()
            finally:
                with contextlib.suppress(Exception):
                    # A settings switch may have replaced the startup client.
                    current_client = gateway.ai_client
                    if current_client is not None:
                        await current_client.close()
                with contextlib.suppress(Exception):
                    shutdown_pool()
                with contextlib.suppress(Exception):
                    db.dispose()
            log("sidecar.stopped")

    app = FastAPI(
        title="CoScience Local Sidecar",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.state.settings = settings
    app.state.db = db
    app.state.gateway = gateway
    app.state.ai_client = ai_client
    app.state.ai_runtime = runtime_snapshot(settings, status="starting")
    app.state.runner = runner
    app.state.token = handshake_token
    app.state.bg_tasks = bg_tasks

    async def sync_ai_runtime() -> dict[str, Any]:
        return await _ensure_runtime_client(app, settings, gateway)

    app.state.sync_ai_runtime = sync_ai_runtime

    app.add_middleware(HandshakeMiddleware, settings=settings, token=handshake_token)

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        trace_id = request.headers.get("x-trace-id") or f"tr_{secrets.token_hex(8)}"
        # Async exception handlers run after this middleware returns; keeping
        # the id on request.state lets them echo a trace that was already reset.
        request.state.trace_id = trace_id
        token_reset = TRACE_ID.set(trace_id)
        started = dt.datetime.now(dt.UTC)
        try:
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - the HTTP boundary must not leak 500 bodies
                # This layer sits inside CORSMiddleware, so even a bug handler
                # response still passes through CORS and receives ACAO.
                log(
                    "http.unhandled",
                    level="error",
                    path=request.url.path,
                    trace_id=trace_id,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                    stack="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:],
                )
                error = CoScienceError("INTERNAL_ERROR")
                response = JSONResponse(
                    status_code=500,
                    content=error.to_problem(trace_id),
                    media_type="application/problem+json",
                )
            response.headers["X-Trace-Id"] = trace_id
            if request.url.path.startswith("/api/v1"):
                # Log before resetting the context var: every request line must
                # be attributable to the trace returned to the client.
                log(
                    "http.request",
                    method=request.method,
                    path=request.url.path,
                    status=response.status_code,
                    duration_ms=int((dt.datetime.now(dt.UTC) - started).total_seconds() * 1000),
                )
            return response
        finally:
            TRACE_ID.reset(token_reset)

    # Added last => outermost, so CORS preflight is answered before the handshake
    # check and desktop webviews (tauri://localhost) receive proper headers. The
    # trace/error layer sits inside CORS so 500 responses keep ACAO.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Accept", "Content-Type", "X-CoScience-Token", "Idempotency-Key", "X-Trace-Id", "Range"],
        expose_headers=["X-Trace-Id", "Content-Range", "Accept-Ranges", "X-Checksum-Sha256"],
        max_age=600,
    )

    @app.exception_handler(CoScienceError)
    async def coscience_error_handler(request: Request, exc: CoScienceError) -> JSONResponse:
        trace_id = _request_trace(request)
        log("http.error", level="warning", code=exc.code, path=request.url.path, trace_id=trace_id)
        return JSONResponse(
            status_code=exc.http_status,
            content=exc.to_problem(trace_id),
            media_type="application/problem+json",
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        error = CoScienceError(
            "VALIDATION_FAILED",
            detail={"errors": exc.errors()[:5]},
            scope={"path": request.url.path},
        )
        return JSONResponse(
            status_code=422,
            content=error.to_problem(_request_trace(request)),
            media_type="application/problem+json",
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_STATUS_CODES.get(exc.status_code, "INTERNAL_ERROR")
        error = CoScienceError(code, message=str(exc.detail))
        return JSONResponse(
            status_code=exc.status_code,
            content=error.to_problem(_request_trace(request)),
            media_type="application/problem+json",
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
        trace_id = _request_trace(request)
        log(
            "http.unhandled",
            level="error",
            path=request.url.path,
            trace_id=trace_id,
            error=f"{type(exc).__name__}: {exc}"[:500],
            stack="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:],
        )
        error = CoScienceError("INTERNAL_ERROR")
        return JSONResponse(
            status_code=500,
            content=error.to_problem(trace_id),
            media_type="application/problem+json",
        )

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, Any]:
        return {"status": "ok", "pid": __import__("os").getpid(), "time": dt.datetime.now(dt.UTC).isoformat()}

    @app.get("/ready", tags=["ops"])
    async def ready() -> dict[str, Any]:
        with db.session() as session:
            session.execute(__import__("sqlalchemy").text("SELECT 1"))
        writable = _check_writable(settings.data_dir)
        if not writable:
            raise CoScienceError("DISK_FULL", message="数据目录不可写。")
        # A runtime outage is reported as a degraded snapshot, never as a
        # failed readiness probe: the desktop can still browse offline data.
        # This also reconciles a mode/runtime change made outside the HTTP API.
        snapshot = await _ensure_runtime_client(app, settings, gateway)
        return {
            "status": "ready" if snapshot.get("status") == "ready" else "degraded",
            "mode": settings.mode,
            "live_configured": settings.live_configured,
            "database": "ok",
            "data_dir_writable": writable,
            "schema_version": settings.schema_version,
            "ai_runtime": snapshot,
        }

    @app.get("/api/v1/health", tags=["ops"])
    async def api_health() -> dict[str, Any]:
        return await health()

    @app.get("/api/v1/errors", tags=["meta"])
    async def errors_catalog() -> dict[str, Any]:
        return {"codes": catalog_for_frontend()}

    @app.get("/api/v1/bootstrap", tags=["meta"])
    async def bootstrap() -> dict[str, Any]:
        with db.session() as session:
            payload = bootstrap_service(session, settings.mode, settings.live_configured)
        payload["errors"] = catalog_for_frontend()
        payload["handshake"] = {
            "schema_version": settings.schema_version,
            "token_required": True,
        }
        return payload

    if settings.mock_stub_enabled:
        app.include_router(mock_router)
    app.include_router(api_router, prefix="/api/v1")
    return app


def _check_writable(path: Any) -> bool:
    try:
        fd, name = tempfile.mkstemp(prefix=".write-probe-", dir=str(path))
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.unlink(name)
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name)

