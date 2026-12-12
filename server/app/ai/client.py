"""AI runtime client: loopback HTTP/SSE, transport reconciliation, test fake.

The client never generates ``request_id`` (the gateway writes the ledger intent
first and passes the same id), never retries a generation request, and never
falls back to mock in live mode. A transport failure is reconciled through
``GET /v1/requests/{id}`` before the caller sees an error.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

import httpx

from ..services.sse import SSEDecoder
from .errors import (
    MAX_COST_USD,
    SQLITE_MAX_INT,
    AiRuntimeError,
    AiUsage,
    http_status_error,
    is_unknown_outcome,
    sqlite_safe_cost,
    sqlite_safe_int,
    sqlite_safe_status,
    transport_error,
)

PROTOCOL_VERSION = 1
_CANCEL_GRACE_SECONDS = 2.0
_RECONCILE_TIMEOUT_SECONDS = 2.0
_HEADER_TOKEN = "X-CoScience-AI-Token"
_HEADER_ADMIN_TOKEN = "X-CoScience-AI-Admin-Token"


@dataclass(frozen=True)
class AiRequest:
    request_id: str
    stage: str
    contract_version: str
    mode: Literal["structured", "agent", "text", "json_text"]
    config_revision: str
    provider_profile_id: str
    model: str
    system_prompt: str
    messages: list[dict[str, str]]
    tools: list[dict[str, Any]] = field(default_factory=list)
    json_schema: dict[str, Any] | None = None
    max_tokens: int = 4000
    temperature: float = 0.0
    reasoning: str = ""
    timeout_ms: int = 90000
    idle_timeout_ms: int = 30000
    max_retries: int = 1
    max_retry_delay_ms: int = 2000
    length_recovery: bool = False
    repair_max_attempts: int = 1
    agent: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    stream: bool = False
    protocol_version: int = PROTOCOL_VERSION

    def body(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "request_id": self.request_id,
            "stage": self.stage,
            "contract_version": self.contract_version,
            "mode": self.mode,
            "config_revision": self.config_revision,
            "provider_profile_id": self.provider_profile_id,
            "model": self.model,
            "stream": self.stream,
            "system_prompt": self.system_prompt,
            "messages": self.messages,
            "tools": self.tools,
            "json_schema": self.json_schema,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "reasoning": self.reasoning,
            "timeout_ms": self.timeout_ms,
            "idle_timeout_ms": self.idle_timeout_ms,
            "max_retries": self.max_retries,
            "max_retry_delay_ms": self.max_retry_delay_ms,
            "length_recovery": {"enabled": self.length_recovery},
            "repair": {"enabled": self.repair_max_attempts > 0, "max_attempts": self.repair_max_attempts},
            "agent": self.agent,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class AiResult:
    kind: Literal["structured", "text"]
    arguments: dict[str, Any] | None
    text: str | None
    degraded: str | None
    json_valid: bool | None
    stop_reason: str
    tool_name: str | None
    usage: AiUsage
    model: str
    provider: str
    provider_request_id: str | None
    provider_status: int | None
    request_attempted: bool
    attempts: int
    agent_steps: int
    latency_ms: int
    tool_calls: int = 0
    reconciled: bool = False

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, request: AiRequest, reconciled: bool = False) -> AiResult:
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        kind = result.get("kind")
        if kind not in {"structured", "text"}:
            kind = "text" if request.mode in {"text", "json_text"} else "structured"
        arguments = result.get("arguments")
        if not isinstance(arguments, dict):
            arguments = None
        text = result.get("text")
        if not isinstance(text, str):
            text = None
        stop_reason = str(result.get("stop_reason") or payload.get("finish_reason") or "")
        tool_name = result.get("tool_name")
        if not isinstance(tool_name, str):
            tool_name = None
        requests = payload.get("request_attempted")
        provider_status = payload.get("provider_status")
        return cls(
            kind=kind,
            arguments=arguments,
            text=text,
            degraded=str(result.get("degraded") or "") or None,
            json_valid=result.get("json_valid") if isinstance(result.get("json_valid"), bool) else None,
            stop_reason=stop_reason,
            tool_name=tool_name,
            usage=AiUsage.from_payload(payload.get("usage")),
            model=str(payload.get("model") or request.model),
            provider=str(payload.get("provider") or request.provider_profile_id),
            provider_request_id=str(payload.get("provider_request_id") or "") or None,
            provider_status=sqlite_safe_status(provider_status),
            request_attempted=bool(requests) if isinstance(requests, bool) else True,
            attempts=sqlite_safe_int(payload.get("attempts")),
            agent_steps=sqlite_safe_int(payload.get("agent_steps") or result.get("agent_steps")),
            latency_ms=sqlite_safe_int(payload.get("latency_ms")),
            tool_calls=sqlite_safe_int(result.get("tool_calls")),
            reconciled=reconciled,
        )


class AiRuntimeClient(Protocol):
    async def generate(
        self,
        request: AiRequest,
        *,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        on_start: Callable[[dict[str, Any]], None] | None = None,
    ) -> AiResult: ...

    async def health(self) -> dict[str, Any]: ...

    async def model_limits(self) -> dict[str, Any]: ...

    async def close(self) -> None: ...


def _error_from_payload(
    payload: Mapping[str, Any],
    *,
    request_attempted: bool,
    usage_fallback: Any = None,
) -> AiRuntimeError:
    error = payload.get("error")
    error = error if isinstance(error, dict) else {}
    detail = error.get("detail")
    usage_payload = error.get("usage")
    if not isinstance(usage_payload, dict) and isinstance(usage_fallback, dict):
        # GET /v1/requests/{id} stores usage at the envelope top level; a failed
        # state must not lose tokens/cost just because error.usage is absent.
        usage_payload = usage_fallback
    attempts = error.get("attempts")
    latency = error.get("latency_ms")
    status = error.get("provider_status")
    return AiRuntimeError(
        str(error.get("code") or "INTERNAL"),
        message=str(error.get("message") or ""),
        retryable=bool(error.get("retryable")),
        detail=detail if isinstance(detail, dict) else {},
        request_attempted=bool(error.get("request_attempted", request_attempted)),
        provider_status=sqlite_safe_status(status),
        usage=AiUsage.from_payload(usage_payload) if isinstance(usage_payload, dict) else None,
        attempts=sqlite_safe_int(attempts),
        latency_ms=sqlite_safe_int(latency),
    )


def _json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AiRuntimeError("INTERNAL", detail={"reason": "envelope"}, request_attempted=True) from exc
    if not isinstance(value, dict):
        raise AiRuntimeError("INTERNAL", detail={"reason": "envelope"}, request_attempted=True)
    return value


class HttpAiRuntimeClient:
    """HTTP/SSE client for the loopback AI runtime (protocol v1)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        connect_timeout: float = 2.0,
        write_timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.connect_timeout = connect_timeout
        self.write_timeout = write_timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._closed = False

    # -- lifecycle -------------------------------------------------------
    @property
    def trust_env(self) -> bool:
        # Loopback traffic must never be intercepted by a system HTTP proxy.
        return False

    def _http(self) -> httpx.AsyncClient:
        if self._closed:
            raise transport_error(request_attempted=False)
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                transport=self._transport,
                trust_env=False,
            )
        return self._client

    async def close(self) -> None:
        self._closed = True
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self, *, admin: bool = False) -> dict[str, str]:
        token = self.token
        return {
            _HEADER_ADMIN_TOKEN if admin else _HEADER_TOKEN: token,
            "Accept": "text/event-stream, application/json",
        }

    def _request_timeout(self, request: AiRequest) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.connect_timeout,
            write=self.write_timeout,
            read=request.timeout_ms / 1000 + 15.0,
            pool=self.connect_timeout,
        )

    # -- generate --------------------------------------------------------
    async def generate(
        self,
        request: AiRequest,
        *,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        on_start: Callable[[dict[str, Any]], None] | None = None,
    ) -> AiResult:
        if self._closed:
            raise transport_error(request_attempted=False)
        if not self.token:
            raise AiRuntimeError(
                "SIDECAR_UNAVAILABLE",
                message="本地 AI runtime 未配置请求令牌。",
                detail={},
                request_attempted=False,
            )
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        self._enforce_deadline(deadline_at)

        callbacks = {
            "on_text_delta": on_text_delta,
            "on_tool_delta": on_tool_delta,
            "on_reset": on_reset,
            "on_start": on_start,
        }
        if cancel_event is None:
            return await self._generate_once(request, callbacks)

        generation = asyncio.create_task(self._generate_once(request, callbacks))
        cancelled = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait({generation, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if cancelled in done and not generation.done():
                await self.cancel(request.request_id, reason="user")
                try:
                    return await asyncio.wait_for(generation, timeout=_CANCEL_GRACE_SECONDS)
                except TimeoutError:
                    generation.cancel()
                    try:
                        await generation
                    except (asyncio.CancelledError, AiRuntimeError):
                        pass
                    raise AiRuntimeError(
                        "ABORTED",
                        detail={"cancel_reason": "user"},
                        request_attempted=True,
                    ) from None
            return await generation
        finally:
            cancelled.cancel()
            generation.cancel()
            for task in (cancelled, generation):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    # The caller already received the real result/error; task
                    # cleanup must not replace it with CancelledError.
                    pass

    async def _generate_once(
        self,
        request: AiRequest,
        callbacks: Mapping[str, Any],
    ) -> AiResult:
        local_timeout = max(0.1, request.timeout_ms / 1000 + 5)
        state = {"attempted": False}
        try:
            async with asyncio.timeout(local_timeout):
                if request.stream:
                    return await self._stream(request, callbacks, state)
                return await self._post(request, callbacks, state)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise transport_error(request_attempted=False) from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            if not state["attempted"]:
                raise transport_error(request_attempted=False) from exc
            return await self._reconcile(request)

    async def _post(self, request: AiRequest, callbacks: Mapping[str, Any], state: dict[str, bool]) -> AiResult:
        state["attempted"] = True
        response = await self._http().post(
            "/v1/generate",
            headers=self._headers(),
            json=request.body(),
            timeout=self._request_timeout(request),
        )
        if response.status_code >= 500 and response.status_code != 503:
            # A runtime crash after provider dispatch may still have a terminal
            # result; reconcile before classifying it as unknown.
            return await self._reconcile(request)
        if response.status_code >= 400:
            raise http_status_error(response.status_code, _body_or_none(response))
        payload = _json_object(response.content)
        return self._result_or_error(payload, request=request)

    def _result_or_error(self, payload: dict[str, Any], *, request: AiRequest) -> AiResult:
        self._check_envelope(payload, request)
        if payload.get("ok") is True:
            return AiResult.from_payload(payload, request=request)
        raise _error_from_payload(payload, request_attempted=True)

    @staticmethod
    def _check_envelope(payload: Mapping[str, Any], request: AiRequest) -> None:
        version = payload.get("protocol_version")
        if version is not None and version != PROTOCOL_VERSION:
            raise AiRuntimeError(
                "PROTOCOL_MISMATCH",
                detail={"protocol_version": version},
                request_attempted=True,
            )
        request_id = payload.get("request_id")
        if request_id is not None and str(request_id) != request.request_id:
            raise AiRuntimeError("INTERNAL", detail={"reason": "request_id_mismatch"}, request_attempted=True)

    async def _stream(
        self,
        request: AiRequest,
        callbacks: Mapping[str, Any],
        state: dict[str, bool],
    ) -> AiResult:
        on_text_delta = callbacks.get("on_text_delta")
        on_tool_delta = callbacks.get("on_tool_delta")
        on_reset = callbacks.get("on_reset")
        on_start = callbacks.get("on_start")
        decoder = SSEDecoder()
        terminal: AiResult | None = None
        error: AiRuntimeError | None = None
        text_parts: list[str] = []
        degraded: str | None = None
        # The POST is dispatched before httpx awaits response headers. Mark it
        # first: a reset while waiting for headers still needs GET
        # reconciliation. Genuine connect refused/timeouts keep their
        # not-attempted semantics in _generate_once.
        state["attempted"] = True
        async with self._http().stream(
            "POST",
            "/v1/generate",
            headers=self._headers(),
            json=request.body(),
            timeout=self._request_timeout(request),
        ) as response:
            if response.status_code >= 500 and response.status_code != 503:
                return await self._reconcile(request)
            if response.status_code >= 400:
                raw = await response.aread()
                raise http_status_error(response.status_code, _decode_body(raw))
            async for chunk in response.aiter_bytes():
                for frame in decoder.feed(chunk):
                    event = frame.event or "message"
                    data = _event_data(frame.data)
                    if event == "start":
                        degraded = str(data.get("degraded") or "") or degraded
                        if on_start is not None:
                            # ``effective_mode`` is authoritative for the whole
                            # request: the runtime decides it before any delta.
                            on_start(data)
                    elif event == "text_delta":
                        delta = str(data.get("delta") or "")
                        text_parts.append(delta)
                        if on_text_delta is not None:
                            on_text_delta(delta)
                    elif event == "tool_call_delta":
                        delta = data.get("delta")
                        if isinstance(delta, str) and on_tool_delta is not None:
                            on_tool_delta(delta)
                    elif event == "reset":
                        text_parts.clear()
                        if on_reset is not None:
                            on_reset()
                    elif event == "done":
                        terminal = self._done_result(data, request=request, degraded=degraded)
                    elif event == "error":
                        error = _error_from_payload(data, request_attempted=True)
                    elif event in {"thinking_delta", "tool_call_start", "tool_call_end"}:
                        continue
                    else:
                        # Unknown event types are forward-compatible and ignored.
                        continue
                    if terminal is not None or error is not None:
                        break
                if terminal is not None or error is not None:
                    break
            if terminal is None and error is None:
                for frame in decoder.close():
                    event = frame.event or "message"
                    data = _event_data(frame.data)
                    if event == "done":
                        terminal = self._done_result(data, request=request, degraded=degraded)
                    elif event == "error":
                        error = _error_from_payload(data, request_attempted=True)
                    elif event == "reset" and on_reset is not None:
                        on_reset()
                    if terminal is not None or error is not None:
                        break
        if error is not None:
            raise error
        if terminal is None:
            return await self._reconcile(request)
        return terminal

    def _done_result(self, data: Mapping[str, Any], *, request: AiRequest, degraded: str | None) -> AiResult:
        self._check_envelope(data, request)
        if data.get("ok") is False:
            raise _error_from_payload(data, request_attempted=True)
        result = AiResult.from_payload(data, request=request)
        if result.degraded is None and degraded:
            return replace(result, degraded=degraded)
        return result

    # -- cancel / reconcile ---------------------------------------------
    async def cancel(self, request_id: str, *, reason: str = "user") -> dict[str, Any]:
        try:
            response = await self._http().post(
                f"/v1/requests/{request_id}/cancel",
                headers=self._headers(),
                json={"protocol_version": PROTOCOL_VERSION, "reason": reason},
                timeout=httpx.Timeout(connect=2.0, write=5.0, read=5.0, pool=2.0),
            )
        except (httpx.HTTPError, TimeoutError):
            return {"ok": False, "state": "unknown"}
        if response.status_code >= 400:
            return {"ok": False, "state": "unknown"}
        return _body_or_none(response)

    async def _reconcile(self, request: AiRequest) -> AiResult:
        payload: dict[str, Any] | None = None
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                response = await self._http().get(
                    f"/v1/requests/{request.request_id}",
                    headers=self._headers(),
                    timeout=httpx.Timeout(connect=2.0, write=2.0, read=2.0, pool=2.0),
                )
                if response.status_code < 400:
                    payload = _body_or_none(response)
        except (httpx.HTTPError, TimeoutError):
            payload = None
        if payload is None:
            raise transport_error(request_attempted=True, outcome_unknown=True, reconciliation="unknown")
        state = str(payload.get("state") or "unknown")
        if state == "completed":
            envelope = {
                **payload,
                "ok": True,
                "model": payload.get("model") or request.model,
                "provider": payload.get("provider") or request.provider_profile_id,
            }
            return AiResult.from_payload(envelope, request=request, reconciled=True)
        if state == "completed_no_payload":
            usage = AiUsage.from_payload(payload.get("usage"))
            raise AiRuntimeError(
                "SIDECAR_UNAVAILABLE",
                message="本地 AI runtime 已完成请求，但正文未保留。",
                detail={"outcome": "unknown", "reconciliation": state},
                request_attempted=True,
                usage=usage,
            )
        if state == "failed":
            raise _error_from_payload(
                {**payload, "ok": False},
                request_attempted=True,
                usage_fallback=payload.get("usage"),
            )
        if state == "cancelled":
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            detail = error.get("detail") if isinstance(error.get("detail"), dict) else {}
            raise AiRuntimeError(
                "ABORTED",
                detail={"cancel_reason": str(detail.get("cancel_reason") or "user"), "outcome": "cancelled"},
                request_attempted=True,
                usage=AiUsage.from_payload(payload.get("usage")),
            )
        raise AiRuntimeError(
            "SIDECAR_UNAVAILABLE",
            message="无法确认本地 AI runtime 的请求结果。",
            detail={"outcome": "unknown", "reconciliation": state},
            request_attempted=True,
        )

    # -- startup reconciliation -----------------------------------------
    async def reconcile(self, request_id: str) -> dict[str, Any]:
        """Read ``GET /v1/requests/{id}`` for a request whose outcome is unknown.

        Used once at startup for ledger intents that were dispatched by a
        previous process. It never re-sends generation; any transport/HTTP
        failure is raised as ``AiRuntimeError`` so the caller keeps ``unknown``.
        """
        if not self.token:
            raise AiRuntimeError(
                "SIDECAR_UNAVAILABLE",
                message="本地 AI runtime 未配置请求令牌。",
                detail={},
                request_attempted=False,
            )
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                response = await self._http().get(
                    f"/v1/requests/{request_id}",
                    headers=self._headers(),
                    timeout=httpx.Timeout(connect=2.0, write=2.0, read=2.0, pool=2.0),
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise transport_error(request_attempted=False) from exc
        if response.status_code >= 400:
            raise http_status_error(response.status_code, _body_or_none(response))
        payload = _decode_body(response.content)
        if not payload:
            raise AiRuntimeError("INTERNAL", detail={"reason": "reconcile_envelope"}, request_attempted=False)
        return payload

    # -- health ----------------------------------------------------------
    async def health(self) -> dict[str, Any]:
        try:
            async with asyncio.timeout(self.connect_timeout + 2.0):
                response = await self._http().get(
                    "/health",
                    timeout=httpx.Timeout(connect=self.connect_timeout, write=2.0, read=5.0, pool=2.0),
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise transport_error(request_attempted=False) from exc
        if response.status_code != 200:
            raise AiRuntimeError("SIDECAR_UNAVAILABLE", detail={}, request_attempted=False)
        return _body_or_none(response)

    async def model_limits(self) -> dict[str, Any]:
        health = await self.health()
        limits = health.get("limits")
        return limits if isinstance(limits, dict) else {}

    @staticmethod
    def _enforce_deadline(deadline_at: dt.datetime | None) -> None:
        if deadline_at is None:
            return
        value = deadline_at if deadline_at.tzinfo is not None else deadline_at.replace(tzinfo=dt.UTC)
        if value <= dt.datetime.now(dt.UTC):
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "deadline"}, request_attempted=False)


def _event_data(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise AiRuntimeError("INTERNAL", detail={"reason": "sse_data"}, request_attempted=True) from exc
    return value if isinstance(value, dict) else {}


def _body_or_none(response: Any) -> dict[str, Any]:
    try:
        content = response.content
    except Exception:
        return {}
    return _decode_body(content)


def _decode_body(content: bytes) -> dict[str, Any]:
    if not content:
        return {}
    try:
        value = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass
class FakeScript:
    result: AiResult | None = None
    error: AiRuntimeError | None = None
    text_deltas: tuple[str, ...] = ()
    tool_deltas: tuple[str, ...] = ()
    resets: int = 0
    on_generate: Callable[[AiRequest], None] | None = None
    start: dict[str, Any] | None = None


class FakeAiRuntimeClient:
    """Deterministic client for mock/replay, unit tests and fault injection.

    Tests can queue a script per ``request_id``; the client records every
    request, drives the same callbacks as the HTTP client and raises the same
    ``AiRuntimeError`` types. It is never selected in a live deployment.
    """

    def __init__(
        self,
        *,
        mode: str = "mock",
        health: Mapping[str, Any] | None = None,
        fault: str | None = None,
    ) -> None:
        self.mode = mode
        self.fault = fault
        self.requests: list[AiRequest] = []
        self.cancellations: list[tuple[str, str]] = []
        self.closed = False
        self._scripts: dict[str, FakeScript] = {}
        self._health = dict(health or {"status": "ready", "protocol_version": PROTOCOL_VERSION})

    def queue(
        self,
        request_id: str,
        *,
        result: AiResult | None = None,
        error: AiRuntimeError | None = None,
        text_deltas: Iterable[str] = (),
        tool_deltas: Iterable[str] = (),
        resets: int = 0,
        on_generate: Callable[[AiRequest], None] | None = None,
        start: Mapping[str, Any] | None = None,
    ) -> None:
        self._scripts[request_id] = FakeScript(
            result=result,
            error=error,
            text_deltas=tuple(text_deltas),
            tool_deltas=tuple(tool_deltas),
            resets=resets,
            on_generate=on_generate,
            start=dict(start) if start is not None else None,
        )

    async def generate(
        self,
        request: AiRequest,
        *,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        on_start: Callable[[dict[str, Any]], None] | None = None,
    ) -> AiResult:
        self.requests.append(request)
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        script = self._scripts.pop(request.request_id, None)
        if script is not None and script.on_generate is not None:
            script.on_generate(request)
        fault = self.fault
        if fault == "connection_refused":
            raise transport_error(request_attempted=False)
        if fault == "transport_unknown":
            raise transport_error(request_attempted=True, outcome_unknown=True, reconciliation="running")
        if fault == "timeout":
            raise AiRuntimeError("TIMEOUT", detail={}, request_attempted=True, attempts=1)
        if fault == "aborted":
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True)
        if script is None:
            if cancel_event is not None and cancel_event.is_set():
                raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True)
            raise AiRuntimeError("INTERNAL", detail={"reason": "fake_missing_script"}, request_attempted=True)
        start_event = script.start if script.start is not None else self._synthesized_start(request)
        if on_start is not None and start_event is not None:
            on_start(dict(start_event))
        for _ in range(script.resets):
            if on_reset is not None:
                on_reset()
        for delta in script.text_deltas:
            if on_text_delta is not None:
                on_text_delta(delta)
        for delta in script.tool_deltas:
            if on_tool_delta is not None:
                on_tool_delta(delta)
        if script.error is not None:
            raise script.error
        if script.result is not None:
            return script.result
        raise AiRuntimeError("INTERNAL", detail={"reason": "fake_empty_script"}, request_attempted=True)

    def _synthesized_start(self, request: AiRequest) -> dict[str, Any]:
        """Mirror the runtime's own precheck for scripts that omit ``start``."""
        capabilities = self._health.get("capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        tools = capabilities.get("tools", True) is not False
        effective = "json_text" if request.mode in {"structured", "agent"} and not tools else request.mode
        return {
            "request_id": request.request_id,
            "stage": request.stage,
            "mode": request.mode,
            "effective_mode": effective,
            "degraded": "json_text" if effective == "json_text" and request.mode != "json_text" else None,
            "model": request.model,
            "provider": request.provider_profile_id,
            "config_revision": request.config_revision,
        }

    async def cancel(self, request_id: str, *, reason: str = "user") -> dict[str, Any]:
        self.cancellations.append((request_id, reason))
        return {"ok": True, "request_id": request_id, "state": "cancelling", "accepted": True}

    async def health(self) -> dict[str, Any]:
        return dict(self._health)

    async def model_limits(self) -> dict[str, Any]:
        limits = self._health.get("limits")
        return limits if isinstance(limits, dict) else {}

    async def close(self) -> None:
        self.closed = True


def fake_structured_result(
    arguments: dict[str, Any],
    *,
    tool_name: str,
    model: str = "fake-model",
    provider: str = "fake-provider",
    usage: AiUsage | None = None,
    attempts: int = 1,
    agent_steps: int = 0,
    stop_reason: str = "toolUse",
) -> AiResult:
    return AiResult(
        kind="structured",
        arguments=arguments,
        text=None,
        degraded=None,
        json_valid=None,
        stop_reason=stop_reason,
        tool_name=tool_name,
        usage=usage or AiUsage(input=100, output=20, total_tokens=120),
        model=model,
        provider=provider,
        provider_request_id="req_fake",
        provider_status=200,
        request_attempted=True,
        attempts=attempts,
        agent_steps=agent_steps,
        latency_ms=10,
        tool_calls=1,
    )


def fake_text_result(
    text: str,
    *,
    model: str = "fake-model",
    provider: str = "fake-provider",
    usage: AiUsage | None = None,
    stop_reason: str = "stop",
) -> AiResult:
    return AiResult(
        kind="text",
        arguments=None,
        text=text,
        degraded=None,
        json_valid=None,
        stop_reason=stop_reason,
        tool_name=None,
        usage=usage or AiUsage(input=50, output=10, total_tokens=60),
        model=model,
        provider=provider,
        provider_request_id="req_fake",
        provider_status=200,
        request_attempted=True,
        attempts=1,
        agent_steps=0,
        latency_ms=8,
    )


__all__ = [
    "MAX_COST_USD",
    "SQLITE_MAX_INT",
    "AiRequest",
    "AiResult",
    "AiRuntimeClient",
    "AiRuntimeError",
    "AiUsage",
    "FakeAiRuntimeClient",
    "FakeScript",
    "HttpAiRuntimeClient",
    "PROTOCOL_VERSION",
    "fake_structured_result",
    "fake_text_result",
    "is_unknown_outcome",
    "sqlite_safe_cost",
    "sqlite_safe_int",
    "sqlite_safe_status",
]
