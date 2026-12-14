"""Local handshake security.

The sidecar binds 127.0.0.1 only and requires a per-process token that is
written to a user-only-readable handshake file. This blocks other web pages and
DNS-rebinding style access without introducing accounts or OAuth.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import pathlib
import secrets
from dataclasses import dataclass

from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings
from .errors import CoScienceError
from .observability import TRACE_ID

TOKEN_HEADER = "x-coscience-token"
PUBLIC_PATHS = {"/health", "/ready", "/api/v1/health", "/api/v1/ready"}


@dataclass(slots=True)
class Handshake:
    pid: int
    port: int
    token: str
    started_at: str
    schema_version: int


def write_handshake(settings: Settings, token: str | None = None) -> Handshake:
    settings.ensure_dirs()
    handshake = Handshake(
        pid=os.getpid(),
        port=settings.port,
        token=token or secrets.token_urlsafe(32),
        started_at=dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        schema_version=settings.schema_version,
    )
    path = settings.handshake_path
    tmp = path.with_suffix(".tmp")
    payload = json.dumps(dataclasses.asdict(handshake), ensure_ascii=False)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return handshake


def read_handshake(path: pathlib.Path) -> Handshake | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Handshake(**data)
    except (OSError, ValueError, TypeError):
        return None


class HandshakeMiddleware:
    """Pure ASGI middleware so SSE responses are never buffered."""

    def __init__(self, app: ASGIApp, settings: Settings, token: str) -> None:
        self.app = app
        self.settings = settings
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        path = scope.get("path", "")
        trace_id = _trace_id(scope)

        origin = headers.get("origin")
        if origin and origin not in self.settings.allowed_origins:
            await _problem(send, CoScienceError("INVALID_ORIGIN", scope={"origin": origin}), trace_id)
            return

        host = headers.get("host", "")
        allowed_hosts = {
            f"127.0.0.1:{self.settings.port}",
            f"localhost:{self.settings.port}",
            "127.0.0.1",
            "localhost",
            "testserver",
        }
        if host and host not in allowed_hosts:
            await _problem(
                send,
                CoScienceError("INVALID_ORIGIN", message="Host 不被允许。", scope={"host": host}),
                trace_id,
            )
            return

        if scope.get("method") == "OPTIONS":
            # Browser preflight never carries the handshake token; CORS decides
            # whether the origin is allowed.
            await self.app(scope, receive, send)
            return

        if path not in PUBLIC_PATHS:
            provided = headers.get(TOKEN_HEADER, "")
            if not _token_matches(provided, self.token):
                await _problem(send, CoScienceError("SIDECAR_UNAUTHORIZED", scope={"path": path}), trace_id)
                return

        await self.app(scope, receive, send)


def _token_matches(provided: str, expected: str) -> bool:
    """Constant-time comparison that also tolerates non-ASCII header bytes.

    ``secrets.compare_digest`` raises TypeError for non-ASCII str values, which
    would turn a malformed token into a 500. Comparing UTF-8 bytes keeps the
    timing-safe property and makes any non-matching token a clean 401.
    """
    try:
        return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except UnicodeError:
        return False


def _trace_id(scope: Scope) -> str | None:
    state = scope.get("state")
    if isinstance(state, dict):
        value = state.get("trace_id")
        if isinstance(value, str) and value:
            return value
    value = TRACE_ID.get()
    return value if value else None


async def _problem(send: Send, error: CoScienceError, trace_id: str | None = None) -> None:
    body = json.dumps(error.to_problem(trace_id), ensure_ascii=False).encode()
    headers = [
        (b"content-type", b"application/problem+json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if trace_id:
        headers.append((b"x-trace-id", trace_id.encode()))
    await send({"type": "http.response.start", "status": error.http_status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
