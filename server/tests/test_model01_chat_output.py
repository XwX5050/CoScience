"""MODEL01: ordinary conversation must not be blocked by the evidence gate.

The bug: every ``kind=question`` turn went through query rewriting, local
evidence retrieval and the strict evidence-JSON contract, even for "你好" or
"测试".  With no documents the turn never reached a model at all, and with
documents the model was forced to answer a greeting as if it were a literature
question.  These tests pin the split:

* casual conversation -> real model, natural text, no citations;
* literature questions -> unchanged evidence whitelist and JSON validation.
"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.llm.smalltalk import is_smalltalk_question
from app.models import Block, Conversation, Document, Evidence, Message, Page, ParseRun, Project, Turn
from app.services import chat as chat_service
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


def _add_document(session: Session, project_id: str, paper_no: str = "P1") -> tuple[Document, Block, Page]:
    document = Document(
        id=new_id("doc"),
        project_id=project_id,
        paper_no=paper_no,
        title=paper_no,
        file_sha256="0" * 64,
        stored_path=f"/tmp/{paper_no}.pdf",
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
        text="本研究共有 96 名参与者。",
    )
    session.add(block)
    session.flush()
    return document, block, page


def _add_evidence(session: Session, project_id: str, document: Document, block: Block, page: Page, text: str) -> Evidence:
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
        state="active",
    )
    session.add(evidence)
    session.flush()
    return evidence


def _add_conversation(session: Session, project_id: str | None, conversation_id: str = "cnv_m01") -> Conversation:
    conversation = Conversation(
        id=conversation_id,
        project_id=project_id,
        title="MODEL01 会话",
        scope_json={"project_id": project_id},
    )
    session.add(conversation)
    session.flush()
    return conversation


class _TextGateway:
    """Smalltalk gateway: records text calls and fails loudly on evidence stages."""

    def __init__(self, text: str = "你好！我是 CoScience，可以帮你阅读本地文献。", truncated: bool = False) -> None:
        self.text = text
        self.truncated = truncated
        self.text_calls: list[dict[str, Any]] = []
        self.json_calls: list[dict[str, Any]] = []

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.text_calls.append({"stage": contract, "payload": payload, **kwargs})
        return {
            "text": self.text,
            "truncated": self.truncated,
            "attempts": 1,
            "_meta": {"model_call_id": "mc_chat_text", "provider_mode": "mock"},
        }

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.json_calls.append({"stage": contract, "payload": payload, **kwargs})
        raise AssertionError(f"casual conversation must not call stage {contract}")

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.json_calls.append({"stage": contract, "payload": payload, **kwargs})
        raise AssertionError(f"casual conversation must not call stage {contract}")


class _EvidenceGateway:
    """Research gateway: canned evidence stages; text calls are a bug."""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self.responses = responses
        self.json_calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    def _canned(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        stage = contract if isinstance(contract, str) else contract.stage
        self.json_calls.append({"stage": stage, "payload": payload, **kwargs})
        if stage not in self.responses:
            raise AssertionError(f"unexpected model stage: {stage}")
        return {**self.responses[stage], "_meta": {"model_call_id": f"mc_{stage}", "provider_mode": "mock"}}

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self._canned(contract, payload, **kwargs)

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.text_calls.append({"stage": contract, "payload": payload, **kwargs})
        raise AssertionError("literature questions must stay on the evidence path")


class _FailingTextGateway:
    def __init__(self, error: CoScienceError) -> None:
        self.error = error
        self.text_calls: list[dict[str, Any]] = []

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.text_calls.append({"stage": contract, "payload": payload, **kwargs})
        raise self.error

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("smalltalk must not fall back to the evidence path")

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("smalltalk must not fall back to the evidence path")


class _CancellingTextGateway:
    def __init__(self, db: Database, turn_id: str) -> None:
        self.db = db
        self.turn_id = turn_id
        self.text_calls: list[dict[str, Any]] = []

    async def complete_text_contract(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.text_calls.append({"stage": contract, "payload": payload, **kwargs})
        chat_service.cancel_turn(self.db, self.turn_id)
        raise CoScienceError("CANCELLED")

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("smalltalk must not fall back to the evidence path")

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("smalltalk must not fall back to the evidence path")


async def _execute(db: Database, gateway: Any, turn_id: str) -> dict[str, Any]:
    try:
        return await chat_service._run_turn(db, gateway, db.settings, turn_id)
    finally:
        cancellations.remove(turn_id)


# ---------------------------------------------------------------------------
# classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "你好",
        "您好！",
        "你好呀",
        "你好，在吗？",
        "测试",
        "测试一下",
        "hello",
        "hi!",
        "谢谢",
        "谢谢！",
        "你能做什么",
        "你是谁",
        "你是什么模型",
        "好的",
        "再见",
        "今天天气怎么样",
        "最近怎么样",
        "吃了吗",
        "讲个笑话",
        "how are you?",
    ],
)
def test_smalltalk_classifier_accepts_short_casual_messages(text: str) -> None:
    assert is_smalltalk_question(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "你好，请总结 P1 的样本量和主要结论",
        "测试一下 P1 的检索结果",
        "这篇论文的样本量是多少？",
        "为什么？",
        "请解释相关证据",
        "这个项目的核心研究问题是什么？",
        "hello, summarize this paper",
        "没有文献时怎么办？",
        "比较 P1 和 P2 的方法",
        "P1 的结论是什么",
    ],
)
def test_smalltalk_classifier_rejects_research_requests(text: str) -> None:
    assert is_smalltalk_question(text) is False


def test_smalltalk_classifier_treats_explicit_scope_as_research() -> None:
    assert is_smalltalk_question("你好", scope={"document_ids": ["doc_1"]}) is False
    assert is_smalltalk_question("测试", scope={"evidence_ids": ["EV-1"]}) is False
    assert is_smalltalk_question("你好", scope={"query": "样本量"}) is False
    assert is_smalltalk_question("你好", scope={}) is True


@pytest.mark.parametrize(
    "scope",
    [
        {"document_ids": []},
        {"evidence_ids": []},
        {"query": ""},
        {"document_ids": [], "evidence_ids": [], "query": ""},
    ],
)
def test_smalltalk_classifier_treats_present_empty_scope_fields_as_research(scope: dict[str, Any]) -> None:
    # Presence, not truthiness: an explicit empty scope is still a real scope.
    assert is_smalltalk_question("你好", scope=scope) is False
    assert is_smalltalk_question("测试", scope=scope) is False


# ---------------------------------------------------------------------------
# casual conversation reaches the real text model without documents
# ---------------------------------------------------------------------------


async def test_greeting_without_documents_uses_natural_text_not_static_message(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_greet")
        _add_conversation(session, "prj_greet", "cnv_greet")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_greet",
        question="你好",
        project_id="prj_greet",
    )
    gateway = _TextGateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert len(gateway.text_calls) == 1
    assert gateway.json_calls == []
    call = gateway.text_calls[0]
    assert call["stage"] == "chat_text"
    assert call["payload"]["question"] == "你好"
    content = result["content"]
    assert content["text"] == gateway.text
    assert content["blocks"] == [{"type": "text", "text": gateway.text}]
    assert content["cited_evidence_ids"] == []
    assert content["used_document_ids"] == []
    assert content["unverified_evidence_ids"] == []
    assert content["scope"] == {
        "used_document_ids": [],
        "retrieved_not_used_document_ids": [],
        "not_retrieved_document_ids": [],
    }
    with db.session() as session:
        turn_row = session.get(Turn, turn["turn_id"])
        assistant = session.execute(
            select(Message).where(
                Message.conversation_id == "cnv_greet",
                Message.run_id == turn["run_id"],
                Message.role == "assistant",
            )
        ).scalars().one()
    assert turn_row is not None and turn_row.status == "complete"
    assert turn_row.router == "conversational"
    assert assistant.status == "complete"


async def test_global_greeting_without_project_uses_natural_text(db: Database) -> None:
    with db.session() as session:
        _add_conversation(session, None, "cnv_global_greet")

    turn = chat_service.create_turn(db, conversation_id="cnv_global_greet", question="测试")
    gateway = _TextGateway("测试收到：文本链路正常。")
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert len(gateway.text_calls) == 1
    assert gateway.text_calls[0]["project_id"] == ""
    assert result["content"]["text"] == "测试收到：文本链路正常。"
    assert result["content"]["cited_evidence_ids"] == []


# ---------------------------------------------------------------------------
# casual conversation also bypasses the evidence gate when documents exist
# ---------------------------------------------------------------------------


async def test_greeting_with_documents_skips_retrieval_and_evidence_json(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_docs")
        document, block, page = _add_document(session, "prj_docs", "P1")
        _add_evidence(session, "prj_docs", document, block, page, "本研究共有 96 名参与者。")
        _add_conversation(session, "prj_docs", "cnv_docs")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_docs",
        question="测试一下",
        project_id="prj_docs",
    )
    gateway = _TextGateway("你好！我是 CoScience，可以帮你阅读本地文献。")
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert len(gateway.text_calls) == 1
    assert gateway.json_calls == []
    assert result["content"]["cited_evidence_ids"] == []
    assert result["content"]["used_document_ids"] == []
    assert all(block["type"] == "text" for block in result["content"]["blocks"])


async def test_explicit_empty_document_scope_keeps_empty_scope_termination(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_empty_scope")
        document, block, page = _add_document(session, "prj_empty_scope", "P1")
        _add_evidence(session, "prj_empty_scope", document, block, page, "本研究共有 96 名参与者。")
        _add_conversation(session, "prj_empty_scope", "cnv_empty_scope")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_empty_scope",
        question="你好",
        project_id="prj_empty_scope",
        scope={"document_ids": []},
    )
    gateway = _TextGateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["answer_status"] == "out_of_scope"
    assert "指定的文献范围为空" in result["content"]["text"]
    assert gateway.text_calls == []
    assert gateway.json_calls == []
    with db.session() as session:
        turn_row = session.get(Turn, turn["turn_id"])
    assert turn_row is not None and turn_row.router == "retrieve_answer_validate"


@pytest.mark.parametrize("scope", [{"evidence_ids": []}, {"query": ""}])
async def test_present_empty_evidence_or_query_scope_does_not_call_text_model(
    db: Database, scope: dict[str, Any]
) -> None:
    with db.session() as session:
        _add_project(session, "prj_empty_evidence")
        _add_conversation(session, "prj_empty_evidence", "cnv_empty_evidence")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_empty_evidence",
        question="测试",
        project_id="prj_empty_evidence",
        scope=scope,
    )
    gateway = _TextGateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["answer_status"] == "out_of_scope"
    assert "当前还没有可检索的文献" in result["content"]["text"]
    assert gateway.text_calls == []
    assert gateway.json_calls == []
    with db.session() as session:
        turn_row = session.get(Turn, turn["turn_id"])
    assert turn_row is not None and turn_row.router == "retrieve_answer_validate"


# ---------------------------------------------------------------------------
# a greeting prefix must not misclassify a real literature question
# ---------------------------------------------------------------------------


async def test_greeting_prefix_with_research_question_stays_on_evidence_path(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_research")
        document, block, page = _add_document(session, "prj_research", "P1")
        evidence = _add_evidence(session, "prj_research", document, block, page, "本研究共有 96 名参与者。")
        _add_conversation(session, "prj_research", "cnv_research")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_research",
        question="你好，请总结 P1 的样本量和主要结论",
        project_id="prj_research",
        scope={"evidence_ids": [evidence.id]},
    )
    gateway = _EvidenceGateway(
        {
            "query_rewrite": {"keywords": ["样本量"]},
            "chat": {
                "answer_status": "answered",
                "statements": [
                    {"text": "P1 报告了 96 名参与者。", "evidence_ids": ["E1"], "statement_type": "direct"}
                ],
                "used_document_ids": [document.id],
                "uncertainties": [],
            },
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    assert gateway.text_calls == []
    assert [call["stage"] for call in gateway.json_calls] == ["query_rewrite", "chat"]
    content = result["content"]
    assert content["cited_evidence_ids"]
    assert any(block["type"] == "citation" for block in content["blocks"])


# ---------------------------------------------------------------------------
# explicit terminal states for the casual path
# ---------------------------------------------------------------------------


async def test_smalltalk_model_timeout_fails_the_turn_explicitly(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_timeout")
        _add_conversation(session, "prj_timeout", "cnv_timeout")

    turn = chat_service.create_turn(db, conversation_id="cnv_timeout", question="你好", project_id="prj_timeout")
    gateway = _FailingTextGateway(CoScienceError("MODEL_TIMEOUT"))
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "failed", result
    assert result["error"]["code"] == "MODEL_TIMEOUT"
    with db.session() as session:
        assistant = session.execute(
            select(Message).where(Message.run_id == turn["run_id"], Message.role == "assistant")
        ).scalars().one()
        turn_row = session.get(Turn, turn["turn_id"])
    assert assistant.status == "failed"
    assert turn_row is not None and turn_row.error_code == "MODEL_TIMEOUT"
    assert assistant.content_json["blocks"][0]["type"] == "error"
    assert assistant.content_json["blocks"][0]["code"] == "MODEL_TIMEOUT"


async def test_smalltalk_second_truncation_fails_instead_of_retrying_forever(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_trunc")
        _add_conversation(session, "prj_trunc", "cnv_trunc")

    turn = chat_service.create_turn(db, conversation_id="cnv_trunc", question="你好", project_id="prj_trunc")
    gateway = _FailingTextGateway(
        CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"attempts": 2, "finish_reason": "length"})
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "failed", result
    assert result["error"]["code"] == "MODEL_OUTPUT_TRUNCATED"
    assert len(gateway.text_calls) == 1
    with db.session() as session:
        assistant = session.execute(
            select(Message).where(Message.run_id == turn["run_id"], Message.role == "assistant")
        ).scalars().one()
    assert assistant.status == "failed"
    assert "截断" in assistant.content_json["text"] or "输出预算" in assistant.content_json["text"]


async def test_smalltalk_reasoning_only_failure_is_explicit(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_reasoning_only")
        _add_conversation(session, "prj_reasoning_only", "cnv_reasoning_only")

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_reasoning_only",
        question="你好",
        project_id="prj_reasoning_only",
    )
    gateway = _FailingTextGateway(
        CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="模型只返回了思考过程，没有返回最终回答。已自动降低思考强度重试一次，仍未完成。",
            retryable=True,
            detail={"reason": "content", "has_reasoning_content": True, "attempts": 2},
        )
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "failed", result
    assert result["error"]["code"] == "MODEL_SCHEMA_VIOLATION"
    with db.session() as session:
        assistant = session.execute(
            select(Message).where(Message.run_id == turn["run_id"], Message.role == "assistant")
        ).scalars().one()
    assert assistant.status == "failed"
    assert "思考过程" in assistant.content_json["text"]
    assert "internal chain of thought" not in assistant.content_json["text"]


async def test_smalltalk_cancelled_turn_is_not_overwritten_by_failure(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_cancel")
        _add_conversation(session, "prj_cancel", "cnv_cancel")

    turn = chat_service.create_turn(db, conversation_id="cnv_cancel", question="你好", project_id="prj_cancel")
    gateway = _CancellingTextGateway(db, turn["turn_id"])
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "cancelled", result
    with db.session() as session:
        assistant = session.execute(
            select(Message).where(Message.run_id == turn["run_id"], Message.role == "assistant")
        ).scalars().one()
        turn_row = session.get(Turn, turn["turn_id"])
    assert assistant.status == "cancelled"
    assert turn_row is not None and turn_row.status == "cancelled"


async def test_truncated_smalltalk_text_is_marked_visible(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_partial")
        _add_conversation(session, "prj_partial", "cnv_partial")

    turn = chat_service.create_turn(db, conversation_id="cnv_partial", question="你好", project_id="prj_partial")
    gateway = _TextGateway("你好！我是 CoScience。", truncated=True)
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    content = result["content"]
    assert content["truncated"] is True
    assert "截断" in content["text"]
    assert gateway.json_calls == []


# ---------------------------------------------------------------------------
# cancelled turns never start a model call
# ---------------------------------------------------------------------------


async def test_already_cancelled_turn_does_not_call_the_text_model(db: Database) -> None:
    with db.session() as session:
        _add_project(session, "prj_pre_cancel")
        _add_conversation(session, "prj_pre_cancel", "cnv_pre_cancel")
    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_pre_cancel",
        question="你好",
        project_id="prj_pre_cancel",
    )
    event = cancellations.get(turn["turn_id"])
    assert event is not None
    event.set()

    gateway = _TextGateway()
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "cancelled", result
    assert gateway.text_calls == []
    assert gateway.json_calls == []
