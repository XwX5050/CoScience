"""Independent review edges for merge undo ordering and user data shapes.

These tests cover combinations the round-12/14 suites do not:
- undo must follow strict reverse order across merge operations in one project;
- undo must not leave a later complete matrix that is missing a restored paper;
- a blank evidence id on a free annotation is stored as NULL and still moves
  with the master version on merge/undo;
- progress conflict detection compares instants, not aware/naive ISO strings;
- note links must be an array of objects.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy import select

from app.models import Annotation, Document, Matrix, MergeOperation, Note, ReadingProgress
from app.services import merge as merge_service
from tests.conftest import import_corpus


def _project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _import_documents(client: httpx.Client, project_id: str, corpus, count: int) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    assert imported["imported"] == count, imported
    return [item["document_id"] for item in imported["files"]]


def _merge(client: httpx.Client, project_id: str, master_id: str, merged_ids: list[str]) -> dict:
    response = client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": master_id, "merged_ids": merged_ids},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _undo(client: httpx.Client, project_id: str, operation_id: str) -> httpx.Response:
    return client.post(f"/api/v1/projects/{project_id}/merge/{operation_id}/undo")


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def test_undo_requires_strict_reverse_order_and_keeps_latest_undo_possible(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "合并严格逆序")
    master_id, first_duplicate, second_duplicate = _import_documents(client, project["id"], corpus, 3)
    matrix_id = "mtx_reverse_order"
    with live_server["app"].state.db.session() as session:
        session.add(Matrix(id=matrix_id, project_id=project["id"], status="complete", is_current=True))
    client.put(f"/api/v1/documents/{first_duplicate}/progress", json={"page_index": 4})
    client.put(f"/api/v1/documents/{second_duplicate}/progress", json={"page_index": 2})

    first = _merge(client, project["id"], master_id, [first_duplicate])
    second = _merge(client, project["id"], master_id, [second_duplicate])
    assert first["operation_id"] != second["operation_id"]

    conflict = _undo(client, project["id"], first["operation_id"])
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "CONFLICT"
    assert conflict.json()["scope"].get("later_operation_id") == second["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, first["operation_id"])
        assert operation.undone_at is None
        document = session.get(Document, first_duplicate)
        assert document.deleted_at is not None
        assert document.merged_into == master_id
        assert session.get(ReadingProgress, first_duplicate) is None
        assert session.get(ReadingProgress, master_id).last_page_index == 4
        matrix = session.get(Matrix, matrix_id)
        assert matrix.status == "stale"
        assert matrix.is_current is True

    undone_latest = _undo(client, project["id"], second["operation_id"])
    assert undone_latest.status_code == 200, undone_latest.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, second_duplicate).deleted_at is None
        assert session.get(ReadingProgress, second_duplicate).last_page_index == 2
        assert session.get(ReadingProgress, master_id).last_page_index == 4

    undone_first = _undo(client, project["id"], first["operation_id"])
    assert undone_first.status_code == 200, undone_first.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, first_duplicate).deleted_at is None
        restored = session.get(ReadingProgress, first_duplicate)
        assert restored is not None and restored.last_page_index == 4
        assert session.get(ReadingProgress, master_id).last_page_index == 0
        matrix = session.get(Matrix, matrix_id)
        assert matrix.status == "complete"
        assert matrix.is_current is True


def test_undo_conflicts_when_matrix_appears_after_merge_without_snapshot(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "合并后新建矩阵")
    master_id, duplicate_id = _import_documents(client, project["id"], corpus, 2)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    matrix_id = "mtx_created_after_merge"
    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, merged["operation_id"])
        assert operation.undo_json["matrix"] == {}
        session.add(Matrix(id=matrix_id, project_id=project["id"], status="complete", is_current=True))

    conflict = _undo(client, project["id"], merged["operation_id"])
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "CONFLICT"
    assert conflict.json()["scope"].get("matrix_id") == matrix_id

    with live_server["app"].state.db.session() as session:
        assert session.get(MergeOperation, merged["operation_id"]).undone_at is None
        document = session.get(Document, duplicate_id)
        assert document.deleted_at is not None
        assert document.merged_into == master_id
        assert session.get(ReadingProgress, duplicate_id) is None
        assert session.get(ReadingProgress, master_id) is not None
        matrix = session.get(Matrix, matrix_id)
        assert matrix.status == "complete"
        assert matrix.is_current is True

    with live_server["app"].state.db.session() as session:
        session.delete(session.get(Matrix, matrix_id))

    recovered = _undo(client, project["id"], merged["operation_id"])
    assert recovered.status_code == 200, recovered.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, duplicate_id).deleted_at is None


@pytest.mark.parametrize("blank", ["", "   "])
def test_create_annotation_normalizes_blank_evidence_id(
    client: httpx.Client, live_server, corpus, blank: str
) -> None:
    project = _project(client, f"空白证据-{len(blank)}")
    _, duplicate_id = _import_documents(client, project["id"], corpus, 2)
    response = client.post(
        f"/api/v1/documents/{duplicate_id}/annotations",
        json={"evidence_id": blank, "kind": "question", "comment": "自由批注不绑定证据"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["evidence_id"] is None
    with live_server["app"].state.db.session() as session:
        assert session.get(Annotation, body["id"]).evidence_id is None


def test_free_annotation_created_with_blank_evidence_id_migrates_and_undoes(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "空白自由批注合并")
    master_id, duplicate_id = _import_documents(client, project["id"], corpus, 2)
    created = client.post(
        f"/api/v1/documents/{duplicate_id}/annotations",
        json={"evidence_id": "", "kind": "question", "comment": "应跟随主文献并可撤销"},
    )
    assert created.status_code == 201, created.text
    annotation_id = created.json()["id"]

    merged = _merge(client, project["id"], master_id, [duplicate_id])
    with live_server["app"].state.db.session() as session:
        assert session.get(Annotation, annotation_id).document_id == master_id
        snapshot = session.get(MergeOperation, merged["operation_id"]).undo_json
        assert snapshot["annotations"][annotation_id] == {"document_id": duplicate_id}

    undo = _undo(client, project["id"], merged["operation_id"])
    assert undo.status_code == 200, undo.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Annotation, annotation_id).document_id == duplicate_id


def test_undo_progress_conflict_compares_instants_not_iso_string_awareness(
    client: httpx.Client, live_server, corpus
) -> None:
    project = _project(client, "进度时区比较")
    master_id, duplicate_id = _import_documents(client, project["id"], corpus, 2)
    seen = dt.datetime(2026, 5, 4, 9, 30, tzinfo=dt.UTC)
    with live_server["app"].state.db.session() as session:
        master_progress = session.get(ReadingProgress, master_id)
        master_progress.last_page_index = 3
        master_progress.max_page_read = 5
        master_progress.status = "in_progress"
        master_progress.last_reviewed_at = seen
        duplicate_progress = session.get(ReadingProgress, duplicate_id)
        duplicate_progress.last_page_index = 2
        duplicate_progress.max_page_read = 2
        duplicate_progress.status = "in_progress"
        duplicate_progress.last_reviewed_at = seen + dt.timedelta(hours=1)
        merge_service.merge_documents(
            session, project["id"], master_document_id=master_id, merged_ids=[duplicate_id]
        )

    with live_server["app"].state.db.session() as session:
        operation = session.execute(
            select(MergeOperation).where(MergeOperation.project_id == project["id"])
        ).scalars().one()
        stored = session.get(ReadingProgress, master_id)
        snapshot_raw = operation.undo_json["reading_progress_after"][master_id]["last_reviewed_at"]
        snapshot_value = dt.datetime.fromisoformat(snapshot_raw)
        # The premise: the snapshot keeps the aware instant while SQLite hands
        # back a naive wall-clock value for the very same moment.
        assert snapshot_value.tzinfo is not None
        assert stored.last_reviewed_at.tzinfo is None
        assert snapshot_value.replace(tzinfo=None) == stored.last_reviewed_at

    undo = _undo(client, project["id"], operation.id)
    assert undo.status_code == 200, undo.text
    with live_server["app"].state.db.session() as session:
        restored_master = session.get(ReadingProgress, master_id)
        assert restored_master.last_page_index == 3
        assert restored_master.max_page_read == 5
        assert _as_utc(restored_master.last_reviewed_at) == seen
        restored_duplicate = session.get(ReadingProgress, duplicate_id)
        assert restored_duplicate.last_page_index == 2
        assert _as_utc(restored_duplicate.last_reviewed_at) == seen + dt.timedelta(hours=1)


@pytest.mark.parametrize(
    "links",
    ["evidence", {"type": "evidence", "id": "ev_anything"}, [1], [None], {}, ""],
)
def test_create_note_rejects_non_array_or_non_object_links(
    client: httpx.Client, live_server, links
) -> None:
    project = _project(client, "笔记链接形状")
    body = f"非法链接形状：{links!r}"
    response = client.post(f"/api/v1/projects/{project['id']}/notes", json={"body": body, "links": links})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Note).where(Note.body == body)).scalars().first() is None
