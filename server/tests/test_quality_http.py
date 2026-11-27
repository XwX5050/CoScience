"""Final-quality HTTP regressions: trace continuity, CORS on 500, strict JSON.

Every test exercises the real sidecar over HTTP (no TestClient shortcuts)
except the lifespan pool reset, which inspects the app lifecycle directly.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
from sqlalchemy import func, select

from app.config import Settings
from app.models import Document, Export, Matrix, MatrixCell, ParseRun, Revision, Task
from tests.conftest import import_corpus, wait_task

ORIGIN = "http://localhost:5173"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _new_project(client: httpx.Client, name: str) -> dict[str, Any]:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _raw_client(live_server: dict[str, Any], *, token: bool = True) -> httpx.Client:
    headers = {"X-CoScience-Token": live_server["token"]} if token else {}
    return httpx.Client(base_url=live_server["base"], headers=headers, timeout=30.0, trust_env=False)


def _log_records(live_server: dict[str, Any]) -> list[dict[str, Any]]:
    path = pathlib.Path(live_server["settings"].log_dir) / "sidecar.jsonl"
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def _log_events(
    live_server: dict[str, Any], event: str, trace_id: str, **fields: Any
) -> list[dict[str, Any]]:
    return [
        record
        for record in _log_records(live_server)
        if record.get("event") == event
        and record.get("trace_id") == trace_id
        and all(record.get(key) == value for key, value in fields.items())
    ]


def _remove_route(app: Any, path: str) -> None:
    app.router.routes = [route for route in app.router.routes if getattr(route, "path", None) != path]


# ---------------------------------------------------------------------------
# 1) trace continuity through header/body/log, CORS on unhandled 500
# ---------------------------------------------------------------------------
def test_successful_request_logs_trace_before_it_is_reset(client: httpx.Client, live_server) -> None:
    trace_id = "tr_quality_ok"
    response = client.get("/api/v1/projects", headers={"X-Trace-Id": trace_id})
    assert response.status_code == 200, response.text
    assert response.headers.get("x-trace-id") == trace_id
    records = _log_events(live_server, "http.request", trace_id, path="/api/v1/projects")
    assert records, "http.request must be logged with the request trace before reset"
    assert records[-1]["status"] == 200


def test_unhandled_exception_returns_cors_problem_json_with_trace(live_server: dict[str, Any]) -> None:
    path = "/api/v1/_quality_unhandled"
    trace_id = "tr_quality_unhandled"

    async def boom() -> None:
        raise RuntimeError("quality-probe-must-not-leak")

    live_server["app"].add_api_route(path, boom, methods=["GET"])
    try:
        with _raw_client(live_server) as raw:
            response = raw.get(
                path,
                headers={"Origin": ORIGIN, "X-Trace-Id": trace_id},
            )
    finally:
        _remove_route(live_server["app"], path)

    assert response.status_code == 500, response.text
    assert response.headers.get("content-type", "").startswith("application/problem+json")
    # The exception is caught inside CORS, so the browser still receives ACAO.
    assert response.headers.get("access-control-allow-origin") == ORIGIN
    assert response.headers.get("x-trace-id") == trace_id

    problem = response.json()
    assert problem["code"] == "INTERNAL_ERROR"
    assert problem["trace_id"] == trace_id
    assert "quality-probe-must-not-leak" not in response.text

    assert _log_events(live_server, "http.unhandled", trace_id, path=path)
    request_logs = _log_events(live_server, "http.request", trace_id, path=path)
    assert request_logs, "the 500 request itself must still be logged"
    assert request_logs[-1]["status"] == 500


def test_unauthorized_401_body_header_and_log_share_the_same_trace(live_server: dict[str, Any]) -> None:
    trace_id = "tr_quality_401"
    with _raw_client(live_server, token=False) as raw:
        response = raw.get(
            "/api/v1/projects",
            headers={"Origin": ORIGIN, "X-Trace-Id": trace_id},
        )

    assert response.status_code == 401, response.text
    assert response.headers.get("content-type", "").startswith("application/problem+json")
    assert response.headers.get("access-control-allow-origin") == ORIGIN
    assert response.headers.get("x-trace-id") == trace_id
    problem = response.json()
    assert problem["code"] == "SIDECAR_UNAUTHORIZED"
    assert problem["trace_id"] == trace_id

    records = _log_events(live_server, "http.request", trace_id, path="/api/v1/projects")
    assert records, "a 401 response must still be logged with its trace"
    assert records[-1]["status"] == 401


def test_per_file_import_errors_carry_the_request_trace(
    client: httpx.Client, live_server: dict[str, Any], tmp_path: pathlib.Path
) -> None:
    project = _new_project(client, "逐文件错误 trace")
    trace_id = "tr_quality_import_paths"
    missing = tmp_path / "missing.pdf"
    response = client.post(
        f"/api/v1/projects/{project['id']}/imports/paths",
        json={"paths": [str(missing)]},
        headers={"X-Trace-Id": trace_id},
    )
    assert response.status_code == 200, response.text
    assert response.headers.get("x-trace-id") == trace_id
    body = response.json()
    assert body["files"][0]["status"] == "failed"
    assert body["files"][0]["error"]["trace_id"] == trace_id

    trace_id = "tr_quality_import_upload"
    upload = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", ("broken.pdf", b"not a pdf", "application/pdf"))],
        headers={"X-Trace-Id": trace_id},
    )
    assert upload.status_code == 200, upload.text
    assert upload.headers.get("x-trace-id") == trace_id
    uploaded = upload.json()
    assert uploaded["files"][0]["status"] == "failed"
    assert uploaded["files"][0]["error"]["trace_id"] == trace_id

# ---------------------------------------------------------------------------
# 2) strict JSON field shapes: every confirmed crash is a 422 with no writes
# ---------------------------------------------------------------------------
def _document(client: httpx.Client, project_id: str, corpus: list[pathlib.Path], index: int = 0) -> str:
    imported = import_corpus(client, project_id, [corpus[index]])
    assert imported["imported"] == 1, imported
    return imported["files"][0]["document_id"]


def _notes(client: httpx.Client, project_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/projects/{project_id}/notes")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _questions(client: httpx.Client, project_id: str) -> list[dict[str, Any]]:
    response = client.get("/api/v1/questions", params={"project_id": project_id})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_note_rejects_bad_body_title_and_link_shapes_without_writes(
    client: httpx.Client, corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "笔记输入边界")
    baseline = _notes(client, project["id"])
    illegal = [
        {"body": 42},
        {"body": ["内容"]},
        {"body": {"text": "内容"}},
        {"body": "合法内容", "title": 42},
        {"body": "合法内容", "title": {"text": "标题"}},
        {"body": "合法内容", "links": "evidence:ev_1"},
        {"body": "合法内容", "links": {"type": "evidence", "id": "ev_1"}},
        {"body": "合法内容", "links": [{"type": {"kind": "evidence"}, "id": "ev_1"}]},
        {"body": "合法内容", "links": [{"type": "evidence", "id": {"id": "ev_1"}}]},
        {"body": "合法内容", "links": [{"type": "bogus", "id": "ev_1"}]},
        {"body": "合法内容", "links": [{"type": "evidence"}]},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/projects/{project['id']}/notes", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    assert _notes(client, project["id"]) == baseline

    created = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"body": "合法内容", "title": "标题", "links": []},
    )
    assert created.status_code == 201, created.text
    assert created.json()["body"] == "合法内容"
    assert created.json()["title"] == "标题"


def test_question_rejects_bad_body_document_and_update_shapes_without_writes(
    client: httpx.Client, corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "疑问输入边界")
    document_id = _document(client, project["id"], corpus)
    baseline = _questions(client, project["id"])
    illegal = [
        {"body": 42},
        {"body": ["疑问"]},
        {"body": {"text": "疑问"}},
        {"body": "合法疑问", "document_id": {"id": document_id}},
        {"body": "合法疑问", "document_id": [document_id]},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/projects/{project['id']}/questions", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
    assert _questions(client, project["id"]) == baseline

    question = client.post(
        f"/api/v1/projects/{project['id']}/questions",
        json={"body": "合法疑问", "document_id": document_id},
    )
    assert question.status_code == 201, question.text
    question_id = question.json()["id"]

    for payload in [
        {"status": {"state": "resolved"}},
        {"status": ["resolved"]},
        {"answer_note": {"text": "已确认"}},
        {"answer_note": ["已确认"]},
        {"answer_note": 42},
        {"answer_note": "已确认", "reason": {"text": "人工修订"}},
    ]:
        response = client.patch(f"/api/v1/questions/{question_id}", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    unchanged = next(item for item in _questions(client, project["id"]) if item["id"] == question_id)
    assert unchanged["status"] == "open"
    assert unchanged["answer_note"] == ""

    updated = client.patch(f"/api/v1/questions/{question_id}", json={"answer_note": "已确认"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["answer_note"] == "已确认"


def test_conversation_rejects_bad_project_parent_title_and_global_without_rows(
    client: httpx.Client, live_server: dict[str, Any]
) -> None:
    project = _new_project(client, "会话输入边界")
    baseline = client.get("/api/v1/conversations").json()["items"]
    illegal = [
        {"project_id": {"id": project["id"]}},
        {"project_id": [project["id"]]},
        {"parent_id": {"id": "cnv_any"}},
        {"parent_id": ["cnv_any"]},
        {"title": {"text": "标题"}},
        {"title": 42},
        {"global": "true"},
        {"global": 1},
        {"global": 0},
    ]
    for payload in illegal:
        response = client.post("/api/v1/conversations", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    assert client.get("/api/v1/conversations").json()["items"] == baseline

    created = client.post(
        "/api/v1/conversations",
        json={"project_id": project["id"], "title": "合法会话", "global": False},
    )
    assert created.status_code == 201, created.text
    assert created.json()["title"] == "合法会话"
    assert created.json()["project_id"] == project["id"]


def test_turn_question_and_project_ids_are_type_checked_before_writing(
    client: httpx.Client, live_server: dict[str, Any]
) -> None:
    project = _new_project(client, "turn 输入边界")
    conversation = client.post("/api/v1/conversations", json={"project_id": project["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    global_conversation = client.post("/api/v1/conversations", json={"global": True})
    assert global_conversation.status_code == 201, global_conversation.text
    global_id = global_conversation.json()["id"]

    illegal = [
        (conversation_id, {"question": "问题", "question_id": {"id": "qst_any"}}),
        (conversation_id, {"question": "问题", "question_id": ["qst_any"]}),
        (global_id, {"question": "问题", "project_id": {"id": project["id"]}}),
        (global_id, {"question": "问题", "project_id": [project["id"]]}),
    ]
    for target, payload in illegal:
        response = client.post(f"/api/v1/conversations/{target}/turns", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    assert client.get(f"/api/v1/conversations/{conversation_id}/turns").json()["items"] == []
    assert client.get(f"/api/v1/conversations/{conversation_id}/messages").json()["items"] == []
    assert client.get(f"/api/v1/conversations/{global_id}/turns").json()["items"] == []
    assert client.get(f"/api/v1/conversations/{global_id}/messages").json()["items"] == []


def test_merge_rejects_bad_master_and_merged_id_shapes_without_mutation(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "合并输入边界")
    imported = import_corpus(client, project["id"], corpus[:2])
    assert imported["imported"] == 2, imported
    master_id, merged_id = [item["document_id"] for item in imported["files"]]
    database = live_server["app"].state.db

    def document_state() -> list[tuple[Any, Any, Any]]:
        with database.session() as session:
            rows = session.execute(
                select(Document.id, Document.deleted_at, Document.merged_into).where(
                    Document.project_id == project["id"]
                )
            ).all()
        return sorted(rows)

    baseline = document_state()
    illegal = [
        {"master_document_id": {"id": master_id}, "merged_ids": [merged_id]},
        {"master_document_id": [master_id], "merged_ids": [merged_id]},
        {"master_document_id": 42, "merged_ids": [merged_id]},
        {"master_document_id": master_id, "merged_ids": "doc_not_a_list"},
        {"master_document_id": master_id, "merged_ids": {"id": merged_id}},
        {"master_document_id": master_id, "merged_ids": [42]},
        {"master_document_id": master_id, "merged_ids": [{"id": merged_id}]},
        {"master_document_id": master_id, "merged_ids": [merged_id, None]},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/projects/{project['id']}/merge", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    assert document_state() == baseline

    accepted = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [merged_id]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["master_document_id"] == master_id
    assert accepted.json()["merged"] == [merged_id]


def test_annotation_rejects_bad_comment_and_evidence_id_without_writes(
    client: httpx.Client, corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "批注输入边界")
    document_id = _document(client, project["id"], corpus)
    baseline = client.get(f"/api/v1/projects/{project['id']}/annotations").json()["items"]
    illegal = [
        {"comment": {"text": "备注"}},
        {"comment": ["备注"]},
        {"comment": 42},
        {"evidence_id": {"id": "ev_any"}},
        {"evidence_id": ["ev_any"]},
        {"evidence_id": 42},
        {"quote": "feedback", "locator": {"page_index": 10**30}},
        {"quote": "feedback", "locator": {"page_index": "1"}},
        {"kind": "bogus"},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/documents/{document_id}/annotations", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
    assert client.get(f"/api/v1/projects/{project['id']}/annotations").json()["items"] == baseline

    created = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"comment": "合法备注", "kind": "support"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["comment"] == "合法备注"


def test_matrix_verify_rejects_bad_review_state_text_and_reason_without_revision(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "矩阵核验输入边界")
    document_id = _document(client, project["id"], corpus)
    matrix_id = "mtx_quality_verify"
    cell_id = "cel_quality_verify"
    database = live_server["app"].state.db
    with database.session() as session:
        session.add(Matrix(id=matrix_id, project_id=project["id"], status="complete", is_current=True))
        session.add(
            MatrixCell(
                id=cell_id,
                matrix_id=matrix_id,
                project_id=project["id"],
                document_id=document_id,
                dimension_key="quality",
                text="原始单元格",
                stance="reported",
                review_state="unreviewed",
            )
        )

    def revisions() -> int:
        with database.session() as session:
            return int(
                session.execute(
                    select(func.count())
                    .select_from(Revision)
                    .where(Revision.entity_type == "matrix_cell", Revision.entity_id == cell_id)
                ).scalar()
                or 0
            )

    baseline = revisions()
    illegal = [
        {"review_state": {"state": "verified"}},
        {"review_state": ["verified"]},
        {"review_state": 1},
        {"text": {"text": "新文本"}},
        {"reason": {"text": "人工"}},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/matrix-cells/{cell_id}/verify", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    with database.session() as session:
        cell = session.get(MatrixCell, cell_id)
        assert cell is not None
        assert cell.review_state == "unreviewed"
        assert cell.text == "原始单元格"
    assert revisions() == baseline

    accepted = client.post(
        f"/api/v1/matrix-cells/{cell_id}/verify",
        json={"review_state": "verified", "text": "人工更新", "reason": "人工核验"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["review_state"] == "verified"
    assert accepted.json()["text"] == "人工更新"
    assert revisions() == baseline + 1


def test_patch_project_rejects_non_string_reason_without_change(client: httpx.Client) -> None:
    project = _new_project(client, "项目修改原因边界")
    original = project["research_direction"]
    for reason in [{"text": "人工修改"}, ["人工修改"], 42]:
        response = client.patch(
            f"/api/v1/projects/{project['id']}",
            json={"research_direction": "不应落库的新方向", "reason": reason},
        )
        assert response.status_code == 422, (reason, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
    unchanged = client.get(f"/api/v1/projects/{project['id']}").json()
    assert unchanged["research_direction"] == original

    accepted = client.patch(
        f"/api/v1/projects/{project['id']}",
        json={"research_direction": "合法的新方向", "reason": "人工修改"},
    )
    assert accepted.status_code == 200, accepted.text
    assert client.get(f"/api/v1/projects/{project['id']}").json()["research_direction"] == "合法的新方向"


def test_tag_rejects_bad_name_and_document_id_shapes_without_rows(
    client: httpx.Client, corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "标签输入边界")
    document_id = _document(client, project["id"], corpus)
    baseline = client.get(f"/api/v1/projects/{project['id']}/tags").json()["items"]
    illegal = [
        {"name": 42},
        {"name": {"text": "标签"}},
        {"name": "合法标签", "document_ids": 42},
        {"name": "合法标签", "document_ids": "doc_not_a_list"},
        {"name": "合法标签", "document_ids": {"id": document_id}},
        {"name": "合法标签", "document_ids": [42]},
        {"name": "合法标签", "document_ids": [{"id": document_id}]},
    ]
    for payload in illegal:
        response = client.post(f"/api/v1/projects/{project['id']}/tags", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
    assert client.get(f"/api/v1/projects/{project['id']}/tags").json()["items"] == baseline

    created = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "合法标签", "document_ids": [document_id]},
    )
    assert created.status_code == 201, created.text
    assert created.json()["document_ids"] == [document_id]


def test_resume_clear_faults_is_a_strict_json_boolean(client: httpx.Client) -> None:
    for value in ["false", "true", 1, 0, [], {}]:
        response = client.post("/api/v1/tasks/task_quality_missing/resume", json={"clear_faults": value})
        assert response.status_code == 422, (value, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    accepted = client.post("/api/v1/tasks/task_quality_missing/resume", json={"clear_faults": False})
    assert accepted.status_code == 404, accepted.text
    assert accepted.json()["code"] == "NOT_FOUND"


def test_export_allow_unverified_is_a_strict_json_boolean_without_export_row(
    client: httpx.Client, live_server: dict[str, Any]
) -> None:
    project = _new_project(client, "导出布尔边界")
    database = live_server["app"].state.db

    def export_count() -> int:
        with database.session() as session:
            return int(
                session.execute(
                    select(func.count()).select_from(Export).where(Export.project_id == project["id"])
                ).scalar()
                or 0
            )

    for value in ["false", "true", 1, 0, [], {}]:
        response = client.post(
            "/api/v1/exports",
            json={"project_id": project["id"], "kind": "json", "scope": {"allow_unverified": value}},
        )
        assert response.status_code == 422, (value, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
    assert export_count() == 0

    accepted = client.post(
        "/api/v1/exports",
        json={"project_id": project["id"], "kind": "json", "scope": {"allow_unverified": False}},
    )
    assert accepted.status_code == 201, accepted.text
    assert export_count() == 1


def test_analyze_deadline_has_a_bounded_range_and_keeps_minus_one(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "deadline 边界")
    document_id = _document(client, project["id"], corpus)
    database = live_server["app"].state.db

    def task_count() -> int:
        with database.session() as session:
            return int(
                session.execute(
                    select(func.count()).select_from(Task).where(Task.project_id == project["id"])
                ).scalar()
                or 0
            )

    for value in [10**18, 10**30, -2]:
        response = client.post(
            f"/api/v1/projects/{project['id']}/analyze",
            json={"document_ids": [document_id], "deadline_seconds": value},
        )
        assert response.status_code == 422, (value, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text
        assert task_count() == 0

    accepted = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": [document_id], "deadline_seconds": -1},
    )
    assert accepted.status_code == 202, accepted.text
    assert task_count() == 1
    assert wait_task(client, accepted.json()["task_id"], timeout=60)["state"] in {"partial", "failed"}


def test_page_index_is_bounded_before_sqlite_binding(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    project = _new_project(client, "page_index 边界")
    document_id = _document(client, project["id"], corpus)
    baseline = client.get(f"/api/v1/documents/{document_id}/progress").json()

    response = client.put(
        f"/api/v1/documents/{document_id}/progress",
        json={"page_index": 10**30},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert client.get(f"/api/v1/documents/{document_id}/progress").json()["last_page_index"] == 0
    assert baseline["last_page_index"] == 0

    database = live_server["app"].state.db
    with database.session() as session:
        session.add(
            ParseRun(
                id="prs_quality_page_bound",
                document_id=document_id,
                status="succeeded",
                parser_version="1",
            )
        )

    huge_page = client.get(f"/api/v1/documents/{document_id}/pages/{10**30}")
    assert huge_page.status_code == 422, huge_page.text
    assert huge_page.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# 3) lifespan reopens the parse pool after an in-place app restart
# ---------------------------------------------------------------------------
async def test_lifespan_starts_the_parse_pool(monkeypatch, tmp_path: pathlib.Path) -> None:
    from app import main as main_module
    from app.parsing import pool as parse_pool

    calls: list[str] = []
    monkeypatch.setattr(parse_pool, "start_pool", lambda: calls.append("started"), raising=False)
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        task_deadline_seconds=5,
    )
    app = main_module.create_app(settings)
    async with app.router.lifespan_context(app):
        assert calls == ["started"]
    assert calls == ["started"]
