"""Independent round-4 review: HTTP settings gates and request boundaries.

Every test here was written before the corresponding production change and was
observed to fail for the documented reason (500 instead of 422, 202 followed by
an internal failure, a missing UTC designator, or a gate that could be
bypassed). They lock the HTTP contract only: response keys, evidence IDs and
database formats stay unchanged.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import Setting, Task
from app.services.settings_store import KEY
from tests.conftest import import_corpus, wait_task


def _new_project(client: httpx.Client, name: str = "第四轮 HTTP 边界项目") -> dict[str, Any]:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _task_ids(client: httpx.Client, project_id: str) -> list[str]:
    response = client.get("/api/v1/tasks", params={"project_id": project_id})
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


@pytest.fixture(scope="module")
def analysed(client: httpx.Client, corpus: list[Any]) -> dict[str, Any]:
    project = _new_project(client, "第四轮 HTTP 分析项目")
    imported = import_corpus(client, project["id"], corpus[0:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": document_ids},
    )
    assert task.status_code == 202, task.text
    assert wait_task(client, task.json()["task_id"], timeout=180)["state"] in ("complete", "partial")
    return {"project": project, "document_ids": document_ids}


def _live_settings(tmp_path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "mock_stub_enabled": False,
        "data_dir": tmp_path / "data",
        "log_dir": tmp_path / "logs",
        "llm_base_url": "https://api.example.com/v1",
        "llm_model": "unit-model",
        "ai_runtime_base_url": "http://127.0.0.1:9911",
        "ai_runtime_token": "runtime-token",
        "ai_runtime_config_revision": "cfg_unit",
    }
    values.update(overrides)
    return Settings(**values)


def _asgi_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-CoScience-Token": "review-token"},
    )


# ---------------------------------------------------------------------------
# PUT /settings: mock mode obeys the same startup gate as create_app
# ---------------------------------------------------------------------------
async def test_put_settings_rejects_mock_mode_when_mock_stub_disabled(tmp_path) -> None:
    settings = _live_settings(tmp_path)
    app = create_app(settings, token="review-token")
    async with _asgi_client(app) as http:
        initial = await http.put("/api/v1/settings", json={"mode": "live", "llm_model": "unit-model"})
        assert initial.status_code == 200, initial.text
        with app.state.db.session() as session:
            stored_before = dict(session.get(Setting, KEY).value_json or {})
        runtime_before = (settings.mode, settings.llm_base_url, settings.llm_model)

        rejected = await http.put("/api/v1/settings", json={"mode": "mock"})
        assert rejected.status_code == 422, rejected.text
        problem = rejected.json()
        assert problem["code"] == "VALIDATION_FAILED"
        assert "mock" in problem["message"].lower()

        assert (settings.mode, settings.llm_base_url, settings.llm_model) == runtime_before
        with app.state.db.session() as session:
            assert dict(session.get(Setting, KEY).value_json or {}) == stored_before

        view = await http.get("/api/v1/settings")
        assert view.status_code == 200, view.text
        assert view.json()["mode"] == "live"


# ---------------------------------------------------------------------------
# PUT /settings: mock-endpoint detection uses normalize + Settings semantics
# ---------------------------------------------------------------------------
async def test_put_settings_live_mode_rejects_mock_endpoint_without_trailing_slash(tmp_path) -> None:
    settings = _live_settings(tmp_path)
    app = create_app(settings, token="review-token")
    async with _asgi_client(app) as http:
        response = await http.put(
            "/api/v1/settings",
            json={"mode": "live", "llm_base_url": "http://127.0.0.1:9/mock"},
        )
        assert response.status_code == 502, response.text
        assert response.json()["code"] == "MODEL_AUTH_FAILED"
        assert settings.llm_base_url == "https://api.example.com/v1"
        with app.state.db.session() as session:
            assert session.get(Setting, KEY) is None


async def test_put_settings_accepts_normalized_live_base_url(tmp_path) -> None:
    settings = _live_settings(tmp_path)
    app = create_app(settings, token="review-token")
    async with _asgi_client(app) as http:
        response = await http.put(
            "/api/v1/settings",
            json={"mode": "live", "llm_base_url": " https://api.example.com/v1 "},
        )
        assert response.status_code == 200, response.text
        assert response.json()["llm_base_url"] == "https://api.example.com/v1"
        assert settings.llm_base_url == "https://api.example.com/v1"


# ---------------------------------------------------------------------------
# Global turns: no empty project_id in events_url, and global SSE stays visible
# ---------------------------------------------------------------------------
def test_global_turn_events_url_omits_project_and_streams_global_event(client: httpx.Client) -> None:
    conversation = client.post("/api/v1/conversations", json={})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    response = client.post(
        f"/api/v1/conversations/{conversation_id}/turns",
        json={"question": "全局会话里的问题"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    turn_id = body["turn_id"]
    assert body["events_url"] == "/api/v1/events?cursor=0"
    assert "project_id=" not in body["events_url"]

    seen = False
    with client.stream("GET", body["events_url"], timeout=httpx.Timeout(10.0)) as stream:
        assert stream.status_code == 200, stream.text
        for line in stream.iter_lines():
            if not line.startswith("data: "):
                continue
            payload = json.loads(line[6:])
            if (payload.get("payload") or {}).get("turn_id") == turn_id:
                seen = True
                break
    assert seen, "全局会话的 turn.started 事件必须出现在全局 SSE 中"


# ---------------------------------------------------------------------------
# limit: only negatives are rejected; 0 is the documented empty baseline
# ---------------------------------------------------------------------------
def test_evidence_limit_zero_returns_empty_browse(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    baseline = client.get("/api/v1/evidence", params={"project_id": project_id, "limit": 1})
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["results"], "浏览基线必须有证据，才能证明 limit=0 不是空项目"

    response = client.get("/api/v1/evidence", params={"project_id": project_id, "limit": 0})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["strategy"] == "browse"
    assert body["results"] == []


def test_evidence_limit_zero_returns_empty_search(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    baseline = client.get("/api/v1/evidence", params={"project_id": project_id, "query": "反馈", "limit": 3})
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["results"]

    response = client.get("/api/v1/evidence", params={"project_id": project_id, "query": "反馈", "limit": 0})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["strategy"] == "rrf"
    assert body["results"] == []
    assert body["keywords"]


def test_messages_limit_zero_returns_empty_items(client: httpx.Client, analysed: dict[str, Any]) -> None:
    conversation = client.post("/api/v1/conversations", json={"project_id": analysed["project"]["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    turn = client.post(f"/api/v1/conversations/{conversation_id}/turns", json={"question": "消息 limit 测试"})
    assert turn.status_code == 202, turn.text

    baseline = client.get(f"/api/v1/conversations/{conversation_id}/messages", params={"limit": 10})
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["items"]

    response = client.get(f"/api/v1/conversations/{conversation_id}/messages", params={"limit": 0})
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


def test_limit_above_cap_is_rejected(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    evidence = client.get("/api/v1/evidence", params={"project_id": project_id, "limit": 101})
    assert evidence.status_code == 422, evidence.text
    assert evidence.json()["code"] == "VALIDATION_FAILED"

    conversation = client.post("/api/v1/conversations", json={"project_id": project_id})
    assert conversation.status_code == 201, conversation.text
    messages = client.get(f"/api/v1/conversations/{conversation.json()['id']}/messages", params={"limit": 301})
    assert messages.status_code == 422, messages.text
    assert messages.json()["code"] == "VALIDATION_FAILED"


def test_negative_limits_stay_rejected(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    evidence = client.get("/api/v1/evidence", params={"project_id": project_id, "limit": -1})
    assert evidence.status_code == 422, evidence.text
    assert evidence.json()["code"] == "VALIDATION_FAILED"

    conversation = client.post("/api/v1/conversations", json={"project_id": project_id})
    assert conversation.status_code == 201, conversation.text
    messages = client.get(f"/api/v1/conversations/{conversation.json()['id']}/messages", params={"limit": -1})
    assert messages.status_code == 422, messages.text
    assert messages.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# Confirmed bad field types must be 422 at submission, never 500 or 202+crash
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stage", [["parse"], {"stage": "parse"}, 7])
def test_reprocess_stage_wrong_type_returns_422(client: httpx.Client, analysed: dict[str, Any], stage: object) -> None:
    document_id = analysed["document_ids"][0]
    response = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": stage})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize("kind", [["question"], {"kind": "question"}])
def test_turn_kind_wrong_type_returns_422(client: httpx.Client, analysed: dict[str, Any], kind: object) -> None:
    conversation = client.post("/api/v1/conversations", json={"project_id": analysed["project"]["id"]})
    assert conversation.status_code == 201, conversation.text
    response = client.post(
        f"/api/v1/conversations/{conversation.json()['id']}/turns",
        json={"question": "kind 类型测试", "kind": kind},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize("template_id", [["tpl_x"], {"id": "tpl_x"}])
def test_analyze_template_id_wrong_type_returns_422(
    client: httpx.Client, analysed: dict[str, Any], template_id: object
) -> None:
    project_id = analysed["project"]["id"]
    before = _task_ids(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": analysed["document_ids"], "template_id": template_id},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert _task_ids(client, project_id) == before


@pytest.mark.parametrize("template_id", [["tpl_x"], {"id": "tpl_x"}])
def test_matrix_template_id_wrong_type_returns_422(
    client: httpx.Client, analysed: dict[str, Any], template_id: object
) -> None:
    project_id = analysed["project"]["id"]
    before = _task_ids(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/matrix",
        json={"document_ids": analysed["document_ids"], "template_id": template_id},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert _task_ids(client, project_id) == before


@pytest.mark.parametrize("kind", [["support"], {"kind": "support"}])
def test_annotation_kind_wrong_type_returns_422(client: httpx.Client, analysed: dict[str, Any], kind: object) -> None:
    document_id = analysed["document_ids"][0]
    response = client.post(f"/api/v1/documents/{document_id}/annotations", json={"kind": kind})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    "payload",
    [
        {"quote": 123},
        {"quote": ["quote"]},
        {"quote": "feedback", "locator": ["page_index"]},
        {"quote": "feedback", "locator": "page_index"},
    ],
)
def test_annotation_quote_or_locator_wrong_type_returns_422(
    client: httpx.Client, analysed: dict[str, Any], payload: dict[str, Any]
) -> None:
    document_id = analysed["document_ids"][0]
    response = client.post(f"/api/v1/documents/{document_id}/annotations", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize("bad_value", [["429"], {"kind": "429"}, 429, True])
def test_analyze_fault_value_wrong_type_returns_422(
    client: httpx.Client, analysed: dict[str, Any], bad_value: object
) -> None:
    project_id = analysed["project"]["id"]
    before = _task_ids(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": analysed["document_ids"], "faults": {"matrix": bad_value}},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert _task_ids(client, project_id) == before


def test_matrix_fault_value_wrong_type_returns_422(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    before = _task_ids(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/matrix",
        json={"document_ids": analysed["document_ids"], "faults": {"matrix": ["one_sided_difference"]}},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert _task_ids(client, project_id) == before


@pytest.mark.parametrize(
    "bad_value",
    ["two", ["2"], {"count": 2}, 2.5, True, -1],
)
def test_analyze_acceptance_wrong_value_type_returns_422(
    client: httpx.Client, analysed: dict[str, Any], bad_value: object
) -> None:
    project_id = analysed["project"]["id"]
    before = _task_ids(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={
            "document_ids": analysed["document_ids"],
            "acceptance": {"require_genuine_differences": bad_value},
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert _task_ids(client, project_id) == before


@pytest.mark.parametrize("kind", [["json"], {"kind": "json"}])
def test_export_kind_wrong_type_returns_422(client: httpx.Client, analysed: dict[str, Any], kind: object) -> None:
    response = client.post(
        "/api/v1/exports",
        json={"project_id": analysed["project"]["id"], "kind": kind},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# Soft-deleted documents never surface through browse or default matrix scope
# ---------------------------------------------------------------------------
def test_evidence_browse_excludes_soft_deleted_documents(client: httpx.Client, corpus: list[Any]) -> None:
    project = _new_project(client, "软删除证据浏览项目")
    imported = import_corpus(client, project["id"], corpus[2:4])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
        assert task.status_code == 202, task.text
        assert wait_task(client, task.json()["task_id"], timeout=180)["state"] == "complete"

    baseline = client.get("/api/v1/evidence", params={"project_id": project["id"], "limit": 50})
    assert baseline.status_code == 200, baseline.text
    assert set(document_ids) <= {item["document_id"] for item in baseline.json()["results"]}

    deleted_id = document_ids[0]
    assert client.delete(f"/api/v1/documents/{deleted_id}").status_code == 200
    try:
        response = client.get("/api/v1/evidence", params={"project_id": project["id"], "limit": 50})
        assert response.status_code == 200, response.text
        visible_ids = {item["document_id"] for item in response.json()["results"]}
        assert deleted_id not in visible_ids
        assert document_ids[1] in visible_ids
    finally:
        assert client.post(f"/api/v1/documents/{deleted_id}/restore").status_code == 200


def test_matrix_default_document_ids_exclude_soft_deleted(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project = _new_project(client, "软删除矩阵默认项目")
    imported = import_corpus(client, project["id"], corpus[2:5])
    document_ids = [item["document_id"] for item in imported["files"]]
    deleted_id = document_ids[1]
    assert client.delete(f"/api/v1/documents/{deleted_id}").status_code == 200
    try:
        response = client.post(f"/api/v1/projects/{project['id']}/matrix", json={})
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        with live_server["app"].state.db.session() as session:
            task = session.get(Task, task_id)
            scope_ids = list((task.scope_json or {}).get("document_ids") or [])
        assert set(scope_ids) == {document_ids[0], document_ids[2]}
    finally:
        assert client.post(f"/api/v1/documents/{deleted_id}/restore").status_code == 200


# ---------------------------------------------------------------------------
# List endpoints serialize timestamps with the shared UTC serializer
# ---------------------------------------------------------------------------
def test_conversation_list_timestamps_are_utc(client: httpx.Client, analysed: dict[str, Any]) -> None:
    conversation = client.post("/api/v1/conversations", json={"project_id": analysed["project"]["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    response = client.get("/api/v1/conversations")
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == conversation_id)
    assert row["updated_at"].endswith("Z")
    parsed = dt.datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
    assert parsed.utcoffset() == dt.timedelta(0)


def test_turn_list_timestamps_are_utc(client: httpx.Client, analysed: dict[str, Any]) -> None:
    conversation = client.post("/api/v1/conversations", json={"project_id": analysed["project"]["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    turn = client.post(f"/api/v1/conversations/{conversation_id}/turns", json={"question": "UTC 列表测试"})
    assert turn.status_code == 202, turn.text

    response = client.get(f"/api/v1/conversations/{conversation_id}/turns")
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == turn.json()["turn_id"])
    assert row["created_at"].endswith("Z")
    parsed = dt.datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    assert parsed.utcoffset() == dt.timedelta(0)


def test_task_list_timestamps_are_utc(client: httpx.Client, analysed: dict[str, Any]) -> None:
    document_id = analysed["document_ids"][0]
    created = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
    assert created.status_code == 202, created.text
    task_id = created.json()["task_id"]

    response = client.get("/api/v1/tasks", params={"project_id": analysed["project"]["id"]})
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == task_id)
    assert row["created_at"].endswith("Z")
    parsed = dt.datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    assert parsed.utcoffset() == dt.timedelta(0)


# ---------------------------------------------------------------------------
# Evidence shape violations belong to the shared error catalog
# ---------------------------------------------------------------------------
def test_error_catalog_registers_evidence_shape_violations(client: httpx.Client) -> None:
    response = client.get("/api/v1/errors")
    assert response.status_code == 200, response.text
    codes = response.json()["codes"]
    for code in ("EVIDENCE_IDS_NOT_LIST", "EVIDENCE_ALIAS_NOT_STRING"):
        assert code in codes
        assert codes[code]["status"] == 422
        assert codes[code]["message"]
