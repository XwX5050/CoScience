"""Review-round edge cases for model transport, gateway and Mock stub.

Each test here reproduces a combined defect found by the independent spec
review:

* live headers must replace every case variant of an auth header instead of
  appending to them, while the handshake token never leaves the process;
* a request timeout caused by the remaining deadline budget must surface as
  ``DEADLINE_EXCEEDED``, not the generic ``MODEL_TIMEOUT``;
* unexpected gateway exceptions are logged with a server-side stack but the
  client only sees the generic ``INTERNAL_ERROR`` problem;
* malformed Mock ``messages`` (non-list or non-object elements) answer 400
  instead of crashing with a 500.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from app import observability
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.adapters import AnthropicAdapter, OpenAICompatAdapter
from app.llm.gateway import ModelGateway
from app.llm.transport import build_headers
from app.models import Base, ModelCall


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        self.server.raw_headers.append(list(self.headers.raw_items()))
        if self.server.delay:
            time.sleep(self.server.delay)
        payload = json.dumps(self.server.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args) -> None:
        pass


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        pass


@pytest.fixture()
def provider():
    server = QuietServer(("127.0.0.1", 0), RecordingHandler)
    server.raw_headers = []
    server.delay = 0.0
    server.payload = {
        "id": "chatcmpl-review",
        "model": "test-model",
        "choices": [{"message": {"content": '{"ok":true}'}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def review_settings(
    tmp_path: pathlib.Path,
    provider,
    protocol: str = "openai-chat",
    **overrides: Any,
) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "llm_protocol": protocol,
        "llm_base_url": provider.url + ("/v1" if protocol != "anthropic" else ""),
        "llm_api_key": "secret-key-abc123",
        "llm_model": "test-model",
        "llm_headers": {"x-opencode-session": "conversation-7"},
        "llm_timeout_seconds": 5.0,
        "data_dir": tmp_path / "data",
        "log_dir": tmp_path / "logs",
    }
    values.update(overrides)
    return Settings(**values)


def make_gateway(settings: Settings) -> tuple[ModelGateway, Database]:
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    return ModelGateway(settings, db, "handshake-token-xyz"), db


def model_calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.query(ModelCall).all())


def header_values(raw: list[tuple[str, str]], name: str) -> list[str]:
    return [value for key, value in raw if key.lower() == name.lower()]


@pytest.mark.asyncio
async def test_live_wire_headers_keep_exactly_one_authorization(tmp_path, provider) -> None:
    settings = review_settings(
        tmp_path,
        provider,
        llm_headers={
            "x-opencode-session": "conversation-7",
            "Authorization": "Bearer stale-one",
            "authorization": "Bearer stale-two",
            "AUTHORIZATION": "Bearer stale-three",
            "X-Api-Key": "stale-api-key",
            "x-api-key": "stale-api-key-2",
            "Anthropic-Version": "1999-01-01",
            "X-CoScience-Token": "leaked-handshake-token",
        },
    )
    adapter = OpenAICompatAdapter(settings, "handshake-token-xyz", mode="live", base_url=settings.llm_base_url)
    await adapter.complete(
        [{"role": "user", "content": "question"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=1000,
        timeout=2,
    )
    raw = provider.raw_headers[-1]
    assert header_values(raw, "authorization") == ["Bearer secret-key-abc123"]
    assert header_values(raw, "x-opencode-session") == ["conversation-7"]
    assert header_values(raw, "x-api-key") == []
    assert header_values(raw, "anthropic-version") == []
    assert header_values(raw, "x-coscience-token") == []


@pytest.mark.asyncio
async def test_live_anthropic_wire_headers_keep_one_api_key_and_version(tmp_path, provider) -> None:
    provider.payload = {
        "id": "msg-review",
        "model": "test-model",
        "content": [{"type": "text", "text": '{"ok":true}'}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    settings = review_settings(
        tmp_path,
        provider,
        protocol="anthropic",
        llm_headers={
            "x-opencode-session": "conversation-7",
            "Authorization": "Bearer stale-one",
            "authorization": "Bearer stale-two",
            "X-Api-Key": "stale-api-key",
            "x-api-key": "stale-api-key-2",
            "Anthropic-Version": "1999-01-01",
            "ANTHROPIC-VERSION": "1999-01-02",
            "X-CoScience-Token": "leaked-handshake-token",
        },
    )
    adapter = AnthropicAdapter(settings, "handshake-token-xyz", mode="live", base_url=settings.llm_base_url)
    await adapter.complete(
        [{"role": "user", "content": "question"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=1000,
        timeout=2,
    )
    raw = provider.raw_headers[-1]
    assert header_values(raw, "x-api-key") == ["secret-key-abc123"]
    assert header_values(raw, "anthropic-version") == ["2023-06-01"]
    assert header_values(raw, "authorization") == []
    assert header_values(raw, "x-opencode-session") == ["conversation-7"]
    assert header_values(raw, "x-coscience-token") == []


@pytest.mark.parametrize(
    ("anthropic", "expected"),
    [
        (False, {"authorization": "Bearer secret-key-abc123"}),
        (True, {"x-api-key": "secret-key-abc123", "anthropic-version": "2023-06-01"}),
    ],
)
def test_build_headers_drops_all_auth_variants_before_writing(
    tmp_path, anthropic: bool, expected: dict[str, str]
) -> None:
    settings = Settings(
        mode="live",
        llm_api_key="secret-key-abc123",
        llm_headers={
            "AUTHORIZATION": "Bearer stale",
            "authorization": "Bearer stale-2",
            "X-API-KEY": "stale",
            "x-api-key": "stale-2",
            "Anthropic-Version": "1999-01-01",
            "X-CoScience-Token": "handshake",
            "x-opencode-session": "conversation-7",
        },
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )
    headers = build_headers(settings, "handshake-token", "live", anthropic=anthropic)
    lowered = [key.lower() for key in headers]
    for name in ("authorization", "x-api-key", "anthropic-version"):
        assert lowered.count(name) <= 1, (name, headers)
    assert "x-coscience-token" not in lowered
    for name, value in expected.items():
        assert headers[[key for key in headers if key.lower() == name][0]] == value
    assert headers["x-opencode-session"] == "conversation-7"


@pytest.mark.asyncio
async def test_deadline_truncated_timeout_maps_to_deadline_exceeded(tmp_path, provider) -> None:
    provider.delay = 1.0
    settings = review_settings(tmp_path, provider, llm_timeout_seconds=5.0)
    gateway, db = make_gateway(settings)
    started = time.monotonic()
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) + dt.timedelta(milliseconds=250),
        )
    elapsed = time.monotonic() - started
    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert elapsed < 0.9, "deadline budget must cut the request short"
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "DEADLINE_EXCEEDED"
    assert rows[0].state == "unknown"


@pytest.mark.asyncio
async def test_ordinary_timeout_keeps_model_timeout(tmp_path, provider) -> None:
    provider.delay = 1.0
    settings = review_settings(tmp_path, provider, llm_timeout_seconds=0.2)
    gateway, db = make_gateway(settings)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
        )
    assert caught.value.code == "MODEL_TIMEOUT"
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "MODEL_TIMEOUT"


@pytest.mark.asyncio
async def test_timeout_with_non_truncating_deadline_keeps_model_timeout(tmp_path, provider) -> None:
    provider.delay = 1.0
    settings = review_settings(tmp_path, provider, llm_timeout_seconds=0.2)
    gateway, _db = make_gateway(settings)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30),
        )
    assert caught.value.code == "MODEL_TIMEOUT"


@pytest.mark.asyncio
async def test_unexpected_gateway_error_logs_stack_but_client_is_generic(tmp_path, provider, monkeypatch) -> None:
    settings = review_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    logger = observability.JsonlLogger(tmp_path / "logs")
    monkeypatch.setattr(observability, "_LOGGER", logger)

    async def explode(*_args, **_kwargs):
        raise RuntimeError("boom-internal-marker")

    monkeypatch.setattr(gateway, "_request", explode)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
        )
    error = caught.value
    assert error.code == "INTERNAL_ERROR"
    assert error.detail == {"stage": "paper_card"}
    rendered = json.dumps(error.to_problem(), ensure_ascii=False)
    assert "boom-internal-marker" not in rendered
    assert "RuntimeError" not in rendered
    assert "Traceback" not in rendered

    records = [
        json.loads(line)
        for line in (tmp_path / "logs" / "sidecar.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    unexpected = [record for record in records if record.get("event") == "model.unexpected_error"]
    assert unexpected, "未预期异常必须写入服务端日志"
    assert "RuntimeError: boom-internal-marker" in unexpected[-1]["stack"]
    assert "Traceback (most recent call last)" in unexpected[-1]["stack"]
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "INTERNAL_ERROR"


def _valid_user_message(task: str = "paper_card", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"role": "user", "content": json.dumps({"task": task, "payload": payload or {}})}


async def _post_mock(messages: Any) -> httpx.Response:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        return await client.post(
            "/mock/v1/chat/completions",
            json={"model": "coscience-mock-1", "messages": messages},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages",
    [
        [_valid_user_message(), "not-an-object"],
        [_valid_user_message(), None],
        [_valid_user_message(), 42],
        "not-a-list",
        {"role": "user", "content": json.dumps({"task": "paper_card", "payload": {}})},
        {"nested": [_valid_user_message()]},
    ],
)
async def test_mock_messages_with_illegal_shape_returns_400(messages: Any) -> None:
    response = await _post_mock(messages)
    assert response.status_code == 400, response.text
    assert "error" in response.json()


@pytest.mark.asyncio
async def test_mock_valid_messages_still_respond(tmp_path) -> None:
    response = await _post_mock([{"role": "system", "content": "rule"}, _valid_user_message()])
    assert response.status_code == 200, response.text
    payload = json.loads(response.json()["choices"][0]["message"]["content"])
    assert isinstance(payload, dict)
