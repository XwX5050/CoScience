"""STREAM08: chat service provisional text, cancellation and evidence timing."""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.models import Message, MessageEvidenceLink, Turn
from app.services import chat as chat_service
from app.services.cancellation import cancellations
from app.services.events import list_events
from tests.test_stream08_helpers import answer_payload, seed_chat_project, split_json


@pytest.fixture()
def runtime(tmp_path: pathlib.Path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)
    seeded = seed_chat_project(settings)
    database = Database(settings)
    try:
        yield database, seeded
    finally:
        database.dispose()


def _execute(db: Database, gateway: Any, turn_id: str) -> dict[str, Any]:
    try:
        return asyncio.run(chat_service._run_turn(db, gateway, db.settings, turn_id))
    finally:
        cancellations.remove(turn_id)


def _snapshot(db: Database, message_id: str) -> dict[str, Any]:
    with db.session() as session:
        message = session.get(Message, message_id)
        assert message is not None
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == message_id)
            ).scalars()
        )
        turn = session.execute(
            select(Turn).where(Turn.run_id == message.run_id)
        ).scalars().first()
        return {
            "status": message.status,
            "content": dict(message.content_json or {}),
            "links": len(links),
            "turn_status": turn.status if turn is not None else None,
        }


def _events(db: Database, project_id: str | None) -> list[dict[str, Any]]:
    with db.session() as session:
        return [
            {"type": event.type, "payload": dict(event.payload_json or {})}
            for event in list_events(session, project_id, 0, 2000)
        ]


class _StreamingGateway:
    """Feed the service's callback fragments, snapshotting the DB after each."""

    def __init__(
        self,
        *,
        json_fragments: list[str] | None = None,
        text_fragments: list[str] | None = None,
        db: Database,
        message_id: str,
        snapshots: list[dict[str, Any]],
        error: CoScienceError | None = None,
        cancel_after: int | None = None,
        turn_id: str | None = None,
        reset_tracker: list[bool] | None = None,
    ) -> None:
        self.json_fragments = json_fragments or []
        self.text_fragments = text_fragments or []
        self.db = db
        self.message_id = message_id
        self.snapshots = snapshots
        self.error = error
        self.cancel_after = cancel_after
        self.turn_id = turn_id
        self.reset_tracker = reset_tracker
        self.text_calls: list[dict[str, Any]] = []
        self.json_calls: list[dict[str, Any]] = []

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = contract if isinstance(contract, str) else contract.stage
        self.json_calls.append({"stage": stage, "payload": payload, **kwargs})
        assert stage == "query_rewrite", stage
        return {"keywords": [], "_meta": {"model_call_id": "mc_rewrite", "provider_mode": "mock"}}

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = contract if isinstance(contract, str) else contract.stage
        self.json_calls.append({"stage": stage, "payload": payload, **kwargs})
        assert stage == "chat", stage
        # The tool path streams raw tool arguments; a text delta would be a
        # protocol preamble and must never reach the provisional snapshot.
        callback = kwargs.get("on_tool_delta")
        for index, fragment in enumerate(self.json_fragments):
            if callback is not None:
                callback(fragment)
            await asyncio.sleep(0)
            self.snapshots.append(_snapshot(self.db, self.message_id))
            if self.cancel_after is not None and index == self.cancel_after:
                assert self.turn_id is not None
                chat_service.cancel_turn(self.db, self.turn_id)
                raise CoScienceError("CANCELLED")
        if self.error is not None:
            raise self.error
        return {**answer_payload(), "_meta": {"model_call_id": "mc_chat", "provider_mode": "mock"}}

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.text_calls.append({"stage": contract, "payload": payload, **kwargs})
        callback = kwargs.get("on_text_delta")
        for index, fragment in enumerate(self.text_fragments):
            if callback is not None:
                callback(fragment)
            await asyncio.sleep(0)
            self.snapshots.append(_snapshot(self.db, self.message_id))
            if self.cancel_after is not None and index == self.cancel_after:
                assert self.turn_id is not None
                chat_service.cancel_turn(self.db, self.turn_id)
                raise CoScienceError("CANCELLED")
        if self.error is not None:
            raise self.error
        return {
            "text": "".join(self.text_fragments),
            "truncated": False,
            "attempts": 1,
            "_meta": {"model_call_id": "mc_text", "provider_mode": "mock"},
        }


def _research_turn(db: Database, seeded: dict[str, str]) -> dict[str, Any]:
    return chat_service.create_turn(
        db,
        conversation_id=seeded["conversation_id"],
        question="这篇论文的样本量和结论是什么？",
        project_id=seeded["project_id"],
        scope={"evidence_ids": [seeded["evidence_id"]]},
    )


