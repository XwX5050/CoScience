"""FastAPI application factory: middleware, lifespan, error mapping, static-free API."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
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
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api.mock_stub import router as mock_router
from .api.v1.router import api_router
from .config import Settings, get_settings
from .db import Database, ensure_fts
from .errors import CoScienceError, catalog_for_frontend
from .llm.gateway import ModelGateway
from .observability import TRACE_ID, configure, log
from .parsing import pool as parse_pool
from .parsing.pool import shutdown_pool
from .security import HandshakeMiddleware, write_handshake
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
    gateway = ModelGateway(settings, db, handshake_token)
    runner = TaskRunner(db, settings, gateway)
    bg_tasks: set[asyncio.Task] = set()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A process may restart the app in place (tests, desktop reload); a pool
        # closed by the previous lifespan must be reopened before tasks parse.
        parse_pool.start_pool()
        recovery = runner.recover()
        write_handshake(settings, handshake_token)
        log(
            "sidecar.started",
            mode=settings.mode,
            port=settings.port,
            recovery=recovery,
            data_dir=str(settings.data_dir),
            mock_stub=settings.mock_stub_enabled,
        )
        await runner.start()
        app.state.recovery = recovery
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
                try:
                    shutdown_pool()
                finally:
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
    app.state.runner = runner
    app.state.token = handshake_token
    app.state.bg_tasks = bg_tasks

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
        return {
            "status": "ready",
            "mode": settings.mode,
            "live_configured": settings.live_configured,
            "database": "ok",
            "data_dir_writable": writable,
            "schema_version": settings.schema_version,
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

