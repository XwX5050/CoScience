"""RESTORE07: restore an exported v2 project archive into an empty workspace.

The archive builder mirrors the JSON contract produced by ``json_payload`` in
``export_format``: project shell, document metadata, evidence locators, the
user's questions/links, conversations with parent/fork relations, ordered
messages with sanitised content references, message evidence links, body
annotations and notes. Matrix/materials/reports are present but intentionally
not restorable without their AI artifacts; PDF bytes are never in the archive.
"""

from __future__ import annotations

import copy
import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import func, select, text

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.models import (
    Annotation,
    Block,
    Conversation,
    Document,
    Evidence,
    IdempotencyKey,
    Message,
    MessageEvidenceLink,
    Note,
    NoteLink,
    Page,
    ParseRun,
    Project,
    Question,
    QuestionLink,
    ReadingProgress,
    Setting,
)
from app.services import import_restore


@pytest.fixture()
def runtime(tmp_path: pathlib.Path):
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def _content() -> dict[str, Any]:
    return {
        "kind": "answer",
        "text": "两篇论文的反馈层级界定不同。",
        "blocks": [
            {"type": "text", "text": "两篇论文的反馈层级界定不同。"},
            {
                "type": "citation",
                "text": "反馈层级与学习效果相关。",
                "evidence_ids": ["EV-RESTORE-1"],
                "citation_state": "verified",
            },
        ],
        "cited_evidence_ids": ["EV-RESTORE-1"],
        "unverified_evidence_ids": [],
        "omissions": [{"text": "可能的遗漏。", "evidence_ids": ["EV-RESTORE-1"]}],
        "used_document_ids": ["doc_restore_1"],
        "used_paper_nos": ["P1"],
        "scope_document_ids": ["doc_restore_1"],
        "scope": {
            "used_document_ids": ["doc_restore_1"],
            "retrieved_not_used_document_ids": ["doc_restore_2"],
            "not_retrieved_document_ids": [],
        },
        "violations": [
            {
                "code": "EVIDENCE_STALE",
                "evidence_id": "EV-RESTORE-1",
                "document_id": "doc_restore_1",
            }
        ],
    }


