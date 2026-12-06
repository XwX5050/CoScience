"""RESTORE07 HTTP: authenticated archive restore, duplicate and conflict paths."""

from __future__ import annotations

import copy
from typing import Any

import httpx

from app.ids import new_id
from app.models import Annotation, Document
from tests.test_restore07_archive_restore import build_archive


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
