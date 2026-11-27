"""Final correctness probes for merge snapshots, corrections and boundary types.

Every test drives the real HTTP sidecar. Database rows are inspected only to
prove what the service persisted (or failed to persist). The cases here are
deliberately narrower than the round-12/14 suites:

- an empty or structurally incomplete undo snapshot is a CONFLICT and never
  marks the operation undone, never overwrites newer reading progress and
  never materialises an empty tag link;
- non-enum correction values are rejected with 422 and write no Revision,
  while legal repeated values do not fabricate a Revision either;
- merge identifiers, annotation comments, note body/title, question body,
  answer notes and tag names/document ids are type-checked at the service
  boundary (422, no 500, no silent ``str()`` coercion).
"""

from __future__ import annotations

import copy
import datetime as dt

import httpx
import pytest
from sqlalchemy import select

from app.models import (
    Annotation,
    Document,
    DocumentTag,
    Evidence,
    MergeOperation,
    Note,
    Project,
    Question,
    ReadingProgress,
    Revision,
    Tag,
)
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _documents(client: httpx.Client, project_id: str, corpus, count: int = 2) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    assert imported["imported"] == count, imported
    return [item["document_id"] for item in imported["files"]]


def _merge(client: httpx.Client, project_id: str, master_id: str, merged_ids: list[str]) -> httpx.Response:
    return client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": master_id, "merged_ids": merged_ids},
    )


def _undo(client: httpx.Client, project_id: str, operation_id: str) -> httpx.Response:
    return client.post(f"/api/v1/projects/{project_id}/merge/{operation_id}/undo")


def _merged_pair(client: httpx.Client, corpus, name: str) -> tuple[dict, str, str, str]:
    project = _project(client, name)
    master_id, duplicate_id = _documents(client, project["id"], corpus)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    return project, master_id, duplicate_id, merged.json()["operation_id"]


def _assert_merge_unchanged(live_server, project_id: str, operation_id: str, master_id: str, duplicate_id: str) -> None:
    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        assert operation.undone_at is None
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id
        assert session.get(ReadingProgress, duplicate_id) is None


# ---------------------------------------------------------------------------
# undo snapshot integrity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corruption",
    [
        "empty",
        "missing_documents",
        "documents_not_mapping",
        "documents_empty",
        "documents_missing_merged_at",
        "documents_bad_deleted_at",
        "progress_after_bad_reviewed_at",
        "progress_after_missing_master",
    ],
)
def test_undo_rejects_incomplete_snapshot_without_marking_undone(
    client: httpx.Client, live_server, corpus, corruption: str
) -> None:
    project, master_id, duplicate_id, operation_id = _merged_pair(
        client, corpus, f"快照完整性-{corruption}"
    )
    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        snapshot = copy.deepcopy(operation.undo_json)
        if corruption == "empty":
            snapshot = {}
        elif corruption == "missing_documents":
            snapshot.pop("documents")
        elif corruption == "documents_not_mapping":
            snapshot["documents"] = [duplicate_id]
        elif corruption == "documents_empty":
            snapshot["documents"] = {}
        elif corruption == "documents_missing_merged_at":
            snapshot["documents"][duplicate_id].pop("merged_at")
        elif corruption == "documents_bad_deleted_at":
            snapshot["documents"][duplicate_id]["deleted_at"] = "not-a-date"
        elif corruption == "progress_after_bad_reviewed_at":
            snapshot["reading_progress_after"][master_id]["last_reviewed_at"] = "not-a-date"
        elif corruption == "progress_after_missing_master":
            snapshot["reading_progress_after"].pop(master_id)
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    _assert_merge_unchanged(live_server, project["id"], operation_id, master_id, duplicate_id)


def test_undo_missing_progress_snapshot_conflicts_instead_of_overwriting_new_progress(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "旧快照不得覆盖新进度")
    master_id, duplicate_id = _documents(client, project["id"], corpus)
    progress = client.put(f"/api/v1/documents/{duplicate_id}/progress", json={"page_index": 4})
    assert progress.status_code == 200, progress.text
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    updated = client.put(f"/api/v1/documents/{master_id}/progress", json={"page_index": 7})
    assert updated.status_code == 200, updated.text

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        snapshot = copy.deepcopy(operation.undo_json)
        snapshot.pop("reading_progress_after")
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    with live_server["app"].state.db.session() as session:
        assert session.get(MergeOperation, operation_id).undone_at is None
        assert session.get(ReadingProgress, master_id).last_page_index == 7
        assert session.get(ReadingProgress, duplicate_id) is None
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id


def test_undo_dropped_tag_without_tag_id_conflicts_without_empty_tag(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "标签快照完整性")
    master_id, duplicate_id = _documents(client, project["id"], corpus)
    created = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "共享标签", "document_ids": [master_id, duplicate_id]},
    )
    assert created.status_code == 201, created.text
    tag_id = created.json()["id"]
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        snapshot = copy.deepcopy(operation.undo_json)
        dropped = [
            entry for entry in snapshot["document_tags"].values() if entry.get("dropped") is True
        ]
        assert len(dropped) == 1
        dropped[0].pop("tag_id")
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    with live_server["app"].state.db.session() as session:
        assert session.get(MergeOperation, operation_id).undone_at is None
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id
        empty_tags = list(
            session.execute(select(DocumentTag).where(DocumentTag.tag_id == "")).scalars()
        )
        assert empty_tags == []
        remaining = list(
            session.execute(select(DocumentTag).where(DocumentTag.tag_id == tag_id)).scalars()
        )
        assert [link.document_id for link in remaining] == [master_id]


