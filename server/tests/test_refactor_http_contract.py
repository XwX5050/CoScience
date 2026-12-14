"""HTTP/app-layer contract regressions for the compatible backend refactor.

Every test here locks a behaviour that must survive the router split and the
HTTP error-mapping cleanup: idempotency conflicts, 404 for missing parents,
422 (never 500) for confirmed bad field types, problem+json error codes,
handshake hardening, scoped retrieval, export scope integrity, the ready probe
and lifespan shutdown.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import pathlib

import httpx
import pytest
from fastapi.routing import APIRouter

from tests.conftest import import_corpus, wait_task

# Frozen route table of api_router before the domain split. Compatibility
# changes must be explicit, including the authenticated provider hot-apply route.
EXPECTED_ROUTES: set[tuple[str, str]] = {
    ("DELETE", "/documents/{document_id}"),
    ("GET", "/conversations"),
    ("GET", "/conversations/{conversation_id}"),
    ("GET", "/conversations/{conversation_id}/messages"),
    ("GET", "/conversations/{conversation_id}/turns"),
    ("GET", "/documents/{document_id}"),
    ("GET", "/documents/{document_id}/file"),
    ("GET", "/documents/{document_id}/pages/{page_index}"),
    ("GET", "/documents/{document_id}/progress"),
    ("GET", "/documents/{document_id}/reports/current"),
    ("GET", "/events"),
    ("GET", "/evidence"),
    ("GET", "/evidence/{evidence_id}"),
    ("GET", "/exports/{export_id}/download"),
    ("GET", "/matrices/{matrix_id}"),
    ("GET", "/projects"),
    ("GET", "/projects/{project_id}"),
    ("GET", "/projects/{project_id}/annotations"),
    ("GET", "/projects/{project_id}/documents"),
    ("GET", "/projects/{project_id}/export-counts"),
    ("GET", "/projects/{project_id}/materials/current"),
    ("GET", "/projects/{project_id}/notes"),
    ("GET", "/projects/{project_id}/questions"),
    ("GET", "/projects/{project_id}/tags"),
    ("GET", "/projects/{project_id}/templates"),
    ("GET", "/questions"),
    ("GET", "/settings"),
    ("GET", "/tasks"),
    ("GET", "/tasks/{task_id}"),
    ("PATCH", "/projects/{project_id}"),
    ("PATCH", "/questions/{question_id}"),
    ("PATCH", "/templates/{template_id}"),
    ("POST", "/conversations"),
    ("POST", "/conversations/{conversation_id}/turns"),
    ("POST", "/documents/{document_id}/annotations"),
    ("POST", "/documents/{document_id}/reports"),
    ("POST", "/documents/{document_id}/reprocess"),
    ("POST", "/documents/{document_id}/restore"),
    ("POST", "/documents/{document_id}/side-conversation"),
    ("POST", "/evidence/{evidence_id}/verify"),
    ("POST", "/exports"),
    ("POST", "/matrix-cells/{cell_id}/verify"),
    ("POST", "/projects"),
    ("POST", "/projects/restore"),
    ("POST", "/projects/{project_id}/analyze"),
    ("POST", "/projects/{project_id}/imports"),
    ("POST", "/projects/{project_id}/imports/paths"),
    ("POST", "/projects/{project_id}/materials"),
    ("POST", "/projects/{project_id}/matrix"),
    ("POST", "/projects/{project_id}/merge"),
    ("POST", "/projects/{project_id}/merge-preview"),
    ("POST", "/projects/{project_id}/merge/{operation_id}/undo"),
    ("POST", "/projects/{project_id}/notes"),
    ("POST", "/projects/{project_id}/questions"),
    ("POST", "/projects/{project_id}/tags"),
    ("POST", "/projects/{project_id}/templates"),
    ("POST", "/tasks/{task_id}/cancel"),
    ("POST", "/tasks/{task_id}/resume"),
    ("POST", "/turns/{turn_id}/cancel"),
    ("PUT", "/documents/{document_id}/progress"),
    ("PUT", "/settings"),
    ("PUT", "/settings/provider"),
}


@pytest.fixture(scope="module")
def analysed(client: httpx.Client, corpus: list[pathlib.Path]) -> dict:
    """One project with two parsed papers, shared by evidence-related tests."""
    project = client.post(
        "/api/v1/projects",
        json={
            "name": "HTTP 契约项目",
            "research_direction": "反馈机制",
            "research_question": "反馈如何影响学习？",
            "purpose": "契约回归",
        },
    )
    assert project.status_code == 201, project.text
    body = project.json()
    imported = import_corpus(client, body["id"], corpus[0:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(f"/api/v1/projects/{body['id']}/analyze", json={"document_ids": document_ids})
    assert task.status_code == 202, task.text
    assert wait_task(client, task.json()["task_id"], timeout=180)["state"] in ("complete", "partial")
    return {"project": body, "document_ids": document_ids}


def _project(client: httpx.Client, name: str = "契约小项目") -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _task_ids(client: httpx.Client, project_id: str) -> list[str]:
    response = client.get("/api/v1/tasks", params={"project_id": project_id})
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


# ---------------------------------------------------------------------------
# Router split: the aggregate entry point and the HTTP surface stay identical.
# ---------------------------------------------------------------------------
def test_api_router_route_table_is_stable(live_server: dict) -> None:
    from app.api.v1.router import api_router

    assert isinstance(api_router, APIRouter)

    meta_paths = {"/api/v1/health", "/api/v1/errors", "/api/v1/bootstrap"}
    schema = live_server["app"].openapi()
    actual = {
        (method.upper(), path.removeprefix("/api/v1"))
        for path, operations in schema["paths"].items()
        if path.startswith("/api/v1/") and path not in meta_paths
        for method in operations
    }
    assert actual == EXPECTED_ROUTES


# ---------------------------------------------------------------------------
# Idempotency: same key + different body is a conflict, never a duplicate task.
# ---------------------------------------------------------------------------
def test_analyze_idempotency_conflict_rejects_without_new_task(
    client: httpx.Client, analysed: dict
) -> None:
    project_id = analysed["project"]["id"]
    document_ids = analysed["document_ids"][:1]
    key = "contract-idempotency-conflict"

    created = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": document_ids, "deadline_seconds": 120},
        headers={"Idempotency-Key": key},
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["task_id"]
    assert wait_task(client, task_id)["state"] in ("complete", "partial")
    before = _task_ids(client, project_id)

    conflict = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": document_ids, "deadline_seconds": 999},
        headers={"Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "CONFLICT"
    assert _task_ids(client, project_id) == before, "冲突请求不得新增任务"

    replay = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": document_ids, "deadline_seconds": 120},
        headers={"Idempotency-Key": key},
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["task_id"] == task_id, "相同请求必须重放原响应"
    assert _task_ids(client, project_id) == before


# ---------------------------------------------------------------------------
# Missing parent conversation / project => 404.
# ---------------------------------------------------------------------------
def test_conversation_with_missing_parent_returns_404(client: httpx.Client) -> None:
    project = _project(client, "父会话缺失项目")
    response = client.post(
        "/api/v1/conversations",
        json={"parent_id": "cnv_missing_parent", "project_id": project["id"]},
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"


def test_conversation_with_missing_project_returns_404(client: httpx.Client) -> None:
    response = client.post("/api/v1/conversations", json={"project_id": "prj_missing_project"})
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"


def test_analyze_with_missing_project_returns_404(client: httpx.Client) -> None:
    response = client.post("/api/v1/projects/prj_missing_project/analyze", json={"document_ids": []})
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# Confirmed bad request field types => 422, never 500.
# ---------------------------------------------------------------------------
def test_progress_page_index_type_error_is_422(client: httpx.Client, analysed: dict) -> None:
    document_id = analysed["document_ids"][0]
    response = client.put(f"/api/v1/documents/{document_id}/progress", json={"page_index": "not-a-number"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    ("path_suffix", "payload"),
    [
        ("analyze", {"deadline_seconds": "soon"}),
        ("analyze", {"document_ids": "doc_not_a_list"}),
        ("analyze", {"faults": "boom"}),
        ("matrix", {"document_ids": {"not": "a-list"}}),
    ],
)
def test_confirmed_field_type_errors_are_422(
    client: httpx.Client, analysed: dict, path_suffix: str, payload: dict
) -> None:
    project_id = analysed["project"]["id"]
    response = client.post(f"/api/v1/projects/{project_id}/{path_suffix}", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# EVIDENCE_OUT_OF_SCOPE is a catalogued 422, both in the catalog and live.
# ---------------------------------------------------------------------------
def test_error_catalog_marks_evidence_out_of_scope_as_422(client: httpx.Client) -> None:
    codes = client.get("/api/v1/errors").json()["codes"]
    assert codes["EVIDENCE_OUT_OF_SCOPE"]["status"] == 422


def test_evidence_out_of_scope_annotation_returns_422(client: httpx.Client, analysed: dict) -> None:
    project_id = analysed["project"]["id"]
    document_ids = analysed["document_ids"]
    evidence = client.get(
        "/api/v1/evidence", params={"project_id": project_id, "document_id": document_ids[0], "limit": 5}
    ).json()["results"]
    assert evidence, "分析后应存在证据"
    response = client.post(
        f"/api/v1/documents/{document_ids[1]}/annotations",
        json={"evidence_id": evidence[0]["evidence_id"]},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "EVIDENCE_OUT_OF_SCOPE"


# ---------------------------------------------------------------------------
# 405 keeps Allow and is not reported as INTERNAL_ERROR.
# ---------------------------------------------------------------------------
def test_method_not_allowed_keeps_allow_header(client: httpx.Client) -> None:
    response = client.request("DELETE", "/api/v1/bootstrap")
    assert response.status_code == 405, response.text
    assert "GET" in response.headers.get("allow", "")
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "METHOD_NOT_ALLOWED"
    assert body["message"] and body["message"] != "None"


# ---------------------------------------------------------------------------
# Handshake: non-ASCII token must be a clean 401, not a 500.
# ---------------------------------------------------------------------------
def test_non_ascii_handshake_token_returns_401(live_server: dict) -> None:
    settings = live_server["settings"]
    connection = http.client.HTTPConnection("127.0.0.1", settings.port, timeout=5)
    try:
        connection.putrequest("GET", "/api/v1/bootstrap")
        connection.putheader("X-CoScience-Token", "é")
        connection.endheaders()
        response = connection.getresponse()
        text = response.read().decode("utf-8", errors="replace")
    finally:
        connection.close()
    assert response.status == 401, text
    assert json.loads(text)["code"] == "SIDECAR_UNAUTHORIZED"


# ---------------------------------------------------------------------------
# Negative limits are rejected by validation instead of disabling LIMIT.
# ---------------------------------------------------------------------------
def test_negative_evidence_limit_is_rejected(client: httpx.Client, analysed: dict) -> None:
    response = client.get(f"/api/v1/evidence?project_id={analysed['project']['id']}&limit=-1")
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


def test_negative_messages_limit_is_rejected(client: httpx.Client, analysed: dict) -> None:
    conversation = client.post("/api/v1/conversations", json={"project_id": analysed["project"]["id"]})
    assert conversation.status_code == 201, conversation.text
    response = client.get(f"/api/v1/conversations/{conversation.json()['id']}/messages?limit=-1")
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# Export scope must never override the server-side provider_mode.
# ---------------------------------------------------------------------------
def test_export_scope_cannot_override_provider_mode(client: httpx.Client) -> None:
    project = _project(client, "导出作用域项目")
    response = client.post(
        "/api/v1/exports",
        json={"project_id": project["id"], "kind": "json", "scope": {"provider_mode": "live"}},
    )
    assert response.status_code == 201, response.text
    manifest = json.loads(pathlib.Path(response.json()["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["provider_mode"] == "mock", "导出清单必须使用服务端 provider_mode"


# ---------------------------------------------------------------------------
# Ready probe must not depend on one fixed probe filename.
# ---------------------------------------------------------------------------
def test_ready_probe_uses_a_unique_filename(tmp_path: pathlib.Path) -> None:
    from app.main import _check_writable

    (tmp_path / ".write-probe").mkdir()
    assert _check_writable(tmp_path) is True
    leftovers = [path.name for path in tmp_path.iterdir() if path.name.startswith(".write-probe-")]
    assert leftovers == [], f"探测文件必须清理干净：{leftovers}"


def test_ready_endpoint_survives_a_stale_probe_path(client: httpx.Client, live_server: dict) -> None:
    (live_server["settings"].data_dir / ".write-probe").mkdir(exist_ok=True)
    response = client.get("/ready")
    assert response.status_code == 200, response.text
    assert response.json()["data_dir_writable"] is True


# ---------------------------------------------------------------------------
# Scoped evidence search: an unresolvable document filter means no results,
# never a fallback to the whole project.
# ---------------------------------------------------------------------------
def test_evidence_query_with_unknown_document_returns_empty(client: httpx.Client, analysed: dict) -> None:
    project_id = analysed["project"]["id"]
    baseline = client.get("/api/v1/evidence", params={"project_id": project_id, "query": "反馈"})
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["results"], "项目级检索应有命中，用于证明回退会泄漏结果"
    scoped = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "query": "反馈", "document_id": "doc_does_not_exist"},
    )
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["results"] == []


def test_evidence_query_with_cross_project_document_returns_empty(
    client: httpx.Client, analysed: dict, corpus: list[pathlib.Path]
) -> None:
    project_id = analysed["project"]["id"]
    other = _project(client, "跨项目证据项目")
    outsider = import_corpus(client, other["id"], corpus[3:4])["files"][0]["document_id"]
    scoped = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "query": "反馈", "document_id": outsider},
    )
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["results"] == []


def test_evidence_query_with_soft_deleted_document_returns_empty(
    client: httpx.Client, analysed: dict, corpus: list[pathlib.Path]
) -> None:
    project_id = analysed["project"]["id"]
    imported = import_corpus(client, project_id, corpus[4:5])["files"][0]["document_id"]
    deleted = client.delete(f"/api/v1/documents/{imported}")
    assert deleted.status_code == 200, deleted.text
    scoped = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "query": "反馈", "document_id": imported},
    )
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["results"] == []


def test_evidence_query_within_one_document_stays_scoped(client: httpx.Client, analysed: dict) -> None:
    document_id = analysed["document_ids"][0]
    scoped = client.get(
        "/api/v1/evidence",
        params={"project_id": analysed["project"]["id"], "query": "反馈", "document_id": document_id},
    )
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["results"]
    assert {item["document_id"] for item in scoped.json()["results"]} == {document_id}


# ---------------------------------------------------------------------------
# Lifespan shutdown cancels and awaits background tasks.
# ---------------------------------------------------------------------------
def test_lifespan_cancels_and_awaits_background_tasks(tmp_path: pathlib.Path) -> None:
    from app.config import Settings
    from app.main import create_app

    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
    )
    app = create_app(settings, token="contract-token")
    events: dict[str, bool] = {}

    async def scenario() -> None:
        async with app.router.lifespan_context(app):

            async def background_work() -> None:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.02)
                    events["cleanup_finished"] = True
                    raise

            task = asyncio.create_task(background_work(), name="contract-bg")
            app.state.bg_tasks.add(task)
            task.add_done_callback(app.state.bg_tasks.discard)

        assert task.cancelled(), "lifespan 必须取消遗留后台任务"
        assert events.get("cleanup_finished") is True, "lifespan 必须等待后台任务清理完成"
        assert not app.state.bg_tasks

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Unexpected failures still surface as problem+json and are logged with a stack.
# ---------------------------------------------------------------------------
def test_unexpected_exception_handler_returns_problem_json_and_logs_stack(tmp_path: pathlib.Path) -> None:
    from starlette.requests import Request as StarletteRequest

    from app.config import Settings
    from app.main import create_app

    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
    )
    app = create_app(settings, token="contract-token")
    handler = app.exception_handlers[Exception]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/boom",
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("test-client", 1),
        "app": app,
    }
    response = asyncio.run(handler(StarletteRequest(scope), RuntimeError("boom")))

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/problem+json")
    assert json.loads(response.body)["code"] == "INTERNAL_ERROR"
    records = [
        json.loads(line)
        for line in (settings.log_dir / "sidecar.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    unhandled = [record for record in records if record.get("event") == "http.unhandled"]
    assert unhandled, "未预期异常必须写入日志"
    assert "RuntimeError: boom" in unhandled[-1]["error"]
    assert "RuntimeError: boom" in unhandled[-1]["stack"]
