"""HISTORY05: bounded conversation context keeps the first convention.

The pre-fix reproduction was: a 202-message conversation whose first user
message defined ``ALPHA-UNIQUE`` produced a summary that only covered seq
199-204 (808 characters) and never contained ``ALPHA-UNIQUE``.  The old code
took the last 12 rows, then the last 6, truncated each to 200 characters and
the total to 1,200 -- after the current user message and streaming assistant
placeholder had already consumed two of those rows.

These tests keep the reproduction and pin the replacement contract:

* the first user message is always represented;
* recent *complete* turns are filled newest-first within a total budget;
* one message is bounded separately from the total;
* the current user message and streaming placeholder never enter the summary;
* query rewrite and smalltalk receive the same bounded history.
"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Database
from app.ids import new_id
from app.models import Block, Conversation, Document, Evidence, Message, Page, ParseRun, Project
from app.services import chat as chat_service
from app.services import query_rewrite as rewrite_service
from app.services.cancellation import cancellations

CONVERSATION_ID = "cnv_history05_context"
FIRST_CONVENTION = "ALPHA-UNIQUE 约定：本项目把反馈称为“逐步脚手架”。"


@pytest.fixture()
def db(tmp_path: pathlib.Path) -> Database:
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)
    database = Database(settings)
    database.migrate()
    yield database
    database.dispose()


class _Gateway:
    """Records every model call and returns stage-shaped canned payloads."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def _record(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> str:
        stage = contract if isinstance(contract, str) else contract.stage
        self.calls.append({"stage": stage, "payload": payload, **kwargs})
        return stage

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = self._record(contract, payload, **kwargs)
        if stage == "query_rewrite":
            return {"keywords": ["feedback"], "_meta": {"model_call_id": "mc_rewrite", "provider_mode": "mock"}}
        raise AssertionError(f"unexpected structured stage: {stage}")

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self._record(contract, payload, **kwargs)
        return {"statements": [], "_meta": {"model_call_id": "mc_chat", "provider_mode": "mock"}}

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self._record(contract, payload, **kwargs)
        return {
            "text": "你好！我是 CoScience。",
            "_meta": {"model_call_id": "mc_smalltalk", "provider_mode": "mock"},
            "attempts": 1,
        }

    def call_for(self, stage: str) -> dict[str, Any]:
        return next(call for call in self.calls if call["stage"] == stage)


async def _execute(db: Database, gateway: _Gateway, turn_id: str) -> dict[str, Any]:
    try:
        return await chat_service._run_turn(db, gateway, db.settings, turn_id)
    finally:
        cancellations.remove(turn_id)


def _add_conversation(session: Session, conversation_id: str = CONVERSATION_ID) -> None:
    session.add(
        Conversation(
            id=conversation_id,
            project_id=None,
            title="202 条消息的会话",
            scope_json={"project_id": None},
        )
    )
    session.flush()


def _add_history(session: Session, conversation_id: str = CONVERSATION_ID, turns: int = 101) -> None:
    for index in range(1, turns + 1):
        user_seq = index * 2 - 1
        assistant_seq = index * 2
        user_text = FIRST_CONVENTION if index == 1 else f"第 {index} 轮用户问题"
        assistant_text = f"第 {index} 轮回答"
        session.add(
            Message(
                id=f"msg_u{index:03d}",
                conversation_id=conversation_id,
                seq=user_seq,
                role="user",
                status="complete",
                content_json={"text": user_text},
            )
        )
        session.add(
            Message(
                id=f"msg_a{index:03d}",
                conversation_id=conversation_id,
                seq=assistant_seq,
                role="assistant",
                status="complete",
                content_json={"text": assistant_text},
                run_id=f"run_old_{index}",
            )
        )
    session.flush()


