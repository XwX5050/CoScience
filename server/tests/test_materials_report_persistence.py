from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import func, select

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result
from app.errors import CoScienceError
from app.llm.gateway import _RuntimeHandle
from app.models import Artifact, ModelCall, Report
from app.services.retrieval import candidates_for_document
from tests.conftest import import_corpus, wait_task


class ContractMock(FakeAiRuntimeClient):
    """Deterministic new-contract runtime for the persistence tests."""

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
                arguments = {
                    "summary": {
                        "text": "研究材料总览。",
                        "evidence_ids": [evidence[0]["alias"]] if evidence else [],
                    },
                    "challenges": [],
                }
                tool = "submit_materials_summary"
            else:
                cards = []
                for index, document in enumerate(payload.get("documents") or []):
                    aliases = [item["alias"] for item in document.get("evidence") or []]
                    cards.append(
                        {
                            "document_id": document["document_id"],
                            "paper_no": document.get("paper_no") or "",
                            "relevance": "与当前研究直接相关。",
                            "relevance_level": ("high", "medium", "low")[index % 3],
                            "usable_content": (
                                [{"text": "可用研究内容。", "evidence_ids": [aliases[0]]}] if aliases else []
                            ),
                            "purpose": "可用于研究现状梳理。",
                            "boundary": "仅限原样本与情境。",
                            "deep_read": "建议阅读方法与结果部分。",
                        }
                    )
                arguments = {"cards": cards}
                tool = "submit_materials_cards"
        elif request.stage == "report":
            keys = list(group.get("keys") or [])
            evidence = [item["alias"] for item in payload.get("evidence") or []]
            sections = []
            for index, key in enumerate(keys):
                alias = evidence[index % len(evidence)] if evidence else ""
                sections.append(
                    {
                        "key": key,
                        "title": key,
                        "origin": "source_statement",
                        "paragraphs": [
                            {"text": f"{key} 段落。", "evidence_ids": [alias] if alias else []}
                        ],
                    }
                )
            arguments = {"document_id": payload["document_id"], "sections": sections}
            if group.get("kind") != "report_first":
                arguments["key_quotes"] = [{"evidence_ids": [evidence[0]]}] if evidence else []
            tool = "submit_report"
        else:
            raise AssertionError(f"unexpected stage: {request.stage}")
        return fake_structured_result(arguments, tool_name=tool)


@pytest.fixture(autouse=True)
def contract_runtime(monkeypatch, live_server):
    runtime = ContractMock()
    gateway = live_server["app"].state.gateway
    monkeypatch.setattr(
        gateway,
        "_handle",
        _RuntimeHandle(runtime, live_server["app"].state.settings),
    )
    return runtime


def _parsed_project(client: httpx.Client, corpus, count: int = 1) -> tuple[dict, list[str]]:
    project = client.post(
        "/api/v1/projects",
        json={"name": "材料与报告缓存项目", "research_direction": "反馈与学习", "research_question": "反馈如何影响学习？", "purpose": "文献综述"},
    ).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, document_ids


def _call_count(db, project_id: str, stage: str) -> int:
    with db.session() as session:
        return int(
            session.execute(select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project_id, ModelCall.stage == stage)).scalar()
            or 0
        )


def test_materials_current_restore_and_identical_request_reuse(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus, 2)
    project_id = project["id"]
    db = live_server["app"].state.db
    missing = client.get(f"/api/v1/projects/{project_id}/materials/current")
    assert missing.status_code == 404
    assert missing.json().get("code") == "NOT_FOUND"
    assert _call_count(db, project_id, "materials") == 0

    created = client.post(f"/api/v1/projects/{project_id}/materials", json={})
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["reused"] is False
    # two documents -> one card batch plus one summary request
    assert _call_count(db, project_id, "materials") == 2

    restored = client.get(f"/api/v1/projects/{project_id}/materials/current")
    assert restored.status_code == 200, restored.text
    assert restored.json()["artifact_id"] == first["artifact_id"]
    assert restored.json()["content"] == first["content"]
    assert restored.json()["provider_mode"] == "mock"
    assert _call_count(db, project_id, "materials") == 2

    repeated = client.post(f"/api/v1/projects/{project_id}/materials", json={})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["artifact_id"] == first["artifact_id"]
    assert repeated.json()["reused"] is True
    assert _call_count(db, project_id, "materials") == 2
    with db.session() as session:
        current = list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project_id, Artifact.kind == "materials", Artifact.is_current.is_(True))
            ).scalars()
        )
        assert len(current) == 1