def build_archive() -> dict[str, Any]:
    """A self-consistent v2 archive with two papers and a forked conversation."""
    return {
        "schema_version": 2,
        "provider_mode": "mock",
        "project": {
            "id": "prj_restore07",
            "name": "完整交接项目",
            "research_direction": "反馈与学习",
        },
        "documents": [
            {
                "id": "doc_restore_1",
                "paper_no": "P1",
                "title": "反馈层级研究",
                "authors": ["研究者甲"],
                "year": 2024,
                "doi": "10.1000/restore1",
                "summary": [{"slot": "conclusion", "text": "长期效果不足。", "evidence_ids": ["EV-RESTORE-1"]}],
                "evidence_ids": ["EV-RESTORE-1"],
            },
            {
                "id": "doc_restore_2",
                "paper_no": "P2",
                "title": "反馈时机研究",
                "authors": ["研究者乙"],
                "year": 2023,
                "doi": None,
                "summary": [],
                "evidence_ids": ["EV-RESTORE-2"],
            },
        ],
        "matrix": {
            "id": "mx_archive",
            "status": "complete",
            "dimensions": [],
            "cells": [],
            "difference_groups": [],
        },
        "materials": [
            {"artifact_id": "art_archive", "provider_mode": "mock", "document_count": 1, "content": {"cards": []}}
        ],
        "reports": [
            {
                "report_id": "rep_archive",
                "document_id": "doc_restore_1",
                "focus": "反馈层级",
                "provider_mode": "mock",
                "content": {"sections": []},
            }
        ],
        "notes": [
            {
                "note_id": "note_restore_1",
                "title": "交接笔记",
                "body": "比较两篇论文的反馈层级。",
                "links": [
                    {"type": "evidence", "id": "EV-RESTORE-1"},
                    {"type": "message", "id": "msg_restore_answer"},
                    {"type": "claim", "id": "clm_not_restored"},
                ],
            }
        ],
        "questions": [
            {
                "id": "qst_restore_1",
                "document_id": "doc_restore_1",
                "body": "反馈层级越高是否一定越有效？",
                "status": "partial",
                "answer_note": "现有证据只覆盖短期效果。",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-03T04:05:06Z",
            }
        ],
        "question_links": [
            {
                "id": "ql_restore_1",
                "question_id": "qst_restore_1",
                "target_type": "conversation",
                "target_id": "cnv_restore_parent",
                "created_at": "2026-01-02T03:04:05Z",
            },
            {
                "id": "ql_restore_2",
                "question_id": "qst_restore_1",
                "target_type": "message",
                "target_id": "msg_restore_answer",
                "created_at": "2026-01-02T03:04:06Z",
            },
            {
                "id": "ql_restore_3",
                "question_id": "qst_restore_1",
                "target_type": "evidence",
                "target_id": "EV-RESTORE-1",
                "created_at": "2026-01-02T03:04:07Z",
            },
        ],
        "conversations": [
            {
                "id": "cnv_restore_parent",
                "title": "反馈层级讨论",
                "parent_id": None,
                "fork_from_message_id": None,
                "created_at": "2026-01-02T03:00:00Z",
                "updated_at": "2026-01-02T03:10:00Z",
            },
            {
                "id": "cnv_restore_branch",
                "title": "反馈层级分支",
                "parent_id": "cnv_restore_parent",
                "fork_from_message_id": "msg_restore_user",
                "created_at": "2026-01-02T04:00:00Z",
                "updated_at": "2026-01-02T04:10:00Z",
            },
        ],
        "messages": [
            {
                "id": "msg_restore_user",
                "conversation_id": "cnv_restore_parent",
                "seq": 1,
                "role": "user",
                "status": "complete",
                "content": {
                    "blocks": [{"type": "text", "text": "请比较这两篇论文。"}],
                    "text": "请比较这两篇论文。",
                },
                "used_document_ids": ["doc_restore_1"],
                "omitted_evidence": [],
                "unresolved_evidence": [],
                "omitted_document_ids": [],
                "run_id": None,
                "created_at": "2026-01-02T03:00:01Z",
            },
            {
                "id": "msg_restore_answer",
                "conversation_id": "cnv_restore_parent",
                "seq": 2,
                "role": "assistant",
                "status": "complete",
                "content": _content(),
                "used_document_ids": ["doc_restore_1"],
                "omitted_evidence": [],
                "unresolved_evidence": [],
                "omitted_document_ids": [],
                "run_id": "run_restore07",
                "created_at": "2026-01-02T03:00:02Z",
            },
            {
                "id": "msg_restore_branch_user",
                "conversation_id": "cnv_restore_branch",
                "seq": 1,
                "role": "user",
                "status": "complete",
                "content": {
                    "blocks": [{"type": "text", "text": "请比较这两篇论文。"}],
                    "text": "请比较这两篇论文。",
                },
                "used_document_ids": ["doc_restore_1"],
                "omitted_evidence": [],
                "unresolved_evidence": [],
                "omitted_document_ids": [],
                "run_id": None,
                "created_at": "2026-01-02T03:00:01Z",
            },
            {
                "id": "msg_restore_branch_answer",
                "conversation_id": "cnv_restore_branch",
                "seq": 2,
                "role": "assistant",
                "status": "complete",
                "content": {
                    **_content(),
                    "text": "分支回答：长期效果证据不足。",
                },
                "used_document_ids": ["doc_restore_1"],
                "omitted_evidence": [],
                "unresolved_evidence": [],
                "omitted_document_ids": [],
                "run_id": "run_restore07_branch",
                "created_at": "2026-01-02T04:00:02Z",
            },
        ],
        "message_evidence_links": [
            {
                "id": "mel_restore_1",
                "message_id": "msg_restore_answer",
                "evidence_id": "EV-RESTORE-1",
                "support_level": "unverified",
                "citation_state": "verified",
            },
            {
                "id": "mel_restore_2",
                "message_id": "msg_restore_branch_answer",
                "evidence_id": "EV-RESTORE-1",
                "support_level": "verified",
                "citation_state": "verified",
            },
        ],
        "annotations": [
            {
                "id": "ann_restore_1",
                "document_id": "doc_restore_1",
                "paper_no": "P1",
                "title": "反馈层级研究",
                "evidence_id": "EV-RESTORE-1",
                "kind": "support",
                "comment": "这条证据支持反馈层级假设。",
                "quote": "反馈层级与学习效果相关。",
                "locator": {"page_index": 2},
                "page_number": 3,
                "created_at": "2026-01-02T05:00:00Z",
            }
        ],
        "evidence": [
            {
                "id": "EV-RESTORE-1",
                "document_id": "doc_restore_1",
                "page_index": 2,
                "page_number": 3,
                "quote": "反馈层级与学习效果相关。",
                "bbox": [0.1, 0.2, 0.3, 0.4],
            },
            {
                "id": "EV-RESTORE-2",
                "document_id": "doc_restore_2",
                "page_index": 0,
                "page_number": 1,
                "quote": "反馈时机影响效果。",
                "bbox": [0.2, 0.2, 0.4, 0.4],
            },
        ],
        "checks": {"ok": True, "issues": []},
        "settings": {"provider": "should-not-be-imported"},
        "secrets": {"api_key": "should-not-be-imported"},
    }


