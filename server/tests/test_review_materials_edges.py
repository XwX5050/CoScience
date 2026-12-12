"""Independent review round 4: materials/report production-chain edge contracts.

Covers:
- the mock and live payload contracts must both produce ``relevance_level``;
- the mock assigns deterministic high/medium/low levels, so a real Mock ``high``
  filter is non-empty;
- stored artifacts keep the model rating; relevance stays a response filter;
- empty (and legacy null/missing) levels normalize to ``unrated``; invalid
  levels are rejected by the contract without an artifact;
- restored legacy artifacts pass the same shape validation as fresh output
  (summary object, challenges list, paragraph text string) and a malformed old
  artifact is NOT_FOUND instead of 200/500;
- a soft-deleted document hides its report from BOTH POST and GET (404);
- a non-string focus is VALIDATION_FAILED (422);
- material/report timestamps use the shared UTC serializer;
- ``services.materials`` re-exports SYSTEM_PROMPT.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import httpx
import pytest
from sqlalchemy import func, select

from app.ai.client import FakeAiRuntimeClient, fake_structured_result
from app.llm.gateway import _RuntimeHandle
from app.models import Artifact, ModelCall, Report
from tests.conftest import import_corpus, wait_task


class MaterialsContractRuntime(FakeAiRuntimeClient):
    """New-contract runtime that returns per-group materials arguments."""

    def __init__(self, cards_builder, summary_builder=None) -> None:
        super().__init__(mode="mock")
        self.cards_builder = cards_builder
        self.summary_builder = summary_builder or _summary_payload
        self.requests = []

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
        payload = json.loads(request.messages[0]["content"])["payload"]
        group = payload.get("group") if isinstance(payload.get("group"), dict) else {}
        if group.get("kind") == "summary":
            arguments = self.summary_builder(payload)
            tool = "submit_materials_summary"
        else:
            arguments = {"cards": self.cards_builder(payload)}
            tool = "submit_materials_cards"
        return fake_structured_result(arguments, tool_name=tool)


def _project(client: httpx.Client, name: str = "材料报告边缘项目") -> dict:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _parsed_project(client: httpx.Client, corpus, count: int = 1) -> tuple[dict, list[str]]:
    project = _project(client)
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, document_ids


def _call_count(db, project_id: str, stage: str) -> int:
    with db.session() as session:
        return int(
            session.execute(
                select(func.count())
                .select_from(ModelCall)
                .where(ModelCall.project_id == project_id, ModelCall.stage == stage)
            ).scalar()
            or 0
        )


_MISSING = object()


def _install_runtime(monkeypatch, live_server, runtime):
    gateway = live_server["app"].state.gateway
    monkeypatch.setattr(
        gateway,
        "_handle",
        _RuntimeHandle(runtime, live_server["app"].state.settings),
    )
    return runtime


def _card(payload: dict, *, level: object = _MISSING, index: int = 0, document_index: int = 0) -> dict:
    document = payload["documents"][document_index]
    aliases = [item["alias"] for item in document["evidence"]]
    card = {
        "document_id": document["document_id"],
        "paper_no": document["paper_no"],
        "relevance": f"相关卡片 {index}",
        "usable_content": [{"text": f"可用内容 {index}", "evidence_ids": [aliases[index % len(aliases)]]}],
        "purpose": "实验设计",
        "boundary": "仅限原样本",
        "deep_read": "方法部分",
    }
    if level is not _MISSING:
        card["relevance_level"] = level
    return card


def _summary_payload(payload: dict) -> dict:
    evidence = payload.get("evidence") or []
    return {
        "summary": {
            "text": "汇总。",
            "evidence_ids": [evidence[0]["alias"]] if evidence else [],
        },
        "challenges": [],
    }


def _report_sections(payload: dict) -> list[dict]:
    alias = payload["evidence"][0]["alias"]
    return [
        {
            "key": "research_question",
            "title": "研究问题",
            "origin": "source_statement",
            "paragraphs": [{"text": "研究问题引文。", "evidence_ids": [alias]}],
        }
    ]


def _rewrite_artifact(live_server, artifact_id: str, mutate) -> None:
    """Tamper a stored artifact the way an older/broken writer could have."""
    db = live_server["app"].state.db
    with db.session() as session:
        artifact = session.get(Artifact, artifact_id)
        assert artifact is not None and artifact.path
        path = pathlib.Path(artifact.path)
        content = json.loads(path.read_text(encoding="utf-8"))
        mutate(content)
        text = json.dumps(content, ensure_ascii=False, indent=2)
        path.write_text(text, encoding="utf-8")
        artifact.content_hash = hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------------------
# 1) mock/live relevance_level producer
# ---------------------------------------------------------------------------


def test_real_mock_assigns_deterministic_levels_and_high_filter_is_non_empty(client: httpx.Client, corpus) -> None:
    project, _ = _parsed_project(client, corpus, 3)
    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    cards = created.json()["content"]["cards"]
    assert len(cards) == 3
    assert [card.get("relevance_level") for card in cards] == ["high", "medium", "low"]

    for level in ("high", "medium", "low"):
        filtered = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": level})
        assert filtered.status_code == 200, filtered.text
        filtered_cards = filtered.json()["content"]["cards"]
        assert filtered_cards, f"真实 Mock 的 {level} 筛选不得为空"
        assert all(card["relevance_level"] == level for card in filtered_cards)

    stored = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert stored.status_code == 200, stored.text
    assert [card["relevance_level"] for card in stored.json()["content"]["cards"]] == ["high", "medium", "low"]


def test_live_materials_payload_instructs_relevance_level(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = MaterialsContractRuntime(lambda payload: [_card(payload, level="high")])
    _install_runtime(monkeypatch, live_server, runtime)

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 200, response.text
    assert len(runtime.requests) == 2

    cards_payload = json.loads(runtime.requests[0].messages[0]["content"])["payload"]
    contract_text = json.dumps(cards_payload, ensure_ascii=False)
    assert "relevance_level" in contract_text, "live payload 必须指示 relevance_level 字段"
    for level in ("high", "medium", "low"):
        assert level in contract_text
    summary_payload = json.loads(runtime.requests[1].messages[0]["content"])["payload"]
    assert summary_payload["group"]["kind"] == "summary"
    assert summary_payload["cards"][0]["document_id"] == cards_payload["documents"][0]["document_id"]


# ---------------------------------------------------------------------------
# 2) stored rating vs response filter; null/invalid levels
# ---------------------------------------------------------------------------


def test_empty_and_missing_levels_are_stored_and_served_as_unrated(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus, 2)
    runtime = MaterialsContractRuntime(
        lambda payload: [
            _card(payload, level="", index=index, document_index=index)
            for index in range(len(payload["documents"]))
        ]
    )
    _install_runtime(monkeypatch, live_server, runtime)

    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    assert [card.get("relevance_level") for card in created.json()["content"]["cards"]] == ["unrated", "unrated"]

    restored = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert restored.status_code == 200, restored.text
    assert [card.get("relevance_level") for card in restored.json()["content"]["cards"]] == ["unrated", "unrated"]

    unrated = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "unrated"})
    assert unrated.status_code == 200, unrated.text
    assert len(unrated.json()["content"]["cards"]) == 2

    high = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "high"})
    assert high.status_code == 200, high.text
    assert high.json()["content"]["cards"] == []

    # The contract requires the field; a legacy null/missing value still serves
    # as unrated instead of leaking None into the response.
    from app.services.materials_reports.materials_generation import _normalized_content

    normalized = _normalized_content({"cards": [{"relevance_level": None}, {}]})
    assert [card["relevance_level"] for card in normalized["cards"]] == ["unrated", "unrated"]


def test_invalid_relevance_level_is_rejected_without_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = MaterialsContractRuntime(lambda payload: [_card(payload, level="extreme")])
    _install_runtime(monkeypatch, live_server, runtime)

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    assert len(runtime.requests) == 1
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda result: result.__setitem__("summary", "不是对象"),
        lambda result: result.pop("summary"),
        lambda result: result.__setitem__("challenges", {"not": "a list"}),
    ],
    ids=["summary-not-object", "summary-missing", "challenges-not-list"],
)
def test_materials_live_payload_with_broken_summary_or_challenges_is_rejected(
    client: httpx.Client, live_server, corpus, monkeypatch, mutate
) -> None:
    project, _ = _parsed_project(client, corpus)

    def broken_summary(payload):
        result = _summary_payload(payload)
        mutate(result)
        return result

    runtime = MaterialsContractRuntime(
        lambda payload: [_card(payload, level="high")],
        broken_summary,
    )
    _install_runtime(monkeypatch, live_server, runtime)

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


# ---------------------------------------------------------------------------
# 3) legacy artifact restore reuses the same shape validation -> NOT_FOUND
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda content: content.__setitem__("summary", "旧产物里的字符串汇总"),
        lambda content: content.pop("summary"),
        lambda content: content.__setitem__("challenges", "旧产物里的字符串挑战"),
        lambda content: content["cards"][0].__setitem__("relevance_level", "extreme"),
    ],
    ids=["legacy-summary-not-object", "legacy-summary-missing", "legacy-challenges-not-list", "legacy-invalid-level"],
)
def test_malformed_legacy_materials_artifact_is_not_found(client: httpx.Client, live_server, corpus, mutate) -> None:
    project, _ = _parsed_project(client, corpus)
    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    artifact_id = created.json()["artifact_id"]

    _rewrite_artifact(live_server, artifact_id, mutate)

    restored = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert restored.status_code == 404, restored.text
    assert restored.json()["code"] == "NOT_FOUND"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda content: content["sections"][0]["paragraphs"][0].__setitem__("text", 123),
        lambda content: content["sections"][0]["paragraphs"][0].__setitem__("text", None),
        lambda content: content["sections"][0]["paragraphs"][0].pop("text"),
    ],
    ids=["paragraph-text-number", "paragraph-text-null", "paragraph-text-missing"],
)
def test_malformed_legacy_report_artifact_is_not_found(client: httpx.Client, live_server, corpus, mutate) -> None:
    _project_row, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "旧产物校验"})
    assert created.status_code == 200, created.text
    artifact_id = created.json()["artifact_id"]

    _rewrite_artifact(live_server, artifact_id, mutate)

    restored = client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "旧产物校验"})
    assert restored.status_code == 404, restored.text
    assert restored.json()["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# 4) soft-deleted document hides its report from POST and GET alike
# ---------------------------------------------------------------------------


def test_soft_deleted_document_current_report_is_not_found(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "归档后不可读"})
    assert created.status_code == 200, created.text

    deleted = client.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code in (200, 204), deleted.text

    restored = client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "归档后不可读"})
    assert restored.status_code == 404, restored.text
    assert restored.json()["code"] == "NOT_FOUND"

    recreated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "归档后不可读"})
    assert recreated.status_code == 404, recreated.text
    assert recreated.json()["code"] == "NOT_FOUND"

    # archived, not destroyed: the old ready row/artifact stays in storage.
    with live_server["app"].state.db.session() as session:
        report = session.get(Report, created.json()["report_id"])
        assert report is not None and report.status == "ready"
        assert session.get(Artifact, created.json()["artifact_id"]) is not None


# ---------------------------------------------------------------------------
# 5) non-string focus is a validation error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("focus", [123, {"method": "results"}, ["results"], True])
def test_non_string_report_focus_is_422(client: httpx.Client, live_server, corpus, focus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": focus})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        assert not list(session.execute(select(Report).where(Report.document_id == document_id)).scalars())
    assert _call_count(live_server["app"].state.db, project["id"], "report") == 0


def test_explicit_null_focus_is_treated_as_default(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": None})
    assert response.status_code == 200, response.text
    assert response.json()["content"]["sections"]


# ---------------------------------------------------------------------------
# 6) shared UTC serializer and SYSTEM_PROMPT re-export
# ---------------------------------------------------------------------------


def test_materials_and_report_timestamps_are_utc_z(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    materials = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert materials.status_code == 200, materials.text
    generated_at = materials.json()["generated_at"]
    assert isinstance(generated_at, str) and generated_at.endswith("Z"), generated_at

    restored_materials = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert restored_materials.status_code == 200, restored_materials.text
    restored_at = restored_materials.json()["generated_at"]
    assert isinstance(restored_at, str) and restored_at.endswith("Z"), restored_at

    report = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "时间格式"})
    assert report.status_code == 200, report.text
    restored_report = client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "时间格式"})
    assert restored_report.status_code == 200, restored_report.text
    created_at = restored_report.json()["created_at"]
    assert isinstance(created_at, str) and created_at.endswith("Z"), created_at


def test_materials_module_reexports_system_prompt() -> None:
    from app.llm.gateway import SYSTEM_PROMPT as GATEWAY_SYSTEM_PROMPT
    from app.services import materials

    assert materials.SYSTEM_PROMPT == GATEWAY_SYSTEM_PROMPT