def test_materials_cache_tracks_profile_scope_and_evidence_content(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus, 2)
    project_id = project["id"]
    db = live_server["app"].state.db
    first = client.post(f"/api/v1/projects/{project_id}/materials", json={}).json()
    scoped_request = {
        "research_direction": "反馈与学习",
        "research_question": "哪些结果可用于实验设计？",
        "purpose": "设计新实验",
        "document_ids": [document_ids[0]],
    }
    scoped = client.post(f"/api/v1/projects/{project_id}/materials", json=scoped_request)
    assert scoped.status_code == 200, scoped.text
    second = scoped.json()
    assert second["artifact_id"] != first["artifact_id"]
    assert _call_count(db, project_id, "materials") == 4

    repeated = client.post(f"/api/v1/projects/{project_id}/materials", json=scoped_request).json()
    assert repeated["artifact_id"] == second["artifact_id"]
    assert _call_count(db, project_id, "materials") == 4

    default_restored = client.get(f"/api/v1/projects/{project_id}/materials/current")
    assert default_restored.status_code == 200, default_restored.text
    assert default_restored.json()["artifact_id"] == first["artifact_id"]
    scoped_restored = client.get(
        f"/api/v1/projects/{project_id}/materials/current",
        params={
            "research_direction": scoped_request["research_direction"],
            "research_question": scoped_request["research_question"],
            "purpose": scoped_request["purpose"],
            "document_ids": document_ids[:1],
        },
    )
    assert scoped_restored.status_code == 200, scoped_restored.text
    assert scoped_restored.json()["artifact_id"] == second["artifact_id"]
    assert _call_count(db, project_id, "materials") == 4

    with db.session() as session:
        evidence = candidates_for_document(session, project_id, document_ids[0], limit=1)[0]
        evidence.quote_raw += " 本地证据版本变化。"
    changed = client.post(f"/api/v1/projects/{project_id}/materials", json=scoped_request)
    assert changed.status_code == 200, changed.text
    assert changed.json()["artifact_id"] != second["artifact_id"]
    assert _call_count(db, project_id, "materials") == 6


def test_report_current_restore_and_focus_specific_reuse(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    db = live_server["app"].state.db
    document_id = document_ids[0]
    missing = client.get(f"/api/v1/documents/{document_id}/reports/current?focus=方法与局限")
    assert missing.status_code == 404
    assert _call_count(db, project["id"], "report") == 0

    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["reused"] is False
    assert _call_count(db, project["id"], "report") == 1

    restored = client.get(f"/api/v1/documents/{document_id}/reports/current?focus=方法与局限")
    assert restored.status_code == 200, restored.text
    assert restored.json()["report_id"] == first["report_id"]
    assert restored.json()["artifact_id"] == first["artifact_id"]
    assert restored.json()["reused"] is True
    assert restored.json()["provider_mode"] == "mock"
    assert restored.json()["content"] == first["content"]
    assert _call_count(db, project["id"], "report") == 1

    repeated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["report_id"] == first["report_id"]
    assert repeated.json()["reused"] is True
    assert _call_count(db, project["id"], "report") == 1

    other_focus = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "实验结果"})
    assert other_focus.status_code == 200, other_focus.text
    assert other_focus.json()["report_id"] != first["report_id"]
    assert _call_count(db, project["id"], "report") == 2

    back_to_original = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert back_to_original.status_code == 200, back_to_original.text
    assert back_to_original.json()["report_id"] == first["report_id"]
    assert back_to_original.json()["reused"] is True
    assert _call_count(db, project["id"], "report") == 2