def _restore(db: Database, settings: Settings, archive: dict[str, Any]) -> dict[str, Any]:
    with db.session() as session:
        return import_restore.restore_archive(session, settings, archive)


def _assert_project_absent(db: Database, project_id: str = "prj_restore07") -> None:
    with db.session() as session:
        assert session.get(Project, project_id) is None


def test_restore_populates_empty_workspace_with_user_history(runtime) -> None:
    db, settings = runtime

    result = _restore(db, settings, build_archive())

    assert result["status"] == "restored"
    assert result["project_id"] == "prj_restore07"
    assert result["counts"] == {
        "documents": 2,
        "evidence": 2,
        "questions": 1,
        "question_links": 3,
        "conversations": 2,
        "messages": 4,
        "message_evidence_links": 2,
        "annotations": 1,
        "notes": 1,
    }
    assert result["assets"]["pdf_included"] is False
    assert result["assets"]["pdf_missing_document_ids"] == ["doc_restore_1", "doc_restore_2"]
    assert {item["section"] for item in result["unrestored"]} >= {"matrix", "materials", "reports"}
    skipped_links = next(item for item in result["warnings"] if item["code"] == "NOTE_LINKS_SKIPPED")
    assert skipped_links["count"] == 1

    with db.session() as session:
        project = session.get(Project, "prj_restore07")
        assert project is not None
        assert project.name == "完整交接项目"
        assert project.research_direction == "反馈与学习"
        documents = {row.id: row for row in session.execute(select(Document)).scalars()}
        assert set(documents) == {"doc_restore_1", "doc_restore_2"}
        assert documents["doc_restore_1"].paper_no == "P1"
        assert documents["doc_restore_1"].authors_json == ["研究者甲"]
        assert all(row.status == "imported" for row in documents.values())
        assert all(not pathlib.Path(row.stored_path).exists() for row in documents.values())
        assert not (settings.projects_dir / "prj_restore07").exists()
        progress = session.get(ReadingProgress, "doc_restore_1")
        assert progress is not None and progress.status == "unread"

        question = session.get(Question, "qst_restore_1")
        assert question is not None
        assert question.document_id == "doc_restore_1"
        assert question.body == "反馈层级越高是否一定越有效？"
        assert question.status == "partial"
        assert question.answer_note == "现有证据只覆盖短期效果。"
        links = {
            (link.target_type, link.target_id)
            for link in session.execute(select(QuestionLink).where(QuestionLink.question_id == question.id)).scalars()
        }
        assert links == {
            ("conversation", "cnv_restore_parent"),
            ("message", "msg_restore_answer"),
            ("evidence", "EV-RESTORE-1"),
        }

        parent = session.get(Conversation, "cnv_restore_parent")
        branch = session.get(Conversation, "cnv_restore_branch")
        assert parent is not None and parent.parent_id is None and parent.fork_from_message_id is None
        assert branch is not None
        assert branch.parent_id == "cnv_restore_parent"
        assert branch.fork_from_message_id == "msg_restore_user"
        assert branch.title == "反馈层级分支"

        parent_messages = list(
            session.execute(
                select(Message).where(Message.conversation_id == "cnv_restore_parent").order_by(Message.seq)
            ).scalars()
        )
        assert [(row.seq, row.role) for row in parent_messages] == [(1, "user"), (2, "assistant")]
        assert parent_messages[1].content_json["cited_evidence_ids"] == ["EV-RESTORE-1"]
        assert parent_messages[1].content_json["blocks"][1]["evidence_ids"] == ["EV-RESTORE-1"]
        assert parent_messages[1].content_json["scope"]["retrieved_not_used_document_ids"] == ["doc_restore_2"]
        assert parent_messages[1].used_document_ids_json == ["doc_restore_1"]
        assert parent_messages[1].run_id == "run_restore07"

        message_links = {
            (row.message_id, row.evidence_id, row.support_level)
            for row in session.execute(select(MessageEvidenceLink)).scalars()
        }
        assert message_links == {
            ("msg_restore_answer", "EV-RESTORE-1", "unverified"),
            ("msg_restore_branch_answer", "EV-RESTORE-1", "verified"),
        }

        evidence = session.get(Evidence, "EV-RESTORE-1")
        assert evidence is not None
        assert evidence.document_id == "doc_restore_1"
        assert evidence.page_index == 2
        assert evidence.quote_raw == "反馈层级与学习效果相关。"
        assert evidence.state == "active"
        assert evidence.confidence == "low_confidence"
        block = session.get(Block, evidence.block_id)
        page = session.get(Page, evidence.page_id)
        assert block is not None and page is not None
        assert block.text == "" and page.text == ""
        run = session.get(ParseRun, page.parse_run_id)
        assert run is not None and run.parser_name == "archive_restore"
        assert run.status == "partial"

        annotation = session.get(Annotation, "ann_restore_1")
        assert annotation is not None
        assert annotation.document_id == "doc_restore_1"
        assert annotation.evidence_id == "EV-RESTORE-1"
        assert annotation.comment == "这条证据支持反馈层级假设。"
        assert annotation.locator_json == {"page_index": 2}

        note = session.get(Note, "note_restore_1")
        assert note is not None and note.body == "比较两篇论文的反馈层级。"
        note_links = {
            (row.target_type, row.target_id)
            for row in session.execute(select(NoteLink).where(NoteLink.note_id == note.id)).scalars()
        }
        assert note_links == {("evidence", "EV-RESTORE-1"), ("message", "msg_restore_answer")}

        assert session.scalar(select(func.count()).select_from(Setting)) == 0


