"""Focused regressions for chat turns, evidence scope and query rewriting.

These tests drive the existing service entry points (``list_messages``,
``create_turn``, ``run_turn`` and ``rewrite_question``) against a real temporary
SQLite database, so the behaviour is pinned at the same boundary the HTTP layer
uses without starting a sidecar.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.client import FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.llm.gateway import ModelGateway
from app.models import (
    Block,
    Conversation,
    Document,
    Evidence,
    Message,
    MessageEvidenceLink,
    ModelCall,
    Page,
    ParseRun,
    Project,
    Question,
    QuestionLink,
)
from app.services import chat as chat_service
from app.services import query_rewrite as rewrite_service
from app.services.cancellation import cancellations


@pytest.fixture()
def db(tmp_path: pathlib.Path) -> Database:
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)
    database = Database(settings)
    database.migrate()
    yield database
    database.dispose()


def _add_project(session: Session, project_id: str = "prj_a") -> Project:
    project = Project(id=project_id, name=project_id)
    session.add(project)
    session.flush()
    return project


def _add_document(
    session: Session,
    project_id: str,
    paper_no: str,
    *,
    deleted: bool = False,
) -> tuple[Document, Block, Page]:
    document = Document(
        id=new_id("doc"),
        project_id=project_id,
        paper_no=paper_no,
        title=paper_no,
        file_sha256="0" * 64,
        stored_path=f"/tmp/{paper_no}.pdf",
        deleted_at=dt.datetime.now(dt.UTC) if deleted else None,
    )
    session.add(document)
    session.flush()
    parse_run = ParseRun(id=new_id("pr"), document_id=document.id, status="succeeded")
    session.add(parse_run)
    session.flush()
    page = Page(id=new_id("pg"), document_id=document.id, parse_run_id=parse_run.id, pdf_page_index=0)
    session.add(page)
    session.flush()
    block = Block(
        id=new_id("blk"),
        document_id=document.id,
        page_id=page.id,
        page_index=0,
        block_no=1,
        text="body",
    )
    session.add(block)
    session.flush()
    return document, block, page


def _add_evidence(
    session: Session,
    project_id: str,
    document: Document,
    block: Block,
    page: Page,
    text: str,
    *,
    state: str = "active",
) -> Evidence:
    evidence = Evidence(
        id=new_id("EV"),
        project_id=project_id,
        document_id=document.id,
        block_id=block.id,
        page_id=page.id,
        page_index=page.pdf_page_index,
        quote_raw=text,
        quote_norm=text.lower(),
        quote_hash="0" * 64,
        state=state,
    )
    session.add(evidence)
    session.flush()
    return evidence


def _add_conversation(session: Session, project_id: str | None, conversation_id: str = "cnv_chat_test") -> Conversation:
    conversation = Conversation(id=conversation_id, project_id=project_id, title="测试会话", scope_json={"project_id": project_id})
    session.add(conversation)
    session.flush()
    return conversation


class _StubGateway:
    """Duck-typed gateway: records contract calls and returns canned payloads."""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def _canned(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = contract if isinstance(contract, str) else contract.stage
        self.calls.append({"stage": stage, "payload": payload, **kwargs})
        if stage not in self.responses:
            raise AssertionError(f"unexpected model stage: {stage}")
        return {
            **self.responses[stage],
            "_meta": {"model_call_id": f"mc_{stage}", "provider_mode": "mock"},
        }

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    def call_for(self, stage: str) -> dict[str, Any]:
        return next(call for call in self.calls if call["stage"] == stage)


async def _execute(db: Database, gateway: Any, turn_id: str) -> dict[str, Any]:
    try:
        return await chat_service._run_turn(db, gateway, db.settings, turn_id)
    finally:
        cancellations.remove(turn_id)


# ---------------------------------------------------------------------------
# message window
# ---------------------------------------------------------------------------


def test_list_messages_returns_latest_window_in_ascending_seq(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session, project_id=None)
        for seq in range(1, 7):
            session.add(
                Message(
                    id=f"msg_{seq}",
                    conversation_id="cnv_chat_test",
                    seq=seq,
                    role="user",
                    content_json={"text": str(seq)},
                )
            )
    with db.session() as session:
        items = chat_service.list_messages(session, "cnv_chat_test", limit=3)
    assert [item["seq"] for item in items] == [4, 5, 6]


def test_list_messages_keeps_all_rows_ascending_without_truncation(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session, project_id=None)
        for seq in range(1, 5):
            session.add(
                Message(
                    id=f"msg_{seq}",
                    conversation_id="cnv_chat_test",
                    seq=seq,
                    role="user",
                    content_json={"text": str(seq)},
                )
            )
    with db.session() as session:
        items = chat_service.list_messages(session, "cnv_chat_test", limit=10)
    assert [item["seq"] for item in items] == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# selected evidence scope and per-turn budget
# ---------------------------------------------------------------------------


async def test_selected_evidence_is_scoped_to_project_documents_and_active_rows(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        scoped_doc, scoped_block, scoped_page = _add_document(session, "prj_a", "P1")
        other_doc, other_block, other_page = _add_document(session, "prj_a", "P2")
        deleted_doc, deleted_block, deleted_page = _add_document(session, "prj_a", "P3", deleted=True)
        valid = _add_evidence(session, "prj_a", scoped_doc, scoped_block, scoped_page, "valid quote")
        outside_scope = _add_evidence(session, "prj_a", other_doc, other_block, other_page, "outside quote")
        deleted = _add_evidence(session, "prj_a", deleted_doc, deleted_block, deleted_page, "deleted quote")
        superseded = _add_evidence(
            session, "prj_a", scoped_doc, scoped_block, scoped_page, "superseded quote", state="superseded"
        )
        _add_project(session, "prj_b")
        foreign_doc, foreign_block, foreign_page = _add_document(session, "prj_b", "P1")
        foreign = _add_evidence(session, "prj_b", foreign_doc, foreign_block, foreign_page, "foreign quote")
        _add_conversation(session, "prj_a")
        selected_ids = [deleted.id, foreign.id, outside_scope.id, superseded.id, valid.id]

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="请解释相关证据",
        project_id="prj_a",
        scope={"document_ids": [scoped_doc.id], "evidence_ids": selected_ids},
    )
    gateway = _StubGateway({"query_rewrite": {"keywords": []}, "chat": {"statements": []}})
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    chat_call = gateway.call_for("chat")
    evidence_ids = [chat_call["alias_map"][item["alias"]] for item in chat_call["payload"]["evidence"]]
    assert evidence_ids == [valid.id]
    assert chat_call["run_id"] == turn["run_id"]
    assert chat_call["cancel_event"] is not None
    rewrite_call = gateway.call_for("query_rewrite")
    assert rewrite_call["run_id"] == turn["run_id"]
    assert rewrite_call["cancel_event"] is not None


async def test_selected_and_retrieved_evidence_share_one_turn_budget(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        document, block, page = _add_document(session, "prj_a", "P1")
        selected = [
            _add_evidence(session, "prj_a", document, block, page, f"selected quote {index}") for index in range(10)
        ]
        for index in range(3):
            _add_evidence(session, "prj_a", document, block, page, f"alpha retrieved quote {index}")
        _add_conversation(session, "prj_a")
        selected_ids = [item.id for item in selected]

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="alpha",
        project_id="prj_a",
        scope={"document_ids": [document.id], "evidence_ids": selected_ids},
    )
    gateway = _StubGateway({"query_rewrite": {"keywords": []}, "chat": {"statements": []}})
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    chat_call = gateway.call_for("chat")
    evidence_ids = [chat_call["alias_map"][item["alias"]] for item in chat_call["payload"]["evidence"]]
    assert len(evidence_ids) == chat_service.MAX_EVIDENCE_PER_TURN
    assert evidence_ids[: len(selected_ids)] == selected_ids
    retrieved = evidence_ids[len(selected_ids) :]
    assert retrieved and set(retrieved) <= {
        evidence.id
        for evidence in _evidence_rows(db, "prj_a")
        if evidence.quote_raw.startswith("alpha")
    }


def _evidence_rows(db: Database, project_id: str) -> list[Evidence]:
    with db.session() as session:
        return list(session.execute(select(Evidence).where(Evidence.project_id == project_id)).scalars().all())


# ---------------------------------------------------------------------------
# understanding diagnosis citations
# ---------------------------------------------------------------------------


async def test_understanding_citations_union_strengths_and_omissions_without_duplicates(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        document, block, page = _add_document(session, "prj_a", "P1")
        strength_evidence = _add_evidence(session, "prj_a", document, block, page, "strength quote")
        omission_evidence = _add_evidence(session, "prj_a", document, block, page, "omission quote")
        _add_conversation(session, "prj_a")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="我的理解是……",
        kind="understanding",
        project_id="prj_a",
        scope={"document_ids": [document.id], "evidence_ids": [strength_evidence.id, omission_evidence.id]},
    )
    gateway = _StubGateway(
        {
            "query_rewrite": {"keywords": []},
            "understanding": {
                "strengths": [{"text": "你抓住了重点。", "evidence_ids": ["E1"]}],
                "omissions": [{"text": "你遗漏了一处原文要点。", "evidence_ids": ["E2", "E2"]}],
                "misconceptions": [],
                "follow_up": [],
            },
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    content = result["content"]
    assert content["cited_evidence_ids"] == [strength_evidence.id, omission_evidence.id]
    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == result["message_id"])
            ).scalars()
        )
    assert sorted(link.evidence_id for link in links) == sorted([strength_evidence.id, omission_evidence.id])
    assert len(links) == 2


# ---------------------------------------------------------------------------
# question -> conversation association
# ---------------------------------------------------------------------------


def test_create_turn_links_question_to_conversation_immediately(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        _add_conversation(session, "prj_a")
        question = Question(id="qst_chat_test", project_id="prj_a", body="样本量是多少？")
        session.add(question)
        session.flush()

    chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="样本量是多少？",
        project_id="prj_a",
        question_id="qst_chat_test",
    )

    with db.session() as session:
        links = list(
            session.execute(
                select(QuestionLink).where(
                    QuestionLink.question_id == "qst_chat_test",
                    QuestionLink.target_type == "conversation",
                )
            ).scalars()
        )
    assert [link.target_id for link in links] == ["cnv_chat_test"]


async def test_turn_without_retrievable_documents_still_returns_question_to_conversation(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        _add_conversation(session, "prj_a")
        session.add(Question(id="qst_no_model", project_id="prj_a", body="没有文献时怎么办？"))
        session.flush()

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="没有文献时怎么办？",
        project_id="prj_a",
        question_id="qst_no_model",
    )
    gateway = _StubGateway({})
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["answer_status"] == "out_of_scope"
    assert gateway.calls == []
    with db.session() as session:
        link = session.execute(
            select(QuestionLink).where(
                QuestionLink.question_id == "qst_no_model",
                QuestionLink.target_type == "conversation",
            )
        ).scalars().one()
    assert link.target_id == "cnv_chat_test"


def test_create_turn_returns_resolved_project_id_for_events_url(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        _add_conversation(session, "prj_a")

    turn = chat_service.create_turn(db, conversation_id="cnv_chat_test", question="项目如何确定？")

    assert turn["project_id"] == "prj_a"


# ---------------------------------------------------------------------------
# query rewriting: run context and cancellation
# ---------------------------------------------------------------------------


class _RecordingRewriteGateway:
    def __init__(self, *, error: CoScienceError | None = None) -> None:
        self.error = error
        self.contract: Any = None
        self.payload: dict[str, Any] = {}
        self.kwargs: dict[str, Any] = {}

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.contract = contract
        self.payload = payload
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return {"keywords": ["反馈", "学习"], "_meta": {"model_call_id": "mc_rewrite"}}


async def test_rewrite_question_forwards_turn_run_context() -> None:
    cancel_event = asyncio.Event()
    deadline_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30)
    gateway = _RecordingRewriteGateway()

    result = await rewrite_service.rewrite_question(
        gateway,  # type: ignore[arg-type]
        question="反馈如何影响学习？",
        project_id="prj_unit",
        research_direction="教育技术",
        documents=[],
        cancel_event=cancel_event,
        deadline_at=deadline_at,
        run_id="run_turn_1",
    )

    assert result.source == "model+local", result
    assert gateway.contract == "query_rewrite"
    assert gateway.kwargs["cancel_event"] is cancel_event
    assert gateway.kwargs["deadline_at"] == deadline_at
    assert gateway.kwargs["run_id"] == "run_turn_1"


async def test_rewrite_question_propagates_cancelled_instead_of_local_fallback() -> None:
    gateway = _RecordingRewriteGateway(error=CoScienceError("CANCELLED"))

    with pytest.raises(CoScienceError) as caught:
        await rewrite_service.rewrite_question(
            gateway,  # type: ignore[arg-type]
            question="反馈如何影响学习？",
            project_id="prj_unit",
            research_direction="",
            documents=[],
        )

    assert caught.value.code == "CANCELLED"


async def test_rewrite_model_call_is_attributed_to_the_turn(db: Database) -> None:
    settings = Settings(
        mode="mock",
        data_dir=db.settings.data_dir,
        log_dir=db.settings.log_dir,
        llm_model="coscience-mock-1",
    )

    class _RewriteFake(FakeAiRuntimeClient):
        async def generate(self, request: Any, **kwargs: Any) -> Any:
            self.queue(
                request.request_id,
                result=fake_structured_result(
                    {"keywords": ["feedback", "学习"]},
                    tool_name="submit_keywords",
                    model=settings.llm_model,
                ),
            )
            return await super().generate(request, **kwargs)

    gateway = ModelGateway(settings, db, "token", ai_client=_RewriteFake(mode="mock"))

    result = await rewrite_service.rewrite_question(
        gateway,
        question="反馈如何影响学习？",
        project_id="prj_unit",
        research_direction="",
        documents=[],
        run_id="run_turn_1",
    )

    assert result.model_call_id
    with db.session() as session:
        call = session.get(ModelCall, result.model_call_id)
    assert call is not None
    assert call.stage == "query_rewrite"
    assert call.run_id == "run_turn_1"


class _CancelledRewriteGateway:
    def __init__(self) -> None:
        self.stages: list[str] = []

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.stages.append(str(contract))
        raise CoScienceError("CANCELLED")

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.stages.append(str(contract))
        raise AssertionError("a cancelled rewrite must not call the answer model")


async def test_cancelled_rewrite_cancels_the_turn_without_calling_the_answer_model(db: Database) -> None:
    with db.session() as session:
        _add_project(session)
        document, block, page = _add_document(session, "prj_a", "P1")
        _add_evidence(session, "prj_a", document, block, page, "some quote")
        _add_conversation(session, "prj_a")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_chat_test",
        question="反馈如何影响学习？",
        project_id="prj_a",
        scope={"document_ids": [document.id]},
    )
    gateway = _CancelledRewriteGateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "cancelled", result
    assert gateway.stages == ["query_rewrite"]