# ---------------------------------------------------------------------------
# correction revisions
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def parsed_evidence(client: httpx.Client, corpus) -> dict:
    project = _project(client, "证据纠错边界")
    document_id = _documents(client, project["id"], corpus, count=1)[0]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    results = client.get(
        "/api/v1/evidence",
        params={"project_id": project["id"], "document_id": document_id, "limit": 5},
    ).json()["results"]
    assert len(results) >= 3, results
    return {
        "project": project,
        "document_id": document_id,
        "evidence_ids": [item["evidence_id"] for item in results],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"state": "bogus"},
        {"confidence": "certain"},
        {"state": 123},
        {"confidence": ["high"]},
        {"state": {"value": "active"}},
    ],
)
def test_record_correction_rejects_non_enum_values_without_revision(
    client: httpx.Client, live_server, parsed_evidence: dict, payload: dict
) -> None:
    evidence_id = parsed_evidence["evidence_ids"][0]
    response = client.post(f"/api/v1/evidence/{evidence_id}/verify", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        evidence = session.get(Evidence, evidence_id)
        assert evidence.state == "active"
        assert evidence.confidence == "high"
        revisions = list(
            session.execute(
                select(Revision).where(
                    Revision.entity_type == "evidence", Revision.entity_id == evidence_id
                )
            ).scalars()
        )
        assert revisions == []


def test_record_correction_repeated_values_write_no_fake_revision(
    client: httpx.Client, live_server, parsed_evidence: dict
) -> None:
    evidence_id = parsed_evidence["evidence_ids"][1]
    response = client.post(
        f"/api/v1/evidence/{evidence_id}/verify",
        json={"state": "active", "confidence": "high", "reason": "重复确认当前值"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "active"
    assert body["confidence"] == "high"
    assert "revision_id" in body
    assert body["revision_id"] is None
    with live_server["app"].state.db.session() as session:
        revisions = list(
            session.execute(
                select(Revision).where(
                    Revision.entity_type == "evidence", Revision.entity_id == evidence_id
                )
            ).scalars()
        )
        assert revisions == []


def test_record_correction_reaffirmed_manual_state_keeps_freeze_revision(
    client: httpx.Client, live_server, parsed_evidence: dict
) -> None:
    evidence_id = parsed_evidence["evidence_ids"][2]
    with live_server["app"].state.db.session() as session:
        session.get(Evidence, evidence_id).state = "superseded"
    response = client.post(
        f"/api/v1/evidence/{evidence_id}/verify",
        json={"state": "superseded", "reason": "人工再次确认不可引用"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "superseded"
    assert body["revision_id"], "重复确认人工冻结状态必须留下可审计的 Revision"
    with live_server["app"].state.db.session() as session:
        revisions = list(
            session.execute(
                select(Revision).where(
                    Revision.entity_type == "evidence", Revision.entity_id == evidence_id
                )
            ).scalars()
        )
        assert len(revisions) == 1
        assert revisions[0].previous_json["state"] == "superseded"
        assert revisions[0].next_json["state"] == "superseded"


# ---------------------------------------------------------------------------
# merge identifier types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload_kind",
    [
        "master_int",
        "master_list",
        "merged_string",
        "merged_int_item",
        "merged_none_item",
        "merged_blank_item",
        "merged_mapping_item",
    ],
)
def test_merge_rejects_illegal_identifier_types_without_writing(
    client: httpx.Client, live_server, corpus, payload_kind: str
) -> None:
    project = _project(client, f"合并类型-{payload_kind}")
    master_id, duplicate_id = _documents(client, project["id"], corpus)
    payloads = {
        "master_int": {"master_document_id": 123, "merged_ids": [duplicate_id]},
        "master_list": {"master_document_id": [master_id], "merged_ids": [duplicate_id]},
        "merged_string": {"master_document_id": master_id, "merged_ids": duplicate_id},
        "merged_int_item": {"master_document_id": master_id, "merged_ids": [duplicate_id, 123]},
        "merged_none_item": {"master_document_id": master_id, "merged_ids": [None]},
        "merged_blank_item": {"master_document_id": master_id, "merged_ids": ["  "]},
        "merged_mapping_item": {"master_document_id": master_id, "merged_ids": [{"id": duplicate_id}]},
    }
    response = client.post(f"/api/v1/projects/{project['id']}/merge", json=payloads[payload_kind])
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        operations = list(
            session.execute(
                select(MergeOperation).where(MergeOperation.project_id == project["id"])
            ).scalars()
        )
        assert operations == []
        for document_id in (master_id, duplicate_id):
            document = session.get(Document, document_id)
            assert document.deleted_at is None
            assert document.merged_into is None


# ---------------------------------------------------------------------------
# annotation / note / question text types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("comment", [123, ["不是字符串"], {"text": "不是字符串"}])
def test_annotation_rejects_non_string_comment(
    client: httpx.Client, live_server, corpus, comment
) -> None:
    project = _project(client, f"批注类型-{type(comment).__name__}")
    document_id = _documents(client, project["id"], corpus, count=1)[0]
    response = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"kind": "question", "comment": comment},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        rows = list(
            session.execute(
                select(Annotation).where(Annotation.project_id == project["id"])
            ).scalars()
        )
        assert rows == []


@pytest.mark.parametrize(
    "payload",
    [
        {"body": 123},
        {"body": ["不是字符串"]},
        {"body": {"text": "不是字符串"}},
        {"body": "合法正文", "title": 123},
        {"body": "合法正文", "title": ["不是字符串"]},
    ],
)
def test_note_rejects_non_string_body_or_title(
    client: httpx.Client, live_server, payload: dict
) -> None:
    project = _project(client, f"笔记类型-{len(str(payload))}")
    response = client.post(f"/api/v1/projects/{project['id']}/notes", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        rows = list(
            session.execute(select(Note).where(Note.project_id == project["id"])).scalars()
        )
        assert rows == []


@pytest.mark.parametrize("body", [123, ["不是字符串"], {"text": "不是字符串"}])
def test_question_rejects_non_string_body(client: httpx.Client, live_server, body) -> None:
    project = _project(client, f"疑问类型-{type(body).__name__}")
    response = client.post(f"/api/v1/projects/{project['id']}/questions", json={"body": body})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        rows = list(
            session.execute(select(Question).where(Question.project_id == project["id"])).scalars()
        )
        assert rows == []


@pytest.mark.parametrize("answer_note", [123, ["不是字符串"], {"text": "不是字符串"}])
def test_question_rejects_non_string_answer_note(
    client: httpx.Client, live_server, answer_note
) -> None:
    project = _project(client, f"答注类型-{type(answer_note).__name__}")
    question = client.post(
        f"/api/v1/projects/{project['id']}/questions", json={"body": "这个答案是否可靠？"}
    ).json()
    response = client.patch(f"/api/v1/questions/{question['id']}", json={"answer_note": answer_note})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        stored = session.get(Question, question["id"])
        assert stored.answer_note == ""
        revisions = list(
            session.execute(
                select(Revision).where(
                    Revision.entity_type == "question", Revision.entity_id == question["id"]
                )
            ).scalars()
        )
        assert revisions == []


# ---------------------------------------------------------------------------
# tag boundary types, project scope and deleted documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [123, ["不是字符串"], {"name": "不是字符串"}])
def test_tag_rejects_non_string_name(client: httpx.Client, live_server, name) -> None:
    project = _project(client, f"标签名类型-{type(name).__name__}")
    response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": name})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        rows = list(
            session.execute(select(Tag).where(Tag.project_id == project["id"])).scalars()
        )
        assert rows == []


@pytest.mark.parametrize("document_ids_kind", ["scalar_int", "numeric_item", "blank_item", "mixed_item"])
def test_tag_rejects_illegal_document_ids_without_partial_write(
    client: httpx.Client, live_server, corpus, document_ids_kind: str
) -> None:
    project = _project(client, f"标签文献类型-{document_ids_kind}")
    document_id = _documents(client, project["id"], corpus, count=1)[0]
    document_ids = {
        "scalar_int": 123,
        "numeric_item": [123],
        "blank_item": ["  "],
        "mixed_item": [document_id, 123],
    }[document_ids_kind]
    name = f"非法文献标签-{document_ids_kind}"
    response = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": name, "document_ids": document_ids},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Tag).where(Tag.name == name)).scalars().first() is None
        assert session.execute(
            select(DocumentTag).where(DocumentTag.document_id == document_id)
        ).scalars().first() is None


def test_tag_uses_get_project_for_deleted_project(client: httpx.Client, live_server) -> None:
    project = _project(client, "已删除项目标签")
    with live_server["app"].state.db.session() as session:
        session.get(Project, project["id"]).deleted_at = dt.datetime.now(dt.UTC)
    response = client.post(
        f"/api/v1/projects/{project['id']}/tags", json={"name": "不应写入的标签"}
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"
    with live_server["app"].state.db.session() as session:
        assert session.execute(
            select(Tag).where(Tag.project_id == project["id"])
        ).scalars().first() is None


def test_tag_rejects_deleted_document(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "已删除文献标签")
    document_id = _documents(client, project["id"], corpus, count=1)[0]
    deleted = client.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text
    response = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "删除文献标签", "document_ids": [document_id]},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Tag).where(Tag.name == "删除文献标签")).scalars().first() is None


def test_tag_rejects_merged_document(client: httpx.Client, live_server, corpus) -> None:
    project, master_id, duplicate_id, _ = _merged_pair(client, corpus, "合并文献标签")
    response = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "合并版本标签", "document_ids": [duplicate_id]},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Tag).where(Tag.name == "合并版本标签")).scalars().first() is None