def test_restore_is_idempotent_for_the_same_archive(runtime) -> None:
    db, settings = runtime
    archive = build_archive()

    first = _restore(db, settings, archive)
    second = _restore(db, settings, archive)

    assert first["status"] == "restored"
    assert second["status"] == "duplicate"
    assert second["project_id"] == first["project_id"]
    assert second["counts"] == first["counts"]
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Project)) == 1
        assert session.scalar(select(func.count()).select_from(Document)) == 2
        assert session.scalar(select(func.count()).select_from(Message)) == 4
        assert session.scalar(select(func.count()).select_from(IdempotencyKey)) == 1


def test_restore_never_overwrites_an_existing_project_id(runtime) -> None:
    db, settings = runtime
    with db.session() as session:
        session.add(Project(id="prj_restore07", name="本地已有项目", research_direction="必须保留"))

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, build_archive())

    assert excinfo.value.code == "CONFLICT"
    with db.session() as session:
        project = session.get(Project, "prj_restore07")
        assert project is not None and project.name == "本地已有项目"
        assert session.scalar(select(func.count()).select_from(Document)) == 0
        assert session.scalar(select(func.count()).select_from(Question)) == 0
        assert session.scalar(select(func.count()).select_from(IdempotencyKey)) == 0


def _drop_cited_evidence(archive: dict[str, Any]) -> None:
    archive["message_evidence_links"][0]["evidence_id"] = "EV-NOT-IN-ARCHIVE"


def _cross_project_annotation(archive: dict[str, Any]) -> None:
    archive["annotations"][0]["document_id"] = "doc-not-in-archive"


def _broken_question_link(archive: dict[str, Any]) -> None:
    archive["question_links"][1]["target_id"] = "msg-not-in-archive"


def _broken_parent(archive: dict[str, Any]) -> None:
    archive["conversations"][1]["parent_id"] = "cnv-not-in-archive"


def _fork_from_other_conversation(archive: dict[str, Any]) -> None:
    archive["conversations"][1]["fork_from_message_id"] = "msg_restore_branch_answer"


@pytest.mark.parametrize(
    "mutate",
    [
        _drop_cited_evidence,
        _cross_project_annotation,
        _broken_question_link,
        _broken_parent,
        _fork_from_other_conversation,
    ],
)
def test_missing_or_cross_project_references_abort_the_whole_restore(
    runtime, mutate: Callable[[dict[str, Any]], None]
) -> None:
    db, settings = runtime
    archive = build_archive()
    mutate(archive)

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_wrong_schema_version() -> None:
    archive = build_archive()
    archive["schema_version"] = 1

    with pytest.raises(CoScienceError) as excinfo:
        import_restore.validate_archive(archive)

    assert excinfo.value.code == "VALIDATION_FAILED"


