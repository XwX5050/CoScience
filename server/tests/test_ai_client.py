"""HTTP/SSE client behavior, cancellation, reconciliation and the test fake."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterable

import httpx
import pytest

import app.ai.client as client_module
from app.ai.client import (
    AiRequest,
    AiRuntimeError,
    FakeAiRuntimeClient,
    HttpAiRuntimeClient,
    fake_structured_result,
    fake_text_result,
)
from app.ai.errors import AiUsage
from app.services.sse import SSEDecoder
from app.services.streaming_text import StatementTextStream

BASE = "http://runtime.invalid"


def make_request(**overrides: object) -> AiRequest:
    values: dict[str, object] = {
        "request_id": "air_custom_1",
        "stage": "query_rewrite",
        "contract_version": "query_rewrite.tool_v1",
        "mode": "structured",
        "config_revision": "cfg_1",
        "provider_profile_id": "provider-1",
        "model": "deepseek-chat",
        "system_prompt": "system",
        "messages": [{"role": "user", "content": "{}"}],
        "tools": [{"name": "submit_keywords", "parameters": {"type": "object"}}],
        "max_tokens": 400,
        "timeout_ms": 2000,
    }
    values.update(overrides)
    return AiRequest(**values)  # type: ignore[arg-type]


def structured_envelope(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "protocol_version": 1,
        "request_id": "air_custom_1",
        "ok": True,
        "result": {
            "kind": "structured",
            "arguments": {"keywords": ["反馈", "学习"]},
            "text": None,
            "degraded": None,
            "json_valid": None,
            "stop_reason": "toolUse",
            "tool_name": "submit_keywords",
            "tool_calls": 1,
            "agent_steps": 0,
        },
        "usage": {"input": 12, "output": 4, "cache_read": 1, "reasoning": 2, "total_tokens": 16, "cost_usd": 0.001},
        "model": "deepseek-chat",
        "provider": "provider-1",
        "provider_request_id": "req_1",
        "provider_status": 200,
        "request_attempted": True,
        "attempts": 1,
        "latency_ms": 9,
        "config_revision": "cfg_1",
        "finish_reason": "toolUse",
    }
    payload.update(overrides)
    return payload


def sse(event: str, data: dict[str, object]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: Iterable[bytes], *, hang_after: int | None = None) -> None:
        self._chunks = list(chunks)
        self._hang_after = hang_after

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self._chunks):
            yield chunk
            if self._hang_after is not None and index >= self._hang_after:
                await asyncio.sleep(30)


class Routes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []
        self.generator = None
        self.reconcile = None
        self.health = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        self.calls.append((request.method, request.url.path, body))
        if request.url.path != "/health":
            assert request.headers.get("x-coscience-ai-token") == "tok"
        if request.url.path == "/v1/generate":
            return self.generator(request)  # type: ignore[misc]
        if request.url.path.startswith("/v1/requests/"):
            return self.reconcile(request)  # type: ignore[misc]
        if request.url.path == "/health":
            return self.health()  # type: ignore[misc]
        return httpx.Response(404, json={"error": {"code": "REQUEST_NOT_FOUND"}})

    @property
    def generate_calls(self) -> list[tuple[str, str, dict[str, object] | None]]:
        return [call for call in self.calls if call[1] == "/v1/generate"]

    @property
    def reconcile_calls(self) -> list[tuple[str, str, dict[str, object] | None]]:
        return [call for call in self.calls if call[1].startswith("/v1/requests/")]


def client_for(routes: Routes, *, token: str = "tok") -> HttpAiRuntimeClient:
    return HttpAiRuntimeClient(BASE, token, transport=httpx.MockTransport(routes))


async def test_non_stream_success_and_request_envelope() -> None:
    routes = Routes()
    routes.generator = lambda request: httpx.Response(200, json=structured_envelope())
    client = client_for(routes)
    result = await client.generate(make_request(), deadline_at=None, cancel_event=None)
    assert result.kind == "structured"
    assert result.arguments == {"keywords": ["反馈", "学习"]}
    assert result.tool_name == "submit_keywords"
    assert result.usage.input == 12
    assert result.usage.cache_read == 1
    assert result.usage.reasoning == 2
    assert result.usage.cost_usd == 0.001
    assert result.request_attempted is True
    assert result.reconciled is False
    method, path, body = routes.calls[0]
    assert (method, path) == ("POST", "/v1/generate")
    assert body is not None
    assert body["protocol_version"] == 1
    assert body["request_id"] == "air_custom_1"
    assert body["stream"] is False
    assert body["tools"][0]["name"] == "submit_keywords"
    assert body["json_schema"] is None
    assert body["length_recovery"] == {"enabled": False}
    assert body["repair"] == {"enabled": True, "max_attempts": 1}
    assert routes.reconcile_calls == []
    await client.close()


async def test_non_stream_error_envelope_is_raised_with_usage() -> None:
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200,
        json={
            "protocol_version": 1,
            "request_id": "air_custom_1",
            "ok": False,
            "error": {
                "code": "RATE_LIMITED",
                "message": "限流",
                "retryable": True,
                "detail": {"provider_status": 429, "retry_after_ms": 5000},
                "request_attempted": True,
                "provider_status": 429,
                "usage": {"input": 3, "output": 0, "total_tokens": 3, "cost_usd": None},
                "attempts": 2,
                "latency_ms": 1800,
            },
        },
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(), deadline_at=None, cancel_event=None)
    assert caught.value.code == "RATE_LIMITED"
    assert caught.value.attempts == 2
    assert caught.value.provider_status == 429
    assert caught.value.usage is not None and caught.value.usage.input == 3
    assert caught.value.request_attempted is True
    await client.close()


async def test_http_unauthorized_is_a_transport_error_without_retry() -> None:
    routes = Routes()
    routes.generator = lambda request: httpx.Response(401, json={"error": {"code": "UNAUTHORIZED"}})
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(), deadline_at=None, cancel_event=None)
    assert caught.value.code == "UNAUTHORIZED"
    assert caught.value.request_attempted is False
    assert len(routes.generate_calls) == 1
    await client.close()


async def test_stream_events_callbacks_and_done_authority() -> None:
    chunks = [
        sse(
            "start",
            {
                "request_id": "air_custom_1",
                "stage": "chat",
                "mode": "agent",
                "effective_mode": "agent",
                "degraded": "json_text",
                "model": "m",
                "provider": "p",
            },
        ),
        sse("thinking_delta", {"request_id": "air_custom_1", "delta": "思考"}),
        sse("tool_call_start", {"request_id": "air_custom_1", "tool_call_id": "c1", "tool_name": "submit_answer"}),
        sse("tool_call_delta", {"request_id": "air_custom_1", "delta": '{"answer_status"'}),
        sse("reset", {"request_id": "air_custom_1", "reason": "correction"}),
        sse("tool_call_delta", {"request_id": "air_custom_1", "delta": '{"answer_status":"answered"}'}),
        sse("text_delta", {"request_id": "air_custom_1", "delta": "研究"}),
        sse(
            "done",
            {
                "request_id": "air_custom_1",
                "ok": True,
                "result": {
                    "kind": "structured",
                    "arguments": {"answer_status": "answered"},
                    "text": None,
                    "degraded": None,
                    "stop_reason": "toolUse",
                    "tool_name": "submit_answer",
                    "tool_calls": 1,
                    "agent_steps": 2,
                },
                "usage": {"input": 10, "output": 5, "total_tokens": 15},
                "model": "m",
                "provider": "p",
                "provider_request_id": "req",
                "provider_status": 200,
                "request_attempted": True,
                "attempts": 1,
                "agent_steps": 2,
                "latency_ms": 10,
            },
        ),
    ]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=ChunkStream(chunks),
    )
    client = client_for(routes)
    text: list[str] = []
    tools: list[str] = []
    resets: list[int] = []
    request = make_request(request_id="air_custom_1", stage="chat", mode="agent", stream=True)
    result = await client.generate(
        request,
        deadline_at=None,
        cancel_event=None,
        on_text_delta=lambda delta: text.append(delta) or True,
        on_tool_delta=tools.append,
        on_reset=lambda: resets.append(1),
    )
    assert text == ["研究"]
    assert tools == ['{"answer_status"', '{"answer_status":"answered"}']
    assert resets == [1]
    assert result.arguments == {"answer_status": "answered"}
    assert result.agent_steps == 2
    assert result.degraded == "json_text"
    assert result.kind == "structured"


async def test_error_can_be_the_first_stream_event() -> None:
    chunks = [
        sse(
            "error",
            {
                "request_id": "air_custom_1",
                "ok": False,
                "error": {
                    "code": "STRICT_SCHEMA_UNSUPPORTED",
                    "message": "不支持",
                    "retryable": False,
                    "detail": {},
                    "request_attempted": False,
                    "provider_status": None,
                    "attempts": 0,
                    "latency_ms": 0,
                },
            },
        )
    ]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="agent"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "STRICT_SCHEMA_UNSUPPORTED"
    assert routes.reconcile_calls == []
    await client.close()


async def test_multibyte_utf8_split_across_chunks() -> None:
    frame = sse("text_delta", {"request_id": "air_custom_1", "delta": "研究反馈"}) + sse(
        "done",
        {
            "request_id": "air_custom_1",
            "ok": True,
            "result": {"kind": "text", "text": "研究反馈", "stop_reason": "stop"},
            "usage": {},
            "model": "m",
            "provider": "p",
            "request_attempted": True,
            "attempts": 1,
        },
    )
    marker = "研究".encode()
    index = frame.index(marker) + 1  # split inside the first 3-byte character
    chunks = [frame[:index], frame[index:]]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    client = client_for(routes)
    text: list[str] = []
    result = await client.generate(
        make_request(stream=True, mode="text"),
        deadline_at=None,
        cancel_event=None,
        on_text_delta=text.append,
    )
    assert text == ["研究反馈"]
    assert result.text == "研究反馈"
    await client.close()


async def test_stream_without_terminal_event_reconciles_running_as_unknown() -> None:
    chunks = [sse("text_delta", {"request_id": "air_custom_1", "delta": "部分"})]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    routes.reconcile = lambda request: httpx.Response(
        200, json={"state": "running", "result": None, "usage": None, "error": None}
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert caught.value.detail["outcome"] == "unknown"
    assert caught.value.request_attempted is True
    assert len(routes.generate_calls) == 1
    assert len(routes.reconcile_calls) == 1
    await client.close()


class ResettingStream(httpx.AsyncByteStream):
    def __init__(self, first: bytes) -> None:
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first
        raise httpx.ReadError("connection reset")


async def test_connection_reset_reconciles_completed_and_adopts_result() -> None:
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=ResettingStream(sse("text_delta", {"request_id": "air_custom_1", "delta": "半"})),
    )
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": "completed",
            "result": {"kind": "text", "text": "完整回答", "stop_reason": "stop"},
            "usage": {"input": 1, "output": 2, "total_tokens": 3},
            "error": None,
        },
    )
    client = client_for(routes)
    result = await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert result.text == "完整回答"
    assert result.reconciled is True
    assert len(routes.generate_calls) == 1
    assert len(routes.reconcile_calls) == 1
    await client.close()


async def test_stream_reset_reconciles_completed_and_adopts_result() -> None:
    chunks = [sse("text_delta", {"request_id": "air_custom_1", "delta": "半"})]

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream(chunks),
        )

    routes = Routes()
    routes.generator = failing
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": "completed",
            "result": {"kind": "text", "text": "完整回答", "stop_reason": "stop"},
            "usage": {"input": 1, "output": 2, "total_tokens": 3},
            "error": None,
        },
    )
    client = client_for(routes)
    result = await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert result.text == "完整回答"
    assert result.reconciled is True
    assert len(routes.generate_calls) == 1
    await client.close()


@pytest.mark.parametrize(
    ("state", "expected_code", "outcome"),
    [
        ("running", "SIDECAR_UNAVAILABLE", "unknown"),
        ("unknown", "SIDECAR_UNAVAILABLE", "unknown"),
        ("completed_no_payload", "SIDECAR_UNAVAILABLE", "unknown"),
        ("failed", "PROVIDER_REJECTED", None),
        ("cancelled", "ABORTED", None),
    ],
)
async def test_reconciliation_states(state: str, expected_code: str, outcome: str | None) -> None:
    chunks = [sse("text_delta", {"request_id": "air_custom_1", "delta": "x"})]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    error = {
        "code": "PROVIDER_REJECTED",
        "message": "拒绝",
        "retryable": False,
        "detail": {},
        "request_attempted": True,
        "provider_status": 400,
        "usage": {"input": 1, "output": 0, "total_tokens": 1},
        "attempts": 1,
        "latency_ms": 5,
    }
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": state,
            "result": None,
            "usage": {"input": 4, "output": 0, "total_tokens": 4},
            "error": error if state in {"failed", "cancelled"} else None,
        },
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert caught.value.code == expected_code
    if outcome is not None:
        assert caught.value.detail["outcome"] == outcome
    if state == "completed_no_payload":
        assert caught.value.usage is not None and caught.value.usage.input == 4
    assert len(routes.generate_calls) == 1


async def test_failed_reconciliation_uses_top_level_usage_fallback() -> None:
    chunks = [sse("text_delta", {"request_id": "air_custom_1", "delta": "x"})]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": "failed",
            "result": None,
            "usage": {"input": 44, "output": 3, "total_tokens": 47, "cost_usd": 0.012},
            "error": {
                "code": "PROVIDER_REJECTED",
                "message": "拒绝",
                "retryable": False,
                "detail": {},
                "request_attempted": True,
                "provider_status": 400,
                "attempts": 1,
                "latency_ms": 5,
            },
        },
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "PROVIDER_REJECTED"
    assert caught.value.usage is not None
    assert caught.value.usage.input == 44
    assert caught.value.usage.output == 3
    assert caught.value.usage.cost_usd == pytest.approx(0.012)


async def test_connection_refused_is_not_attempted_and_never_reconciles() -> None:
    routes = Routes()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    routes.generator = refuse
    routes.reconcile = lambda request: pytest.fail("must not reconcile a request that never connected")
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(), deadline_at=None, cancel_event=None)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert caught.value.request_attempted is False
    await client.close()


async def test_pre_header_reset_is_attempted_and_reconciles_completed() -> None:
    def reset(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("reset before headers", request=request)

    routes = Routes()
    routes.generator = reset
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": "completed",
            "result": {"kind": "text", "text": "对账完成", "stop_reason": "stop"},
            "usage": {"input": 9, "output": 2, "total_tokens": 11},
            "error": None,
        },
    )
    client = client_for(routes)
    result = await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert result.text == "对账完成"
    assert result.reconciled is True
    assert len(routes.generate_calls) == 1
    assert len(routes.reconcile_calls) == 1
    await client.close()


async def test_pre_header_reset_is_attempted_and_reconciles_running_as_unknown() -> None:
    def reset(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("reset before headers", request=request)

    routes = Routes()
    routes.generator = reset
    routes.reconcile = lambda request: httpx.Response(
        200, json={"state": "running", "result": None, "usage": None, "error": None}
    )
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert caught.value.detail["outcome"] == "unknown"
    assert caught.value.request_attempted is True
    assert len(routes.generate_calls) == 1
    assert len(routes.reconcile_calls) == 1
    await client.close()


async def test_streaming_connect_refused_is_still_not_attempted() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    routes = Routes()
    routes.generator = refuse
    routes.reconcile = lambda request: pytest.fail("must not reconcile a connection that never opened")
    client = client_for(routes)
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(stream=True, mode="text"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert caught.value.request_attempted is False
    await client.close()


async def test_missing_token_never_connects() -> None:
    routes = Routes()
    routes.generator = lambda request: pytest.fail("must not connect without a token")
    client = client_for(routes, token="")
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(), deadline_at=None, cancel_event=None)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert caught.value.request_attempted is False
    assert routes.calls == []


async def test_cancel_before_dispatch_never_attempts() -> None:
    routes = Routes()
    routes.generator = lambda request: pytest.fail("must not dispatch after cancel")
    client = client_for(routes)
    event = asyncio.Event()
    event.set()
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(make_request(), deadline_at=None, cancel_event=event)
    assert caught.value.code == "ABORTED"
    assert caught.value.request_attempted is False
    assert routes.calls == []


async def test_cancel_mid_stream_posts_cancel_and_stops_after_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_CANCEL_GRACE_SECONDS", 0.1)
    chunks = [
        sse("text_delta", {"request_id": "air_custom_1", "delta": "半"}),
    ]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks, hang_after=0)
    )
    routes.reconcile = lambda request: httpx.Response(200, json={"state": "running"})
    client = client_for(routes)
    event = asyncio.Event()
    text: list[str] = []

    async def trigger() -> None:
        await asyncio.sleep(0.05)
        event.set()

    trigger_task = asyncio.create_task(trigger())
    with pytest.raises(AiRuntimeError) as caught:
        await client.generate(
            make_request(stream=True, mode="text"),
            deadline_at=None,
            cancel_event=event,
            on_text_delta=text.append,
        )
    await trigger_task
    assert caught.value.code == "ABORTED"
    assert caught.value.request_attempted is True
    assert text == ["半"]
    assert len(routes.generate_calls) == 1
    cancel_calls = [call for call in routes.calls if call[1] == "/v1/requests/air_custom_1/cancel"]
    assert cancel_calls and cancel_calls[0][2] == {"protocol_version": 1, "reason": "user"}
    await client.close()


async def test_health_does_not_require_a_token() -> None:
    routes = Routes()
    routes.health = lambda: httpx.Response(200, json={"status": "ready", "limits": {"max_output_tokens": 8192}})
    client = client_for(routes, token="")
    assert (await client.health())["status"] == "ready"
    assert await client.model_limits() == {"max_output_tokens": 8192}
    assert routes.calls[0][0] == "GET"
    await client.close()


async def test_client_never_generates_request_id_and_disables_proxy_env() -> None:
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, json=structured_envelope(request_id=json.loads(request.content)["request_id"])
    )
    client = client_for(routes)
    assert client.trust_env is False
    await client.generate(make_request(request_id="air_supplied"), deadline_at=None, cancel_event=None)
    assert routes.generate_calls[0][2]["request_id"] == "air_supplied"
    assert client._client is not None
    assert client._client.trust_env is False
    await client.close()


def test_sse_decoder_handles_split_utf8_and_comments() -> None:
    frame = b": keep-alive\n\n" + sse("text_delta", {"delta": "研究"})
    decoder = SSEDecoder()
    marker = "研究".encode()
    index = frame.index(marker) + 1
    frames = decoder.feed(frame[:index]) + decoder.feed(frame[index:])
    assert [item.event for item in frames] == ["text_delta"]
    assert json.loads(frames[0].data)["delta"] == "研究"


def test_statement_text_stream_emits_only_solution_text() -> None:
    seen: list[str] = []
    stream = StatementTextStream(on_text=seen.append)
    for fragment in ('{"answer_status":"answered","statements":[{"text":"第一', '句","evidence_ids":[]},', '{"text":"第二句"}]}'):
        stream.feed(fragment)
    assert stream.finish() == "第一句\n第二句"
    assert "".join(seen) == "第一句\n第二句"
    stream.reset()
    stream.feed('{"statements":[{"text":"重新"}]}')
    assert stream.finish() == "重新"


async def test_fake_client_queues_by_request_id_and_drives_callbacks() -> None:
    fake = FakeAiRuntimeClient()
    fake.queue(
        "air_custom_1",
        result=fake_structured_result({"keywords": ["a", "b"]}, tool_name="submit_keywords"),
        text_deltas=["先"],
        tool_deltas=['{"keywords"'],
        resets=1,
    )
    text: list[str] = []
    tools: list[str] = []
    resets: list[int] = []
    result = await fake.generate(
        make_request(),
        deadline_at=None,
        cancel_event=None,
        on_text_delta=text.append,
        on_tool_delta=tools.append,
        on_reset=lambda: resets.append(1),
    )
    assert result.arguments == {"keywords": ["a", "b"]}
    assert fake.requests[0].request_id == "air_custom_1"
    assert text == ["先"]
    assert tools == ['{"keywords"']
    assert resets == [1]
    assert fake.mode == "mock"


@pytest.mark.parametrize(
    ("fault", "code", "attempted"),
    [
        ("connection_refused", "SIDECAR_UNAVAILABLE", False),
        ("transport_unknown", "SIDECAR_UNAVAILABLE", True),
        ("timeout", "TIMEOUT", True),
        ("aborted", "ABORTED", True),
    ],
)
async def test_fake_fault_injection(fault: str, code: str, attempted: bool) -> None:
    fake = FakeAiRuntimeClient(fault=fault)
    with pytest.raises(AiRuntimeError) as caught:
        await fake.generate(make_request(), deadline_at=None, cancel_event=None)
    assert caught.value.code == code
    assert caught.value.request_attempted is attempted


async def test_fake_text_result_and_missing_script() -> None:
    fake = FakeAiRuntimeClient()
    fake.queue("air_custom_1", result=fake_text_result("你好"))
    result = await fake.generate(make_request(mode="text"), deadline_at=None, cancel_event=None)
    assert result.kind == "text" and result.text == "你好"
    with pytest.raises(AiRuntimeError) as caught:
        await fake.generate(make_request(request_id="air_missing"), deadline_at=None, cancel_event=None)
    assert caught.value.code == "INTERNAL"
    await fake.close()
    assert fake.closed is True


def test_ai_usage_from_payload_is_tolerant() -> None:
    assert AiUsage.from_payload(None) == AiUsage()
    usage = AiUsage.from_payload({"input": True, "output": -2, "cache_read": 3, "total_tokens": 0, "cost_usd": 0})
    assert usage.input == 0
    assert usage.output == 0
    assert usage.cache_read == 3
    assert usage.total_tokens == 0
    assert usage.cost_usd == 0.0


async def test_stream_reports_start_before_any_delta() -> None:
    chunks = [
        sse(
            "start",
            {
                "request_id": "air_custom_1",
                "stage": "chat",
                "mode": "agent",
                "effective_mode": "json_text",
                "degraded": "json_text",
                "model": "m",
                "provider": "p",
                "config_revision": "cfg_1",
            },
        ),
        sse("text_delta", {"request_id": "air_custom_1", "delta": '{"answer_status"'}),
        sse(
            "done",
            {
                "request_id": "air_custom_1",
                "ok": True,
                "result": {"kind": "text", "text": '{"answer_status":"answered"}', "stop_reason": "stop"},
                "usage": {"input": 3, "output": 2, "total_tokens": 5},
                "model": "m",
                "provider": "p",
                "request_attempted": True,
                "attempts": 1,
                "latency_ms": 5,
            },
        ),
    ]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    client = client_for(routes)
    order: list[tuple[str, str]] = []
    result = await client.generate(
        make_request(request_id="air_custom_1", stage="chat", mode="agent", stream=True),
        deadline_at=None,
        cancel_event=None,
        on_start=lambda data: order.append(("start", str(data.get("effective_mode")))),
        on_text_delta=lambda delta: order.append(("text", delta)) or True,
        on_tool_delta=lambda delta: order.append(("tool", delta)),
    )
    assert order[0] == ("start", "json_text")
    assert order[1] == ("text", '{"answer_status"')
    assert all(kind != "tool" for kind, _ in order)
    assert result.degraded == "json_text"
    await client.close()


async def test_error_as_first_event_never_reports_start() -> None:
    chunks = [
        sse(
            "error",
            {
                "request_id": "air_custom_1",
                "ok": False,
                "error": {
                    "code": "STRICT_SCHEMA_UNSUPPORTED",
                    "message": "不支持",
                    "retryable": False,
                    "detail": {},
                    "request_attempted": False,
                    "provider_status": None,
                    "attempts": 0,
                    "latency_ms": 0,
                },
            },
        )
    ]
    routes = Routes()
    routes.generator = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )
    client = client_for(routes)
    starts: list[dict[str, object]] = []
    with pytest.raises(AiRuntimeError):
        await client.generate(
            make_request(stream=True, mode="agent"),
            deadline_at=None,
            cancel_event=None,
            on_start=starts.append,
        )
    assert starts == []
    await client.close()


async def test_fake_client_reports_the_effective_mode_from_start() -> None:
    fake = FakeAiRuntimeClient()
    fake.queue(
        "air_custom_1",
        start={"effective_mode": "json_text", "degraded": "json_text"},
        text_deltas=['{"answer_status":"answered"}'],
        result=fake_text_result('{"answer_status":"answered"}'),
    )
    starts: list[dict[str, object]] = []
    texts: list[str] = []
    await fake.generate(
        make_request(mode="agent", stream=True),
        deadline_at=None,
        cancel_event=None,
        on_start=starts.append,
        on_text_delta=lambda delta: texts.append(delta) or True,
    )
    assert starts[0]["effective_mode"] == "json_text"
    assert texts == ['{"answer_status":"answered"}']


async def test_fake_client_synthesizes_start_from_its_capabilities() -> None:
    with_tools = FakeAiRuntimeClient()
    with_tools.queue("air_custom_1", result=fake_structured_result({"keywords": ["a", "b"]}, tool_name="submit_keywords"))
    starts: list[dict[str, object]] = []
    await with_tools.generate(make_request(mode="agent"), deadline_at=None, cancel_event=None, on_start=starts.append)
    assert starts[0]["effective_mode"] == "agent"

    without_tools = FakeAiRuntimeClient(health={"status": "ready", "capabilities": {"tools": False}})
    without_tools.queue("air_custom_1", result=fake_text_result('{"keywords":["a","b"]}'))
    starts = []
    await without_tools.generate(make_request(mode="agent"), deadline_at=None, cancel_event=None, on_start=starts.append)
    assert starts[0]["effective_mode"] == "json_text"
    assert starts[0]["degraded"] == "json_text"


async def test_reconcile_reads_the_request_state_without_regenerating() -> None:
    routes = Routes()
    routes.reconcile = lambda request: httpx.Response(
        200,
        json={
            "state": "completed",
            "result": {"kind": "structured", "arguments": {"keywords": ["a", "b"]}},
            "usage": {"input": 4, "output": 2, "total_tokens": 6},
            "request_attempted": True,
        },
    )
    client = client_for(routes)
    payload = await client.reconcile("air_custom_1")
    assert payload["state"] == "completed"
    assert [call[1] for call in routes.calls] == ["/v1/requests/air_custom_1"]
    assert routes.generate_calls == []
    await client.close()


async def test_reconcile_without_a_token_never_connects() -> None:
    routes = Routes()
    client = HttpAiRuntimeClient(BASE, "", transport=httpx.MockTransport(routes))
    with pytest.raises(AiRuntimeError) as caught:
        await client.reconcile("air_custom_1")
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert routes.calls == []
    await client.close()
