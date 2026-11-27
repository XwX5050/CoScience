"""Focused regressions for merge, userdata and tag compatibility refactors.

Every test drives the real HTTP sidecar; SQLite rows are inspected only to
verify persisted state and snapshot contents. These tests intentionally cover
behaviour the existing round-12/14 suites do not: free-annotation undo,
deterministic reading-progress merge, matrix undo conflicts, deterministic
question relations and project scoping for notes.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy import select, update

from app.ids import new_id
from app.models import (
    Annotation,
    Conversation,
    Document,
    DocumentTag,
    Matrix,
    MergeOperation,
    Message,
    Note,
    QuestionLink,
    ReadingProgress,
    Revision,
)
from tests.conftest import import_corpus


def _project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _duplicate_pair(client: httpx.Client, corpus) -> tuple[dict, str, str]:
    """Two distinct document rows for the same file: import, archive, import, restore."""
    project = _project(client, f"合并回归-{corpus[0].stem}")
    first = import_corpus(client, project["id"], [corpus[0]])["files"][0]["document_id"]
    archived = client.delete(f"/api/v1/documents/{first}")
    assert archived.status_code == 200, archived.text
    second = import_corpus(client, project["id"], [corpus[0]])["files"][0]["document_id"]
    restored = client.post(f"/api/v1/documents/{first}/restore")
    assert restored.status_code == 200, restored.text
    assert first != second
    return project, first, second


def _merge(client: httpx.Client, project_id: str, master_id: str, merged_ids: list[str]) -> dict:
    response = client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": master_id, "merged_ids": merged_ids},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def test_undo_restores_free_annotation_after_merge(client: httpx.Client, live_server, corpus) -> None:
    project, master_id, duplicate_id = _duplicate_pair(client, corpus)
    created = client.post(
        f"/api/v1/documents/{duplicate_id}/annotations",
        json={"kind": "question", "comment": "自由批注必须跟随主文献，并在撤销时回到原版本"},
    )
    assert created.status_code == 201, created.text
    annotation_id = created.json()["id"]

    merged = _merge(client, project["id"], master_id, [duplicate_id])
    with live_server["app"].state.db.session() as session:
        assert session.get(Annotation, annotation_id).document_id == master_id
        snapshot = session.get(MergeOperation, merged["operation_id"]).undo_json
        assert snapshot["annotations"][annotation_id] == {"document_id": duplicate_id}

    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{merged['operation_id']}/undo")
    assert undo.status_code == 200, undo.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Annotation, annotation_id).document_id == duplicate_id
        assert session.get(Document, duplicate_id).deleted_at is None


@pytest.mark.parametrize(
    (
        "master_page",
        "master_max",
        "duplicate_page",
        "duplicate_max",
        "master_reviewed_days",
        "duplicate_reviewed_days",
        "expected_source",
    ),
    [
        (3, 8, 7, 7, 0, 2, "duplicate"),  # a further page wins even with a smaller max_page_read
        (5, 8, 5, 7, 1, 3, "duplicate"),  # same page: the later review wins
        (9, 9, 2, 4, 3, 4, "master"),  # a later review never overrides a further page
    ],
)
def test_merge_reading_progress_uses_page_then_review_time(
    client: httpx.Client,
    live_server,
    corpus,
    master_page: int,
    master_max: int,
    duplicate_page: int,
    duplicate_max: int,
    master_reviewed_days: int,
    duplicate_reviewed_days: int,
    expected_source: str,
) -> None:
    project, master_id, duplicate_id = _duplicate_pair(client, corpus)
    base = dt.datetime(2026, 1, 1, 8, 0, tzinfo=dt.UTC)
    master_reviewed = base + dt.timedelta(days=master_reviewed_days)
    duplicate_reviewed = base + dt.timedelta(days=duplicate_reviewed_days)
    with live_server["app"].state.db.session() as session:
        master_progress = session.get(ReadingProgress, master_id)
        master_progress.last_page_index = master_page
        master_progress.max_page_read = master_max
        master_progress.status = "in_progress"
        master_progress.last_reviewed_at = master_reviewed
        duplicate_progress = session.get(ReadingProgress, duplicate_id)
        duplicate_progress.last_page_index = duplicate_page
        duplicate_progress.max_page_read = duplicate_max
        duplicate_progress.status = "reading"
        duplicate_progress.last_reviewed_at = duplicate_reviewed

    merged = _merge(client, project["id"], master_id, [duplicate_id])
    expected_reviewed = duplicate_reviewed if expected_source == "duplicate" else master_reviewed
    expected_status = "reading" if expected_source == "duplicate" else "in_progress"
    with live_server["app"].state.db.session() as session:
        progress = session.get(ReadingProgress, master_id)
        assert progress is not None
        assert progress.last_page_index == max(master_page, duplicate_page)
        assert progress.max_page_read == max(master_max, duplicate_max)
        assert progress.status == expected_status
        assert _as_utc(progress.last_reviewed_at) == expected_reviewed
        assert session.get(ReadingProgress, duplicate_id) is None

    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{merged['operation_id']}/undo")
    assert undo.status_code == 200, undo.text
    with live_server["app"].state.db.session() as session:
        restored_master = session.get(ReadingProgress, master_id)
        assert restored_master.last_page_index == master_page
        assert restored_master.max_page_read == master_max
        assert restored_master.status == "in_progress"
        assert _as_utc(restored_master.last_reviewed_at) == master_reviewed
        restored_duplicate = session.get(ReadingProgress, duplicate_id)
        assert restored_duplicate is not None
        assert restored_duplicate.last_page_index == duplicate_page
        assert restored_duplicate.max_page_read == duplicate_max
        assert restored_duplicate.status == "reading"
        assert _as_utc(restored_duplicate.last_reviewed_at) == duplicate_reviewed


@pytest.mark.parametrize("mutation", ["rebuilt", "rebuilt_without_demoting_old", "independently_modified"])
def test_undo_conflicts_when_matrix_changed_after_merge(
    client: httpx.Client, live_server, corpus, mutation: str
) -> None:
    project, master_id, duplicate_id = _duplicate_pair(client, corpus)
    old_matrix_id = new_id("mtx")
    with live_server["app"].state.db.session() as session:
        session.add(Matrix(id=old_matrix_id, project_id=project["id"], status="complete", is_current=True))
        progress = session.get(ReadingProgress, duplicate_id)
        progress.last_page_index = 4
        progress.max_page_read = 4
        progress.status = "in_progress"

    merged = _merge(client, project["id"], master_id, [duplicate_id])
    new_matrix_id: str | None = None
    with live_server["app"].state.db.session() as session:
        old_matrix = session.get(Matrix, old_matrix_id)
        assert old_matrix.status == "stale"
        assert old_matrix.is_current is True
        if mutation.startswith("rebuilt"):
            if mutation == "rebuilt":
                session.execute(
                    update(Matrix).where(Matrix.project_id == project["id"]).values(is_current=False)
                )
            new_matrix_id = new_id("mtx")
            session.add(
                Matrix(
                    id=new_matrix_id,
                    project_id=project["id"],
                    status="complete",
                    artifact_version=2,
                    is_current=True,
                )
            )
        else:
            old_matrix.status = "complete"

    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{merged['operation_id']}/undo")
    assert undo.status_code == 409, undo.text
    assert undo.json()["code"] == "CONFLICT"
    expected_scope = new_matrix_id if mutation == "rebuilt_without_demoting_old" else old_matrix_id
    assert undo.json()["scope"].get("matrix_id") == expected_scope

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, merged["operation_id"])
        assert operation.undone_at is None
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id
        progress = session.get(ReadingProgress, master_id)
        assert progress.last_page_index == 4
        assert session.get(ReadingProgress, duplicate_id) is None
        old_matrix = session.get(Matrix, old_matrix_id)
        if mutation.startswith("rebuilt"):
            assert old_matrix.status == "stale"
            assert old_matrix.is_current is (mutation != "rebuilt")
            rebuilt = session.get(Matrix, new_matrix_id)
            assert rebuilt.status == "complete"
            assert rebuilt.is_current is True
        else:
            assert old_matrix.status == "complete"
            assert old_matrix.is_current is True


def test_question_relations_pick_latest_conversation_and_message_deterministically(
    client: httpx.Client, live_server
) -> None:
    project = _project(client, "疑问关联顺序")
    question = client.post(
        f"/api/v1/projects/{project['id']}/questions", json={"body": "哪个会话回答了这个问题？"}
    ).json()
    base = dt.datetime(2026, 2, 1, 9, 0, tzinfo=dt.UTC)
    with live_server["app"].state.db.session() as session:
        session.add(
            Conversation(
                id="cnv_a_newer",
                project_id=project["id"],
                title="较新的会话",
                created_at=base + dt.timedelta(hours=1),
                updated_at=base + dt.timedelta(hours=1),
            )
        )
        session.add(
            Conversation(
                id="cnv_z_older",
                project_id=project["id"],
                title="较旧的会话",
                created_at=base,
                updated_at=base,
            )
        )
        session.flush()
        # Insert the newer link first but give the older conversation the
        # lexicographically larger id: neither insertion order nor the unique
        # index order may decide "latest".
        session.add(
            QuestionLink(
                id="ql_cnv_newer",
                question_id=question["id"],
                target_type="conversation",
                target_id="cnv_a_newer",
                created_at=base + dt.timedelta(hours=1),
            )
        )
        session.flush()
        session.add(
            QuestionLink(
                id="ql_cnv_older",
                question_id=question["id"],
                target_type="conversation",
                target_id="cnv_z_older",
                created_at=base,
            )
        )
        session.flush()
        session.add(
            Message(
                id="msg_z_expected",
                conversation_id="cnv_a_newer",
                project_id=project["id"],
                seq=1,
                role="assistant",
                content_json={"text": "较新会话的回答"},
                created_at=base + dt.timedelta(hours=2),
            )
        )
        session.flush()
        session.add(
            Message(
                id="msg_a_tie",
                conversation_id="cnv_a_newer",
                project_id=project["id"],
                seq=2,
                role="assistant",
                content_json={"text": "同一时间的另一条回答"},
                created_at=base + dt.timedelta(hours=2),
            )
        )
        session.flush()
        session.add(
            QuestionLink(
                id="ql_msg_expected",
                question_id=question["id"],
                target_type="message",
                target_id="msg_z_expected",
                created_at=base + dt.timedelta(hours=2),
            )
        )
        session.flush()
        session.add(
            QuestionLink(
                id="ql_msg_tie",
                question_id=question["id"],
                target_type="message",
                target_id="msg_a_tie",
                created_at=base + dt.timedelta(hours=2),
            )
        )

    items = client.get(f"/api/v1/projects/{project['id']}/questions").json()["items"]
    stored = next(item for item in items if item["id"] == question["id"])
    assert stored["conversation_id"] == "cnv_a_newer"
    assert stored["answer_message_id"] == "msg_z_expected"
    assert stored["evidence_ids"] == []


def test_create_note_rejects_missing_project(client: httpx.Client, live_server) -> None:
    body = "项目不存在时这条笔记不得写入"
    response = client.post("/api/v1/projects/prj_missing_refactor/notes", json={"body": body})
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"
    assert response.json()["scope"].get("project_id") == "prj_missing_refactor"
    with live_server["app"].state.db.session() as session:
        assert session.execute(select(Note).where(Note.body == body)).scalars().first() is None


def test_undo_restores_tag_link_dropped_as_duplicate(client: httpx.Client, live_server, corpus) -> None:
    project, master_id, duplicate_id = _duplicate_pair(client, corpus)
    tag = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "共同标签", "document_ids": [master_id, duplicate_id]},
    )
    assert tag.status_code == 201, tag.text
    tag_id = tag.json()["id"]
    with live_server["app"].state.db.session() as session:
        duplicate_link = session.execute(
            select(DocumentTag).where(DocumentTag.document_id == duplicate_id, DocumentTag.tag_id == tag_id)
        ).scalar_one()
        duplicate_link_id = duplicate_link.id

    merged = _merge(client, project["id"], master_id, [duplicate_id])
    with live_server["app"].state.db.session() as session:
        assert session.get(DocumentTag, duplicate_link_id) is None
        remaining = list(
            session.execute(select(DocumentTag).where(DocumentTag.tag_id == tag_id)).scalars()
        )
        assert [link.document_id for link in remaining] == [master_id]
        snapshot = session.get(MergeOperation, merged["operation_id"]).undo_json
        assert snapshot["document_tags"][duplicate_link_id]["dropped"] is True
        assert snapshot["document_tags"][duplicate_link_id]["tag_id"] == tag_id

    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{merged['operation_id']}/undo")
    assert undo.status_code == 200, undo.text
    with live_server["app"].state.db.session() as session:
        restored = session.get(DocumentTag, duplicate_link_id)
        assert restored.document_id == duplicate_id
        assert restored.tag_id == tag_id
        linked = {
            link.document_id
            for link in session.execute(select(DocumentTag).where(DocumentTag.tag_id == tag_id)).scalars()
        }
        assert linked == {master_id, duplicate_id}


def test_question_status_update_appends_revision(client: httpx.Client, live_server) -> None:
    project = _project(client, "疑问修订记录")
    question = client.post(
        f"/api/v1/projects/{project['id']}/questions", json={"body": "样本是否具有代表性？"}
    ).json()
    updated = client.patch(
        f"/api/v1/questions/{question['id']}",
        json={"status": "partial", "reason": "已核对方法部分"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "partial"

    with live_server["app"].state.db.session() as session:
        revisions = list(
            session.execute(
                select(Revision)
                .where(Revision.entity_type == "question", Revision.entity_id == question["id"])
                .order_by(Revision.created_at, Revision.id)
            ).scalars()
        )
        assert len(revisions) == 1
        revision = revisions[0]
        assert revision.project_id == project["id"]
        assert revision.actor == "user"
        assert revision.previous_json["status"] == "open"
        assert revision.next_json["status"] == "partial"
        assert revision.reason == "已核对方法部分"
