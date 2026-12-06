"""RESTORE07 contract test: a real EXPORT07 JSON archive restores in a fresh DB.

This is the compatibility boundary between the merged exporter and the new
restore path. It deliberately uses the exporter's own fixture so field names,
nested message references and branch relations are not re-invented by the test.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.models import Annotation, Conversation, Document, Evidence, Message, Project, Question
from app.services.import_restore import restore_archive
from tests.test_export07_complete_data import _download, _project_with_complete_data


@pytest.fixture()
def fresh_runtime(tmp_path: pathlib.Path):
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def test_exported_archive_restores_into_an_empty_workspace(
    client: httpx.Client,
    live_server: dict[str, Any],
    corpus: list[pathlib.Path],
    fresh_runtime,
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    body, content = _download(client, fixture["project_id"], "json")
    assert body["checks"]["ok"] is True, body["checks"]["issues"]
    payload = json.loads(content)
    assert payload["schema_version"] == 2

    db, settings = fresh_runtime
    with db.session() as session:
        result = restore_archive(session, settings, payload)

    assert result["status"] == "restored"
    assert result["project_id"] == fixture["project_id"]
    assert result["counts"] == {
        "documents": 1,
        "evidence": 1,
        "questions": 1,
        "question_links": 3,
        "conversations": 2,
        "messages": 4,
        "message_evidence_links": 2,
        "annotations": 1,
        "notes": 1,
    }
    assert result["assets"]["pdf_missing_document_ids"] == [fixture["document_id"]]

    with db.session() as session:
        project = session.get(Project, fixture["project_id"])
        assert project is not None
        assert project.name == fixture["project"]["name"]
        assert project.research_direction == fixture["project"]["research_direction"]
        document = session.get(Document, fixture["document_id"])
        assert document is not None
        assert document.paper_no == "P1"
        assert document.title == "反馈层级研究"
        assert document.authors_json == ["研究者"]
        assert document.year == 2024
        assert document.status == "imported"
        assert document.stored_path
        assert not pathlib.Path(document.stored_path).exists()

        question = session.get(Question, fixture["question_id"])
        assert question is not None
        assert question.status == "partial"
        assert question.answer_note.startswith("现有证据只覆盖短期效果")

        parent = session.get(Conversation, fixture["conversation_id"])
        branch = session.get(Conversation, fixture["branch_id"])
        assert parent is not None and branch is not None
        assert branch.parent_id == fixture["conversation_id"]
        assert branch.fork_from_message_id == fixture["user_message_id"]

        answer = session.get(Message, fixture["answer_message_id"])
        assert answer is not None
        assert answer.content_json["cited_evidence_ids"] == [fixture["evidence_id"]]
        assert answer.content_json["blocks"][1]["evidence_ids"] == [fixture["evidence_id"]]
        assert answer.content_json["violations"][0]["evidence_id"] == fixture["evidence_id"]
        assert answer.used_document_ids_json == [fixture["document_id"]]

        evidence = session.get(Evidence, fixture["evidence_id"])
        assert evidence is not None
        assert evidence.quote_raw == fixture["evidence"]["quote"]
        assert evidence.page_index == fixture["evidence"]["page_index"]

        annotation = session.get(Annotation, fixture["annotation"]["id"])
        assert annotation is not None
        assert annotation.evidence_id == fixture["evidence_id"]
        assert annotation.comment == "这条证据支持反馈层级假设。"
        assert annotation.locator_json == {"page_index": fixture["evidence"]["page_index"]}


def test_export_with_an_archived_paper_restores_user_history_and_drops_the_dead_link(
    client: httpx.Client,
    live_server: dict[str, Any],
    corpus: list[pathlib.Path],
    fresh_runtime,
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    deleted = client.delete(f"/api/v1/documents/{fixture['document_id']}")
    assert deleted.status_code == 200, deleted.text
    body, content = _download(client, fixture["project_id"], "json")
    assert body["checks"]["ok"] is True, body["checks"]["issues"]
    payload = json.loads(content)
    assert payload["documents"] == []
    assert payload["annotations"] == []
    assert payload["evidence"] == []

    db, settings = fresh_runtime
    with db.session() as session:
        result = restore_archive(session, settings, payload)

    assert result["status"] == "restored"
    assert result["counts"]["documents"] == 0
    assert result["counts"]["evidence"] == 0
    assert result["counts"]["annotations"] == 0
    assert result["counts"]["questions"] == 1
    assert result["counts"]["conversations"] == 2
    assert result["counts"]["messages"] == 4
    warning = next(item for item in result["warnings"] if item["code"] == "QUESTION_DOCUMENT_LINKS_DROPPED")
    assert warning["count"] == 1

    with db.session() as session:
        question = session.get(Question, fixture["question_id"])
        assert question is not None
        assert question.document_id is None
        assert question.body == "反馈层级越高是否一定越有效？"
        branch = session.get(Conversation, fixture["branch_id"])
        assert branch is not None and branch.parent_id == fixture["conversation_id"]
        answer = session.get(Message, fixture["answer_message_id"])
        assert answer is not None
        assert answer.content_json["cited_evidence_ids"] == []
        assert all(
            fixture["evidence_id"] not in (block.get("evidence_ids") or [])
            for block in answer.content_json.get("blocks") or []
        )
        assert answer.used_document_ids_json == []
