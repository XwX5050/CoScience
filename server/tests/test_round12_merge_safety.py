"""Merge safety: original-source annotations and later user changes."""

from __future__ import annotations

import httpx
from sqlalchemy import select

from app.models import Annotation, Document, Evidence, Message, Question, ReadingProgress
from tests.conftest import import_corpus, wait_task


def _version_pair(client: httpx.Client, db, corpus) -> tuple[dict, list[str]]:
    project = client.post("/api/v1/projects", json={"name": "预印本与正式版"}).json()
    imported = import_corpus(client, project["id"], corpus[:2])
    assert imported["imported"] == 2
    document_ids = [item["document_id"] for item in imported["files"]]
    with db.session() as session:
        for document_id in document_ids:
            document = session.get(Document, document_id)
            assert document is not None
            document.doi = "10.0000/coscience-version-pair"
    return project, document_ids


def test_merge_rejects_master_in_merged_documents(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _version_pair(client, live_server["app"].state.db, corpus)
    master_id, duplicate_id = document_ids
    response = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [master_id, duplicate_id]},
    )
    assert response.status_code == 422, response.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, duplicate_id).deleted_at is None


def test_evidence_annotation_keeps_its_actual_source_and_old_pdf_is_readable(
    client: httpx.Client, live_server, corpus
) -> None:
    project, document_ids = _version_pair(client, live_server["app"].state.db, corpus)
    master_id, duplicate_id = document_ids
    task = client.post(f"/api/v1/documents/{duplicate_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    evidence = client.get(
        f"/api/v1/evidence?project_id={project['id']}&document_id={duplicate_id}&limit=1"
    ).json()["results"][0]
    created = client.post(
        f"/api/v1/documents/{duplicate_id}/annotations",
        json={
            "evidence_id": evidence["evidence_id"],
            "quote": evidence["quote"],
            "kind": "support",
            "comment": "这条批注必须留在它的实际原文版本上",
            "locator": {"page_index": evidence["page_index"]},
        },
    )
    assert created.status_code == 201, created.text

    merged = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    )
    assert merged.status_code == 200, merged.text

    with live_server["app"].state.db.session() as session:
        annotation = session.get(Annotation, created.json()["id"])
        assert annotation is not None
        linked = session.get(Evidence, annotation.evidence_id)
        assert linked is not None
        assert linked.document_id == annotation.document_id, "批注显示的论文必须与引用原文所属版本一致"
    original = client.get(f"/api/v1/documents/{duplicate_id}/file")
    assert original.status_code == 200, "合并的旧版本仍应可打开核验，普通删除仍应拒绝文件访问"
    assert original.content.startswith(b"%PDF")


def test_undo_does_not_overwrite_reading_progress_changed_after_merge(
    client: httpx.Client, live_server, corpus
) -> None:
    project, document_ids = _version_pair(client, live_server["app"].state.db, corpus)
    master_id, duplicate_id = document_ids
    client.put(f"/api/v1/documents/{duplicate_id}/progress", json={"page_index": 4})
    merged = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    )
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    updated = client.put(f"/api/v1/documents/{master_id}/progress", json={"page_index": 7})
    assert updated.status_code == 200, updated.text
    response = client.post(f"/api/v1/projects/{project['id']}/merge/{operation_id}/undo")
    assert response.status_code == 409, response.text
    assert response.json().get("scope", {}).get("document_id") == master_id
    with live_server["app"].state.db.session() as session:
        progress = session.execute(select(ReadingProgress).where(ReadingProgress.document_id == master_id)).scalar_one()
        assert progress.last_page_index == 7
        assert session.get(Document, duplicate_id).merged_into == master_id


def test_clean_merge_can_be_undone_after_database_round_trip(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _version_pair(client, live_server["app"].state.db, corpus)
    master_id, duplicate_id = document_ids
    merged = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    )
    assert merged.status_code == 200, merged.text

    undone = client.post(f"/api/v1/projects/{project['id']}/merge/{merged.json()['operation_id']}/undo")
    assert undone.status_code == 200, undone.text
    with live_server["app"].state.db.session() as session:
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is None
        assert duplicate.merged_into is None


def test_question_rejects_document_from_another_project(client: httpx.Client, live_server, corpus) -> None:
    project, _ = _version_pair(client, live_server["app"].state.db, corpus)
    other = client.post("/api/v1/projects", json={"name": "另一个研究项目"}).json()
    imported = import_corpus(client, other["id"], corpus[:1])
    other_document_id = imported["files"][0]["document_id"]
    response = client.post(
        f"/api/v1/projects/{project['id']}/questions",
        json={"body": "跨项目关联必须被拒绝", "document_id": other_document_id},
    )
    assert response.status_code == 422, response.text
    with live_server["app"].state.db.session() as session:
        stored = session.execute(select(Question).where(Question.project_id == project["id"])).scalars().first()
        assert stored is None


def test_conversation_detail_can_be_loaded_by_persistent_id(client: httpx.Client) -> None:
    created = client.post("/api/v1/conversations", json={"title": "较早的文献问答"})
    assert created.status_code == 201, created.text
    detail = client.get(f"/api/v1/conversations/{created.json()['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == created.json()["id"]
    assert detail.json()["title"] == "较早的文献问答"
    assert client.get("/api/v1/conversations/cnv_missing").status_code == 404


def test_conversation_history_distinguishes_empty_drafts_from_real_messages(client: httpx.Client, live_server) -> None:
    project = client.post("/api/v1/projects", json={"name": "会话历史"}).json()
    empty = client.post("/api/v1/conversations", json={"global": True, "project_id": project["id"]}).json()
    with live_server["app"].state.db.session() as session:
        session.add(Message(
            id="msg_history",
            conversation_id=empty["id"],
            project_id=project["id"],
            seq=1,
            role="user",
            content_json={"text": "这条会话已有真实提问"},
        ))
    item = client.get("/api/v1/conversations").json()["items"][0]
    assert item["id"] == empty["id"]
    assert item["has_messages"] is True
