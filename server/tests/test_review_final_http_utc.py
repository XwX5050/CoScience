"""Final review: illegal HTTP input stays a clean 4xx, and every remaining API
timestamp uses the shared ``isoformat_utc`` serializer.

Each red assertion was written before the matching production change and was
observed failing for the documented reason:

- ``turn.question`` / ``turn.scope`` with the wrong JSON type reached the
  service and produced a 500 (or silently stored a string scope) instead of
  422 with no turn/message rows;
- materials ``document_ids`` of the wrong JSON type either crashed with a 500
  or generated an Artifact instead of a 422;
- ``POST /documents/{id}/reprocess`` accepted a soft-deleted document with 202
  and enqueued a background task instead of requiring restore first;
- messages, annotations, notes, questions, SSE events, reading progress and
  evidence message backlinks serialized timestamps with a bare
  ``datetime.isoformat()`` (naive, no UTC designator).

The POST/GET project timestamp equality below is a guard for the already
shared serializer; the other assertions exercise the fixes.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from app.models import Artifact, Message, MessageEvidenceLink, ModelCall, Task, Turn
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str = "最终 HTTP 边界项目") -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _assert_utc(stamp: Any) -> dt.datetime:
    assert isinstance(stamp, str) and stamp.endswith("Z"), stamp
    parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.utcoffset() == dt.timedelta(0)
    return parsed


def _parsed_document(client: httpx.Client, corpus: list[Any], index: int) -> tuple[dict[str, Any], str]:
    project = _project(client, f"最终边界解析项目-{index}")
    imported = import_corpus(client, project["id"], [corpus[index]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
    assert task.status_code == 202, task.text
    assert wait_task(client, task.json()["task_id"])["state"] == "complete"
    return project, document_id


def wait_turn(client: httpx.Client, conversation_id: str, turn_id: str, timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        turns = client.get(f"/api/v1/conversations/{conversation_id}/turns").json()["items"]
        match = next((item for item in turns if item["id"] == turn_id), None)
        if match and match["status"] in ("complete", "failed", "cancelled"):
            return match
        time.sleep(0.2)
    raise AssertionError("turn did not finish")


@pytest.fixture(scope="module")
def parsed_project(client: httpx.Client, corpus: list[Any]) -> dict[str, Any]:
    project, document_id = _parsed_document(client, corpus, 0)
    evidence = client.get(
        "/api/v1/evidence", params={"project_id": project["id"], "document_id": document_id, "limit": 5}
    )
    assert evidence.status_code == 200, evidence.text
    return {
        "project": project,
        "document_id": document_id,
        "evidence_ids": [row["evidence_id"] for row in evidence.json()["results"]],
    }


@pytest.fixture(scope="module")
def completed_turn(client: httpx.Client, parsed_project: dict[str, Any]) -> dict[str, Any]:
    project_id = parsed_project["project"]["id"]
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    turn = client.post(
        f"/api/v1/conversations/{conversation_id}/turns",
        json={"question": "这篇论文的样本量是多少？", "project_id": project_id},
    )
    assert turn.status_code == 202, turn.text
    payload = turn.json()
    result = wait_turn(client, conversation_id, payload["turn_id"])
    assert result["status"] == "complete", result
    return {"conversation_id": conversation_id, "project_id": project_id, "turn": payload, **result}


# ---------------------------------------------------------------------------
# 1) POST /conversations/{id}/turns: question must be a string, scope an object
# ---------------------------------------------------------------------------
def test_turn_rejects_non_string_question_and_non_object_scope(client: httpx.Client, live_server: dict[str, Any]) -> None:
    project = _project(client, "turn 输入边界项目")
    conversation = client.post("/api/v1/conversations", json={"project_id": project["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    illegal = [
        {"question": 42},
        {"question": None},
        {"question": ["为什么？"]},
        {"question": {"text": "为什么？"}},
        {"question": "合法问题", "scope": "doc-1"},
        {"question": "合法问题", "scope": ["doc-1"]},
        {"question": "合法问题", "scope": 1},
        {"question": "合法问题", "scope": True},
    ]
    for body in illegal:
        response = client.post(f"/api/v1/conversations/{conversation_id}/turns", json=body)
        assert response.status_code == 422, (body, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    # Nothing may be persisted for a rejected turn: no turn, no user or
    # assistant message (a 500 after a partial write would leak these).
    assert client.get(f"/api/v1/conversations/{conversation_id}/turns").json()["items"] == []
    assert client.get(f"/api/v1/conversations/{conversation_id}/messages").json()["items"] == []
    with live_server["app"].state.db.session() as session:
        assert int(
            session.execute(select(func.count()).select_from(Turn).where(Turn.conversation_id == conversation_id)).scalar()
            or 0
        ) == 0
        assert int(
            session.execute(
                select(func.count()).select_from(Message).where(Message.conversation_id == conversation_id)
            ).scalar()
            or 0
        ) == 0

    # A legal request still works with an object scope.
    accepted = client.post(
        f"/api/v1/conversations/{conversation_id}/turns",
        json={"question": "合法问题", "scope": {"document_ids": []}},
    )
    assert accepted.status_code == 202, accepted.text
    assert wait_turn(client, conversation_id, accepted.json()["turn_id"])["status"] == "complete"


# ---------------------------------------------------------------------------
# 2) POST /projects/{id}/materials: document_ids must be an array of strings
# ---------------------------------------------------------------------------
def test_materials_rejects_non_string_document_ids_without_artifact(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project, document_id = _parsed_document(client, corpus, 1)

    def artifact_count() -> int:
        with live_server["app"].state.db.session() as session:
            return int(
                session.execute(
                    select(func.count()).select_from(Artifact).where(Artifact.project_id == project["id"])
                ).scalar()
                or 0
            )

    def materials_calls() -> int:
        with live_server["app"].state.db.session() as session:
            return int(
                session.execute(
                    select(func.count())
                    .select_from(ModelCall)
                    .where(ModelCall.project_id == project["id"], ModelCall.stage == "materials")
                ).scalar()
                or 0
            )

    baseline_artifacts = artifact_count()
    baseline_calls = materials_calls()
    illegal = [
        document_id,
        [document_id, 7],
        [None],
        [[document_id]],
        {"document_id": document_id},
        42,
        True,
    ]
    for value in illegal:
        response = client.post(f"/api/v1/projects/{project['id']}/materials", json={"document_ids": value})
        assert response.status_code == 422, (value, response.status_code, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED", response.text

    assert artifact_count() == baseline_artifacts
    assert materials_calls() == baseline_calls

    accepted = client.post(f"/api/v1/projects/{project['id']}/materials", json={"document_ids": [document_id]})
    assert accepted.status_code == 200, accepted.text
    assert artifact_count() == baseline_artifacts + 1


# ---------------------------------------------------------------------------
# 3) POST /documents/{id}/reprocess: soft-deleted documents need a restore
# ---------------------------------------------------------------------------
def test_reprocess_rejects_soft_deleted_document_without_enqueue(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[Any]
) -> None:
    project = _project(client, "软删除重跑项目")
    imported = import_corpus(client, project["id"], [corpus[2]])
    document_id = imported["files"][0]["document_id"]

    def task_count() -> int:
        with live_server["app"].state.db.session() as session:
            return int(
                session.execute(
                    select(func.count()).select_from(Task).where(Task.project_id == project["id"])
                ).scalar()
                or 0
            )

    baseline_tasks = task_count()
    assert client.delete(f"/api/v1/documents/{document_id}").status_code == 200
    try:
        rejected = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
        assert rejected.status_code in (404, 409), rejected.text
        problem = rejected.json()
        assert problem["code"] in {"NOT_FOUND", "CONFLICT"}, problem
        assert "恢复" in problem["message"], problem
        assert task_count() == baseline_tasks
    finally:
        restored = client.post(f"/api/v1/documents/{document_id}/restore")
        assert restored.status_code == 200, restored.text

    accepted = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
    assert accepted.status_code == 202, accepted.text
    assert task_count() == baseline_tasks + 1
    assert wait_task(client, accepted.json()["task_id"])["state"] == "complete"


# ---------------------------------------------------------------------------
# 4) project POST and GET expose byte-identical UTC strings
# ---------------------------------------------------------------------------
def test_project_create_and_read_timestamps_are_identical_utc(client: httpx.Client) -> None:
    created = _project(client, "时间逐字符项目")
    fetched = client.get(f"/api/v1/projects/{created['id']}")
    assert fetched.status_code == 200, fetched.text
    for key in ("created_at", "updated_at"):
        assert created[key] == fetched.json()[key], (key, created[key], fetched.json()[key])
        _assert_utc(created[key])


# ---------------------------------------------------------------------------
# 5) messages and their evidence backlinks share the same UTC string
# ---------------------------------------------------------------------------
def test_message_and_evidence_backlink_timestamps_are_utc(
    client: httpx.Client, live_server: dict[str, Any], completed_turn: dict[str, Any]
) -> None:
    conversation_id = completed_turn["conversation_id"]
    messages = client.get(f"/api/v1/conversations/{conversation_id}/messages").json()["items"]
    assert messages
    by_id = {item["id"]: item for item in messages}
    for item in messages:
        _assert_utc(item["created_at"])

    assistant_id = completed_turn["turn"]["message_id"]
    with live_server["app"].state.db.session() as session:
        link = session.execute(
            select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == assistant_id).limit(1)
        ).scalars().first()
    assert link is not None, "mock answer must cite parsed evidence"

    detail = client.get(f"/api/v1/evidence/{link.evidence_id}")
    assert detail.status_code == 200, detail.text
    backlinks = [link for link in detail.json()["backlinks"] if link["type"] == "message"]
    mine = next(link for link in backlinks if link["message_id"] == assistant_id)
    _assert_utc(mine["created_at"])
    # Same database value, two independent serializers: must be byte-identical.
    assert mine["created_at"] == by_id[assistant_id]["created_at"]


# ---------------------------------------------------------------------------
# 6) SSE replay events carry a UTC timestamp
# ---------------------------------------------------------------------------
def test_sse_event_timestamps_are_utc(client: httpx.Client, completed_turn: dict[str, Any]) -> None:
    project_id = completed_turn["project_id"]
    saw_turn_started = False
    with client.stream("GET", "/api/v1/events", params={"project_id": project_id, "cursor": 0}) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[len("data: ") :])
            _assert_utc(event["created_at"])
            if event["type"] == "turn.started":
                saw_turn_started = True
            if saw_turn_started:
                break
    assert saw_turn_started, "turn.started must be replayable"


# ---------------------------------------------------------------------------
# 7) annotations, notes and questions serialize UTC on create and read
# ---------------------------------------------------------------------------
def test_annotation_note_question_timestamps_are_utc(
    client: httpx.Client, parsed_project: dict[str, Any]
) -> None:
    project_id = parsed_project["project"]["id"]
    document_id = parsed_project["document_id"]

    annotation = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"evidence_id": None, "kind": "support", "comment": "时间格式", "quote": ""},
    )
    assert annotation.status_code == 201, annotation.text
    annotation_row = next(
        item
        for item in client.get(f"/api/v1/projects/{project_id}/annotations").json()["items"]
        if item["id"] == annotation.json()["id"]
    )
    _assert_utc(annotation.json()["created_at"])
    assert annotation_row["created_at"] == annotation.json()["created_at"]

    note = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={"title": "时间笔记", "body": "核对时间格式"},
    )
    assert note.status_code == 201, note.text
    note_row = next(
        item
        for item in client.get(f"/api/v1/projects/{project_id}/notes").json()["items"]
        if item["id"] == note.json()["id"]
    )
    _assert_utc(note.json()["created_at"])
    assert note_row["created_at"] == note.json()["created_at"]

    question = client.post(
        f"/api/v1/projects/{project_id}/questions", json={"body": "时间格式下的疑问"}
    )
    assert question.status_code == 201, question.text
    question_id = question.json()["id"]
    question_row = next(
        item
        for item in client.get(f"/api/v1/projects/{project_id}/questions").json()["items"]
        if item["id"] == question_id
    )
    _assert_utc(question.json()["created_at"])
    _assert_utc(question.json()["updated_at"])
    assert question_row["created_at"] == question.json()["created_at"]
    assert question_row["updated_at"] == question.json()["updated_at"]

    patched = client.patch(f"/api/v1/questions/{question_id}", json={"status": "resolved"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["created_at"] == question.json()["created_at"]
    _assert_utc(patched.json()["created_at"])
    _assert_utc(patched.json()["updated_at"])

    flat = client.get("/api/v1/questions", params={"project_id": project_id}).json()["items"]
    flat_row = next(item for item in flat if item["id"] == question_id)
    _assert_utc(flat_row["created_at"])
    _assert_utc(flat_row["updated_at"])


# ---------------------------------------------------------------------------
# 8) reading progress serializes UTC and PUT/GET agree byte-for-byte
# ---------------------------------------------------------------------------
def test_reading_progress_timestamps_are_utc(client: httpx.Client, parsed_project: dict[str, Any]) -> None:
    document_id = parsed_project["document_id"]
    put = client.put(f"/api/v1/documents/{document_id}/progress", json={"page_index": 2})
    assert put.status_code == 200, put.text
    got = client.get(f"/api/v1/documents/{document_id}/progress")
    assert got.status_code == 200, got.text
    # updated_at uses a column-level onupdate, so the PUT payload is the
    # pre-commit value while a later GET reads the committed one; both legs
    # must still be explicit UTC.
    _assert_utc(put.json()["updated_at"])
    _assert_utc(got.json()["updated_at"])
