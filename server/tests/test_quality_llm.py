"""Correctness probes for model transport, the call ledger and Mock fidelity.

Each test reproduces a defect found by the independent review: credentials in
JSON-shaped supplier text surviving into TaskStep/SSE, a slow-drip response
outliving the advertised timeout, queued calls ignoring cancellation, ledger
finalisation masking the original outcome, missing supplier error mappings,
adapter crashes on non-object response blocks, and Mock outputs that hide the
default template or invert an explicit not_reported.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm import mock_responses
from app.llm.adapters import (
    AdapterResponse,
    AnthropicAdapter,
    OpenAICompatAdapter,
    OpenAIResponsesAdapter,
)
from app.llm.gateway import ModelGateway
from app.llm.transport import post_json, provider_error, redact_provider_text
from app.models import Base, ModelCall, Project, Task, TaskStep
from app.services.events import emit, event_to_sse
from app.services.tasks import task_detail

DEFAULT_TEMPLATE_KEYS = [
    "research_question",
    "core_claim",
    "theory_method",
    "sample_data",
    "key_evidence",
    "main_conclusion",
    "applicability",
    "limitation",
]


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        self.server.raw_headers.append(list(self.headers.raw_items()))
        queue = self.server.responses
        status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


class DripHandler(BaseHTTPRequestHandler):
    """Headers immediately, body in slow chunks: no single gap exceeds 0.35s."""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        payload = json.dumps(
            {"id": "drip", "model": "test-model", "choices": [{"message": {"content": "{}"}}], "usage": {}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        chunk = max(1, (len(payload) + 9) // 10)
        for start in range(0, len(payload), chunk):
            try:
                self.wfile.write(payload[start : start + chunk])
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            time.sleep(0.12)

    def log_message(self, *_args) -> None:
        pass


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        pass


def _start_server(handler: Callable[..., BaseHTTPRequestHandler]) -> QuietServer:
    server = QuietServer(("127.0.0.1", 0), handler)
    server.raw_headers = []
    server.responses = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    return server


@pytest.fixture()
def provider():
    server = _start_server(RecordingHandler)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def drip_provider():
    server = _start_server(DripHandler)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def live_settings(tmp_path: pathlib.Path, server: QuietServer, protocol: str = "openai-chat", **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "llm_protocol": protocol,
        "llm_base_url": server.url + ("/v1" if protocol != "anthropic" else ""),
        "llm_api_key": "secret-key-abc123",
        "llm_model": "test-model",
        "llm_reasoning_effort": "",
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


def chat_envelope(content: str, tokens_in: int = 0, tokens_out: int = 0) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "model": "test-model",
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


def chat_payload() -> dict[str, Any]:
    return {"id": "chat", "model": "test-model", "choices": [{"message": {"content": "{}"}}], "usage": {}}


def responses_payload() -> dict[str, Any]:
    return {
        "id": "resp",
        "model": "test-model",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}],
        "usage": {},
    }


def anthropic_payload() -> dict[str, Any]:
    return {
        "id": "msg",
        "model": "test-model",
        "content": [{"type": "text", "text": "{}"}],
        "usage": {},
    }


ADAPTER_CASES = [
    (OpenAICompatAdapter, "openai-chat", chat_payload, "prompt_tokens"),
    (OpenAIResponsesAdapter, "openai-responses", responses_payload, "input_tokens"),
    (AnthropicAdapter, "anthropic", anthropic_payload, "input_tokens"),
]


async def _complete(
    adapter_cls: type[Any],
    settings: Settings,
    *,
    max_tokens: int = 1000,
) -> AdapterResponse:
    adapter = adapter_cls(settings, "", mode="live", base_url=settings.llm_base_url)
    return await adapter.complete(
        [{"role": "system", "content": "rule"}, {"role": "user", "content": "question"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=max_tokens,
        timeout=2,
    )


# ---------------------------------------------------------------------------
# redaction: quoted JSON keys, camelCase and nested payloads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("secret", "text"),
    [
        ("cred-double-aa", 'Invalid request: {"api_key": "cred-double-aa"}'),
        ("cred-single-bb", "Invalid request: {'x-api-key': 'cred-single-bb'}"),
        ("cred-camel-cc", 'Invalid request: {"apiKey": "cred-camel-cc"}'),
        ("cred-auth-dd", 'Invalid request: {"authorization": "cred-auth-dd"}'),
        ("cred-basic-ii", "Invalid request: authorization: Basic cred-basic-ii"),
        ("cred-unquoted-ee", "Invalid request: api_key=cred-unquoted-ee"),
        ("cred-xkey-ff", "Invalid request: x-api-key: cred-xkey-ff"),
        ("cred-escaped-gg", 'Invalid request: "{\\"api_key\\": \\"cred-escaped-gg\\"}"'),
    ],
)
def test_redact_provider_text_hides_quoted_and_camel_case_credentials(secret: str, text: str) -> None:
    redacted = redact_provider_text(text)
    assert secret not in redacted
    assert "[redacted]" in redacted
    assert "Invalid request" in redacted


def test_redact_provider_text_recurses_into_json_payload() -> None:
    secret = "cred-nested-hh"
    text = json.dumps(
        {
            "error": {
                "message": "bad credentials",
                "api_key": secret,
                "headers": {"Authorization": f"Bearer {secret}"},
            }
        }
    )
    redacted = redact_provider_text(text)
    assert secret not in redacted
    assert "[redacted]" in redacted
    assert "bad credentials" in redacted


def test_provider_error_and_task_surfaces_never_carry_credentials(tmp_path: pathlib.Path) -> None:
    secret = "TASK-SECRET-ABC123"
    body = json.dumps({"error": {"message": f'Invalid request: {{"api_key": "{secret}"}}'}})
    error = provider_error(400, body, "openai-chat")
    problem = error.to_problem()
    rendered_problem = json.dumps(problem, ensure_ascii=False)
    assert secret not in rendered_problem
    assert "Invalid request" in problem["message"]
    assert "api_key" in problem["message"]

    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs", mode="mock")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    try:
        with db.session() as session:
            session.add(Project(id="proj-redact", name="redaction"))
            session.add(
                Task(
                    id="task-redact",
                    project_id="proj-redact",
                    kind="literature_review",
                    state="failed",
                    error_code=error.code,
                    error_message=error.message,
                )
            )
            session.add(
                TaskStep(
                    id="step-redact",
                    task_id="task-redact",
                    project_id="proj-redact",
                    stage="card",
                    state="failed",
                    error_code=error.code,
                    error_message=error.message,
                )
            )
        with db.session() as session:
            detail = task_detail(session, "task-redact")
            assert secret not in json.dumps(detail, ensure_ascii=False)
            event = emit(
                session,
                "proj-redact",
                "message.failed",
                {"message_id": "msg", "turn_id": "turn", "error": error.to_problem()},
            )
            assert secret not in json.dumps(event_to_sse(event), ensure_ascii=False)
    finally:
        db.dispose()


# ---------------------------------------------------------------------------
# supplier error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "adapter", "expected", "retryable"),
    [
        (
            400,
            '{"error": {"code": "context_length_exceeded", "message": "Please reduce the length of the messages."}}',
            "openai-chat",
            "CONTEXT_TOO_LARGE",
            False,
        ),
        (
            400,
            '{"error": {"message": "This model\'s maximum context length is 4097 tokens."}}',
            "openai-chat",
            "CONTEXT_TOO_LARGE",
            False,
        ),
        (
            400,
            '{"error": {"message": "max context exceeded"}}',
            "openai-chat",
            "CONTEXT_TOO_LARGE",
            False,
        ),
        (408, '{"error": {"message": "Request Timeout"}}', "openai-chat", "MODEL_TIMEOUT", True),
        (413, '{"error": {"message": "payload too large"}}', "openai-chat", "CONTEXT_TOO_LARGE", False),
        (400, '{"error": {"message": "invalid parameter: temperature"}}', "openai-chat", "MODEL_REQUEST_REJECTED", False),
    ],
)
def test_provider_error_catalog_mapping(
    status: int, body: str, adapter: str, expected: str, retryable: bool
) -> None:
    error = provider_error(status, body, adapter)
    assert error.code == expected
    assert error.retryable is retryable
    assert error.detail.get("status") == status


# ---------------------------------------------------------------------------
# wall-clock transport timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deadline_limited", "expected"),
    [(False, "MODEL_TIMEOUT"), (True, "DEADLINE_EXCEEDED")],
)
async def test_post_json_enforces_wall_clock_budget_on_slow_drip(
    drip_provider: QuietServer, deadline_limited: bool, expected: str
) -> None:
    started = time.monotonic()
    with pytest.raises(CoScienceError) as caught:
        await post_json(
            drip_provider.url,
            {},
            {},
            0.35,
            "openai_chat",
            deadline_limited=deadline_limited,
        )
    elapsed = time.monotonic() - started
    assert caught.value.code == expected
    assert elapsed < 1.0, "the whole request, not each read, must honour the budget"


# ---------------------------------------------------------------------------
# semaphore/cancellation race and ledger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_queued_call_cancels_immediately_and_ledger_says_cancelled(
    tmp_path: pathlib.Path, provider: QuietServer
) -> None:
    settings = live_settings(tmp_path, provider, llm_max_concurrency=1)
    gateway, db = make_gateway(settings)
    assert gateway.semaphore is not None
    await gateway.semaphore.acquire()

    requested = asyncio.Event()

    async def should_not_run(*_args, **_kwargs):
        requested.set()
        return AdapterResponse(content="{}", model_id="test-model")

    gateway._request = should_not_run  # type: ignore[method-assign]
    cancel_event = asyncio.Event()
    task = asyncio.create_task(
        gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
            cancel_event=cancel_event,
        )
    )
    for _ in range(200):
        if gateway.semaphore._waiters:  # type: ignore[attr-defined]
            break
        await asyncio.sleep(0.005)
    assert gateway.semaphore._waiters, "the call must be queued behind the held slot"

    started = time.monotonic()
    cancel_event.set()
    with pytest.raises(CoScienceError) as caught:
        await asyncio.wait_for(task, timeout=2)
    elapsed = time.monotonic() - started

    assert caught.value.code == "CANCELLED"
    assert elapsed < 1.0, "a queued call must react to cancellation without waiting for a slot"
    assert not requested.is_set()
    rows = model_calls(db)
    assert len(rows) == 1
    assert rows[0].state == "cancelled"
    assert rows[0].error_code == "CANCELLED"
    assert rows[0].tokens_in == 0 and rows[0].tokens_out == 0

    gateway.semaphore.release()
    assert gateway.semaphore._value == 1, "the queued acquire must not leak a permit"


# ---------------------------------------------------------------------------
# ledger finalisation is best-effort
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_success_response_survives_failed_ledger_finalize(
    tmp_path: pathlib.Path, provider: QuietServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider.responses = [(200, chat_envelope('{"ok":true}'))]
    settings = live_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    original_session = db.session
    calls = {"count": 0}

    def flaky_session():
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("ledger-finalize-broken")
        return original_session()

    monkeypatch.setattr(db, "session", flaky_session)
    data = await gateway.complete_json(
        stage="paper_card",
        payload={},
        alias_map={},
        project_id="project-1",
    )
    assert data["ok"] is True
    assert data["_meta"]["model_id"] == "test-model"
    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_original_error_survives_failed_ledger_finalize(
    tmp_path: pathlib.Path, provider: QuietServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = live_settings(tmp_path, provider)
    gateway, db = make_gateway(settings)
    original_session = db.session
    calls = {"count": 0}

    def flaky_session():
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("ledger-finalize-broken")
        return original_session()

    async def explode(*_args, **_kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"stage": "paper_card"})

    monkeypatch.setattr(db, "session", flaky_session)
    monkeypatch.setattr(gateway, "_request", explode)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="paper_card",
            payload={},
            alias_map={},
            project_id="project-1",
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"


# ---------------------------------------------------------------------------
# adapters: model fallback and response shape validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter_cls", "protocol", "payload_factory", "_token_field"), ADAPTER_CASES)
async def test_null_response_model_falls_back_to_request_model(
    tmp_path: pathlib.Path,
    provider: QuietServer,
    adapter_cls: type[Any],
    protocol: str,
    payload_factory: Callable[[], dict[str, Any]],
    _token_field: str,
) -> None:
    payload = payload_factory()
    payload["model"] = None
    provider.responses = [(200, payload)]
    settings = live_settings(tmp_path, provider, protocol=protocol)
    response = await _complete(adapter_cls, settings)
    assert response.model_id == "test-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter_cls", "protocol", "payload_factory", "_token_field"), ADAPTER_CASES)
async def test_non_string_model_shape_is_schema_violation(
    tmp_path: pathlib.Path,
    provider: QuietServer,
    adapter_cls: type[Any],
    protocol: str,
    payload_factory: Callable[[], dict[str, Any]],
    _token_field: str,
) -> None:
    payload = payload_factory()
    payload["model"] = {"served": "test-model"}
    provider.responses = [(200, payload)]
    settings = live_settings(tmp_path, provider, protocol=protocol)
    with pytest.raises(CoScienceError) as caught:
        await _complete(adapter_cls, settings)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail.get("reason") == "model"


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter_cls", "protocol", "payload_factory", "_token_field"), ADAPTER_CASES)
async def test_non_object_usage_shape_is_schema_violation(
    tmp_path: pathlib.Path,
    provider: QuietServer,
    adapter_cls: type[Any],
    protocol: str,
    payload_factory: Callable[[], dict[str, Any]],
    _token_field: str,
) -> None:
    payload = payload_factory()
    payload["usage"] = ["not", "an", "object"]
    provider.responses = [(200, payload)]
    settings = live_settings(tmp_path, provider, protocol=protocol)
    with pytest.raises(CoScienceError) as caught:
        await _complete(adapter_cls, settings)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail.get("reason") == "usage"


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter_cls", "protocol", "payload_factory", "token_field"), ADAPTER_CASES)
async def test_non_integer_usage_tokens_is_schema_violation(
    tmp_path: pathlib.Path,
    provider: QuietServer,
    adapter_cls: type[Any],
    protocol: str,
    payload_factory: Callable[[], dict[str, Any]],
    token_field: str,
) -> None:
    payload = payload_factory()
    payload["usage"] = {token_field: "12"}
    provider.responses = [(200, payload)]
    settings = live_settings(tmp_path, provider, protocol=protocol)
    with pytest.raises(CoScienceError) as caught:
        await _complete(adapter_cls, settings)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail.get("reason") == "usage"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_cls", "protocol", "payload"),
    [
        (
            OpenAIResponsesAdapter,
            "openai-responses",
            {"id": "resp", "model": "test-model", "output": ["not-a-block"], "usage": {}},
        ),
        (
            OpenAIResponsesAdapter,
            "openai-responses",
            {
                "id": "resp",
                "model": "test-model",
                "output": [{"type": "message", "content": ["not-a-part"]}],
                "usage": {},
            },
        ),
        (
            OpenAIResponsesAdapter,
            "openai-responses",
            {"id": "resp", "model": "test-model", "output": {"type": "message"}, "usage": {}},
        ),
        (
            AnthropicAdapter,
            "anthropic",
            {"id": "msg", "model": "test-model", "content": ["not-a-block"], "usage": {}},
        ),
        (
            AnthropicAdapter,
            "anthropic",
            {"id": "msg", "model": "test-model", "content": {"type": "text", "text": "{}"}, "usage": {}},
        ),
    ],
)
async def test_non_object_response_blocks_are_schema_violation(
    tmp_path: pathlib.Path,
    provider: QuietServer,
    adapter_cls: type[Any],
    protocol: str,
    payload: dict[str, Any],
) -> None:
    provider.responses = [(200, payload)]
    settings = live_settings(tmp_path, provider, protocol=protocol)
    with pytest.raises(CoScienceError) as caught:
        await _complete(adapter_cls, settings)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail.get("reason") == "content"


# ---------------------------------------------------------------------------
# Mock fidelity: default template, matrix structured fields
# ---------------------------------------------------------------------------


def _default_template_payload() -> dict[str, Any]:
    return {
        "title": "默认模板论文",
        "document_id": "doc_default",
        "paper_no": "P1",
        "evidence": [
            {"alias": "E1", "text": "第一段正文证据。", "source": "text"},
            {"alias": "E2", "text": "第二段正文证据。", "source": "text"},
        ],
        "template": {
            "fields": [
                {
                    "key": key,
                    "label": key,
                    "source": "body",
                    "allowed_evidence_aliases": ["E1", "E2"],
                }
                for key in DEFAULT_TEMPLATE_KEYS
            ]
        },
    }


def test_mock_default_template_card_emits_all_eight_template_fields() -> None:
    card = mock_responses.paper_card(_default_template_payload())
    entries = card["template_fields"]
    assert [entry["key"] for entry in entries] == DEFAULT_TEMPLATE_KEYS
    for entry in entries:
        assert entry["statement_type"] == "direct", entry
        assert entry["evidence_ids"] and entry["evidence_ids"][0] in {"E1", "E2"}


def test_mock_card_without_template_uses_the_default_eight_fields() -> None:
    card = mock_responses.paper_card(
        {
            "title": "无模板论文",
            "evidence": [{"alias": "E1", "text": "正文证据。", "source": "text"}],
        }
    )
    assert [entry["key"] for entry in card["template_fields"]] == DEFAULT_TEMPLATE_KEYS


@pytest.mark.parametrize("statement_type", ["not_reported", "direct"])
def test_mock_matrix_does_not_turn_structured_evidence_free_cell_into_reported(statement_type: str) -> None:
    result = mock_responses.matrix(
        {
            "documents": [
                {
                    "document_id": "doc_1",
                    "paper_no": "P1",
                    "template_fields": {
                        "core_claim": [
                            {
                                "text": "结构化字段没有证据。",
                                "evidence_ids": [],
                                "statement_type": statement_type,
                            }
                        ]
                    },
                    "evidence": [{"alias": "E_BODY", "text": "普通正文证据。", "source": "text"}],
                }
            ],
            "dimensions": [{"key": "core_claim", "label": "核心论点", "source": "body"}],
        }
    )
    cell = result["cells"][0]
    assert cell["stance"] == "not_reported"
    assert cell["evidence_ids"] == []
    assert cell["text"] == ""


# ---------------------------------------------------------------------------
# Mock stub: builder faults are server errors, not client 400s
# ---------------------------------------------------------------------------


async def _post_mock(payload: dict[str, Any]) -> httpx.Response:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        return await client.post(
            "/mock/v1/chat/completions",
            json={
                "model": "coscience-mock-1",
                "messages": [{"role": "user", "content": json.dumps(payload)}],
            },
        )


@pytest.mark.asyncio
async def test_mock_builder_internal_keyerror_is_not_reported_as_client_400() -> None:
    response = await _post_mock(
        {
            "task": "matrix",
            "payload": {
                "documents": [{"paper_no": "P1"}],
                "dimensions": [{"key": "core_claim", "label": "核心论点", "source": "body"}],
            },
        }
    )
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "mock_internal_error"
    assert "document_id" not in response.text