def _add_project_with_evidence(session: Session) -> tuple[str, Document, Evidence]:
    project = Project(id="prj_history05", name="反馈研究")
    session.add(project)
    session.flush()
    document = Document(
        id=new_id("doc"),
        project_id=project.id,
        paper_no="P1",
        title="反馈与学习",
        file_sha256="0" * 64,
        stored_path="/tmp/feedback.pdf",
    )
    session.add(document)
    session.flush()
    parse_run = ParseRun(id=new_id("pr"), document_id=document.id, status="succeeded")
    session.add(parse_run)
    session.flush()
    page = Page(id=new_id("pg"), document_id=document.id, parse_run_id=parse_run.id, pdf_page_index=0)
    session.add(page)
    session.flush()
    block = Block(id=new_id("blk"), document_id=document.id, page_id=page.id, page_index=0, block_no=1, text="body")
    session.add(block)
    session.flush()
    evidence = Evidence(
        id=new_id("EV"),
        project_id=project.id,
        document_id=document.id,
        block_id=block.id,
        page_id=page.id,
        page_index=0,
        quote_raw="feedback improves learning",
        quote_norm="feedback improves learning",
        quote_hash="0" * 64,
        state="active",
    )
    session.add(evidence)
    session.flush()
    return project.id, document, evidence


async def test_research_payload_keeps_first_convention_and_excludes_current_turn(db: Database) -> None:
    with db.session() as session:
        project_id, document, evidence = _add_project_with_evidence(session)
        conversation = Conversation(
            id=CONVERSATION_ID,
            project_id=project_id,
            title="长期项目对话",
            scope_json={"project_id": project_id},
        )
        session.add(conversation)
        session.flush()
        _add_history(session)

    question = "“逐步脚手架”在 feedback 研究中指什么？"
    turn = chat_service.create_turn(
        db,
        conversation_id=CONVERSATION_ID,
        question=question,
        project_id=project_id,
        scope={"document_ids": [document.id], "evidence_ids": [evidence.id]},
    )
    gateway = _Gateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    summary = gateway.call_for("chat")["payload"]["conversation_summary"]
    assert "ALPHA-UNIQUE" in summary
    assert "第 101 轮回答" in summary
    assert question not in summary
    assert "正在检索本地证据" not in summary
    assert len(summary) <= chat_service.HISTORY_TOTAL_MAX_CHARS

    rewrite_payload = gateway.call_for("query_rewrite")["payload"]
    assert rewrite_payload["conversation_summary"] == summary


def test_first_convention_survives_when_it_is_a_recent_candidate_and_budget_is_short(db: Database) -> None:
    """The first user may be inside the recent candidate set but outside the
    turns the budget can actually fit; the convention must still be present
    exactly once."""
    with db.session() as session:
        _add_conversation(session)
        for index in range(1, 13):
            user_text = (
                "第 1 轮用户 ALPHA-UNIQUE " + ("U" * 5000)
                if index == 1
                else f"第 {index} 轮用户 " + ("U" * 5000)
            )
            session.add(
                Message(
                    id=f"msg_budget_u{index:02d}",
                    conversation_id=CONVERSATION_ID,
                    seq=index * 2 - 1,
                    role="user",
                    status="complete",
                    content_json={"text": user_text},
                )
            )
            session.add(
                Message(
                    id=f"msg_budget_a{index:02d}",
                    conversation_id=CONVERSATION_ID,
                    seq=index * 2,
                    role="assistant",
                    status="complete",
                    content_json={"text": f"第 {index} 轮回答 " + ("A" * 5000)},
                    run_id=f"run_budget_{index}",
                )
            )
        session.add(
            Message(
                id="msg_budget_current_user",
                conversation_id=CONVERSATION_ID,
                seq=25,
                role="user",
                status="complete",
                content_json={"text": "当前问题"},
            )
        )
        session.add(
            Message(
                id="msg_budget_current_assistant",
                conversation_id=CONVERSATION_ID,
                seq=26,
                role="assistant",
                status="streaming",
                content_json={"text": "正在生成回答"},
            )
        )
        session.flush()

    with db.session() as session:
        summary = chat_service.build_conversation_context(
            session, CONVERSATION_ID, current_message_id="msg_budget_current_assistant"
        )

    assert "ALPHA-UNIQUE" in summary
    assert summary.count("ALPHA-UNIQUE") == 1
    assert summary.count("第 1 轮用户") == 1
    assert summary.count("第 1 轮回答") == 1
    assert "第 12 轮回答" in summary
    assert "第 10 轮回答" not in summary
    assert "当前问题" not in summary
    assert "正在生成回答" not in summary
    assert len(summary) <= chat_service.HISTORY_TOTAL_MAX_CHARS


