"""New-contract integration tests for materials and report generation.

Covers the M22 acceptance surface:
- materials are generated in bounded document batches plus one summary call;
- reports are generated through ``submit_report`` with a 3 + 2 section recovery;
- deadline/cancel scope reaches every runtime request and aborts leave no
  ready/current artifact;
- the logic versions are bumped exactly once and legacy artifacts stay readable
  without being reused.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from contextlib import asynccontextmanager

import httpx

from app.ai.client import AiRuntimeError, FakeAiRuntimeClient, fake_structured_result
from app.ai.contracts import REPORT_SECTION_KEYS
from app.api.v1 import documents as documents_api
from app.api.v1 import materials as materials_api
from app.llm.gateway import _RuntimeHandle
from app.models import Artifact, ModelCall, Report
from app.services.materials_reports import artifacts as artifact_store
from app.services.materials_reports.identity import (
    MATERIALS_LOGIC_VERSION,
    REPORT_LOGIC_VERSION,
    materials_identity,
    report_identity,
)
from app.services.materials_reports.request_scope import GenerationScope, generation_scope
from tests.conftest import import_corpus, wait_task


def _payload(request) -> dict:
    return json.loads(request.messages[0]["content"])["payload"]


def _default_arguments(request, payload: dict, group: dict, cancel_event) -> dict:
    if request.stage == "materials":
        if group.get("kind") == "summary":
            evidence = payload.get("evidence") or []
            return {
                "summary": {
                    "text": "研究材料总览。",
                    "evidence_ids": [evidence[0]["alias"]] if evidence else [],
                },
                "challenges": [],
            }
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
        return {"cards": cards}
    if request.stage == "report":
        keys = list(group.get("keys") or REPORT_SECTION_KEYS)
        evidence = [item["alias"] for item in payload.get("evidence") or []]
        arguments = {
            "document_id": payload["document_id"],
            "sections": [
                {
                    "key": key,
                    "title": key,
                    "origin": "source_statement",
                    "paragraphs": [
                        {
                            "text": f"{key} 段落。",
                            "evidence_ids": [evidence[index % len(evidence)]] if evidence else [],
                        }
                    ],
                }
                for index, key in enumerate(keys)
            ],
        }
        if group.get("kind") != "report_first":
            arguments["key_quotes"] = [{"evidence_ids": [evidence[0]]}] if evidence else []
        return arguments
    raise AssertionError(f"unexpected stage: {request.stage}")


class ScriptedRuntime(FakeAiRuntimeClient):
    """New-contract runtime with an ordered per-call script."""

    def __init__(self) -> None:
        super().__init__(mode="mock")
        self.requests = []
        self.scopes: list[tuple[dt.datetime | None, asyncio.Event | None]] = []
        self.script: list = []

    def push(self, action) -> None:
        self.script.append(action)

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
        self.scopes.append((deadline_at, cancel_event))
        payload = _payload(request)
        group = payload.get("group") if isinstance(payload.get("group"), dict) else {}
        action = self.script.pop(0) if self.script else _default_arguments
        arguments = action(request, payload, group, cancel_event)
        if isinstance(arguments, BaseException):
            raise arguments
        return fake_structured_result(arguments, tool_name=request.tools[0]["name"])


def _parsed_project(client: httpx.Client, corpus, count: int = 1) -> tuple[dict, list[str]]:
    project = client.post(
        "/api/v1/projects",
        json={
            "name": "材料与报告集成项目",
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    ).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, document_ids


def _install(monkeypatch, live_server, runtime: ScriptedRuntime) -> ScriptedRuntime:
    gateway = live_server["app"].state.gateway
    monkeypatch.setattr(
        gateway,
        "_handle",
        _RuntimeHandle(runtime, live_server["app"].state.settings),
    )
    return runtime


def _calls(db, project_id: str, stage: str) -> list[ModelCall]:
    from sqlalchemy import select

    with db.session() as session:
        return list(
            session.execute(
                select(ModelCall)
                .where(ModelCall.project_id == project_id, ModelCall.stage == stage)
                .order_by(ModelCall.created_at)
            ).scalars()
        )


def _artifacts(db, project_id: str, kind: str) -> list[Artifact]:
    from sqlalchemy import select

    with db.session() as session:
        return list(
            session.execute(
                select(Artifact)
                .where(Artifact.project_id == project_id, Artifact.kind == kind)
                .order_by(Artifact.created_at)
            ).scalars()
        )


@asynccontextmanager
async def _fixed_scope(*, deadline_at: dt.datetime | None = None, cancel_event: asyncio.Event | None = None):
    yield GenerationScope(
        cancel_event=cancel_event or asyncio.Event(),
        deadline_at=deadline_at or dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30),
    )


def _scope_factory(
    *,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
):
    def factory(**_kwargs):
        return _fixed_scope(deadline_at=deadline_at, cancel_event=cancel_event)

    return factory


# ---------------------------------------------------------------------------
# materials batching
# ---------------------------------------------------------------------------


def test_materials_use_bounded_document_batches_plus_one_summary(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus, 6)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    created = client.post(
        f"/api/v1/projects/{project['id']}/materials",
        json={},
        headers={"X-Trace-Id": "tr_materials_contract"},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["reused"] is False
    assert len(runtime.requests) == 3
    assert all(request.contract_version == "materials.tool_v1" for request in runtime.requests)

    card_requests = [request for request in runtime.requests if request.tools[0]["name"] == "submit_materials_cards"]
    summary_requests = [request for request in runtime.requests if request.tools[0]["name"] == "submit_materials_summary"]
    assert len(card_requests) == 2
    assert len(summary_requests) == 1
    assert runtime.requests[-1] is summary_requests[0]

    seen_documents: list[str] = []
    for request in card_requests:
        payload = _payload(request)
        batch_ids = payload["group"]["document_ids"]
        schema = request.tools[0]["parameters"]
        enum = schema["properties"]["cards"]["items"]["properties"]["document_id"]["enum"]
        assert len(batch_ids) <= 4
        assert sorted(enum) == sorted(batch_ids)
        assert len(payload["documents"]) == len(batch_ids)
        assert all(len(document["evidence"]) > 0 for document in payload["documents"])
        seen_documents.extend(document["document_id"] for document in payload["documents"])
    assert sorted(seen_documents) == sorted(document_ids)

    summary_payload = _payload(summary_requests[0])
    assert summary_payload["group"]["kind"] == "summary"
    assert len(summary_payload["cards"]) == 6
    assert {card["document_id"] for card in summary_payload["cards"]} == set(document_ids)

    content = body["content"]
    assert [card["document_id"] for card in content["cards"]] == document_ids
    assert content["summary"]["text"] == "研究材料总览。"
    calls = _calls(live_server["app"].state.db, project["id"], "materials")
    assert len(calls) == 3
    assert {call.run_id for call in calls} == {"tr_materials_contract"}

    repeated = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["artifact_id"] == body["artifact_id"]
    assert repeated.json()["reused"] is True
    assert len(runtime.requests) == 3


def test_materials_truncated_batch_is_bisected_before_failing(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus, 6)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    runtime.push(lambda request, payload, group, cancel: AiRuntimeError("LENGTH", request_attempted=True))

    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    assert len(runtime.requests) == 5
    payloads = [_payload(request) for request in runtime.requests]
    assert [len(payload["documents"]) for payload in payloads[:3]] == [4, 2, 2]
    assert payloads[3]["group"]["kind"] == "cards"
    assert len(payloads[3]["documents"]) == 2
    assert payloads[4]["group"]["kind"] == "summary"
    assert len({doc["document_id"] for payload in payloads[:4] for doc in payload["documents"]}) == 6


def test_materials_failure_in_a_later_batch_leaves_no_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus, 6)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    runtime.push(
        lambda request, payload, group, cancel: _default_arguments(request, payload, group, cancel)
    )
    runtime.push(lambda request, payload, group, cancel: AiRuntimeError("TIMEOUT", request_attempted=True))

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code >= 500, response.text
    assert len(runtime.requests) == 2
    assert _artifacts(live_server["app"].state.db, project["id"], "materials") == []
    assert client.get(f"/api/v1/projects/{project['id']}/materials/current").status_code == 404


def test_materials_evidence_must_belong_to_the_card_document(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus, 2)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    def cross_document(request, payload, group, cancel):
        documents = payload["documents"]
        cards = _default_arguments(request, payload, group, cancel)["cards"]
        cards[0]["usable_content"] = [
            {"text": "错误挂接另一篇论文的证据。", "evidence_ids": [documents[1]["evidence"][0]["alias"]]}
        ]
        return {"cards": cards}

    runtime.push(cross_document)
    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    assert _artifacts(live_server["app"].state.db, project["id"], "materials") == []


# ---------------------------------------------------------------------------
# report contract + 3 + 2 recovery
# ---------------------------------------------------------------------------


def test_report_uses_submit_report_contract_and_reuses_identical_input(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    created = client.post(
        f"/api/v1/documents/{document_id}/reports",
        json={"focus": "方法与局限"},
        headers={"X-Trace-Id": "tr_report_contract"},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["reused"] is False
    assert len(runtime.requests) == 1
    request = runtime.requests[0]
    assert request.contract_version == "report.tool_v1"
    assert request.tools[0]["name"] == "submit_report"
    schema = request.tools[0]["parameters"]
    assert schema["properties"]["sections"]["minItems"] == 5
    assert schema["properties"]["sections"]["maxItems"] == 5
    assert "key_quotes" in schema["required"]

    sections = body["content"]["sections"]
    assert [section["key"] for section in sections] == list(REPORT_SECTION_KEYS)
    calls = _calls(live_server["app"].state.db, project["id"], "report")
    assert len(calls) == 1
    assert calls[0].run_id == "tr_report_contract"

    repeated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["report_id"] == body["report_id"]
    assert repeated.json()["reused"] is True
    assert len(runtime.requests) == 1


def test_report_truncation_recovers_with_three_plus_two_section_groups(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    runtime.push(lambda request, payload, group, cancel: AiRuntimeError("LENGTH", request_attempted=True))

    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "截断恢复"})
    assert created.status_code == 200, created.text
    assert len(runtime.requests) == 3

    first, second = runtime.requests[1], runtime.requests[2]
    first_schema = first.tools[0]["parameters"]
    second_schema = second.tools[0]["parameters"]
    assert first_schema["properties"]["sections"]["minItems"] == 3
    assert first_schema["properties"]["sections"]["maxItems"] == 3
    assert sorted(first_schema["properties"]["sections"]["items"]["properties"]["key"]["enum"]) == sorted(REPORT_SECTION_KEYS[:3])
    assert "key_quotes" not in first_schema["required"]
    assert second_schema["properties"]["sections"]["minItems"] == 2
    assert second_schema["properties"]["sections"]["maxItems"] == 2
    assert sorted(second_schema["properties"]["sections"]["items"]["properties"]["key"]["enum"]) == sorted(REPORT_SECTION_KEYS[3:])
    assert "key_quotes" in second_schema["required"]

    content = created.json()["content"]
    assert [section["key"] for section in content["sections"]] == list(REPORT_SECTION_KEYS)
    assert len(content["key_quotes"]) == 1
    calls = _calls(live_server["app"].state.db, project["id"], "report")
    assert len(calls) == 3
    assert [call.group_key for call in calls] == ["report", "report:0", "report:1"]


def test_report_split_failure_leaves_no_ready_report_or_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    runtime.push(lambda request, payload, group, cancel: AiRuntimeError("LENGTH", request_attempted=True))
    runtime.push(
        lambda request, payload, group, cancel: _default_arguments(request, payload, group, cancel)
    )
    runtime.push(lambda request, payload, group, cancel: AiRuntimeError("TIMEOUT", request_attempted=True))

    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "拆分失败"})
    assert response.status_code >= 500, response.text
    with live_server["app"].state.db.session() as session:
        states = list(session.query(Report).filter(Report.document_id == document_id).all())
        assert [row.status for row in states] == ["failed"]
        assert states[0].artifact_id is None
    assert _artifacts(live_server["app"].state.db, project["id"], "report") == []
    assert client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "拆分失败"}).status_code == 404


# ---------------------------------------------------------------------------
# deadline / cancellation propagation
# ---------------------------------------------------------------------------


def test_materials_deadline_reaches_generation_and_leaves_no_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    def slow(request, payload, group, cancel):
        import time

        time.sleep(1.1)
        return _default_arguments(request, payload, group, cancel)

    runtime.push(slow)
    expired = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1.0)
    monkeypatch.setattr(materials_api, "generation_scope", _scope_factory(deadline_at=expired))

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 504, response.text
    assert response.json()["code"] == "DEADLINE_EXCEEDED"
    assert runtime.requests and runtime.scopes[0][0] == expired
    assert _artifacts(live_server["app"].state.db, project["id"], "materials") == []
    assert client.get(f"/api/v1/projects/{project['id']}/materials/current").status_code == 404


def test_materials_cancel_reaches_generation_and_leaves_no_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    def cancel_after_cards(request, payload, group, cancel):
        cancel.set()
        return _default_arguments(request, payload, group, cancel)

    runtime.push(cancel_after_cards)
    scope_event = asyncio.Event()
    monkeypatch.setattr(materials_api, "generation_scope", _scope_factory(cancel_event=scope_event))

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CANCELLED"
    assert len(runtime.requests) == 1
    assert runtime.scopes[0][1] is scope_event
    assert _artifacts(live_server["app"].state.db, project["id"], "materials") == []
    assert client.get(f"/api/v1/projects/{project['id']}/materials/current").status_code == 404


def test_cancelled_request_never_calls_the_runtime(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    scope_event = asyncio.Event()
    scope_event.set()
    monkeypatch.setattr(materials_api, "generation_scope", _scope_factory(cancel_event=scope_event))

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 409, response.text
    assert runtime.requests == []
    assert _artifacts(live_server["app"].state.db, project["id"], "materials") == []


def test_report_cancel_marks_failure_and_leaves_no_ready_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())

    def cancel_after_report(request, payload, group, cancel):
        cancel.set()
        return _default_arguments(request, payload, group, cancel)

    runtime.push(cancel_after_report)
    scope_event = asyncio.Event()
    monkeypatch.setattr(documents_api, "generation_scope", _scope_factory(cancel_event=scope_event))

    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "取消"})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CANCELLED"
    assert runtime.scopes[0][1] is scope_event
    with live_server["app"].state.db.session() as session:
        row = session.query(Report).filter(Report.document_id == document_id).one()
        assert row.status == "failed"
        assert row.artifact_id is None
        assert row.error_json["error"] == "CANCELLED"
    assert _artifacts(live_server["app"].state.db, project["id"], "report") == []
    assert client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "取消"}).status_code == 404


async def test_generation_scope_sets_cancel_on_disconnect(monkeypatch) -> None:
    state = {"connected": True}

    async def probe() -> bool:
        return not state["connected"]

    async with generation_scope(deadline_seconds=30, is_disconnected=probe) as scope:
        assert scope.deadline_at > dt.datetime.now(dt.UTC)
        assert scope.cancel_event.is_set() is False
        state["connected"] = False
        await asyncio.wait_for(scope.cancel_event.wait(), timeout=1.0)


# ---------------------------------------------------------------------------
# logic versions and legacy artifacts
# ---------------------------------------------------------------------------


def test_logic_versions_are_bumped_once() -> None:
    assert MATERIALS_LOGIC_VERSION == "2"
    assert REPORT_LOGIC_VERSION == "2"
    identity = materials_identity(
        direction="方向",
        question="问题",
        purpose="目的",
        document_ids=["doc-a"],
        evidence_digest="digest",
        model_id="model",
    )
    assert identity.split("\x1e")[1] == "2"
    report = report_identity(document_id="doc-a", focus="", evidence_digest="digest", model_id="model")
    assert report.split("\x1e")[1] == "2"


def test_legacy_materials_artifact_is_readable_but_not_current(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    artifact_id = created.json()["artifact_id"]

    with live_server["app"].state.db.session() as session:
        artifact = session.get(Artifact, artifact_id)
        legacy_path = artifact.path
        legacy_content = artifact_store.artifact_content(artifact)
        artifact.validity_key = "materials\x1e1\x1elegacy"
        session.flush()
    assert legacy_content is not None
    assert client.get(f"/api/v1/projects/{project['id']}/materials/current").status_code == 404

    regenerated = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert regenerated.status_code == 200, regenerated.text
    assert regenerated.json()["artifact_id"] != artifact_id
    assert regenerated.json()["reused"] is False
    assert len(runtime.requests) == 4
    import pathlib

    assert pathlib.Path(legacy_path).is_file()
    with live_server["app"].state.db.session() as session:
        old = session.get(Artifact, artifact_id)
        assert old.is_current is False


def test_legacy_report_is_not_reused_but_stays_readable(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    runtime = _install(monkeypatch, live_server, ScriptedRuntime())
    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "旧报告"})
    assert created.status_code == 200, created.text
    artifact_id = created.json()["artifact_id"]

    with live_server["app"].state.db.session() as session:
        artifact = session.get(Artifact, artifact_id)
        legacy_path = artifact.path
        legacy_content = artifact_store.artifact_content(artifact)
        artifact.validity_key = "report\x1e1\x1elegacy"
        session.flush()
    assert legacy_content is not None
    assert client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "旧报告"}).status_code == 404

    regenerated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "旧报告"})
    assert regenerated.status_code == 200, regenerated.text
    assert regenerated.json()["artifact_id"] != artifact_id
    assert len(runtime.requests) == 2
    import pathlib

    assert pathlib.Path(legacy_path).is_file()
    with live_server["app"].state.db.session() as session:
        old = session.get(Artifact, artifact_id)
        assert old.is_current is False
        assert old.kind == "report"


def _rewrite_artifact(live_server, artifact_id: str, mutate) -> None:
    import hashlib
    import pathlib

    with live_server["app"].state.db.session() as session:
        artifact = session.get(Artifact, artifact_id)
        path = pathlib.Path(artifact.path)
        content = json.loads(path.read_text(encoding="utf-8"))
        mutate(content)
        text = json.dumps(content, ensure_ascii=False, indent=2)
        path.write_text(text, encoding="utf-8")
        artifact.content_hash = hashlib.sha256(text.encode()).hexdigest()


def test_malformed_current_artifact_is_not_found(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus, 2)
    _install(monkeypatch, live_server, ScriptedRuntime())
    materials = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert materials.status_code == 200, materials.text
    _rewrite_artifact(live_server, materials.json()["artifact_id"], lambda content: content.pop("summary"))
    assert client.get(f"/api/v1/projects/{project['id']}/materials/current").status_code == 404

    document_id = document_ids[0]
    report = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "损坏产物"})
    assert report.status_code == 200, report.text
    _rewrite_artifact(
        live_server,
        report.json()["artifact_id"],
        lambda content: content["sections"][0]["paragraphs"][0].__setitem__("text", 123),
    )
    assert (
        client.get(
            f"/api/v1/documents/{document_id}/reports/current",
            params={"focus": "损坏产物"},
        ).status_code
        == 404
    )
