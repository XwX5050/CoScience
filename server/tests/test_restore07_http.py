"""RESTORE07 HTTP: authenticated archive restore, duplicate and conflict paths."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from app.api.v1.projects import _read_limited_archive_body
from app.errors import CoScienceError
from app.ids import new_id
from app.models import Annotation, Document
from app.services import import_restore
from tests.test_restore07_archive_restore import (
    _BBOX_COMPONENT_CASES,
    _BBOX_CONTAINER_CASES,
    _ENUM_CASES,
    _NUMERIC_CASES,
    build_archive,
)


def _post(client: httpx.Client, archive: dict[str, Any]) -> httpx.Response:
    return client.post("/api/v1/projects/restore", json=archive)


def test_http_restore_populates_empty_workspace_and_duplicate_is_idempotent(client: httpx.Client) -> None:
    archive = build_archive()

    response = _post(client, archive)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "restored"
    project_id = body["project_id"]
    assert project_id == "prj_restore07"

    project = client.get(f"/api/v1/projects/{project_id}")
    assert project.status_code == 200, project.text
    assert project.json()["name"] == "完整交接项目"
    assert {item["id"] for item in project.json()["documents"]} == {"doc_restore_1", "doc_restore_2"}

    questions = client.get(f"/api/v1/projects/{project_id}/questions")
    assert questions.status_code == 200, questions.text
    question = questions.json()["items"][0]
    assert question["document_id"] == "doc_restore_1"
    assert question["conversation_id"] == "cnv_restore_parent"
    assert question["answer_message_id"] == "msg_restore_answer"
    assert question["evidence_ids"] == ["EV-RESTORE-1"]

    conversations = client.get("/api/v1/conversations").json()["items"]
    branch = next(item for item in conversations if item["id"] == "cnv_restore_branch")
    assert branch["parent_id"] == "cnv_restore_parent"
    branch_detail = client.get("/api/v1/conversations/cnv_restore_branch")
    assert branch_detail.status_code == 200, branch_detail.text
    assert branch_detail.json()["fork_from_message_id"] == "msg_restore_user"
    branch_messages = client.get("/api/v1/conversations/cnv_restore_branch/messages?limit=200")
    assert branch_messages.status_code == 200, branch_messages.text
    assert [item["seq"] for item in branch_messages.json()["items"]] == [1, 2]
    messages = client.get("/api/v1/conversations/cnv_restore_parent/messages?limit=200")
    assert messages.status_code == 200, messages.text
    ordered = messages.json()["items"]
    assert [item["seq"] for item in ordered] == [1, 2]
    assert ordered[1]["content"]["cited_evidence_ids"] == ["EV-RESTORE-1"]

    progress = client.get("/api/v1/documents/doc_restore_1/progress")
    assert progress.status_code == 200, progress.text
    assert progress.json()["last_page_index"] == 0

    evidence = client.get("/api/v1/evidence/EV-RESTORE-1")
    assert evidence.status_code == 200, evidence.text
    assert evidence.json()["document_id"] == "doc_restore_1"
    assert evidence.json()["quote"] == "反馈层级与学习效果相关。"

    annotations = client.get(f"/api/v1/projects/{project_id}/annotations")
    assert annotations.status_code == 200, annotations.text
    assert [item["id"] for item in annotations.json()["items"]] == ["ann_restore_1"]

    duplicate = _post(client, archive)
    assert duplicate.status_code == 200, duplicate.text
    duplicate_body = duplicate.json()
    assert duplicate_body["status"] == "duplicate"
    assert duplicate_body["project_id"] == project_id
    assert duplicate_body["counts"] == body["counts"]
    assert len(client.get(f"/api/v1/projects/{project_id}/questions").json()["items"]) == 1


def test_http_restore_rejects_malformed_json_without_creating_anything(client: httpx.Client) -> None:
    response = client.post(
        "/api/v1/projects/restore",
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


def test_http_restore_conflict_keeps_existing_project(client: httpx.Client) -> None:
    existing = client.post("/api/v1/projects", json={"name": "本地已有项目"})
    assert existing.status_code == 201, existing.text
    existing_id = existing.json()["id"]
    archive = copy.deepcopy(build_archive())
    archive["project"]["id"] = existing_id
    archive["project"]["name"] = "归档中的新名称"

    response = _post(client, archive)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    project = client.get(f"/api/v1/projects/{existing_id}")
    assert project.status_code == 200
    assert project.json()["name"] == "本地已有项目"
    assert client.get(f"/api/v1/projects/{existing_id}/questions").json()["items"] == []


def test_http_restore_late_id_conflict_rolls_back_before_insert(
    client: httpx.Client, live_server: dict[str, Any]
) -> None:
    host = client.post("/api/v1/projects", json={"name": "冲突宿主项目"})
    assert host.status_code == 201, host.text
    host_id = host.json()["id"]
    host_document_id = new_id("doc")
    archive = copy.deepcopy(build_archive())
    archive["project"]["id"] = "prj_restore07_late_conflict"
    archive["annotations"][0]["id"] = "ann_restore07_late_conflict"
    with live_server["app"].state.db.session() as session:
        session.add(
            Document(
                id=host_document_id,
                project_id=host_id,
                paper_no="P1",
                title="本地占用该 ID 的论文",
                file_sha256="f" * 64,
                file_size=0,
                stored_path="/tmp/host.pdf",
            )
        )
        session.flush()
        session.add(
            Annotation(
                id="ann_restore07_late_conflict",
                project_id=host_id,
                document_id=host_document_id,
                kind="support",
                comment="本地占用该批注 ID。",
            )
        )

    response = _post(client, archive)

    assert response.status_code == 409, response.text
    assert client.get("/api/v1/projects/prj_restore07_late_conflict").status_code == 404
    assert client.get(f"/api/v1/projects/{host_id}/questions").json()["items"] == []


def test_http_restore_missing_reference_writes_nothing(client: httpx.Client) -> None:
    archive = copy.deepcopy(build_archive())
    archive["project"]["id"] = "prj_restore07_missing_ref"
    archive["message_evidence_links"][0]["evidence_id"] = "EV-NOT-IN-ARCHIVE"

    response = _post(client, archive)

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert client.get("/api/v1/projects/prj_restore07_missing_ref").status_code == 404


def test_restore_route_requires_the_sidecar_token(live_server: dict[str, Any]) -> None:
    response = httpx.post(
        f"{live_server['base']}/api/v1/projects/restore",
        json=build_archive(),
        timeout=5,
        trust_env=False,
    )
    assert response.status_code == 401
    assert response.json()["code"] == "SIDECAR_UNAUTHORIZED"


def _minimal_archive(
    suffix: str,
    *,
    message_content: dict[str, Any] | None = None,
    question_created_at: str | None = None,
) -> dict[str, Any]:
    archive: dict[str, Any] = {
        "schema_version": 2,
        "provider_mode": "mock",
        "project": {"id": f"prj_{suffix}", "name": f"最小归档 {suffix}", "research_direction": ""},
        "documents": [],
        "matrix": None,
        "materials": [],
        "reports": [],
        "notes": [],
        "questions": [],
        "question_links": [],
        "conversations": [],
        "messages": [],
        "message_evidence_links": [],
        "annotations": [],
        "evidence": [],
        "checks": {"ok": True, "issues": []},
    }
    if message_content is not None:
        archive["conversations"] = [
            {
                "id": f"cnv_{suffix}",
                "title": "最小会话",
                "parent_id": None,
                "fork_from_message_id": None,
                "created_at": "2026-01-02T03:00:00Z",
                "updated_at": "2026-01-02T03:00:00Z",
            }
        ]
        archive["messages"] = [
            {
                "id": f"msg_{suffix}",
                "conversation_id": f"cnv_{suffix}",
                "seq": 1,
                "role": "assistant",
                "status": "complete",
                "content": message_content,
                "used_document_ids": [],
                "omitted_evidence": [],
                "unresolved_evidence": [],
                "omitted_document_ids": [],
                "run_id": None,
                "created_at": "2026-01-02T03:00:01Z",
            }
        ]
    if question_created_at is not None:
        archive["questions"] = [
            {
                "id": f"qst_{suffix}",
                "document_id": None,
                "body": "极端时间疑问？",
                "status": "open",
                "answer_note": "",
                "created_at": question_created_at,
                "updated_at": question_created_at,
            }
        ]
    return archive


def test_http_restore_rejects_1e400_as_inf_without_writing(client: httpx.Client) -> None:
    archive = _minimal_archive("nonfinite", message_content={"kind": "answer", "text": "x", "overflow": "__OVERFLOW__"})
    raw = json.dumps(archive, ensure_ascii=False).replace('"__OVERFLOW__"', "1e400").encode("utf-8")

    response = client.post(
        "/api/v1/projects/restore",
        content=raw,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert client.get("/api/v1/projects/prj_nonfinite").status_code == 404


@pytest.mark.parametrize(
    "timestamp",
    ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"],
)
def test_http_restore_rejects_iso_utc_overflow_without_writing(client: httpx.Client, timestamp: str) -> None:
    archive = _minimal_archive("iso_overflow", question_created_at=timestamp)

    response = _post(client, archive)

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert client.get("/api/v1/projects/prj_iso_overflow").status_code == 404


def test_http_restore_rejects_oversized_content_length(client: httpx.Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(import_restore, "MAX_ARCHIVE_BYTES", 64)
    body = json.dumps(_minimal_archive("too_large"), ensure_ascii=False).encode("utf-8")
    assert len(body) > 64

    response = client.post(
        "/api/v1/projects/restore",
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "PAYLOAD_TOO_LARGE"
    assert client.get("/api/v1/projects/prj_too_large").status_code == 404


async def test_http_restore_rejects_oversized_chunked_body(
    live_server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_restore, "MAX_ARCHIVE_BYTES", 64)
    yielded = {"count": 0}

    async def body():
        for _ in range(20):
            yielded["count"] += 1
            yield b"x" * 32

    async with httpx.AsyncClient(
        base_url=live_server["base"],
        headers={"X-CoScience-Token": live_server["token"]},
        timeout=10,
        trust_env=False,
    ) as async_client:
        response = await async_client.post(
            "/api/v1/projects/restore",
            content=body(),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "PAYLOAD_TOO_LARGE"


async def test_read_limited_archive_body_stops_after_crossing_the_limit() -> None:
    delivered: list[int] = []
    pending = [b"x" * 32 for _ in range(20)]

    async def receive():
        if not pending:
            return {"type": "http.disconnect"}
        chunk = pending.pop(0)
        delivered.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": True}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)

    with pytest.raises(CoScienceError) as excinfo:
        await _read_limited_archive_body(request, 64)

    assert excinfo.value.code == "PAYLOAD_TOO_LARGE"
    assert len(delivered) == 3


async def test_read_limited_archive_body_rejects_declared_size_without_reading() -> None:
    called = False

    async def receive():
        nonlocal called
        called = True
        return {"type": "http.request", "body": b"{}", "more_body": False}

    request = Request(
        {"type": "http", "method": "POST", "headers": [(b"content-length", b"999")]},
        receive,
    )

    with pytest.raises(CoScienceError) as excinfo:
        await _read_limited_archive_body(request, 64)

    assert excinfo.value.code == "PAYLOAD_TOO_LARGE"
    assert called is False


def test_http_restore_preflight_race_returns_409_not_500(client: httpx.Client, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = client.post("/api/v1/projects", json={"name": "竞态宿主项目"})
    assert existing.status_code == 201, existing.text
    existing_id = existing.json()["id"]
    archive = copy.deepcopy(build_archive())
    archive["project"]["id"] = existing_id
    archive["project"]["name"] = "竞态归档"
    monkeypatch.setattr(import_restore, "_existing_conflicts", lambda *_: [])

    response = _post(client, archive)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    assert client.get(f"/api/v1/projects/{existing_id}").json()["name"] == "竞态宿主项目"


def _post_raw_archive(client: httpx.Client, archive: dict[str, Any]) -> httpx.Response:
    raw = json.dumps(archive, ensure_ascii=False).encode("utf-8")
    return client.post(
        "/api/v1/projects/restore",
        content=raw,
        headers={"Content-Type": "application/json"},
    )


def _assert_http_validation_failure(client: httpx.Client, mutator) -> None:
    archive = build_archive()
    project_id = new_id("prj")
    archive["project"]["id"] = project_id
    mutator(archive)

    response = _post_raw_archive(client, archive)

    assert response.status_code == 422, (project_id, response.text)
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert isinstance(body.get("detail", {}).get("field"), str)
    assert body["detail"]["field"]
    assert client.get(f"/api/v1/projects/{project_id}").status_code == 404


@pytest.mark.parametrize("mutator,value,field", _ENUM_CASES)
def test_http_malformed_enum_matrix_is_422_with_zero_writes(client: httpx.Client, mutator, value, field) -> None:
    _assert_http_validation_failure(client, lambda archive: mutator(archive, value))


@pytest.mark.parametrize("mutator,value", _BBOX_COMPONENT_CASES)
def test_http_malformed_bbox_component_matrix_is_422_with_zero_writes(client: httpx.Client, mutator, value) -> None:
    _assert_http_validation_failure(client, lambda archive: mutator(archive, value))


@pytest.mark.parametrize("value", _BBOX_CONTAINER_CASES)
def test_http_malformed_bbox_container_matrix_is_422_with_zero_writes(client: httpx.Client, value) -> None:
    def mutate(archive):
        archive["evidence"][0]["bbox"] = value

    _assert_http_validation_failure(client, mutate)


@pytest.mark.parametrize("mutator,value,field", _NUMERIC_CASES)
def test_http_malformed_numeric_matrix_is_422_with_zero_writes(client: httpx.Client, mutator, value, field) -> None:
    _assert_http_validation_failure(client, lambda archive: mutator(archive, value))