async def test_context_budget_truncates_long_messages_and_prefers_complete_turns(db: Database) -> None:
    with db.session() as session:
        project_id, document, evidence = _add_project_with_evidence(session)
        session.add(
            Conversation(
                id=CONVERSATION_ID,
                project_id=project_id,
                title="长消息预算",
                scope_json={"project_id": project_id},
            )
        )
        session.flush()
        _add_history(session)
        # Turn 100 carries a very long answer; turn 101 is unfinished and must
        # not be glued onto the context as a half turn.
        long_message = session.get(Message, "msg_a100")
        assert long_message is not None
        long_prefix = "LONGTOKEN"
        long_message.content_json = {"text": long_prefix + ("Z" * 5000)}
        unfinished = session.get(Message, "msg_a101")
        incomplete_user = session.get(Message, "msg_u101")
        assert unfinished is not None and incomplete_user is not None
        unfinished.status = "streaming"
        unfinished.content_json = {"text": "INCOMPLETE-ASSISTANT"}
        incomplete_user.content_json = {"text": "INCOMPLETE-USER"}

    turn = chat_service.create_turn(
        db,
        conversation_id=CONVERSATION_ID,
        question="请复述 feedback 的定义",
        project_id=project_id,
        scope={"document_ids": [document.id], "evidence_ids": [evidence.id]},
    )
    gateway = _Gateway()
    result = await _execute(db, gateway, turn["turn_id"])
    assert result["status"] == "complete", result

    summary = gateway.call_for("chat")["payload"]["conversation_summary"]
    assert "ALPHA-UNIQUE" in summary
    assert "INCOMPLETE-ASSISTANT" not in summary
    assert "INCOMPLETE-USER" not in summary
    assert "第 99 轮回答" in summary
    assert summary.count("Z") == chat_service.HISTORY_MESSAGE_MAX_CHARS - len(long_prefix)
    assert "Z" * (chat_service.HISTORY_MESSAGE_MAX_CHARS - len(long_prefix) + 1) not in summary
    assert len(summary) <= chat_service.HISTORY_TOTAL_MAX_CHARS
    assert "LONGTOKEN" in summary


async def test_smalltalk_receives_the_same_bounded_first_convention(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)
        _add_history(session)

    turn = chat_service.create_turn(db, conversation_id=CONVERSATION_ID, question="你好")
    gateway = _Gateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    payload = gateway.call_for("chat_text")["payload"]
    summary = payload["conversation_summary"]
    assert "ALPHA-UNIQUE" in summary
    assert "第 101 轮回答" in summary
    assert "你好" not in summary
    assert "正在生成回答" not in summary
    assert len(summary) <= chat_service.HISTORY_TOTAL_MAX_CHARS


async def test_smalltalk_without_history_sends_an_empty_summary(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session)

    turn = chat_service.create_turn(db, conversation_id=CONVERSATION_ID, question="你好")
    gateway = _Gateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert gateway.call_for("chat_text")["payload"]["conversation_summary"] == ""


async def test_query_rewrite_includes_bounded_history() -> None:
    class RecordingRewriteGateway:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            self.contract = contract
            self.kwargs = {"payload": payload, **kwargs}
            return {"keywords": ["feedback", "scaffold"], "_meta": {"model_call_id": "mc_rewrite"}}

    gateway = RecordingRewriteGateway()
    history = "首轮约定：\n用户：ALPHA-UNIQUE 约定：本项目把反馈称为“逐步脚手架”。"
    result = await rewrite_service.rewrite_question(
        gateway,  # type: ignore[arg-type]
        question="它如何影响学习？",
        project_id="prj_history05",
        research_direction="反馈研究",
        documents=[],
        history=history,
    )

    assert result.source == "model+local", result
    assert gateway.kwargs["payload"]["conversation_summary"] == history
