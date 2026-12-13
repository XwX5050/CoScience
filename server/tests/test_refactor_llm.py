"""LLM gateway/refactor regressions.

Provider transport, header purity, supplier error mapping and protocol response
shapes are runtime contract tests now. These tests pin the remaining Python
gateway responsibilities: the runtime request carries no provider secret or
Mock-only field, deadlines preflight before an intent, unexpected client errors
stay generic, and the Mock stub keeps its input validation.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app import observability
from app.ai.client import FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project


def _settings(tmp_path: pathlib.Path) -> Settings:
    return Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="test-model",
    )


def _make_gateway(settings: Settings, fake: FakeAiRuntimeClient) -> tuple[ModelGateway, Database]:
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="project-1", name="项目"))
    return ModelGateway(settings, db, "handshake-token-xyz", ai_client=fake), db


def _model_calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.execute(select(ModelCall)).scalars().all())


def _queue_rewrite(fake: FakeAiRuntimeClient) -> None:
    original_generate = fake.generate

    async def generate(request, **kwargs):
        fake.queue(
            request.request_id,
            result=fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords"),
        )
        return await original_generate(request, **kwargs)

    fake.generate = generate  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_runtime_request_carries_no_provider_secret_or_mock_field(tmp_path: pathlib.Path) -> None:
    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")
    _queue_rewrite(fake)
    gateway, _db = _make_gateway(settings, fake)

    await gateway.complete_structured(
        "query_rewrite",
        {"question": "反馈如何影响学习？"},
        alias_map={},
        project_id="project-1",
        fault="bad_alias",
    )

    request = fake.requests[0]
    body = request.body()
    rendered = json.dumps(body, ensure_ascii=False).lower()
    assert body["metadata"]["fault"] == "bad_alias"
    assert "authorization" not in rendered
    assert "api_key" not in rendered
    assert "x-mock-fault" not in rendered
    assert "coscience_mock" not in rendered
    assert "handshake-token-xyz" not in rendered
    assert body["system_prompt"]
    assert body["contract_version"] == "query_rewrite.tool_v1"


@pytest.mark.asyncio
async def test_preflight_deadline_sends_no_request_and_writes_no_intent(tmp_path: pathlib.Path) -> None:
    import datetime as dt

    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")
    gateway, db = _make_gateway(settings, fake)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_structured(
            "query_rewrite",
            {"question": "反馈如何影响学习？"},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
        )
    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert fake.requests == []
    assert _model_calls(db) == []


@pytest.mark.asyncio
async def test_unexpected_client_error_is_generic_and_ledgered(tmp_path: pathlib.Path) -> None:
    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")

    async def explode(*_args, **_kwargs):
        raise RuntimeError("boom-internal-marker")

    fake.generate = explode  # type: ignore[method-assign]
    gateway, db = _make_gateway(settings, fake)
    logger = observability.JsonlLogger(tmp_path / "logs")
    original_logger = observability._LOGGER
    observability._LOGGER = logger
    try:
        with pytest.raises(CoScienceError) as caught:
            await gateway.complete_structured(
                "query_rewrite",
                {"question": "反馈如何影响学习？"},
                alias_map={},
                project_id="project-1",
            )
    finally:
        observability._LOGGER = original_logger

    error = caught.value
    assert error.code == "INTERNAL_ERROR"
    assert error.detail == {"stage": "query_rewrite"}
    rendered = json.dumps(error.to_problem(), ensure_ascii=False)
    assert "boom-internal-marker" not in rendered
    assert "RuntimeError" not in rendered
    assert "Traceback" not in rendered

    records = [
        json.loads(line)
        for line in (tmp_path / "logs" / "sidecar.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    unexpected = [record for record in records if record.get("event") == "model.contract_unexpected_error"]
    assert unexpected, "未预期异常必须写入服务端日志"
    assert "RuntimeError: boom-internal-marker" in unexpected[-1]["error"]
    rows = _model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "INTERNAL_ERROR"


def test_unknown_stage_never_reaches_the_runtime(tmp_path: pathlib.Path) -> None:
    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")
    gateway, db = _make_gateway(settings, fake)
    with pytest.raises(ValueError):
        import asyncio

        asyncio.run(
            gateway.complete_json(
                stage="not_a_stage",
                payload={},
                alias_map={},
                project_id="project-1",
            )
        )
    assert fake.requests == []
    assert _model_calls(db) == []


# ---------------------------------------------------------------------------
# Mock stub input validation
# ---------------------------------------------------------------------------


async def _post_mock(payload: dict[str, Any] | bytes) -> httpx.Response:
    from fastapi import FastAPI

    from app.api.mock_stub import router

    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        if isinstance(payload, bytes):
            return await client.post(
                "/mock/v1/chat/completions",
                content=payload,
                headers={"content-type": "application/json"},
            )
        return await client.post("/mock/v1/chat/completions", json={"model": "coscience-mock-1", "messages": payload})


@pytest.mark.asyncio
async def test_mock_unrecognized_request_returns_400() -> None:
    response = await _post_mock([{"role": "user", "content": "please answer"}])
    assert response.status_code == 400, response.text
    assert "error" in response.json()


@pytest.mark.asyncio
async def test_mock_malformed_json_body_returns_400() -> None:
    response = await _post_mock(b"{not-json")
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_mock_unknown_stage_returns_400() -> None:
    response = await _post_mock(
        [
            {
                "role": "user",
                "content": json.dumps({"task": "not_a_stage", "payload": {}}),
            }
        ]
    )
    assert response.status_code == 400, response.text
    assert "error" in response.json()


def test_llm_helper_entry_points_are_stable() -> None:
    """Cancellation and pre-flight helpers stay importable; legacy modules do not."""
    import importlib

    from app.llm.cancellation import acquire_with_cancel, run_with_cancel
    from app.llm.validation import normalized_reasoning_effort, validate_request_params

    assert all(
        callable(item)
        for item in (run_with_cancel, acquire_with_cancel, normalized_reasoning_effort, validate_request_params)
    )
    for legacy in ("app.llm.adapters", "app.llm.transport", "app.llm.streaming"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(legacy)


def test_production_sources_have_no_legacy_provider_kernel() -> None:
    """The W4 audit: no provider transport, secret setting or JSON-repair path."""
    app_dir = pathlib.Path(__file__).resolve().parents[1] / "app"
    forbidden = (
        "legacy_json",
        "COSCIENCE_AI_CONTRACT_",
        "llm_api_key",
        "llm_headers",
        "COSCIENCE_LLM_API_KEY",
        "COSCIENCE_LLM_HEADERS",
        "app.llm.adapters",
        "app.llm.transport",
        "app.llm.streaming",
        "_parse_json",
    )
    hits: list[str] = []
    for path in app_dir.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for marker in forbidden:
            if marker in source:
                hits.append(f"{path.relative_to(app_dir)}: {marker}")
    assert hits == []

    for deleted in ("adapters.py", "transport.py", "streaming.py"):
        assert not (app_dir / "llm" / deleted).exists(), deleted

    for path in (app_dir / "llm").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "httpx" not in source, path
        assert "Authorization" not in source, path
        assert "x-api-key" not in source, path
        assert "不是合法 JSON 对象。请只输出" not in path.read_text(encoding="utf-8"), path


def test_live_runtime_env_docs_use_the_canonical_full_names() -> None:
    """README, benchmark guidance and .env.example must name the variables Python reads."""
    root = pathlib.Path(__file__).resolve().parents[2]
    for relative in ("README.md", "scripts/benchmark.py", ".env.example"):
        text = (root / relative).read_text(encoding="utf-8")
        assert "COSCIENCE_AI_RUNTIME_BASE_URL" in text, relative
        assert "COSCIENCE_AI_RUNTIME_TOKEN" in text, relative
        assert "COSCIENCE_AI_BASE_URL" not in text, relative
        assert "COSCIENCE_AI_TOKEN" not in text, relative

    env_example = (root / ".env.example").read_text(encoding="utf-8")
    assert "COSCIENCE_AI_RUNTIME_CONFIG_REVISION" in env_example
    assert "COSCIENCE_LLM_API_KEY" not in env_example
    assert "COSCIENCE_LLM_HEADERS" not in env_example
    assert "钥匙串" in env_example
