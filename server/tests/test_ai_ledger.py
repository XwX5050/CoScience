"""Gateway facade ledger lifecycle: intent, usage, groups, unknown, no secrets."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import event

from app.ai.client import (
    AiResult,
    AiRuntimeError,
    FakeAiRuntimeClient,
    HttpAiRuntimeClient,
    fake_structured_result,
    fake_text_result,
)
from app.ai.contracts import get_contract
from app.ai.errors import AiUsage
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project

CHAT_ARGUMENTS = {"answer_status": "answered", "statements": [], "uncertainties": []}
SQLITE_MAX_INT = 2**63 - 1
HUGE = 2**63


def _set_path(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    target = payload
    for key in path[:-1]:
        child = target.get(key)
        if not isinstance(child, dict):
            child = {}
            target[key] = child
        target = child
    target[path[-1]] = value


def _http_success_envelope(request_id: str, path: tuple[str, ...] | None, value: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "request_id": request_id,
        "ok": True,
        "result": {
            "kind": "structured",
            "arguments": {"keywords": ["反馈", "学习"]},
            "text": None,
            "degraded": None,
            "stop_reason": "toolUse",
            "tool_name": "submit_keywords",
            "tool_calls": 1,
            "agent_steps": 0,
        },
        "usage": {
            "input": 10,
            "output": 4,
            "cache_read": 2,
            "cache_write": 1,
            "reasoning": 3,
            "total_tokens": 17,
            "cost_usd": 0.0001,
        },
        "model": "served-model",
        "provider": "provider-deepseek",
        "provider_request_id": "req_http",
        "provider_status": 200,
        "request_attempted": True,
        "attempts": 1,
        "agent_steps": 0,
        "latency_ms": 12,
        "config_revision": "cfg_7_a1b2",
        "finish_reason": "toolUse",
    }
    if path is not None:
        _set_path(payload, path, value)
    return payload


def _http_failure_envelope(request_id: str, path: tuple[str, ...] | None, value: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "request_id": request_id,
        "ok": False,
        "error": {
            "code": "RATE_LIMITED",
            "message": "限流",
            "retryable": True,
            "detail": {"provider_status": 429, "retry_after_ms": 1000},
            "request_attempted": True,
            "provider_status": 429,
            "usage": {
                "input": 8,
                "output": 0,
                "cache_read": 1,
                "cache_write": 0,
                "reasoning": 0,
                "total_tokens": 9,
                "cost_usd": 0.0002,
            },
            "attempts": 2,
            "latency_ms": 50,
        },
    }
    if path is not None:
        _set_path(payload, path, value)
    return payload


def _assert_safe_ledger_numbers(row: ModelCall) -> None:
    for column in (
        "tokens_in",
        "tokens_out",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "attempt_count",
        "agent_steps",
        "latency_ms",
    ):
        value = getattr(row, column)
        assert isinstance(value, int) and 0 <= value <= SQLITE_MAX_INT
    if row.cost_usd is not None:
        assert math.isfinite(row.cost_usd) and 0 <= row.cost_usd <= 1_000_000
    if row.provider_status is not None:
        assert 100 <= row.provider_status <= 599


class ScriptedFake(FakeAiRuntimeClient):
    """Queue one script per generated request id before the base fake runs."""

    def __init__(self, factory: Callable[[Any], AiResult | AiRuntimeError | None], **kwargs: Any) -> None:
        self.factory = factory
        super().__init__(**kwargs)

    async def generate(self, request: Any, **kwargs: Any) -> AiResult:
        outcome = self.factory(request)
        if isinstance(outcome, AiRuntimeError):
            self.queue(request.request_id, error=outcome)
        elif outcome is not None:
            self.queue(request.request_id, result=outcome)
        return await super().generate(request, **kwargs)


def make_env(tmp_path) -> tuple[Settings, Database]:
    settings = Settings(
        mode="live",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="requested-model",
        ai_runtime_token="sk-secret-canary-key",
        llm_max_output_tokens=4000,
    ).model_copy(
        update={
            "ai_runtime_config_revision": "cfg_7_a1b2",
            "ai_runtime_provider_profile_id": "provider-deepseek",
        }
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
    return settings, db


def make_gateway(settings: Settings, db: Database, fake: FakeAiRuntimeClient | None = None) -> ModelGateway:
    return ModelGateway(settings, db, "token", ai_client=fake or FakeAiRuntimeClient())


def model_calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.query(ModelCall).order_by(ModelCall.created_at).all())


def query_rewrite_call(gateway: ModelGateway, *, group_key: str = "summary", deadline_at=None, cancel_event=None):
    return gateway.complete_structured(
        "query_rewrite",
        {"question": "反馈如何影响学习？", "research_direction": "教育"},
        alias_map={},
        project_id="p1",
        group_key=group_key,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
    )


async def test_intent_is_written_before_the_network_call(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    seen: list[dict[str, Any]] = []

    def factory(request: Any) -> AiResult:
        rows = model_calls(db)
        assert len(rows) == 1
        row = rows[0]
        seen.append(
            {
                "state": row.state,
                "ai_request_id": row.ai_request_id,
                "contract_version": row.contract_version,
                "group_key": row.group_key,
                "prompt_hash": row.prompt_hash,
                "provider": row.provider,
                "provider_mode": row.provider_mode,
                "requested_model": row.requested_model,
                "config_revision": row.config_revision,
            }
        )
        assert row.ai_request_id == request.request_id
        return fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")

    fake = ScriptedFake(factory)
    gateway = make_gateway(settings, db, fake)
    data = await query_rewrite_call(gateway, group_key="summary")
    assert data["keywords"] == ["反馈", "学习"]
    assert seen[0]["state"] == "intent"
    assert seen[0]["ai_request_id"].startswith("air_")
    assert seen[0]["contract_version"] == "query_rewrite.tool_v1"
    assert seen[0]["group_key"] == "summary"
    assert seen[0]["provider"] == "provider-deepseek"
    assert seen[0]["provider_mode"] == "mock"
    assert seen[0]["requested_model"] == "requested-model"
    assert seen[0]["config_revision"] == "cfg_7_a1b2"
    assert len(seen[0]["prompt_hash"]) == 64


async def test_success_ledger_records_usage_and_meta(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    usage = AiUsage(input=1200, output=320, cache_read=40, cache_write=5, reasoning=7, total_tokens=1520, cost_usd=0.00042)
    fake = ScriptedFake(
        lambda request: fake_structured_result(
            {"keywords": ["反馈", "学习"]},
            tool_name="submit_keywords",
            model="served-model",
            provider="provider-deepseek",
            usage=usage,
        )
    )
    gateway = make_gateway(settings, db, fake)
    data = await query_rewrite_call(gateway, group_key="fields:0")
    meta = data["_meta"]
    for key in (
        "model_call_id",
        "model_id",
        "provider_mode",
        "endpoint_mock",
        "prompt_hash",
        "request_hash",
        "tokens_in",
        "tokens_out",
        "latency_ms",
        "attempts",
        "contract_version",
        "config_revision",
        "degraded",
        "ai_request_id",
        "schema_hash",
    ):
        assert key in meta
    assert meta["model_id"] == "served-model"
    assert meta["contract_version"] == "query_rewrite.tool_v1"
    assert meta["config_revision"] == "cfg_7_a1b2"
    assert meta["tokens_in"] == 1200
    assert meta["tokens_out"] == 320
    assert meta["endpoint_mock"] is True

    rows = model_calls(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.state == "succeeded"
    assert row.model_id == "served-model"
    assert row.provider_request_id == "req_fake"
    assert row.provider_status == 200
    assert row.tokens_in == 1200
    assert row.tokens_out == 320
    assert row.cache_read_tokens == 40
    assert row.cache_write_tokens == 5
    assert row.reasoning_tokens == 7
    assert row.cost_usd == pytest.approx(0.00042)
    assert row.attempt_count == 1
    assert row.agent_steps == 0
    assert row.stop_reason == "toolUse"
    assert row.request_attempted is True
    assert row.degraded == ""
    assert row.finished_at is not None


async def test_each_group_is_one_ledger_row(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(
        lambda request: fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")
    )
    gateway = make_gateway(settings, db, fake)
    await query_rewrite_call(gateway, group_key="fields:0")
    await query_rewrite_call(gateway, group_key="fields:1")
    rows = model_calls(db)
    assert [row.group_key for row in rows] == ["fields:0", "fields:1"]
    assert rows[0].ai_request_id != rows[1].ai_request_id
    assert all(row.state == "succeeded" for row in rows)
    assert len(fake.requests) == 2


async def test_agent_usage_aggregates_into_one_row(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    usage = AiUsage(input=1000, output=500, cache_read=100, reasoning=20, total_tokens=1500, cost_usd=0.01)
    fake = ScriptedFake(
        lambda request: fake_structured_result(
            CHAT_ARGUMENTS,
            tool_name="submit_answer",
            usage=usage,
            attempts=3,
            agent_steps=3,
            stop_reason="toolUse",
        )
    )
    tools: list[str] = []
    resets: list[int] = []

    async def run() -> dict[str, Any]:
        return await gateway.run_agent(
            "chat",
            {"question": "反馈如何影响学习？", "evidence": [{"alias": "E1", "text": "证据"}]},
            alias_map={"E1": "ev1"},
            project_id="p1",
            stream=True,
            group_key="chat:turn",
            on_tool_delta=tools.append,
            on_reset=lambda: resets.append(1),
        )

    gateway = make_gateway(settings, db, fake)
    data = await run()
    assert data["answer_status"] == "answered"
    rows = model_calls(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.contract_version == "chat.agent_v1"
    assert row.group_key == "chat:turn"
    assert row.agent_steps == 3
    assert row.attempt_count == 3
    assert row.tokens_in == 1000
    assert row.tokens_out == 500
    assert row.cache_read_tokens == 100
    assert row.reasoning_tokens == 20
    assert row.cost_usd == pytest.approx(0.01)
    assert row.model_id == "fake-model"
    request = fake.requests[0]
    assert request.mode == "agent"
    assert request.stream is True
    assert request.agent == {"max_steps": 3, "finish_tool": "submit_answer", "nudge": "请调用提交工具给出最终结果。"}
    assert request.tools[0]["name"] == "submit_answer"


async def test_runtime_failure_maps_to_python_error_and_failed_ledger(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    error = AiRuntimeError(
        "RATE_LIMITED",
        retryable=True,
        request_attempted=True,
        provider_status=429,
        usage=AiUsage(input=8, output=0, total_tokens=8),
        attempts=2,
        latency_ms=1800,
        detail={"retry_after_ms": 5000},
    )
    fake = ScriptedFake(lambda request: error)
    gateway = make_gateway(settings, db, fake)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "MODEL_RATE_LIMITED"
    assert caught.value.http_status == 503
    rows = model_calls(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.state == "failed"
    assert row.error_code == "MODEL_RATE_LIMITED"
    assert row.attempt_count == 2
    assert row.provider_status == 429
    assert row.request_attempted is True
    assert row.tokens_in == 8
    assert row.stop_reason == "error"


async def test_transport_unknown_marks_the_ledger_unknown(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = FakeAiRuntimeClient(fault="transport_unknown")
    gateway = make_gateway(settings, db, fake)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    row = model_calls(db)[0]
    assert row.state == "unknown"
    assert row.error_code == "SIDECAR_UNAVAILABLE"
    assert row.request_attempted is True
    assert len(fake.requests) == 1


async def test_connection_refused_is_failed_not_unknown(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = FakeAiRuntimeClient(fault="connection_refused")
    gateway = make_gateway(settings, db, fake)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    row = model_calls(db)[0]
    assert row.state == "failed"
    assert row.request_attempted is False


async def test_cancel_before_dispatch_writes_no_ledger_row(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = FakeAiRuntimeClient()
    gateway = make_gateway(settings, db, fake)
    import asyncio

    event = asyncio.Event()
    event.set()
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway, cancel_event=event)
    assert caught.value.code == "CANCELLED"
    assert model_calls(db) == []
    assert fake.requests == []


async def test_expired_deadline_writes_no_ledger_row(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = FakeAiRuntimeClient()
    gateway = make_gateway(settings, db, fake)
    deadline = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway, deadline_at=deadline)
    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert model_calls(db) == []
    assert fake.requests == []


async def test_ledger_never_contains_prompt_or_api_key(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(
        lambda request: fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")
    )
    gateway = make_gateway(settings, db, fake)
    await query_rewrite_call(gateway)
    request = fake.requests[0]
    assert "你是 CoScience" in request.system_prompt
    row = model_calls(db)[0]
    serialized = json.dumps({column.name: getattr(row, column.name) for column in ModelCall.__table__.columns}, default=str)
    assert "你是 CoScience" not in serialized
    assert "sk-secret-canary-key" not in serialized
    assert "反馈如何影响学习" not in serialized
    assert row.prompt_hash and row.prompt_hash in serialized


async def test_validation_failure_marks_failed_and_keeps_usage(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(lambda request: fake_structured_result({"keywords": ["只有一个"]}, tool_name="submit_keywords"))
    gateway = make_gateway(settings, db, fake)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    row = model_calls(db)[0]
    assert row.state == "failed"
    assert row.error_code == "MODEL_SCHEMA_VIOLATION"
    assert row.tokens_in == 100
    assert row.tokens_out == 20
    assert row.request_attempted is True


async def test_text_contract_returns_text_and_ledger_row(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(lambda request: fake_text_result("你好，我是本地助手。"))
    gateway = make_gateway(settings, db, fake)
    data = await gateway.complete_text_contract(
        "chat_text",
        {"question": "你好"},
        project_id="p1",
        group_key="smalltalk",
    )
    assert data["text"] == "你好，我是本地助手。"
    assert data["truncated"] is False
    row = model_calls(db)[0]
    assert row.contract_version == "chat_text.text_v1"
    assert row.state == "succeeded"
    assert row.group_key == "smalltalk"
    request = fake.requests[0]
    assert request.mode == "text"
    assert request.tools == []
    assert request.json_schema is None
    assert fake.requests[0].length_recovery is True


async def test_empty_truncated_text_is_model_output_truncated(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(lambda request: fake_text_result("", stop_reason="length"))
    gateway = make_gateway(settings, db, fake)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="p1")
    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    row = model_calls(db)[0]
    assert row.state == "failed"
    assert row.error_code == "MODEL_OUTPUT_TRUNCATED"
    assert row.stop_reason == "length"


async def test_structured_degraded_json_text_is_parsed_and_validated(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    degraded = dataclasses.replace(
        fake_text_result('{"keywords": ["反馈", "学习"]}'),
        degraded="json_text",
    )
    fake = ScriptedFake(lambda request: degraded)
    gateway = make_gateway(settings, db, fake)
    data = await query_rewrite_call(gateway)
    assert data["keywords"] == ["反馈", "学习"]
    assert data["_meta"]["degraded"] == "json_text"
    row = model_calls(db)[0]
    assert row.state == "succeeded"
    assert row.degraded == "json_text"


async def test_json_text_contract_parses_one_object(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    json_text_contract = dataclasses.replace(
        get_contract("query_rewrite"),
        mode="json_text",
        tool_name=None,
        stream=False,
    )
    fake = ScriptedFake(lambda request: fake_text_result('```json\n{"keywords": ["反馈", "学习"]}\n```'))
    gateway = make_gateway(settings, db, fake)
    data = await gateway.complete_text_contract(
        json_text_contract,
        {"question": "反馈如何影响学习？"},
        project_id="p1",
    )
    assert data["keywords"] == ["反馈", "学习"]
    request = fake.requests[0]
    assert request.tools == []
    assert request.json_schema is not None
    row = model_calls(db)[0]
    assert row.state == "succeeded"

    fake_invalid = ScriptedFake(lambda request: fake_text_result("[1, 2, 3]"))
    gateway_invalid = make_gateway(settings, db, fake_invalid)
    with pytest.raises(CoScienceError) as caught:
        await gateway_invalid.complete_text_contract(
            json_text_contract,
            {"question": "反馈如何影响学习？"},
            project_id="p1",
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert model_calls(db)[-1].state == "failed"


async def test_missing_ai_client_is_sidecar_unavailable_without_ledger(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    gateway = ModelGateway(settings, db, "token")
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert model_calls(db) == []


async def test_facade_works_with_the_http_client(tmp_path) -> None:
    settings, db = make_env(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "protocol_version": 1,
                "request_id": body["request_id"],
                "ok": True,
                "result": {
                    "kind": "structured",
                    "arguments": {"keywords": ["反馈", "学习"]},
                    "text": None,
                    "degraded": None,
                    "stop_reason": "toolUse",
                    "tool_name": "submit_keywords",
                    "tool_calls": 1,
                    "agent_steps": 0,
                },
                "usage": {"input": 10, "output": 4, "total_tokens": 14, "cost_usd": 0.0001},
                "model": "served-model",
                "provider": "provider-deepseek",
                "provider_request_id": "req_http",
                "provider_status": 200,
                "request_attempted": True,
                "attempts": 1,
                "latency_ms": 12,
                "config_revision": "cfg_7_a1b2",
                "finish_reason": "toolUse",
            },
        )

    http_client = HttpAiRuntimeClient("http://127.0.0.1:9999", "token", transport=httpx.MockTransport(handler))
    gateway = ModelGateway(settings, db, "token", ai_client=http_client)
    data = await query_rewrite_call(gateway)
    assert data["keywords"] == ["反馈", "学习"]
    row = model_calls(db)[0]
    assert row.provider_mode == "live"
    assert row.provider == "provider-deepseek"
    assert row.ai_request_id.startswith("air_")
    assert row.provider_request_id == "req_http"
    assert row.cost_usd == pytest.approx(0.0001)
    await http_client.close()


async def test_semaphore_is_released_after_failure(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(lambda request: AiRuntimeError("INTERNAL", request_attempted=True, attempts=1))
    gateway = make_gateway(settings, db, fake)
    initial = gateway.semaphore._value
    with pytest.raises(CoScienceError):
        await query_rewrite_call(gateway)
    assert gateway.semaphore._value == initial


SUCCESS_NUMERIC_PATHS = [
    ("usage.input", ("usage", "input")),
    ("usage.output", ("usage", "output")),
    ("usage.cache_read", ("usage", "cache_read")),
    ("usage.cache_write", ("usage", "cache_write")),
    ("usage.reasoning", ("usage", "reasoning")),
    ("usage.total_tokens", ("usage", "total_tokens")),
    ("usage.cost_usd", ("usage", "cost_usd")),
    ("provider_status", ("provider_status",)),
    ("attempts", ("attempts",)),
    ("agent_steps", ("agent_steps",)),
    ("latency_ms", ("latency_ms",)),
]

FAILURE_NUMERIC_PATHS = [
    ("error.usage.input", ("error", "usage", "input")),
    ("error.usage.output", ("error", "usage", "output")),
    ("error.usage.cache_read", ("error", "usage", "cache_read")),
    ("error.usage.cache_write", ("error", "usage", "cache_write")),
    ("error.usage.reasoning", ("error", "usage", "reasoning")),
    ("error.usage.total_tokens", ("error", "usage", "total_tokens")),
    ("error.usage.cost_usd", ("error", "usage", "cost_usd")),
    ("error.provider_status", ("error", "provider_status")),
    ("error.attempts", ("error", "attempts")),
    ("error.latency_ms", ("error", "latency_ms")),
]


@pytest.mark.parametrize(("label", "path"), SUCCESS_NUMERIC_PATHS, ids=[item[0] for item in SUCCESS_NUMERIC_PATHS])
async def test_http_facade_normalizes_huge_success_numerics(tmp_path, label: str, path: tuple[str, ...]) -> None:
    settings, db = make_env(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json=_http_success_envelope(body["request_id"], path, HUGE))

    http_client = HttpAiRuntimeClient("http://127.0.0.1:9999", "token", transport=httpx.MockTransport(handler))
    gateway = ModelGateway(settings, db, "token", ai_client=http_client)
    data = await query_rewrite_call(gateway)
    assert data["keywords"] == ["反馈", "学习"]
    row = model_calls(db)[0]
    assert row.state == "succeeded"
    assert row.finished_at is not None
    _assert_safe_ledger_numbers(row)
    await http_client.close()


@pytest.mark.parametrize(("label", "path"), FAILURE_NUMERIC_PATHS, ids=[item[0] for item in FAILURE_NUMERIC_PATHS])
async def test_http_facade_normalizes_huge_failure_numerics(tmp_path, label: str, path: tuple[str, ...]) -> None:
    settings, db = make_env(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json=_http_failure_envelope(body["request_id"], path, HUGE))

    http_client = HttpAiRuntimeClient("http://127.0.0.1:9999", "token", transport=httpx.MockTransport(handler))
    gateway = ModelGateway(settings, db, "token", ai_client=http_client)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "MODEL_RATE_LIMITED"
    row = model_calls(db)[0]
    assert row.state in {"failed", "unknown"}
    assert row.finished_at is not None
    _assert_safe_ledger_numbers(row)
    await http_client.close()


async def test_finish_bookkeeping_failure_keeps_the_generation_result(tmp_path, monkeypatch) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(
        lambda request: fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")
    )
    gateway = make_gateway(settings, db, fake)
    real = gateway._update_call_once
    calls: list[dict[str, Any]] = []

    def flaky(call_id: str, fields: dict[str, Any]) -> bool:
        calls.append(dict(fields))
        if len(calls) == 1:
            return False
        return real(call_id, fields)

    monkeypatch.setattr(gateway, "_update_call_once", flaky)
    data = await query_rewrite_call(gateway)
    assert data["keywords"] == ["反馈", "学习"]
    row = model_calls(db)[0]
    assert row.state == "succeeded"
    assert row.finished_at is not None
    assert len(calls) == 2
    assert calls[1] == {"state": "succeeded"}


async def test_finish_bookkeeping_failure_does_not_mask_the_runtime_error(tmp_path, monkeypatch) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(
        lambda request: AiRuntimeError(
            "RATE_LIMITED",
            retryable=True,
            request_attempted=True,
            provider_status=429,
            attempts=2,
            latency_ms=1800,
        )
    )
    gateway = make_gateway(settings, db, fake)
    real = gateway._update_call_once
    calls: list[dict[str, Any]] = []

    def flaky(call_id: str, fields: dict[str, Any]) -> bool:
        calls.append(dict(fields))
        if len(calls) == 1:
            return False
        return real(call_id, fields)

    monkeypatch.setattr(gateway, "_update_call_once", flaky)
    with pytest.raises(CoScienceError) as caught:
        await query_rewrite_call(gateway)
    assert caught.value.code == "MODEL_RATE_LIMITED"
    row = model_calls(db)[0]
    assert row.state == "failed"
    assert row.finished_at is not None
    assert calls[1]["state"] == "failed"
    assert calls[1]["error_code"] == "MODEL_RATE_LIMITED"


async def test_real_ledger_write_error_falls_back_to_terminal_state(tmp_path) -> None:
    settings, db = make_env(tmp_path)
    fake = ScriptedFake(
        lambda request: fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")
    )
    gateway = make_gateway(settings, db, fake)
    raised = {"once": False}

    def fail_once(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if statement.lstrip().upper().startswith("UPDATE MODEL_CALLS") and not raised["once"]:
            raised["once"] = True
            raise RuntimeError("simulated ledger write failure")

    event.listen(db.engine, "before_cursor_execute", fail_once)
    try:
        data = await query_rewrite_call(gateway)
    finally:
        event.remove(db.engine, "before_cursor_execute", fail_once)
    assert raised["once"] is True
    assert data["keywords"] == ["反馈", "学习"]
    row = model_calls(db)[0]
    assert row.state == "succeeded"
    assert row.finished_at is not None
