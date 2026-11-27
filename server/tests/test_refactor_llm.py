"""LLM gateway/provider refactor regressions.

Covers live request purity (no mock fields, no local handshake token), supplier
error mapping with redacted summaries, cancellation execution, pre-flight
validation, ledger accounting for deadlines/repairs/cancellation, and the Mock
stub's repair handling.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import pathlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.adapters import AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        self.server.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "json": parsed,
            }
        )
        responses = self.server.responses
        status, payload = responses.pop(0) if len(responses) > 1 else responses[0]
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture()
def provider():
    server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
    server.requests = []
    server.responses = [(200, {"choices": [{"message": {"content": '{"ok":true}'}}]})]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def live_settings(tmp_path: pathlib.Path, provider, protocol: str = "openai-chat", **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "llm_protocol": protocol,
        "llm_base_url": provider.url + ("/v1" if protocol != "anthropic" else ""),
        "llm_api_key": "secret-key-abc123",
        "llm_model": "test-model",
        "llm_headers": {"x-opencode-session": "conversation-7"},
        "data_dir": tmp_path / "data",
        "log_dir": tmp_path / "logs",
    }
    values.update(overrides)
    return Settings(**values)


def make_gateway(settings: Settings) -> tuple[ModelGateway, Database]:
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    return ModelGateway(settings, db, "handshake-token-xyz"), db


def chat_envelope(content: str, tokens_in: int = 0, tokens_out: int = 0) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "model": "test-model",
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


def model_calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.query(ModelCall).all())


@pytest.mark.asyncio
async def test_live_adapter_never_sends_mock_fields_or_handshake_token(tmp_path, provider) -> None:
    provider.responses = [(200, chat_envelope('{"ok":true}'))]
    settings = live_settings(
        tmp_path,
        provider,
        llm_headers={
            "x-opencode-session": "conversation-7",
            "X-CoScience-Token": "leaked-handshake-token",
            "X-Mock-Fault": "bad_alias",
        },
    )
    adapter = OpenAICompatAdapter(settings, "handshake-token-xyz", mode="live", base_url=settings.llm_base_url)
    await adapter.complete(
        [{"role": "system", "content": "rule"}, {"role": "user", "content": "question"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=1000,
        timeout=2,
        fault="invalid_json",
        mock_context={"stage": "matrix", "mode": "live"},
    )
    request = provider.requests[-1]
    assert request["headers"]["authorization"] == "Bearer secret-key-abc123"
    assert request["headers"]["x-opencode-session"] == "conversation-7"
    assert "x-coscience-token" not in request["headers"]
    assert "x-mock-fault" not in request["headers"]
    assert "coscience_mock" not in request["json"]


@pytest.mark.asyncio
async def test_mock_adapter_keeps_fault_and_mock_context(tmp_path, provider) -> None:
    provider.responses = [(200, chat_envelope("{}"))]
    settings = live_settings(tmp_path, provider, mode="mock", llm_api_key="")
    adapter = OpenAICompatAdapter(settings, "handshake-token-xyz", mode="mock", base_url=settings.llm_base_url)
    await adapter.complete(
        [{"role": "user", "content": "question"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=1000,
        timeout=2,
        fault="bad_alias",
        mock_context={"stage": "matrix", "mode": "mock"},
    )
    request = provider.requests[-1]
    assert request["headers"]["x-coscience-token"] == "handshake-token-xyz"
    assert request["headers"]["x-mock-fault"] == "bad_alias"
    assert request["json"]["coscience_mock"] == {"stage": "matrix", "mode": "mock"}


@pytest.mark.asyncio
async def test_gateway_live_request_has_no_mock_fields(tmp_path, provider) -> None:
    provider.responses = [(200, chat_envelope('{"ok":true}'))]
    settings = live_settings(
        tmp_path,
        provider,
        llm_headers={"X-CoScience-Token": "leaked-handshake-token"},
    )
    gateway, db = make_gateway(settings)
    await gateway.complete_json(
        stage="paper_card",
        payload={"document_id": "doc-1"},
        alias_map={"E1": "ev-1"},
        project_id="project-1",
    )
    request = provider.requests[-1]
    assert "x-coscience-token" not in request["headers"]
    assert "x-mock-fault" not in request["headers"]
    assert "coscience_mock" not in request["json"]
    assert provider.requests
    assert len(model_calls(db)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("with_event", [False, True])
async def test_outer_cancelled_error_cancels_and_awaits_request_task(tmp_path, provider, with_event: bool) -> None:
    settings = live_settings(tmp_path, provider)
    gateway, _ = make_gateway(settings)
    started = asyncio.Event()
    request_cancelled = asyncio.Event()

    async def slow_request(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            request_cancelled.set()

    gateway._request = slow_request  # type: ignore[method-assign]
    cancel_event = asyncio.Event() if with_event else None
    task = asyncio.create_task(
        gateway._call_with_cancel(
            [],
            mode="live",
            base_url=settings.llm_base_url,
            stage="paper_card",
            fault=None,
            timeout=30,
            cancel_event=cancel_event,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert request_cancelled.is_set()
    assert task.done()


@pytest.mark.asyncio
async def test_provider_400_keeps_redacted_summary(tmp_path, provider) -> None:
    provider.responses = [
        (
            400,
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": "invalid_parameter",
                    "message": "Invalid request: api_key=secret-key-abc123 Bearer sk-live-TOPSECRET99",
                }
            },
        )
    ]
    settings = live_settings(tmp_path, provider)
    adapter = OpenAICompatAdapter(settings, "", mode="live", base_url=settings.llm_base_url)
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=1000,
            timeout=2,
        )
    error = caught.value
    assert error.code == "MODEL_REQUEST_REJECTED"
    assert 400 <= error.http_status < 500
    assert error.retryable is False
    assert "Invalid request" in error.message
    rendered = json.dumps(error.to_problem(), ensure_ascii=False)
    assert "secret-key-abc123" not in rendered
    assert "TOPSECRET99" not in rendered
    assert error.detail.get("status") == 400


@pytest.mark.asyncio
async def test_provider_404_keeps_sanitized_summary(tmp_path, provider) -> None:
    provider.responses = [(404, {"error": {"message": "model not found: test-model"}})]
    settings = live_settings(tmp_path, provider)
    adapter = OpenAICompatAdapter(settings, "", mode="live", base_url=settings.llm_base_url)
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=1000,
            timeout=2,
        )
    error = caught.value
    assert error.code == "MODEL_REQUEST_REJECTED"
    assert "model not found" in error.message
    assert error.detail.get("status") == 404


@pytest.mark.asyncio
async def test_anthropic_prompt_too_long_maps_to_context_too_large(tmp_path, provider) -> None:
    provider.responses = [
        (
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "prompt is too long: 213476 tokens > 200000 maximum",
                },
            },
        )
    ]
    settings = live_settings(tmp_path, provider, protocol="anthropic")
    adapter = AnthropicAdapter(settings, "", mode="live", base_url=settings.llm_base_url)
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "system", "content": "rule"}, {"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=10000,
            timeout=2,
        )
    error = caught.value
    assert error.code == "CONTEXT_TOO_LARGE"
    assert error.retryable is False
    assert error.detail.get("status") == 400
    assert "prompt is too long" in json.dumps(error.detail, ensure_ascii=False)


@pytest.mark.asyncio
async def test_invalid_reasoning_effort_fails_before_any_request(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider, llm_reasoning_effort="ultra")
    gateway, db = make_gateway(settings)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
        )
    assert caught.value.code == "VALIDATION_FAILED"
    assert provider.requests == []
    assert model_calls(db) == []


@pytest.mark.asyncio
async def test_invalid_max_tokens_fails_before_any_request(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider, llm_max_output_tokens=0)
    gateway, db = make_gateway(settings)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
        )
    assert caught.value.code == "VALIDATION_FAILED"
    assert provider.requests == []
    assert model_calls(db) == []


@pytest.mark.asyncio
async def test_adapter_rejects_invalid_effort_before_http(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider, llm_reasoning_effort="ultra")
    adapter = OpenAICompatAdapter(settings, "", mode="live", base_url=settings.llm_base_url)
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=1000,
            timeout=2,
        )
    assert caught.value.code == "VALIDATION_FAILED"
    assert provider.requests == []


@pytest.mark.asyncio
async def test_adapter_rejects_invalid_max_tokens_before_http(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider)
    adapter = OpenAICompatAdapter(settings, "", mode="live", base_url=settings.llm_base_url)
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=0,
            timeout=2,
        )
    assert caught.value.code == "VALIDATION_FAILED"
    assert provider.requests == []


@pytest.mark.asyncio
async def test_deadline_precheck_without_request_is_failed_not_unknown(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
        )
    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert provider.requests == []
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].state == "failed"
    assert rows[0].state != "unknown"
    assert rows[0].error_code == "DEADLINE_EXCEEDED"
    assert rows[0].tokens_in == 0 and rows[0].tokens_out == 0


@pytest.mark.asyncio
async def test_repair_tokens_are_accumulated(tmp_path, provider) -> None:
    provider.responses = [
        (200, chat_envelope("not-json-at-all", tokens_in=11, tokens_out=3)),
        (200, chat_envelope('{"ok":true}', tokens_in=17, tokens_out=5)),
    ]
    settings = live_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    data = await gateway.complete_json(
        stage="paper_card",
        payload={},
        alias_map={},
        project_id="project-1",
    )
    assert data["ok"] is True
    assert data["_meta"]["tokens_in"] == 28
    assert data["_meta"]["tokens_out"] == 8
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].state == "succeeded"
    assert rows[0].tokens_in == 28
    assert rows[0].tokens_out == 8


@pytest.mark.asyncio
async def test_cancel_after_response_keeps_produced_tokens(tmp_path, provider) -> None:
    settings = live_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    cancel_event = asyncio.Event()

    async def responding_request(*_args, **_kwargs):
        cancel_event.set()
        from app.llm.adapters import AdapterResponse

        return AdapterResponse(content='{"ok":true}', model_id="test-model", tokens_in=9, tokens_out=4)

    gateway._request = responding_request  # type: ignore[method-assign]
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
            cancel_event=cancel_event,
        )
    assert caught.value.code == "CANCELLED"
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].state == "cancelled"
    assert rows[0].tokens_in == 9
    assert rows[0].tokens_out == 4


@pytest.mark.asyncio
async def test_mock_repair_preserves_original_stage() -> None:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    messages = [
        {"role": "system", "content": "rule"},
        {"role": "user", "content": json.dumps({"task": "matrix", "payload": {"documents": [], "dimensions": []}})},
        {"role": "assistant", "content": "not-json"},
        {"role": "user", "content": "上面的输出不是合法 JSON 对象。请只输出一个合法 JSON 对象，不要任何其他文字。"},
    ]
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        response = await client.post("/mock/v1/chat/completions", json={"model": "coscience-mock-1", "messages": messages})
    assert response.status_code == 200, response.text
    content = json.loads(response.json()["choices"][0]["message"]["content"])
    assert "dimensions" in content
    assert "cells" in content
    assert "difference_groups" in content
    assert "title" not in content


@pytest.mark.asyncio
async def test_mock_unrecognized_request_returns_400() -> None:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        response = await client.post(
            "/mock/v1/chat/completions",
            json={"model": "coscience-mock-1", "messages": [{"role": "user", "content": "please answer"}]},
        )
    assert response.status_code == 400, response.text
    assert "error" in response.json()


@pytest.mark.asyncio
async def test_each_live_adapter_never_sends_handshake_token(tmp_path, provider) -> None:
    provider.responses = [
        (200, chat_envelope('{"ok":true}')),
        (
            200,
            {
                "id": "resp",
                "model": "test-model",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]}],
                "usage": {},
            },
        ),
        (
            200,
            {
                "id": "msg",
                "model": "test-model",
                "content": [{"type": "text", "text": '{"ok":true}'}],
                "usage": {},
            },
        ),
    ]
    settings = live_settings(
        tmp_path,
        provider,
        llm_headers={"X-CoScience-Token": "leaked-handshake-token", "x-opencode-session": "conversation-7"},
    )
    base = settings.llm_base_url
    adapters = [
        OpenAICompatAdapter(settings, "handshake-token-xyz", mode="live", base_url=base),
        OpenAIResponsesAdapter(settings, "handshake-token-xyz", mode="live", base_url=base),
        AnthropicAdapter(settings, "handshake-token-xyz", mode="live", base_url=base),
    ]
    for adapter in adapters:
        await adapter.complete(
            [{"role": "system", "content": "rule"}, {"role": "user", "content": "question"}],
            settings.llm_model,
            temperature=0.0,
            max_tokens=10000,
            timeout=2,
        )
    assert len(provider.requests) == 3
    for request in provider.requests:
        assert "x-coscience-token" not in request["headers"]
        assert "x-mock-fault" not in request["headers"]
        assert "coscience_mock" not in request["json"]
        assert request["headers"]["x-opencode-session"] == "conversation-7"


@pytest.mark.asyncio
async def test_mock_malformed_json_body_returns_400() -> None:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        response = await client.post(
            "/mock/v1/chat/completions",
            content=b"{not-json",
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_mock_unknown_stage_returns_400() -> None:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        response = await client.post(
            "/mock/v1/chat/completions",
            json={
                "model": "coscience-mock-1",
                "messages": [{"role": "user", "content": json.dumps({"task": "not_a_stage", "payload": {}})}],
            },
        )
    assert response.status_code == 400, response.text
    assert "error" in response.json()


def test_llm_helper_entry_points_are_stable() -> None:
    """The transport/error/cancellation split keeps importable helper entry points."""

    from app.llm.cancellation import run_with_cancel
    from app.llm.transport import build_headers, post_json, provider_error, redact_provider_text
    from app.llm.validation import validate_request_params

    assert all(callable(item) for item in (run_with_cancel, build_headers, post_json, provider_error, redact_provider_text, validate_request_params))
