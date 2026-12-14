"""Regression tests for pragmatic evidence and verification relaxation."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database, ensure_fts
from app.ids import new_id
from app.llm.gateway import _RuntimeHandle
from app.models import (
    Artifact,
    Block,
    Claim,
    Document,
    Evidence,
    EvidenceLink,
    Page,
    PaperCard,
    ParseRun,
    Project,
    Report,
)
from app.services.analysis import SUMMARY_SLOTS
from app.services.numeric import verify_numbers
from app.services.task_verify import build_verification
from tests.conftest import import_corpus, wait_task


@pytest.fixture()
def verify_db(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _seed_summary_doc(
    db: Database,
    *,
    statuses: dict[str, str] | None = None,
    statement_types: dict[str, str] | None = None,
    with_links: dict[str, bool] | None = None,
    active_evidence: bool = True,
) -> tuple[str, str]:
    project_id = new_id("prj")
    document_id = new_id("doc")
    parse_run_id = new_id("run")
    page_id = new_id("pg")
    block_id = new_id("blk")
    card_id = new_id("card")
    evidence_id = f"EV-{new_id('ev')}"
    statuses = statuses or {}
    statement_types = statement_types or {}
    with_links = with_links or {}
    quote = "96 children participated."
    with db.session() as session:
        session.add(Project(id=project_id, name="校验放宽测试"))
        session.flush()
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="Verification Paper",
                file_sha256="a" * 64,
                stored_path="/tmp/v1.pdf",
                page_count=1,
                status="analyzed",
            )
        )
        session.flush()
        session.add(ParseRun(id=parse_run_id, document_id=document_id, status="complete"))
        session.flush()
        session.add(
            Page(
                id=page_id,
                document_id=document_id,
                parse_run_id=parse_run_id,
                pdf_page_index=0,
                width=100.0,
                height=100.0,
                text=quote,
            )
        )
        session.flush()
        session.add(
            Block(
                id=block_id,
                document_id=document_id,
                page_id=page_id,
                page_index=0,
                block_no=1,
                reading_order=1,
                kind="text",
                text=quote,
                section="results",
                indexed=True,
            )
        )
        session.flush()
        session.add(
            Evidence(
                id=evidence_id,
                project_id=project_id,
                document_id=document_id,
                block_id=block_id,
                page_id=page_id,
                page_index=0,
                quote_raw=quote,
                quote_norm=quote.lower(),
                quote_hash=f"hash-{document_id}",
                bbox_json=[0.0, 0.0, 1.0, 1.0],
                char_start=0,
                char_end=len(quote),
                state="active" if active_evidence else "superseded",
            )
        )
        session.add(
            PaperCard(
                id=card_id,
                project_id=project_id,
                document_id=document_id,
                artifact_version=1,
                fields_json={},
                prompt_hash="p",
                validity_key="k",
                is_current=True,
            )
        )
        session.flush()
        for ordinal, slot in enumerate(SUMMARY_SLOTS, start=1):
            stmt_type = statement_types.get(slot, "direct")
            status = statuses.get(slot, "ok")
            claim_id = new_id("clm")
            session.add(
                Claim(
                    id=claim_id,
                    project_id=project_id,
                    document_id=document_id,
                    kind="summary",
                    ordinal=ordinal,
                    slot=slot,
                    text=f"{slot} text",
                    statement_type=stmt_type,
                    status=status,
                    artifact_id=card_id,
                )
            )
            session.flush()
            if with_links.get(slot, True):
                session.add(
                    EvidenceLink(
                        id=new_id("el"),
                        claim_id=claim_id,
                        evidence_id=evidence_id,
                        relation="supports",
                        origin="model",
                        support_level="unverified",
                    )
                )
    return project_id, document_id


def test_build_verification_allows_needs_review_and_unverified_claims(verify_db: Database) -> None:
    project_id, document_id = _seed_summary_doc(
        verify_db,
        statuses={
            "method": "needs_review",
            "data": "needs_review",
            "result": "needs_review",
        },
        statement_types={
            "method": "unverified",
            "data": "not_reported_conflict",
            "result": "direct",
        },
        with_links={
            "method": False,
            "data": False,
            "result": True,
        },
    )
    with verify_db.session() as session:
        detail = build_verification(
            session,
            project_id=project_id,
            document_ids=[document_id],
        )
    assert detail["verified"] is True
    assert detail["summaries_ok"] is True
    assert detail["needs_review_count"] == 3
    assert detail["summaries"][0]["links_ok"] is True
    assert detail["summaries"][0]["status_ok"] is True
    assert detail["summaries"][0]["needs_review_claims"] == 3


def test_build_verification_still_rejects_broken_links_or_unlinked_ok_direct_claims(verify_db: Database) -> None:
    p1, d1 = _seed_summary_doc(
        verify_db,
        statuses={"result": "ok"},
        statement_types={"result": "direct"},
        with_links={"result": False},
    )
    with verify_db.session() as session:
        missing_ok_link = build_verification(session, project_id=p1, document_ids=[d1])
    assert missing_ok_link["verified"] is False
    assert missing_ok_link["summaries"][0]["links_ok"] is False

    p2, d2 = _seed_summary_doc(
        verify_db,
        statuses={"result": "needs_review"},
        statement_types={"result": "unverified"},
        with_links={"result": True},
        active_evidence=False,
    )
    with verify_db.session() as session:
        stale_link = build_verification(session, project_id=p2, document_ids=[d2])
    assert stale_link["verified"] is False
    assert stale_link["summaries"][0]["links_ok"] is False


def test_numeric_verification_accepts_english_words_and_conservative_rounding() -> None:
    assert verify_numbers("研究分为三组，共纳入两个条件。", ["Participants were assigned to three groups across two conditions."]).ok
    assert verify_numbers("共2组样本。", ["We compared two groups."]).ok
    assert verify_numbers("准确率为 96%。", ["Accuracy reached 95.6% on the benchmark."]).ok
    assert verify_numbers("准确率为 96%。", ["The ratio was 0.956."]).ok
    assert verify_numbers("比例为 0.96。", ["Accuracy was 95.6%."]).ok
    assert verify_numbers("相关性为 0.87。", ["Correlation was 0.874."]).ok
    assert verify_numbers("样本约 1.1M 条。", ["Total rows: 1,140,000."]).ok

    assert not verify_numbers("结果为97", ["结果为96"]).ok
    assert not verify_numbers("The study used 7 groups.", ["The study used 5 groups."]).ok
    assert not verify_numbers("准确率为 98%。", ["Accuracy reached 95.6%."]).ok


class _ForbiddenFieldsRuntime(FakeAiRuntimeClient):
    """Fake runtime whose structured tool output includes quote/page fields."""

    def __init__(self) -> None:
        super().__init__(mode="mock")

    async def generate(
        self,
        request,
        *,
        deadline_at,
        cancel_event,
        on_text_delta=None,
        on_tool_delta=None,
        on_reset=None,
        on_start=None,
    ):
        self.requests.append(request)
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        payload = json.loads(request.messages[0]["content"])["payload"]
        group = payload.get("group") if isinstance(payload.get("group"), dict) else {}
        if request.stage == "materials":
            if group.get("kind") == "summary":
                evidence = payload.get("evidence") or []
                alias = [evidence[0]["alias"]] if evidence else []
                arguments = {
                    "summary": {
                        "text": "研究材料总览。",
                        "evidence_ids": alias,
                        "quote": "model quote",
                        "page": 1,
                    },
                    "challenges": [],
                }
                tool = "submit_materials_summary"
            else:
                cards = []
                for document in payload.get("documents") or []:
                    aliases = [item["alias"] for item in document.get("evidence") or []]
                    cards.append(
                        {
                            "document_id": document["document_id"],
                            "paper_no": document.get("paper_no") or "",
                            "relevance": "与研究问题直接相关。",
                            "relevance_level": "high",
                            "usable_content": (
                                [
                                    {
                                        "text": "可用证据。",
                                        "evidence_ids": [aliases[0]],
                                        "quote": "extra quote",
                                        "page_index": 0,
                                    }
                                ]
                                if aliases
                                else []
                            ),
                            "purpose": "方法参考",
                            "boundary": "仅限原样本",
                            "deep_read": "详见结果部分",
                        }
                    )
                arguments = {"cards": cards}
                tool = "submit_materials_cards"
        elif request.stage == "report":
            keys = list(group.get("keys") or [])
            evidence = [item["alias"] for item in payload.get("evidence") or []]
            sections = [
                {
                    "key": key,
                    "title": key,
                    "origin": "source_statement",
                    "paragraphs": [
                        {
                            "text": f"{key} 精读内容。",
                            "evidence_ids": [evidence[index % len(evidence)]] if evidence else [],
                            "quote": "model quote",
                            "url": "https://example.invalid",
                        }
                    ],
                }
                for index, key in enumerate(keys)
            ]
            arguments = {"document_id": payload["document_id"], "sections": sections}
            if group.get("kind") != "report_first":
                arguments["key_quotes"] = [{"evidence_ids": [evidence[0]]}] if evidence else []
            tool = "submit_report"
        else:
            raise AssertionError(f"unexpected stage: {request.stage}")
        return fake_structured_result(arguments, tool_name=tool)


def test_materials_and_report_strip_forbidden_quote_fields_cleanly(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    created = client.post(
        "/api/v1/projects",
        json={
            "name": "材料与报告过滤测试",
            "research_direction": "反馈研究",
            "research_question": "即时反馈有何作用？",
            "purpose": "精读测试",
        },
    ).json()
    imported = import_corpus(client, created["id"], corpus[:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    runtime = _ForbiddenFieldsRuntime()
    monkeypatch.setattr(
        live_server["app"].state.gateway,
        "_handle",
        _RuntimeHandle(runtime, live_server["app"].state.settings),
    )

    mat_resp = client.post(f"/api/v1/projects/{created['id']}/materials", json={})
    assert mat_resp.status_code == 200, mat_resp.text
    summary_block = mat_resp.json()["content"]["summary"]
    assert "quote" not in summary_block
    assert "page" not in summary_block

    rep_resp = client.post(f"/api/v1/documents/{document_ids[0]}/reports", json={"focus": "引文清理"})
    assert rep_resp.status_code == 200, rep_resp.text
    first_para = rep_resp.json()["content"]["sections"][0]["paragraphs"][0]
    assert "quote" not in first_para
    assert "url" not in first_para
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Report).where(Report.document_id == document_ids[0])).scalar_one().status == "ready"
        assert list(
            session.execute(select(Artifact).where(Artifact.project_id == created["id"], Artifact.kind == "materials")).scalars()
        )


def test_regenerate_matrix_upgrades_to_literature_review_when_cards_missing_and_stays_matrix_after(
    client: httpx.Client, corpus
) -> None:
    created = client.post(
        "/api/v1/projects",
        json={
            "name": "自动补全卡片矩阵测试",
            "research_direction": "反馈",
            "research_question": "两篇论文差异如何？",
            "purpose": "矩阵测试",
        },
    ).json()
    import_corpus(client, created["id"], corpus[:2])

    first = client.post(f"/api/v1/projects/{created['id']}/matrix", json={})
    assert first.status_code == 202, first.text
    first_task_id = first.json()["task_id"]
    first_detail = client.get(f"/api/v1/tasks/{first_task_id}")
    assert first_detail.status_code == 200, first_detail.text
    assert first_detail.json()["kind"] == "literature_review"

    finished = wait_task(client, first_task_id, timeout=180)
    assert finished["state"] == "complete", finished

    second = client.post(f"/api/v1/projects/{created['id']}/matrix", json={})
    assert second.status_code == 202, second.text
    second_task_id = second.json()["task_id"]
    second_detail = client.get(f"/api/v1/tasks/{second_task_id}")
    assert second_detail.status_code == 200, second_detail.text
    assert second_detail.json()["kind"] == "matrix"
    second_finished = wait_task(client, second_task_id, timeout=180)
    assert second_finished["state"] == "complete", second_finished