def _smalltalk_turn(db: Database, seeded: dict[str, str]) -> dict[str, Any]:
    return chat_service.create_turn(
        db,
        conversation_id=seeded["conversation_id"],
        question="你好",
        project_id=seeded["project_id"],
    )


def test_research_deltas_show_plain_text_without_early_citations(runtime) -> None:
    db, seeded = runtime
    turn = _research_turn(db, seeded)
    snapshots: list[dict[str, Any]] = []
    gateway = _StreamingGateway(
        json_fragments=split_json(answer_payload(), 9),
        db=db,
        message_id=turn["message_id"],
        snapshots=snapshots,
    )

    result = _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    provisional = [
        snapshot
        for snapshot in snapshots
        if snapshot["status"] == "streaming" and snapshot["content"].get("text")
    ]
    assert provisional, "the user must see plain answer text before completion"
    for snapshot in provisional:
        content = snapshot["content"]
        assert content.get("provisional") is True
        assert snapshot["links"] == 0
        assert content.get("cited_evidence_ids") == []
        assert "statements" not in content.get("text", "")
        assert '"evidence_ids"' not in content.get("text", "")
        assert result["content"]["text"].startswith(content["text"]) or content["text"] in result["content"]["text"]
    assert any("第一段" in snapshot["content"].get("text", "") for snapshot in provisional)

    final = result["content"]
    assert final["cited_evidence_ids"] == [seeded["evidence_id"]]
    assert any(block.get("type") == "citation" for block in final["blocks"])
    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == turn["message_id"])
            ).scalars()
        )
        message = session.get(Message, turn["message_id"])
    assert message is not None and message.status == "complete"
    assert len(links) == 1
    assert links[0].citation_state == "verified"

    events = _events(db, seeded["project_id"])
    delta_indexes = [index for index, event in enumerate(events) if event["type"] == "message.delta"]
    completed_indexes = [index for index, event in enumerate(events) if event["type"] == "message.completed"]
    assert delta_indexes and completed_indexes
    assert max(delta_indexes) < min(completed_indexes)
    delta_texts = [events[index]["payload"].get("text", "") for index in delta_indexes]
    assert all("statements" not in text and '"evidence_ids"' not in text for text in delta_texts)
    assert any(text and final["text"].startswith(text) for text in delta_texts)


def test_smalltalk_deltas_arrive_before_completion(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    snapshots: list[dict[str, Any]] = []
    gateway = _StreamingGateway(
        text_fragments=["你好", "！我是", " CoScience。"],
        db=db,
        message_id=turn["message_id"],
        snapshots=snapshots,
    )

    result = _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["text"] == "你好！我是 CoScience。"
    assert result["content"]["cited_evidence_ids"] == []
    assert any(
        snapshot["status"] == "streaming" and "你好" in snapshot["content"].get("text", "")
        for snapshot in snapshots
    )
    events = _events(db, seeded["project_id"])
    types = [event["type"] for event in events]
    assert types.index("message.delta") < types.index("message.completed")


def test_cancel_preserves_the_generated_prefix_and_marks_citations_unverified(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    snapshots: list[dict[str, Any]] = []
    gateway = _StreamingGateway(
        text_fragments=["第一段已经生成。", "第二段不应出现。"],
        db=db,
        message_id=turn["message_id"],
        snapshots=snapshots,
        cancel_after=0,
        turn_id=turn["turn_id"],
    )

    result = _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "cancelled", result
    with db.session() as session:
        message = session.get(Message, turn["message_id"])
        turn_row = session.get(Turn, turn["turn_id"])
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == turn["message_id"])
            ).scalars()
        )
    assert message is not None and turn_row is not None
    assert message.status == "cancelled"
    assert turn_row.status == "cancelled"
    content = message.content_json
    assert "第一段已经生成。" in content["text"]
    assert "第二段不应出现。" not in content["text"]
    assert content["cited_evidence_ids"] == []
    assert content.get("citation_state") == "unverified"
    assert any(
        block.get("type") == "run_status" and "引用" in (block.get("label") or "")
        for block in content["blocks"]
    )
    assert links == []
    events = _events(db, seeded["project_id"])
    assert not any(event["type"] == "message.completed" for event in events)
    assert any(event["type"] == "turn.cancelled" for event in events)


