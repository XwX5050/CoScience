"""CITATION03 regressions: comparison, negation and no-difference claims.

The handoff build only detected a bare ``subject + 提高/降低 + outcome`` claim.
Comparative clauses ("相比即时反馈，…"), negated evidence ("未提高"),
"没有显著差异" evidence and metric-dependent "改善/improve" wording all fell
back to "结论待核对" without saying why, or were not flagged at all. These
tests pin comparison sides, faithful paraphrases, the numeric check and the
evidence whitelist together.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.ids import new_id
from app.models import (
    Block,
    Conversation,
    Document,
    Evidence,
    MessageEvidenceLink,
    Page,
    ParseRun,
    Project,
)
from app.services import chat as chat_service
from app.services.cancellation import cancellations
from app.services.evidence import ValidationReport, citation_direction_warning


def _rows(quote: str, *, evidence_id: str = "ev1") -> dict[str, Any]:
    return {evidence_id: SimpleNamespace(document_id="doc1", quote_raw=quote)}


def _build(claim: str, quote: str, *, evidence_ids: list[str] | None = None):
    ids = evidence_ids if evidence_ids is not None else ["ev1"]
    return chat_service._build_answer_content(
        {"statements": [{"text": claim, "evidence_ids": ids}]},
        _rows(quote),
        {"doc1": "P1"},
        ValidationReport(),
        {},
        ["doc1"],
    )


def _build_many(claim: str, quotes: list[str]):
    rows = {
        f"ev{index}": SimpleNamespace(document_id="doc1", quote_raw=quote)
        for index, quote in enumerate(quotes, start=1)
    }
    return chat_service._build_answer_content(
        {"statements": [{"text": claim, "evidence_ids": list(rows)}]},
        rows,
        {"doc1": "P1"},
        ValidationReport(),
        {},
        ["doc1"],
    )


# ---------------------------------------------------------------------------
# comparison / negation / no significant difference: wrong paraphrases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("claim", "quote", "keyword"),
    [
        ("延迟反馈提高准确率", "延迟反馈降低准确率", "方向相反"),
        ("相比即时反馈，延迟反馈提高准确率", "相比即时反馈，延迟反馈降低准确率", "方向相反"),
        ("与即时反馈相比，延迟反馈提高准确率", "相比即时反馈，延迟反馈降低准确率", "方向相反"),
        ("相比即时反馈，延迟反馈提高准确率", "相比延迟反馈，即时反馈提高准确率", "方向相反"),
        ("相比即时反馈，延迟反馈降低准确率", "相比延迟反馈，即时反馈降低准确率", "方向相反"),
        ("相比即时反馈，延迟反馈提高准确率", "相比延迟反馈，即时反馈改善准确率", "方向相反"),
        ("相比即时反馈，延迟反馈降低反应时间", "相比延迟反馈，即时反馈改善反应时间", "方向相反"),
        ("相比即时反馈，延迟反馈降低错误率", "相比延迟反馈，即时反馈改善错误率", "方向相反"),
        ("Compared with immediate feedback, delayed feedback improved accuracy.", "Compared with immediate feedback, delayed feedback reduced accuracy.", "方向相反"),
        ("Compared with immediate feedback, delayed feedback improved accuracy.", "Compared with delayed feedback, immediate feedback improved accuracy.", "方向相反"),
        ("Compared with immediate feedback, delayed feedback reduced response time.", "Compared with delayed feedback, immediate feedback improved response time.", "方向相反"),
        ("Compared with immediate feedback, delayed feedback reduced error rate.", "Compared with delayed feedback, immediate feedback improved error rate.", "方向相反"),
        ("延迟反馈降低准确率", "延迟反馈改善准确率", "方向相反"),
        ("延迟反馈提高反应时间", "延迟反馈改善反应时间", "方向相反"),
        ("延迟反馈提高错误率", "延迟反馈改善错误率", "方向相反"),
        ("Delayed feedback reduced accuracy.", "Delayed feedback improved accuracy.", "方向相反"),
        ("Delayed feedback increased response time.", "Delayed feedback improved response time.", "方向相反"),
        ("Delayed feedback increased error rate.", "Delayed feedback improved error rate.", "方向相反"),
        ("延迟反馈显著提高准确率", "延迟反馈未提高准确率", "否定"),
        ("延迟反馈提高了准确率", "延迟反馈并未提高准确率", "否定"),
        ("延迟反馈降低了准确率", "延迟反馈未降低准确率", "否定"),
        ("延迟反馈降低了反应时间", "延迟反馈未改善反应时间", "否定"),
        ("延迟反馈提高了准确率", "延迟反馈未改善准确率", "否定"),
        ("Delayed feedback significantly improved accuracy.", "Delayed feedback did not improve accuracy.", "否定"),
        ("Delayed feedback reduced response time.", "Delayed feedback did not improve response time.", "否定"),
        ("延迟反馈显著提高准确率", "延迟反馈与即时反馈的准确率没有显著差异", "无显著差异"),
        ("延迟反馈显著提高准确率", "延迟反馈与即时反馈没有显著差异", "无显著差异"),
        ("提供线索显著提高正确率", "提供线索与即时反馈没有显著差异", "无显著差异"),
        ("延迟反馈降低了准确率", "延迟反馈和即时反馈在准确率上无显著差异", "无显著差异"),
        ("延迟反馈与即时反馈没有显著差异", "延迟反馈显著提高准确率", "无显著差异"),
        ("延迟反馈与即时反馈的准确率没有显著差异", "延迟反馈显著提高准确率", "无显著差异"),
        ("相比即时反馈，延迟反馈显著提高准确率", "延迟反馈与即时反馈的准确率没有显著差异", "无显著差异"),
        ("延迟反馈与即时反馈的准确率没有显著差异", "相比即时反馈，延迟反馈显著提高准确率", "无显著差异"),
        (
            "Compared with immediate feedback, delayed feedback significantly improved accuracy.",
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            "无显著差异",
        ),
        (
            "Compared with immediate feedback, delayed feedback significantly improved accuracy.",
            "Delayed feedback and immediate feedback did not differ in accuracy.",
            "无显著差异",
        ),
        (
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            "Compared with immediate feedback, delayed feedback significantly improved accuracy.",
            "无显著差异",
        ),
        ("延迟反馈提高准确率", "即时反馈降低反应时间，延迟反馈与即时反馈的准确率没有显著差异", "无显著差异"),
        ("延迟反馈提高准确率", "准确率上，延迟反馈与即时反馈没有显著差异", "无显著差异"),
        (
            "Delayed feedback improved accuracy.",
            "In accuracy, delayed feedback and immediate feedback did not differ significantly.",
            "无显著差异",
        ),
        (
            "Delayed feedback significantly improved accuracy.",
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            "无显著差异",
        ),
    ],
)
def test_wrong_paraphrase_returns_a_specific_conflict_note(claim: str, quote: str, keyword: str) -> None:
    note = citation_direction_warning(claim, [quote])

    assert note, (claim, quote)
    assert keyword in note
    assert "引文" in note and "回答" in note
    assert quote[:12] in note
    assert claim[:12] in note


@pytest.mark.parametrize(
    ("claim", "quote", "keyword"),
    [
        ("相比即时反馈，延迟反馈提高准确率", "相比即时反馈，延迟反馈降低准确率", "方向相反"),
        ("相比即时反馈，延迟反馈提高准确率", "相比延迟反馈，即时反馈提高准确率", "方向相反"),
        ("延迟反馈显著提高准确率", "延迟反馈未提高准确率", "否定"),
        ("延迟反馈显著提高准确率", "延迟反馈与即时反馈的准确率没有显著差异", "无显著差异"),
        ("延迟反馈提高反应时间", "延迟反馈改善反应时间", "方向相反"),
        ("延迟反馈提高错误率", "延迟反馈改善错误率", "方向相反"),
        ("延迟反馈提高准确率", "即时反馈降低反应时间，延迟反馈与即时反馈的准确率没有显著差异", "无显著差异"),
        ("延迟反馈提高准确率", "准确率上，延迟反馈与即时反馈没有显著差异", "无显著差异"),
        (
            "Delayed feedback improved accuracy.",
            "In accuracy, delayed feedback and immediate feedback did not differ significantly.",
            "无显著差异",
        ),
    ],
)
def test_conflicting_answer_block_keeps_evidence_and_explains_the_conflict(
    claim: str, quote: str, keyword: str
) -> None:
    content = _build(claim, quote)
    block, = content["blocks"]

    assert block["type"] == "citation"
    assert block["evidence_ids"] == ["ev1"]
    assert block["citation_state"] == "unverified"
    assert keyword in block["verification_note"]
    assert keyword in block["verification"]["checks"][0]["detail"]
    assert block["verification"]["checks"][0]["kind"] == "direction"
    assert block["text"] == claim
    assert content["cited_evidence_ids"] == ["ev1"]
    assert content["unverified_evidence_ids"] == ["ev1"]


@pytest.mark.parametrize(
    ("claim", "conflict", "unrelated", "unrelated_marker"),
    [
        (
            "延迟反馈与即时反馈的准确率没有显著差异",
            "相比即时反馈，延迟反馈显著提高准确率",
            "无反馈与对照组的准确率没有显著差异",
            "对照组",
        ),
        (
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            "Compared with immediate feedback, delayed feedback significantly improved accuracy.",
            "There was no significant difference in accuracy between no feedback and the control group.",
            "control group",
        ),
    ],
)
def test_unrelated_no_difference_evidence_does_not_suppress_a_real_conflict(
    claim: str, conflict: str, unrelated: str, unrelated_marker: str
) -> None:
    for quotes in ([conflict, unrelated], [unrelated, conflict]):
        note = citation_direction_warning(claim, quotes)
        assert note, (claim, quotes)
        assert "无显著差异" in note
        assert conflict[:12] in note
        assert unrelated_marker not in note
        assert claim[:12] in note


@pytest.mark.parametrize(
    ("claim", "conflict", "unrelated", "unrelated_marker"),
    [
        (
            "延迟反馈与即时反馈的准确率没有显著差异",
            "相比即时反馈，延迟反馈显著提高准确率",
            "无反馈与对照组的准确率没有显著差异",
            "对照组",
        ),
        (
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            "Compared with immediate feedback, delayed feedback significantly improved accuracy.",
            "There was no significant difference in accuracy between no feedback and the control group.",
            "control group",
        ),
    ],
)
def test_unrelated_no_difference_evidence_keeps_the_conflict_block_unverified(
    claim: str, conflict: str, unrelated: str, unrelated_marker: str
) -> None:
    for quotes in ([conflict, unrelated], [unrelated, conflict]):
        content = _build_many(claim, quotes)
        block, = content["blocks"]

        assert block["type"] == "citation"
        assert block["evidence_ids"] == ["ev1", "ev2"]
        assert block["citation_state"] == "unverified"
        assert "无显著差异" in block["verification_note"]
        assert conflict[:12] in block["verification_note"]
        assert unrelated_marker not in block["verification_note"]
        assert "无显著差异" in block["verification"]["checks"][0]["detail"]
        assert block["text"] == claim
        assert content["cited_evidence_ids"] == ["ev1", "ev2"]
        assert content["unverified_evidence_ids"] == ["ev1", "ev2"]


# ---------------------------------------------------------------------------
# faithful paraphrases must not be reported as conflicts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("claim", "quotes"),
    [
        ("延迟反馈提高准确率", ["延迟反馈提高了准确率"]),
        ("延迟反馈降低准确率", ["延迟反馈降低准确率"]),
        ("相比即时反馈，延迟反馈降低准确率", ["相比即时反馈，延迟反馈降低准确率"]),
        ("与即时反馈相比，延迟反馈提高准确率", ["相比即时反馈，延迟反馈提高了准确率"]),
        ("相比即时反馈，延迟反馈降低准确率", ["相比延迟反馈，即时反馈提高准确率"]),
        ("相比即时反馈，延迟反馈降低准确率", ["相比延迟反馈，即时反馈改善准确率"]),
        ("相比即时反馈，延迟反馈提高反应时间", ["相比延迟反馈，即时反馈改善反应时间"]),
        ("相比即时反馈，延迟反馈提高错误率", ["相比延迟反馈，即时反馈改善错误率"]),
        ("Compared with immediate feedback, delayed feedback reduced accuracy.", ["Compared with delayed feedback, immediate feedback improved accuracy."]),
        ("Compared with immediate feedback, delayed feedback increased response time.", ["Compared with delayed feedback, immediate feedback improved response time."]),
        ("Compared with immediate feedback, delayed feedback increased error rate.", ["Compared with delayed feedback, immediate feedback improved error rate."]),
        ("Compared with immediate feedback, delayed feedback reduced accuracy.", ["Compared with delayed feedback, immediate feedback improved accuracy."]),
        ("延迟反馈提高准确率", ["延迟反馈改善准确率"]),
        ("延迟反馈降低反应时间", ["延迟反馈改善反应时间"]),
        ("延迟反馈降低错误率", ["延迟反馈改善错误率"]),
        ("Delayed feedback increased accuracy.", ["Delayed feedback improved accuracy."]),
        ("Delayed feedback reduced response time.", ["Delayed feedback improved response time."]),
        ("Delayed feedback reduced error rate.", ["Delayed feedback improved error rate."]),
        ("延迟反馈未提高准确率", ["延迟反馈未提高准确率"]),
        ("延迟反馈并未提高准确率", ["延迟反馈降低了准确率"]),
        ("延迟反馈未降低准确率", ["延迟反馈未降低准确率"]),
        ("延迟反馈未降低反应时间", ["延迟反馈未改善反应时间"]),
        ("延迟反馈未提高准确率", ["延迟反馈未改善准确率"]),
        ("Delayed feedback did not reduce response time.", ["Delayed feedback did not improve response time."]),
        ("延迟反馈与即时反馈的准确率没有显著差异", ["延迟反馈和即时反馈的准确率差异不显著"]),
        ("延迟反馈与即时反馈的准确率没有显著差异", ["延迟反馈与即时反馈的准确率没有显著差异"]),
        ("延迟反馈与即时反馈没有显著差异", ["延迟反馈和即时反馈之间没有显著差异"]),
        ("Delayed feedback improved accuracy.", ["Delayed feedback increased accuracy."]),
        ("Delayed feedback did not improve accuracy.", ["Delayed feedback reduced accuracy."]),
        (
            "There was no significant difference in accuracy between delayed feedback and immediate feedback.",
            ["Delayed feedback and immediate feedback did not differ significantly in accuracy."],
        ),
    ],
)
def test_faithful_paraphrase_is_not_flagged(claim: str, quotes: list[str]) -> None:
    assert citation_direction_warning(claim, quotes) is None


@pytest.mark.parametrize(
    ("claim", "quote"),
    [
        ("相比即时反馈，延迟反馈降低准确率", "相比即时反馈，延迟反馈降低准确率"),
        ("相比即时反馈，延迟反馈降低准确率", "相比延迟反馈，即时反馈提高准确率"),
        ("延迟反馈提高准确率", "相比无反馈，延迟反馈降低准确率"),
        ("延迟反馈降低反应时间", "延迟反馈改善反应时间"),
        ("延迟反馈降低错误率", "延迟反馈改善错误率"),
        ("延迟反馈提高准确率", "即时反馈降低反应时间，即时反馈与无反馈的准确率没有显著差异"),
        ("延迟反馈提高反应时间", "准确率上，延迟反馈与即时反馈没有显著差异"),
        ("即时反馈提高准确率", "延迟反馈降低反应时间，即时反馈与无反馈没有显著差异"),
        (
            "Delayed feedback increased response time.",
            "In accuracy, delayed feedback and immediate feedback did not differ significantly.",
        ),
    ],
)
def test_faithful_answer_block_stays_verified(claim: str, quote: str) -> None:
    content = _build(claim, quote)
    block, = content["blocks"]

    assert block["citation_state"] == "verified"
    assert not block.get("verification_note")
    assert block["text"] == claim
    assert content["cited_evidence_ids"] == ["ev1"]
    assert content["unverified_evidence_ids"] == []


@pytest.mark.parametrize(
    ("claim", "quotes"),
    [
        ("延迟反馈提高准确率", ["延迟反馈降低了反应时间，提高了准确率"]),
        ("延迟反馈提高准确率", ["即时反馈降低了准确率"]),
        ("延迟反馈提高准确率", ["延迟反馈降低了错误率"]),
        ("延迟反馈提高准确率", ["延迟反馈降低了准确率", "延迟反馈提高了准确率"]),
        ("延迟反馈提高准确率", ["延迟反馈降低了准确率，但仅限初学者"]),
        ("延迟反馈提高准确率", ["延迟反馈可能降低准确率"]),
        ("延迟反馈可能提高准确率", ["延迟反馈降低准确率"]),
        ("延迟反馈提高准确率", ["延迟反馈降低了准确率。即时反馈提高了准确率"]),
        ("延迟反馈提高准确率", ["Delayed feedback may reduce accuracy."]),
        ("延迟反馈提高准确率", []),
        ("相比即时反馈，延迟反馈提高准确率", ["相比无反馈，延迟反馈降低准确率"]),
        ("相比即时反馈，延迟反馈提高准确率", ["相比无反馈，延迟反馈提高准确率"]),
        ("相比无反馈，延迟反馈提高准确率", ["相比无反馈，即时反馈降低准确率"]),
        ("Compared with immediate feedback, delayed feedback improved accuracy.", ["Compared with no feedback, delayed feedback reduced accuracy."]),
        ("延迟反馈提高准确率", ["延迟反馈降低反应时间，即时反馈与无反馈的准确率没有显著差异"]),
        ("延迟反馈提高准确率", ["延迟反馈降低反应时间，即时反馈与无反馈没有显著差异"]),
        ("延迟反馈提高了准确率", ["延迟反馈改善了准确率和反应时间"]),
        ("即时反馈提高准确率", ["与即时反馈相比，准确率没有显著差异"]),
        (
            "Immediate feedback improved accuracy.",
            ["Compared with immediate feedback, there was no significant difference in accuracy."],
        ),
        ("延迟反馈提高反应时间", ["准确率上，延迟反馈与即时反馈没有显著差异"]),
        ("即时反馈提高准确率", ["延迟反馈降低反应时间，即时反馈与无反馈没有显著差异"]),
        (
            "Delayed feedback increased response time.",
            ["In accuracy, delayed feedback and immediate feedback did not differ significantly."],
        ),
        ("延迟反馈降低反应时间", ["准确率提高，反应时间上，延迟反馈与即时反馈没有显著差异"]),
    ],
)
def test_uncertain_or_mixed_evidence_is_not_flagged(claim: str, quotes: list[str]) -> None:
    assert citation_direction_warning(claim, quotes) is None


# ---------------------------------------------------------------------------
# numeric verification still runs alongside the direction check
# ---------------------------------------------------------------------------


def test_direction_and_numeric_conflicts_are_reported_together() -> None:
    content = _build(
        "研究招募了99名学生，延迟反馈提高准确率",
        "研究招募了96名学生。延迟反馈降低准确率",
    )
    block, = content["blocks"]

    assert block["citation_state"] == "unverified"
    assert "99" in block["verification_note"]
    assert "方向相反" in block["verification_note"]
    assert block["evidence_ids"] == ["ev1"]


def test_supported_numbers_do_not_turn_a_faithful_paraphrase_into_a_conflict() -> None:
    content = _build(
        "研究招募了96名学生，延迟反馈降低准确率",
        "研究招募了96名学生。延迟反馈降低准确率",
    )
    block, = content["blocks"]

    assert block["citation_state"] == "verified"
    assert not block.get("verification_note")


# ---------------------------------------------------------------------------
# end-to-end turn: citation block and MessageEvidenceLink stay in sync
# ---------------------------------------------------------------------------


@pytest.fixture()
def db(tmp_path) -> Database:
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)
    database = Database(settings)
    database.migrate()
    yield database
    database.dispose()


class _StubGateway:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def complete_structured(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"stage": contract, "payload": payload, **kwargs})
        return {"keywords": [], "_meta": {"model_call_id": "mc_rewrite", "provider_mode": "mock"}}

    async def run_agent(self, contract: Any, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"stage": contract, "payload": payload, **kwargs})
        return {**self.response, "_meta": {"model_call_id": "mc_chat", "provider_mode": "mock"}}


def _seed_turn(db: Database, quote: str) -> tuple[dict[str, Any], str, str]:
    with db.session() as session:
        project = Project(id="prj_cit03", name="citation03")
        session.add(project)
        session.flush()
        document = Document(
            id=new_id("doc"),
            project_id=project.id,
            paper_no="P1",
            title="P1",
            file_sha256="0" * 64,
            stored_path="/tmp/citation03.pdf",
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
            text=quote,
        )
        session.add(block)
        session.flush()
        evidence = Evidence(
            id=new_id("EV"),
            project_id=project.id,
            document_id=document.id,
            block_id=block.id,
            page_id=page.id,
            page_index=0,
            quote_raw=quote,
            quote_norm=quote.lower(),
            quote_hash="0" * 64,
        )
        session.add(evidence)
        session.flush()
        conversation = Conversation(
            id="cnv_cit03",
            project_id=project.id,
            title="citation03",
            scope_json={"project_id": project.id},
        )
        session.add(conversation)
        session.flush()
        document_id = document.id
        evidence_id = evidence.id

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_cit03",
        question="延迟反馈如何影响准确率？",
        project_id="prj_cit03",
        scope={"document_ids": [document_id], "evidence_ids": [evidence_id]},
    )
    return turn, document_id, evidence_id


async def _execute(db: Database, gateway: _StubGateway, turn_id: str) -> dict[str, Any]:
    try:
        return await chat_service._run_turn(db, gateway, db.settings, turn_id)
    finally:
        cancellations.remove(turn_id)


def _seed_turn_with_quotes(db: Database, quotes: list[str]) -> tuple[dict[str, Any], list[str]]:
    with db.session() as session:
        project = Project(id="prj_cit03_multi", name="citation03 multi")
        session.add(project)
        session.flush()
        document = Document(
            id=new_id("doc"),
            project_id=project.id,
            paper_no="P1",
            title="P1",
            file_sha256="0" * 64,
            stored_path="/tmp/citation03-multi.pdf",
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
            text=" ".join(quotes),
        )
        session.add(block)
        session.flush()
        evidence_ids: list[str] = []
        for index, quote in enumerate(quotes):
            evidence = Evidence(
                id=new_id("EV"),
                project_id=project.id,
                document_id=document.id,
                block_id=block.id,
                page_id=page.id,
                page_index=0,
                quote_raw=quote,
                quote_norm=quote.lower(),
                quote_hash=f"{index:064d}",
            )
            session.add(evidence)
            session.flush()
            evidence_ids.append(evidence.id)
        conversation = Conversation(
            id="cnv_cit03_multi",
            project_id=project.id,
            title="citation03 multi",
            scope_json={"project_id": project.id},
        )
        session.add(conversation)
        session.flush()
        document_id = document.id

    turn = chat_service.create_turn(
        db,
        conversation_id="cnv_cit03_multi",
        question="延迟反馈如何影响准确率？",
        project_id="prj_cit03_multi",
        scope={"document_ids": [document_id], "evidence_ids": evidence_ids},
    )
    return turn, evidence_ids


async def test_conflicting_turn_keeps_the_evidence_link_openable(db: Database) -> None:
    turn, _document_id, evidence_id = _seed_turn(db, "相比即时反馈，延迟反馈降低准确率")
    gateway = _StubGateway(
        {
            "answer_status": "answered",
            "statements": [
                {"text": "相比即时反馈，延迟反馈提高准确率", "evidence_ids": ["E1"]}
            ],
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    content = result["content"]
    block, = content["blocks"]
    assert block["evidence_ids"] == [evidence_id]
    assert block["citation_state"] == "unverified"
    assert "方向相反" in block["verification_note"]
    assert "方向相反" in block["verification"]["checks"][0]["detail"]
    assert block["text"] == "相比即时反馈，延迟反馈提高准确率"
    assert content["cited_evidence_ids"] == [evidence_id]
    assert content["unverified_evidence_ids"] == [evidence_id]

    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == result["message_id"])
            ).scalars()
        )
    assert [(link.evidence_id, link.citation_state) for link in links] == [(evidence_id, "unverified")]


async def test_unrelated_no_difference_evidence_does_not_suppress_conflict_links(db: Database) -> None:
    claim = "延迟反馈与即时反馈的准确率没有显著差异"
    conflict = "相比即时反馈，延迟反馈显著提高准确率"
    unrelated = "无反馈与对照组的准确率没有显著差异"
    turn, evidence_ids = _seed_turn_with_quotes(db, [unrelated, conflict])
    gateway = _StubGateway(
        {
            "answer_status": "answered",
            "statements": [{"text": claim, "evidence_ids": ["E1", "E2"]}],
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    block, = result["content"]["blocks"]
    assert block["evidence_ids"] == evidence_ids
    assert block["citation_state"] == "unverified"
    assert "无显著差异" in block["verification_note"]
    assert conflict[:12] in block["verification_note"]
    assert "对照组" not in block["verification_note"]

    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == result["message_id"])
            ).scalars()
        )
    assert sorted((link.evidence_id, link.citation_state) for link in links) == sorted(
        (evidence_id, "unverified") for evidence_id in evidence_ids
    )


async def test_faithful_turn_links_evidence_as_verified(db: Database) -> None:
    turn, _document_id, evidence_id = _seed_turn(db, "相比即时反馈，延迟反馈降低准确率")
    gateway = _StubGateway(
        {
            "answer_status": "answered",
            "statements": [
                {"text": "相比即时反馈，延迟反馈降低准确率", "evidence_ids": ["E1"]}
            ],
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    block, = result["content"]["blocks"]
    assert block["citation_state"] == "verified"
    assert not block.get("verification_note")

    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == result["message_id"])
            ).scalars()
        )
    assert [(link.evidence_id, link.citation_state) for link in links] == [(evidence_id, "verified")]


async def test_fabricated_alias_is_still_rejected_not_turned_into_a_citation(db: Database) -> None:
    turn, _document_id, _evidence_id = _seed_turn(db, "延迟反馈降低准确率")
    gateway = _StubGateway(
        {
            "answer_status": "answered",
            "statements": [{"text": "延迟反馈提高准确率", "evidence_ids": ["E999"]}],
        }
    )
    result = await _execute(db, gateway, turn["turn_id"])

    assert result["status"] == "complete", result
    content = result["content"]
    assert content["cited_evidence_ids"] == []
    assert content["blocks"][0] == {"type": "text", "text": "延迟反馈提高准确率", "uncited": True}

    with db.session() as session:
        links = list(
            session.execute(
                select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == result["message_id"])
            ).scalars()
        )
    assert links == []