def test_report_current_rejects_stale_evidence(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "证据版本"})
    assert created.status_code == 200, created.text
    with live_server["app"].state.db.session() as session:
        evidence = candidates_for_document(session, project["id"], document_id, limit=1)[0]
        evidence.quote_raw += " 报告生成后的证据变化。"
    restored = client.get(f"/api/v1/documents/{document_id}/reports/current?focus=证据版本")
    assert restored.status_code == 404
    assert restored.json()["code"] == "NOT_FOUND"


def test_failed_report_is_not_current_and_can_be_retried(client: httpx.Client, live_server, corpus, monkeypatch) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def fail(contract, payload, **kwargs):
        raise CoScienceError("MODEL_UPSTREAM_FAILED", message="测试模拟模型上游失败")

    original = live_server["app"].state.gateway.complete_structured
    monkeypatch.setattr(live_server["app"].state.gateway, "complete_structured", fail)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "失败恢复"})
    assert response.status_code >= 500, response.text
    db = live_server["app"].state.db
    with db.session() as session:
        failed = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert failed.status == "failed"
        assert failed.artifact_id is None
    assert client.get(f"/api/v1/documents/{document_id}/reports/current?focus=失败恢复").status_code == 404

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_structured", original)
    retry = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "失败恢复"})
    assert retry.status_code == 200, retry.text
    with db.session() as session:
        states = list(session.execute(select(Report.status).where(Report.document_id == document_id)).scalars())
        assert states == ["failed", "ready"]
    assert client.get(f"/api/v1/documents/{document_id}/reports/current?focus=失败恢复").status_code == 200


def test_report_rejects_unknown_evidence_without_ready_artifact(client: httpx.Client, live_server, corpus, monkeypatch) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def invalid_alias(contract, payload, **kwargs):
        return {
            "_meta": {"model_id": "fake", "prompt_hash": "fake", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "document_id": document_id,
            "sections": [
                {
                    "key": key,
                    "title": key,
                    "origin": "agent_summary",
                    "paragraphs": [{"text": "不能绑定真实原文的观点。", "evidence_ids": ["E999"]}],
                }
                for key in (
                    "research_question",
                    "argument_chain",
                    "method_data",
                    "results",
                    "limitations",
                )
            ],
            "key_quotes": [],
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_structured", invalid_alias)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "引用校验"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        failed = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert failed.status == "failed"
        assert failed.artifact_id is None
        assert not list(session.execute(select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")).scalars())
    assert client.get(f"/api/v1/documents/{document_id}/reports/current?focus=引用校验").status_code == 404


def test_materials_rejects_cross_document_card_evidence(client: httpx.Client, live_server, corpus, monkeypatch) -> None:
    project, document_ids = _parsed_project(client, corpus, 2)

    async def cross_document_evidence(contract, payload, **kwargs):
        if (payload.get("group") or {}).get("kind") == "summary":
            evidence = payload.get("evidence") or []
            return {
                "_meta": {"model_id": "fake", "prompt_hash": "fake", "provider_mode": "mock", "model_call_id": "mc-fake"},
                "summary": {"text": "跨文献汇总。", "evidence_ids": [evidence[0]["alias"]] if evidence else []},
                "challenges": [],
            }
        documents = payload["documents"]
        cards = [
            {
                "document_id": document["document_id"],
                "paper_no": document["paper_no"],
                "relevance": "相关",
                "relevance_level": "high",
                "usable_content": [],
                "purpose": "实验设计",
                "boundary": "仅限原样本",
                "deep_read": "方法部分",
            }
            for document in documents
        ]
        cards[0]["usable_content"] = [
            {"text": "错误挂接另一篇论文的证据。", "evidence_ids": [documents[1]["evidence"][0]["alias"]]}
        ]
        return {
            "_meta": {"model_id": "fake", "prompt_hash": "fake", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "cards": cards,
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_structured", cross_document_evidence)
    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")).scalars()
        )