def test_parse_archive_rejects_malformed_json() -> None:
    with pytest.raises(CoScienceError) as excinfo:
        import_restore.parse_archive(b"{not-json")
    assert excinfo.value.code == "VALIDATION_FAILED"


def test_parse_archive_rejects_oversized_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(import_restore, "MAX_ARCHIVE_BYTES", 10)
    with pytest.raises(CoScienceError) as excinfo:
        import_restore.parse_archive(b'{"padding": "0123456789"}')
    assert excinfo.value.code == "PAYLOAD_TOO_LARGE"


def test_restore_rejects_duplicate_message_sequence(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["seq"] = 1

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_parent_cycle(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["conversations"][0]["parent_id"] = "cnv_restore_branch"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_does_not_execute_or_interpret_archived_text(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    payload = "<script>globalThis.__restore_executed = true</script>"
    archive["messages"][0]["content"]["text"] = payload

    _restore(db, settings, archive)

    with db.session() as session:
        message = session.get(Message, "msg_restore_user")
        assert message is not None
        assert message.content_json["text"] == payload


def test_restore_rejects_oversized_identifiers(runtime) -> None:
    db, settings = runtime
    archive = copy.deepcopy(build_archive())
    archive["messages"][0]["id"] = "msg_" + "x" * 100

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_unresolved_evidence_metadata(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["unresolved_evidence"] = [
        {"evidence_id": "EV-MISSING", "missing": True, "state": "missing", "reason": "missing"}
    ]

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_duplicate_paper_numbers(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["documents"][1]["paper_no"] = "P1"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_unknown_content_document_reference(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["content"]["scope"]["used_document_ids"] = ["doc-not-in-archive"]

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_annotation_evidence_from_another_document(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["evidence"][0]["document_id"] = "doc_restore_2"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_missing_evidence_locator(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["evidence"][0]["missing"] = True

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_note_link_to_missing_evidence(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["notes"][0]["links"][0]["id"] = "EV-NOT-IN-ARCHIVE"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_too_deep_message_content(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    nested: dict[str, Any] = {"leaf": "x"}
    for _ in range(40):
        nested = {"next": nested}
    archive["messages"][1]["content"]["nested"] = nested

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_parse_archive_rejects_nonstandard_json_constants() -> None:
    with pytest.raises(CoScienceError) as excinfo:
        import_restore.parse_archive(b'{"value": NaN}')
    assert excinfo.value.code == "VALIDATION_FAILED"


def test_parse_archive_rejects_top_level_array() -> None:
    with pytest.raises(CoScienceError) as excinfo:
        import_restore.parse_archive(b"[]")
    assert excinfo.value.code == "VALIDATION_FAILED"


def test_restore_late_table_conflict_creates_nothing(runtime) -> None:
    db, settings = runtime
    with db.session() as session:
        session.add(Project(id="prj_conflict_host", name="宿主项目"))
        session.flush()
        session.add(
            Document(
                id="doc_restore_1",
                project_id="prj_conflict_host",
                paper_no="P1",
                title="占用 ID 的本地论文",
                file_sha256="e" * 64,
                file_size=0,
                stored_path="/tmp/host.pdf",
            )
        )
    archive = build_archive()
    archive["project"]["id"] = "prj_restore07_free"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "CONFLICT"
    with db.session() as session:
        assert session.get(Project, "prj_restore07_free") is None
        assert session.get(Project, "prj_conflict_host").name == "宿主项目"


def test_restore_idempotency_ignores_json_key_order(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    reordered = {key: archive[key] for key in reversed(list(archive))}

    first = _restore(db, settings, archive)
    second = _restore(db, settings, reordered)

    assert first["status"] == "restored"
    assert second["status"] == "duplicate"
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Project)) == 1


def test_restore_never_imports_archive_settings_or_secrets(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["settings"] = {"llm_api_key": "secret-value", "provider": "live"}
    archive["secrets"] = {"api_key": "secret-value"}

    _restore(db, settings, archive)

    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Setting)) == 0
        assert (
            session.scalar(select(func.count()).select_from(Setting).where(Setting.value_json.contains("secret-value")))
            == 0
        )


def test_restore_rejects_too_deep_ignored_section(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    nested: dict[str, Any] = {"leaf": "x"}
    for _ in range(40):
        nested = {"next": nested}
    archive["matrix"]["unused"] = nested

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_requires_an_integer_schema_version(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["schema_version"] = 2.0

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_rejects_an_unfinished_streaming_message(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["status"] = "streaming"

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_keeps_question_text_when_its_paper_is_not_in_the_archive(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["questions"][0]["document_id"] = "doc-archived-not-in-archive"

    result = _restore(db, settings, archive)

    assert result["status"] == "restored"
    warning = next(item for item in result["warnings"] if item["code"] == "QUESTION_DOCUMENT_LINKS_DROPPED")
    assert warning["count"] == 1
    with db.session() as session:
        question = session.get(Question, "qst_restore_1")
        assert question is not None
        assert question.document_id is None
        assert question.body == "反馈层级越高是否一定越有效？"


def test_restore_rolls_back_when_an_insert_fails_mid_transaction(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    db, settings = runtime

    def boom(project_id: str):
        raise RuntimeError("injected insert failure")

    monkeypatch.setattr(import_restore, "build_default_template", boom)
    with pytest.raises(RuntimeError):
        _restore(db, settings, build_archive())

    _assert_project_absent(db)
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Document)) == 0
        assert session.scalar(select(func.count()).select_from(IdempotencyKey)) == 0


@pytest.mark.parametrize("bad_id", ["..", ".", "doc/../../escape", "doc\\escape", "doc:stream"])
def test_restore_rejects_unsafe_identifiers(runtime, bad_id: str) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["project"]["id"] = bad_id

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db, bad_id)


def test_restore_an_empty_project_shell(runtime) -> None:
    db, settings = runtime
    archive = {
        "schema_version": 2,
        "provider_mode": "mock",
        "project": {"id": "prj_restore07_empty", "name": "空项目", "research_direction": ""},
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

    result = _restore(db, settings, archive)

    assert result["status"] == "restored"
    assert result["counts"] == dict.fromkeys(
        [
            "documents",
            "evidence",
            "questions",
            "question_links",
            "conversations",
            "messages",
            "message_evidence_links",
            "annotations",
            "notes",
        ],
        0,
    )
    assert result["assets"]["pdf_missing_document_ids"] == []
    assert all(item["code"] != "PDF_NOT_INCLUDED" for item in result["warnings"])
    with db.session() as session:
        project = session.get(Project, "prj_restore07_empty")
        assert project is not None and project.name == "空项目"


def test_restored_evidence_enters_the_local_search_index(runtime) -> None:
    db, settings = runtime
    _restore(db, settings, build_archive())

    with db.session() as session:
        found = (
            session.execute(
                text(
                    "SELECT evidence_id FROM evidence_fts WHERE project_id = :project_id AND evidence_fts MATCH :query"
                ),
                {"project_id": "prj_restore07", "query": "反馈层级"},
            )
            .scalars()
            .all()
        )

    assert "EV-RESTORE-1" in found


def test_restore_rejects_a_truncated_v2_section(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    del archive["notes"]

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_accepts_interrupted_terminal_messages(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["status"] = "interrupted"

    result = _restore(db, settings, archive)

    assert result["status"] == "restored"
    with db.session() as session:
        message = session.get(Message, "msg_restore_answer")
        assert message is not None
        assert message.status == "interrupted"


@pytest.mark.parametrize("nonfinite", [float("inf"), float("-inf"), float("nan")])
def test_restore_rejects_non_finite_numbers_in_message_content(runtime, nonfinite: float) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["content"]["overflow"] = nonfinite

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_validate_archive_rejects_non_finite_numbers_in_ignored_sections() -> None:
    archive = build_archive()
    archive["checks"]["overflow"] = float("inf")

    with pytest.raises(CoScienceError) as excinfo:
        import_restore.validate_archive(archive)

    assert excinfo.value.code == "VALIDATION_FAILED"


def test_parse_archive_rejects_numeric_overflow_that_becomes_inf() -> None:
    archive = build_archive()
    archive["messages"][1]["content"]["overflow"] = "__OVERFLOW__"
    raw = json.dumps(archive, ensure_ascii=False).replace('"__OVERFLOW__"', "1e400").encode("utf-8")

    with pytest.raises(CoScienceError) as excinfo:
        import_restore.parse_archive(raw)

    assert excinfo.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    "timestamp",
    ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"],
)
def test_restore_rejects_iso_timestamp_utc_overflow(runtime, timestamp: str) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["questions"][0]["created_at"] = timestamp

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    _assert_project_absent(db)


def test_restore_reports_bounded_message_reference_omissions(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["omitted_evidence"] = [
        {"evidence_id": "EV-ARCHIVED-1", "document_id": "doc-archived-1", "reason": "documents_archived"}
    ]
    archive["messages"][2]["omitted_evidence"] = [
        {"evidence_id": "EV-ARCHIVED-2", "document_id": "doc-archived-2", "reason": "documents_archived"}
    ]
    archive["messages"][1]["omitted_document_ids"] = ["doc-archived-1"]
    archive["messages"][2]["omitted_document_ids"] = ["doc-archived-2"]

    result = _restore(db, settings, archive)

    warning = next(item for item in result["warnings"] if item["code"] == "MESSAGE_REFERENCES_OMITTED")
    assert warning["messages"] == 2
    assert warning["evidence_ids"] == ["EV-ARCHIVED-1", "EV-ARCHIVED-2"]
    assert warning["document_ids"] == ["doc-archived-1", "doc-archived-2"]
    assert warning["count"] == 2


def test_integrity_race_for_the_same_archive_returns_duplicate(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both sessions pass the preflight; the second insert races the first."""
    db, settings = runtime
    archive = build_archive()
    with db.session() as session:
        first = import_restore.restore_archive(session, settings, archive)
    assert first["status"] == "restored"

    original_receipt = import_restore._receipt_result
    calls = {"count": 0}

    def miss_receipt_once(session, key):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return original_receipt(session, key)

    monkeypatch.setattr(import_restore, "_receipt_result", miss_receipt_once)
    monkeypatch.setattr(import_restore, "_existing_conflicts", lambda *_: [])
    with db.session() as session:
        second = import_restore.restore_archive(session, settings, archive)

    assert calls["count"] == 2
    assert second["status"] == "duplicate"
    assert second["project_id"] == first["project_id"]
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(Project)) == 1
        assert session.scalar(select(func.count()).select_from(Message)) == 4


def test_integrity_race_for_a_different_archive_returns_conflict(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    """A different archive that loses the same ID race must be a 409, not 500."""
    db, settings = runtime
    first_archive = build_archive()
    with db.session() as session:
        import_restore.restore_archive(session, settings, first_archive)

    other_archive = copy.deepcopy(first_archive)
    other_archive["project"]["name"] = "另一个归档"
    conflict_calls = {"count": 0}

    def conflicts_after_preflight(session, validated):
        conflict_calls["count"] += 1
        return []

    monkeypatch.setattr(import_restore, "_existing_conflicts", conflicts_after_preflight)

    with pytest.raises(CoScienceError) as excinfo:
        with db.session() as session:
            import_restore.restore_archive(session, settings, other_archive)

    assert excinfo.value.code == "CONFLICT"
    assert conflict_calls["count"] >= 2
    with db.session() as session:
        project = session.get(Project, "prj_restore07")
        assert project is not None and project.name == "完整交接项目"
        assert session.scalar(select(func.count()).select_from(Message)) == 4


def test_message_reference_omission_ids_are_bounded(runtime) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["messages"][1]["omitted_document_ids"] = [f"doc-omitted-{index}" for index in range(25)]

    result = _restore(db, settings, archive)

    warning = next(item for item in result["warnings"] if item["code"] == "MESSAGE_REFERENCES_OMITTED")
    assert warning["document_count"] == 25
    assert len(warning["document_ids"]) == 20


# Data-driven malformed values are deliberately broad: unhashable enums and
# numeric conversions must fail at the validation boundary, not escape as 500.
_MALFORMED_ENUM_VALUES = (
    ("list", []),
    ("object", {}),
    ("invalid-string", "not-an-allowed-value"),
    ("huge-int", 10**400),
    ("infinity", float("inf")),
    ("nan", float("nan")),
)


def _set_question_status(archive, value):
    archive["questions"][0]["status"] = value


def _set_message_role(archive, value):
    archive["messages"][0]["role"] = value


def _set_question_link_target_type(archive, value):
    archive["question_links"][0]["target_type"] = value


def _set_annotation_kind(archive, value):
    archive["annotations"][0]["kind"] = value


def _set_note_link_type(archive, value):
    archive["notes"][0]["links"][2]["type"] = value


_ENUM_MUTATORS = (
    ("question.status", "questions[0].status", _set_question_status),
    ("message.role", "messages[0].role", _set_message_role),
    ("question_link.target_type", "question_links[0].target_type", _set_question_link_target_type),
    ("annotation.kind", "annotations[0].kind", _set_annotation_kind),
    ("note.link.type", "notes[0].links[2].type", _set_note_link_type),
)

_ENUM_CASES = [
    pytest.param(mutator, value, field, id=f"{name}-{value_name}")
    for name, field, mutator in _ENUM_MUTATORS
    for value_name, value in _MALFORMED_ENUM_VALUES
]

_BBOX_COMPONENT_VALUES = (
    ("list", []),
    ("object", {}),
    ("string", "0.1"),
    ("bool", True),
    ("huge-int", 10**400),
    ("too-large-finite", 1e300),
    ("infinity", float("inf")),
    ("nan", float("nan")),
)

_BBOX_COMPONENT_CASES = [
    pytest.param(mutator, value, id=f"bbox-component-{name}")
    for name, value in _BBOX_COMPONENT_VALUES
    for mutator in (lambda archive, item: archive["evidence"][0].__setitem__("bbox", [item]),)
]

_BBOX_CONTAINER_CASES = [
    pytest.param(value, id=f"bbox-container-{name}")
    for name, value in (("object", {}), ("string", "[]"), ("list-of-list", [[]]), ("list-of-object", [{}]))
]


def _set_document_year(archive, value):
    archive["documents"][0]["year"] = value


def _set_message_seq(archive, value):
    archive["messages"][0]["seq"] = value


def _set_evidence_page_index(archive, value):
    archive["evidence"][0]["page_index"] = value


_NUMERIC_MUTATORS = (
    ("document.year", "documents[0].year", _set_document_year),
    ("message.seq", "messages[0].seq", _set_message_seq),
    ("evidence.page_index", "evidence[0].page_index", _set_evidence_page_index),
)

_NUMERIC_CASES = [
    pytest.param(mutator, value, field, id=f"{name}-{value_name}")
    for name, field, mutator in _NUMERIC_MUTATORS
    for value_name, value in (
        ("list", []),
        ("object", {}),
        ("string", "2024"),
        ("bool", True),
        ("huge-int", 10**400),
        ("infinity", float("inf")),
        ("nan", float("nan")),
    )
]


@pytest.mark.parametrize("mutator,value,field", _ENUM_CASES)
def test_malformed_enum_values_are_field_level_validation_errors(runtime, mutator, value, field) -> None:
    db, settings = runtime
    archive = build_archive()
    mutator(archive, value)

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert str(excinfo.value.detail.get("field", "")).endswith(field)
    _assert_project_absent(db)


@pytest.mark.parametrize("mutator,value", _BBOX_COMPONENT_CASES)
def test_malformed_bbox_components_are_validation_errors(runtime, mutator, value) -> None:
    db, settings = runtime
    archive = build_archive()
    mutator(archive, value)

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert str(excinfo.value.detail.get("field", "")).endswith("bbox[0]")
    _assert_project_absent(db)


@pytest.mark.parametrize("value", _BBOX_CONTAINER_CASES)
def test_malformed_bbox_containers_are_validation_errors(runtime, value) -> None:
    db, settings = runtime
    archive = build_archive()
    archive["evidence"][0]["bbox"] = value

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert "bbox" in str(excinfo.value.detail.get("field", ""))
    _assert_project_absent(db)


@pytest.mark.parametrize("mutator,value,field", _NUMERIC_CASES)
def test_malformed_numeric_fields_are_field_level_validation_errors(runtime, mutator, value, field) -> None:
    db, settings = runtime
    archive = build_archive()
    mutator(archive, value)

    with pytest.raises(CoScienceError) as excinfo:
        _restore(db, settings, archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert str(excinfo.value.detail.get("field", "")).endswith(field)
    _assert_project_absent(db)


def test_public_validation_boundary_normalizes_residual_data_driven_type_errors() -> None:
    archive = build_archive()
    archive["checks"]["not-json"] = {1, 2}

    with pytest.raises(CoScienceError) as excinfo:
        import_restore.validate_archive(archive)

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert excinfo.value.detail.get("field")
