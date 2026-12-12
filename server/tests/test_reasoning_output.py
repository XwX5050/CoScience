"""REASONING: output mapping for reasoning-heavy providers.

Provider wire-format assertions live in the runtime contract tests
(``test_ai_client``/``test_ai_error_mapping``); these tests pin the gateway
behaviour chat and the analysis stages rely on: truncation vs schema violation,
stage-specific reasoning effort, visible partial text and ledger usage.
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

CHAT_ARGUMENTS = {"answer_status": "answered", "statements": [], "uncertainties": []}


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        mode="mock",
        llm_model="deepseek-v4.1-flash",
        llm_reasoning_effort="max",
        llm_max_output_tokens=4000,
    )


@pytest.fixture()
def runtime(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj", name="项目"))
    yield settings, db
    db.dispose()


class _ResultFake(FakeAiRuntimeClient):
    """Queue one scripted result/error per generated request."""

    def __init__(self, outcome: Any) -> None:
        super().__init__(mode="mock")
        self.outcome = outcome

    async def generate(self, request: Any, **kwargs: Any) -> Any:
        if self.outcome is not None:
            if isinstance(self.outcome, AiRuntimeError):
                self.queue(request.request_id, error=self.outcome)
            else:
                self.queue(request.request_id, result=self.outcome)
        return await super().generate(request, **kwargs)


def _gateway(settings: Settings, db: Database, outcome: Any) -> ModelGateway:
    return ModelGateway(settings, db, "token", ai_client=_ResultFake(outcome))


def _text_error(code: str, **kwargs: Any) -> AiRuntimeError:
    return AiRuntimeError(code, detail=kwargs.pop("detail", {}), request_attempted=True, **kwargs)


def _rows(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.execute(select(ModelCall).order_by(ModelCall.created_at)).scalars().all())


async def test_length_without_text_is_truncation_and_keeps_usage(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(
        settings,
        db,
        _text_error(
            "LENGTH",
            usage=AiUsage(input=5000, output=4000, total_tokens=9000),
            attempts=2,
            latency_ms=40,
        ),
    )

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    rows = _rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert (row.state, row.error_code) == ("failed", "MODEL_OUTPUT_TRUNCATED")
    assert (row.tokens_in, row.tokens_out) == (5000, 4000)
    assert row.attempt_count == 2


async def test_reasoning_only_text_is_not_the_final_answer(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(settings, db, fake_text_result("", stop_reason="stop"))

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "empty_response"
    assert "internal chain of thought" not in caught.value.message


async def test_final_text_is_preferred_over_any_partial_stream(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(settings, db, fake_text_result("你好！我是 CoScience。"))
    seen: list[str] = []

    data = await gateway.complete_text_contract(
        "chat_text",
        {"question": "你好"},
        project_id="prj",
        on_text_delta=lambda delta: seen.append(delta) or True,
    )

    assert data["text"] == "你好！我是 CoScience。"
    assert data["truncated"] is False


async def test_truncated_text_keeps_the_visible_partial(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(settings, db, fake_text_result("已经生成的前缀", stop_reason="length"))

    data = await gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="prj")

    assert data["text"] == "已经生成的前缀"
    assert data["truncated"] is True


@pytest.mark.parametrize(
    ("stage", "expected_effort"),
    [
        ("paper_card", "low"),
        ("matrix", "low"),
        ("chat", "max"),
        ("understanding", "max"),
        ("query_rewrite", ""),
        ("materials", "max"),
        ("report", "max"),
    ],
)
async def test_contract_reasoning_effort_is_stage_specific(runtime, stage, expected_effort) -> None:
    settings, db = runtime
    fake = _ResultFake(_text_error("TIMEOUT"))
    gateway = ModelGateway(settings, db, "token", ai_client=fake)

    with pytest.raises(CoScienceError):
        if stage in {"chat", "understanding"}:
            await gateway.run_agent(
                stage,
                {"question": "q", "evidence": []},
                alias_map={},
                project_id="prj",
                stream=stage == "chat",
            )
        else:
            await gateway.complete_structured(
                stage,
                {"question": "q", "document_id": "doc1"},
                alias_map={},
                project_id="prj",
            )

    assert fake.requests[0].reasoning == expected_effort


async def test_empty_user_effort_is_kept_for_a_plain_chat(runtime) -> None:
    settings, db = runtime
    settings = settings.model_copy(update={"llm_reasoning_effort": ""})
    fake = _ResultFake(_text_error("TIMEOUT"))
    gateway = ModelGateway(settings, db, "token", ai_client=fake)

    with pytest.raises(CoScienceError):
        await gateway.run_agent("chat", {"question": "q", "evidence": []}, alias_map={}, project_id="prj", stream=True)
    with pytest.raises(CoScienceError):
        await gateway.complete_structured("paper_card", {"document_id": "doc1"}, alias_map={}, project_id="prj")

    assert fake.requests[0].reasoning == ""
    assert fake.requests[1].reasoning == "low"


async def test_agent_without_tool_arguments_is_a_schema_violation(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(settings, db, fake_text_result("我直接回答，没有调用工具。"))

    with pytest.raises(CoScienceError) as caught:
        await gateway.run_agent("chat", {"question": "q", "evidence": []}, alias_map={}, project_id="prj", stream=False)

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "tool_not_called"


async def test_chat_structured_result_is_validated_by_the_contract(runtime) -> None:
    settings, db = runtime
    gateway = _gateway(settings, db, fake_structured_result(CHAT_ARGUMENTS, tool_name="submit_answer"))

    data = await gateway.run_agent(
        "chat",
        {"question": "q", "evidence": []},
        alias_map={},
        project_id="prj",
        stream=True,
    )

    assert data["answer_status"] == "answered"
    assert data["_meta"]["contract_version"] == "chat.agent_v1"
