"""MODEL01: truncation recovery is a runtime contract, not a Python retry.

The AI runtime owns provider retries, length recovery and reasoning-channel
extraction. These tests pin the Python half of that boundary:

* a text/agent request asks the runtime for one bounded length recovery and
  never loops in Python;
* a terminal ``LENGTH`` error still maps to ``MODEL_OUTPUT_TRUNCATED`` and keeps
  the billed usage/attempts in the ledger;
* a reasoning-only or otherwise empty answer is a schema violation, not text;
* cancellation and other failures are terminal after exactly one request.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.ai.client import AiRuntimeError, AiUsage, FakeAiRuntimeClient, fake_structured_result, fake_text_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        mode="mock",
        llm_model="deepseek-v4.1-flash",
        llm_reasoning_effort="max",
        llm_max_output_tokens=4000,
    )


def _gateway(tmp_path, outcome: Any) -> tuple[ModelGateway, FakeAiRuntimeClient, Database]:
    settings = _settings(tmp_path)
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj", name="项目"))

    class _Scripted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            if isinstance(outcome, AiRuntimeError):
                self.queue(request.request_id, error=outcome)
            elif callable(outcome):
                self.queue(request.request_id, result=outcome())
            else:
                self.queue(request.request_id, result=outcome)
            return await super().generate(request, **kwargs)

    fake = _Scripted(mode="mock")
    return ModelGateway(settings, db, "token", ai_client=fake), fake, db


def _rows(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.execute(select(ModelCall).order_by(ModelCall.created_at)).scalars().all())


async def test_text_request_asks_the_runtime_for_one_bounded_length_recovery(tmp_path) -> None:
    gateway, fake, db = _gateway(tmp_path, fake_text_result("你好！我是 CoScience。"))

    data = await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert data["text"] == "你好！我是 CoScience。"
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request.length_recovery is True
    assert request.max_retries == 1
    assert request.mode == "text"
    assert len(_rows(db)) == 1


async def test_length_error_is_truncation_and_keeps_billed_usage(tmp_path) -> None:
    gateway, fake, db = _gateway(
        tmp_path,
        AiRuntimeError(
            "LENGTH",
            usage=AiUsage(input=5000, output=4000, total_tokens=9000),
            attempts=2,
            latency_ms=40,
            request_attempted=True,
        ),
    )

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert len(fake.requests) == 1
    row = _rows(db)[0]
    assert (row.state, row.error_code) == ("failed", "MODEL_OUTPUT_TRUNCATED")
    assert (row.tokens_in, row.tokens_out) == (5000, 4000)
    assert row.attempt_count == 2


async def test_research_agent_length_error_is_truncation_with_usage(tmp_path) -> None:
    gateway, fake, db = _gateway(
        tmp_path,
        AiRuntimeError(
            "LENGTH",
            usage=AiUsage(input=120, output=800),
            attempts=2,
            request_attempted=True,
        ),
    )

    with pytest.raises(CoScienceError) as caught:
        await gateway.run_agent(
            "chat",
            {"question": "P1 的样本量是多少？", "evidence": []},
            alias_map={},
            project_id="prj",
            stream=False,
        )

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert len(fake.requests) == 1
    assert fake.requests[0].mode == "agent"
    row = _rows(db)[0]
    assert (row.tokens_in, row.tokens_out) == (120, 800)
    assert row.attempt_count == 2


async def test_reasoning_only_empty_answer_is_not_promoted_to_text(tmp_path) -> None:
    gateway, fake, db = _gateway(tmp_path, fake_text_result("", stop_reason="stop"))

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "empty_response"
    assert len(fake.requests) == 1
    assert _rows(db)[0].state == "failed"


async def test_visible_partial_text_survives_a_terminal_truncation(tmp_path) -> None:
    gateway, _fake, db = _gateway(tmp_path, fake_text_result("已经生成的前缀", stop_reason="length"))

    data = await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert data["text"] == "已经生成的前缀"
    assert data["truncated"] is True
    assert _rows(db)[0].state == "succeeded"


async def test_schema_failure_is_terminal_after_one_runtime_request(tmp_path) -> None:
    gateway, fake, db = _gateway(
        tmp_path,
        AiRuntimeError("INVALID_JSON", detail={"reason": "invalid_json"}, attempts=1, request_attempted=True),
    )

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_structured("query_rewrite", {"question": "反馈"}, alias_map={}, project_id="prj")

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert len(fake.requests) == 1
    assert _rows(db)[0].state == "failed"


async def test_cancelled_runtime_error_is_terminal_after_one_request(tmp_path) -> None:
    gateway, fake, db = _gateway(
        tmp_path,
        AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True),
    )

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert caught.value.code == "CANCELLED"
    assert len(fake.requests) == 1
    row = _rows(db)[0]
    assert (row.state, row.error_code) == ("cancelled", "CANCELLED")


async def test_structured_result_is_validated_by_the_contract(tmp_path) -> None:
    gateway, _fake, _db = _gateway(
        tmp_path,
        fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords"),
    )

    data = await gateway.complete_structured(
        "query_rewrite",
        {"question": "反馈如何影响学习？"},
        alias_map={},
        project_id="prj",
    )

    assert data["keywords"] == ["反馈", "学习"]
