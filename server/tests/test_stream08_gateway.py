"""STREAM08: gateway delegation, streaming callbacks and ledger.

The provider wire protocol now belongs to the AI runtime; these tests pin the
gateway behaviours chat and the analysis stages rely on: one contract request
per call, streamed preview deltas, the final result as authority, cancellation
mapping and one ledger row per call.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from sqlalchemy import select

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result, fake_text_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, ModelCall, Project


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="fake-model",
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_stream", name="stream"))
    fake = FakeAiRuntimeClient(mode="mock")
    gateway = ModelGateway(settings, db, "token", ai_client=fake)
    try:
        yield gateway, fake, db
    finally:
        db.dispose()


def _calls(db: Database) -> list[ModelCall]:
    with db.session() as session:
        return list(session.execute(select(ModelCall)).scalars().all())


@pytest.mark.asyncio
async def test_complete_text_streams_final_text_and_records_one_ledger_row(runtime) -> None:
    gateway, _fake, db = runtime
    seen: list[str] = []
    scratch = fake_text_result("你好！我是 CoScience。")

    class _Scripted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            self.queue(request.request_id, text_deltas=("你好", "！我是", " CoScience。"), result=scratch)
            return await super().generate(request, **kwargs)

    gateway = ModelGateway(gateway.settings, db, "token", ai_client=_Scripted(mode="mock"))

    data = await gateway.complete_text(
        stage="chat_text",
        payload={"question": "你好"},
        project_id="prj_stream",
        on_text_delta=lambda fragment: seen.append(fragment) or True,
    )

    assert data["text"] == "你好！我是 CoScience。"
    assert data["truncated"] is False
    assert seen == ["你好", "！我是", " CoScience。"]
    request = gateway.ai_client.requests[0]
    assert (request.stage, request.contract_version, request.mode) == ("chat_text", "chat_text.text_v1", "text")
    rows = _calls(db)
    assert len(rows) == 1
    assert rows[0].state == "succeeded"
    assert rows[0].contract_version == "chat_text.text_v1"


@pytest.mark.asyncio
async def test_complete_json_delegates_structured_contract(runtime) -> None:
    gateway, fake, db = runtime

    class _Scripted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            self.queue(
                request.request_id,
                result=fake_structured_result({"keywords": ["反馈", "学习"]}, tool_name="submit_keywords"),
            )
            return await super().generate(request, **kwargs)

    gateway = ModelGateway(gateway.settings, db, "token", ai_client=_Scripted(mode="mock"))
    data = await gateway.complete_json(
        stage="query_rewrite",
        payload={"question": "反馈如何影响学习？", "research_direction": "教育"},
        alias_map={},
        project_id="prj_stream",
    )

    assert data["keywords"] == ["反馈", "学习"]
    request = gateway.ai_client.requests[0]
    assert (request.stage, request.contract_version, request.mode) == (
        "query_rewrite",
        "query_rewrite.tool_v1",
        "structured",
    )
    rows = _calls(db)
    assert len(rows) == 1 and rows[0].state == "succeeded"


@pytest.mark.asyncio
async def test_complete_json_delegates_agent_contract(runtime) -> None:
    gateway, _fake, db = runtime

    class _Scripted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            self.queue(
                request.request_id,
                result=fake_structured_result(
                    {"answer_status": "answered", "statements": [], "uncertainties": []},
                    tool_name="submit_answer",
                ),
            )
            return await super().generate(request, **kwargs)

    gateway = ModelGateway(gateway.settings, db, "token", ai_client=_Scripted(mode="mock"))
    data = await gateway.complete_json(
        stage="chat",
        payload={"question": "主要结论是什么？", "evidence": []},
        alias_map={},
        project_id="prj_stream",
        on_text_delta=lambda _fragment: True,
        on_text_reset=lambda: None,
    )

    assert data["answer_status"] == "answered"
    assert data["_meta"]["contract_version"] == "chat.agent_v1"
    assert gateway.ai_client.requests[0].mode == "agent"


@pytest.mark.asyncio
async def test_cancelled_runtime_error_marks_the_ledger_cancelled(runtime) -> None:
    gateway, _fake, db = runtime

    class _Aborted(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            self.queue(
                request.request_id,
                error=AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True),
            )
            return await super().generate(request, **kwargs)

    gateway = ModelGateway(gateway.settings, db, "token", ai_client=_Aborted(mode="mock"))
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj_stream")

    assert caught.value.code == "CANCELLED"
    rows = _calls(db)
    assert len(rows) == 1
    assert rows[0].state == "cancelled"
    assert rows[0].error_code == "CANCELLED"


@pytest.mark.asyncio
async def test_preflight_deadline_sends_no_request_and_writes_no_intent(runtime) -> None:
    gateway, fake, db = runtime
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(
            stage="chat_text",
            payload={"question": "你好"},
            project_id="prj_stream",
            deadline_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
        )

    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert fake.requests == []
    assert _calls(db) == []


@pytest.mark.asyncio
async def test_cancelled_before_dispatch_never_calls_the_runtime(runtime) -> None:
    gateway, fake, db = runtime
    cancel_event = asyncio.Event()
    cancel_event.set()
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(
            stage="chat_text",
            payload={"question": "你好"},
            project_id="prj_stream",
            cancel_event=cancel_event,
        )

    assert caught.value.code == "CANCELLED"
    assert fake.requests == []
    assert _calls(db) == []
