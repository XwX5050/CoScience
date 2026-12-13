"""Review-round edge cases for the gateway deadline mapping and Mock stub.

Provider wire headers and adapter-level error parsing are gone with the legacy
kernel; the remaining review regressions are the deadline-vs-timeout mapping at
the gateway ledger boundary and malformed Mock ``messages`` answering 400.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project


def _settings(tmp_path) -> Settings:
    return Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="test-model",
    )


def _gateway(tmp_path, error: AiRuntimeError) -> tuple[ModelGateway, Database]:
    settings = _settings(tmp_path)
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="project-1", name="项目"))

    class _Scripted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            self.queue(request.request_id, error=error)
            return await super().generate(request, **kwargs)

    return ModelGateway(settings, db, "token", ai_client=_Scripted(mode="mock")), db


def _model_calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.execute(select(ModelCall)).scalars().all())


@pytest.mark.asyncio
async def test_deadline_limited_timeout_maps_to_deadline_exceeded(tmp_path) -> None:
    gateway, db = _gateway(
        tmp_path,
        AiRuntimeError("TIMEOUT", detail={}, request_attempted=True, attempts=1),
    )
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_structured(
            "query_rewrite",
            {"question": "反馈如何影响学习？"},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) + dt.timedelta(milliseconds=250),
        )
    assert caught.value.code == "DEADLINE_EXCEEDED"
    rows = _model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "DEADLINE_EXCEEDED"
    assert rows[0].state == "unknown"


@pytest.mark.asyncio
async def test_ordinary_timeout_keeps_model_timeout(tmp_path) -> None:
    gateway, db = _gateway(
        tmp_path,
        AiRuntimeError("TIMEOUT", detail={}, request_attempted=True, attempts=1),
    )
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_structured(
            "query_rewrite",
            {"question": "反馈如何影响学习？"},
            alias_map={},
            project_id="project-1",
        )
    assert caught.value.code == "MODEL_TIMEOUT"
    rows = _model_calls(db)
    assert len(rows) == 1
    assert rows[0].error_code == "MODEL_TIMEOUT"
    assert rows[0].state == "failed"


@pytest.mark.asyncio
async def test_timeout_with_non_truncating_deadline_keeps_model_timeout(tmp_path) -> None:
    gateway, _db = _gateway(
        tmp_path,
        AiRuntimeError("TIMEOUT", detail={}, request_attempted=True, attempts=1),
    )
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_structured(
            "query_rewrite",
            {"question": "反馈如何影响学习？"},
            alias_map={},
            project_id="project-1",
            deadline_at=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30),
        )
    assert caught.value.code == "MODEL_TIMEOUT"


# ---------------------------------------------------------------------------
# Mock stub message-shape validation
# ---------------------------------------------------------------------------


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
async def test_mock_valid_messages_still_respond() -> None:
    response = await _post_mock([{"role": "system", "content": "rule"}, _valid_user_message()])
    assert response.status_code == 200, response.text
    payload = json.loads(response.json()["choices"][0]["message"]["content"])
    assert isinstance(payload, dict)
