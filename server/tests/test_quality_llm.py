"""Correctness probes for the call ledger and Mock fidelity.

Provider transport, header purity, supplier error mapping and response-shape
validation are runtime contract tests now. What remains here is the Python
ledger's failure isolation (a broken finalize must not lose or replace the
result) and the deterministic Mock builders the offline Fake runtime uses.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm import mock_responses
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project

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


def _settings(tmp_path: pathlib.Path, **overrides: Any) -> Settings:
    return Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="test-model",
        **overrides,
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


# ---------------------------------------------------------------------------
# semaphore/cancellation race and ledger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_queued_call_cancels_immediately_and_ledger_says_cancelled(tmp_path: pathlib.Path) -> None:
    settings = _settings(tmp_path, llm_max_concurrency=1)
    fake = FakeAiRuntimeClient(mode="mock")
    gateway, db = _make_gateway(settings, fake)
    await gateway.semaphore.acquire()

    cancel_event = asyncio.Event()
    task = asyncio.create_task(
        gateway.complete_text(
            stage="chat_text",
            payload={"question": "你好"},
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
    assert fake.requests == []
    # Design §9.3 writes the intent only after the semaphore is acquired, so a
    # call cancelled while queued never looks "possibly billed".
    assert _model_calls(db) == []

    gateway.semaphore.release()
    assert gateway.semaphore._value == 1, "the queued acquire must not leak a permit"


# ---------------------------------------------------------------------------
# ledger finalisation is best-effort
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_success_response_survives_failed_ledger_finalize(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")
    result = fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords")
    original_generate = fake.generate

    async def generate(request, **kwargs):
        fake.queue(request.request_id, result=result)
        return await original_generate(request, **kwargs)

    monkeypatch.setattr(fake, "generate", generate)
    gateway, db = _make_gateway(settings, fake)
    original_session = db.session
    calls = {"count": 0}

    def flaky_session():
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("ledger-finalize-broken")
        return original_session()

    monkeypatch.setattr(db, "session", flaky_session)
    data = await gateway.complete_structured(
        "query_rewrite",
        {"question": "反馈如何影响学习？"},
        alias_map={},
        project_id="project-1",
    )
    assert data["keywords"] == ["反馈", "学习"]
    assert data["_meta"]["model_id"] == result.model
    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_original_error_survives_failed_ledger_finalize(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    fake = FakeAiRuntimeClient(mode="mock")
    original_generate = fake.generate

    async def generate(request, **kwargs):
        fake.queue(
            request.request_id,
            error=AiRuntimeError("INVALID_JSON", detail={"reason": "invalid_json"}, request_attempted=True),
        )
        return await original_generate(request, **kwargs)

    monkeypatch.setattr(fake, "generate", generate)
    gateway, db = _make_gateway(settings, fake)
    original_session = db.session
    calls = {"count": 0}

    def flaky_session():
        calls["count"] += 1
        if calls["count"] >= 2:
            raise RuntimeError("ledger-finalize-broken")
        return original_session()

    monkeypatch.setattr(db, "session", flaky_session)
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="project-1")
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"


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