def test_failure_after_partial_text_keeps_the_prefix_and_terminates_explicitly(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    snapshots: list[dict[str, Any]] = []
    gateway = _StreamingGateway(
        text_fragments=["已经生成的前缀。"],
        db=db,
        message_id=turn["message_id"],
        snapshots=snapshots,
        error=CoScienceError("MODEL_OUTPUT_TRUNCATED", message="模型在输出最终回答前耗尽了输出预算。"),
    )

    result = _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "failed", result
    with db.session() as session:
        message = session.get(Message, turn["message_id"])
        turn_row = session.get(Turn, turn["turn_id"])
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == turn["message_id"])
            ).scalars()
        )
    assert message is not None and turn_row is not None
    assert message.status == "failed"
    assert turn_row.status == "failed"
    content = message.content_json
    assert "已经生成的前缀。" in content["text"]
    assert any(block.get("type") == "error" for block in content["blocks"])
    assert "不会出现" not in content["text"]
    assert links == []


def test_repair_reset_clears_text_with_a_monotonic_revision(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    event = cancellations.get(turn["turn_id"])
    assert event is not None
    provisional = chat_service._ProvisionalAnswer(
        db,
        turn_id=turn["turn_id"],
        message_id=turn["message_id"],
        project_id=seeded["project_id"],
        conversation_id=seeded["conversation_id"],
        seq=2,
        run_id=turn["run_id"],
        cancel_event=event,
        json_mode=False,
        label="正在生成回答",
    )
    provisional.feed("旧正文")
    before = _snapshot(db, turn["message_id"])["content"]
    assert before["text"] == "旧正文"

    provisional.reset()
    after_reset = _snapshot(db, turn["message_id"])["content"]
    assert after_reset["text"] == ""
    assert after_reset["stream_revision"] > before["stream_revision"]

    provisional.feed("新正文")
    after_repair = _snapshot(db, turn["message_id"])["content"]
    assert after_repair["text"] == "新正文"
    assert after_repair["stream_revision"] > after_reset["stream_revision"]
    provisional.close()


def test_delta_events_are_coalesced_and_do_not_create_extra_messages(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    snapshots: list[dict[str, Any]] = []
    gateway = _StreamingGateway(
        text_fragments=["长" for _ in range(6000)],
        db=db,
        message_id=turn["message_id"],
        snapshots=snapshots,
    )

    result = _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    events = _events(db, seeded["project_id"])
    deltas = [event for event in events if event["type"] == "message.delta"]
    assert 1 <= len(deltas) <= 240
    lengths = [len(event["payload"].get("text", "")) for event in deltas]
    assert lengths == sorted(lengths)
    with db.session() as session:
        assistant_count = len(
            session.execute(
                select(Message.id).where(
                    Message.conversation_id == seeded["conversation_id"],
                    Message.role == "assistant",
                )
            ).scalars().all()
        )
    assert assistant_count == 1


def test_provisional_feed_reports_only_visible_text_and_reset_clears_whitespace(runtime) -> None:
    db, seeded = runtime
    turn = _smalltalk_turn(db, seeded)
    event = cancellations.get(turn["turn_id"])
    assert event is not None
    provisional = chat_service._ProvisionalAnswer(
        db,
        turn_id=turn["turn_id"],
        message_id=turn["message_id"],
        project_id=seeded["project_id"],
        conversation_id=seeded["conversation_id"],
        seq=2,
        run_id=turn["run_id"],
        cancel_event=event,
        json_mode=False,
        label="正在生成回答",
    )

    assert provisional.feed(" ") is False
    whitespace = _snapshot(db, turn["message_id"])["content"]
    assert whitespace["text"] == " "
    provisional.reset()
    cleared = _snapshot(db, turn["message_id"])["content"]
    assert cleared["text"] == ""
    assert cleared["stream_revision"] > whitespace["stream_revision"]
    assert provisional.feed("正文") is True
    provisional.close()


def test_research_provisional_visibility_ignores_json_syntax(runtime) -> None:
    db, seeded = runtime
    turn = _research_turn(db, seeded)
    event = cancellations.get(turn["turn_id"])
    assert event is not None
    provisional = chat_service._ProvisionalAnswer(
        db,
        turn_id=turn["turn_id"],
        message_id=turn["message_id"],
        project_id=seeded["project_id"],
        conversation_id=seeded["conversation_id"],
        seq=2,
        run_id=turn["run_id"],
        cancel_event=event,
        json_mode=True,
        label="正在生成回答 · 引用核验中",
    )

    assert provisional.feed('{"statements":[{"text":" ') is False
    assert provisional.feed('正文"}]}') is True
    provisional.close()
