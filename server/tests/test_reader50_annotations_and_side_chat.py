"""READER50 backend contract tests: personal annotations, side-chat isolation, and export/restore."""

from __future__ import annotations

import csv
import io
import json
import pathlib
import sqlite3
from typing import Any

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import select

from alembic import command
from app.config import Settings
from app.db import Database
from app.models import Annotation, Conversation, Document, Evidence, Project
from app.services.import_restore import restore_archive
from tests.conftest import wait_task


def _setup_project_with_two_docs(client: httpx.Client, corpus: list[pathlib.Path]) -> dict[str, Any]:
    project = client.post(
        "/api/v1/projects",
        json={"name": "READER50 后端测试", "research_direction": "反馈与学习"},
    ).json()
    project_id = project["id"]
    with corpus[0].open("rb") as f1, corpus[1].open("rb") as f2:
        imported = client.post(
            f"/api/v1/projects/{project_id}/imports",
            files=[
                ("files", (corpus[0].name, f1, "application/pdf")),
                ("files", (corpus[1].name, f2, "application/pdf")),
            ],
        )
    assert imported.status_code == 200, imported.text
    doc_ids = [item["document_id"] for item in imported.json()["files"]]
    task = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": doc_ids}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    ev_doc0 = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": doc_ids[0], "limit": 5},
    ).json()["results"]
    ev_doc1 = client.get(
        "/api/v1/evidence",
        params={"project_id": project_id, "document_id": doc_ids[1], "limit": 5},
    ).json()["results"]
    return {
        "project_id": project_id,
        "doc0": doc_ids[0],
        "doc1": doc_ids[1],
        "ev0": ev_doc0[0],
        "ev1": ev_doc1[0],
    }


def test_annotations_decoupled_a1_to_a15(
    client: httpx.Client,
    live_server: dict[str, Any],
    corpus: list[pathlib.Path],
) -> None:
    ctx = _setup_project_with_two_docs(client, corpus)
    other_project = client.post("/api/v1/projects", json={"name": "另一项目", "research_direction": "其他"}).json()
    doc0 = ctx["doc0"]
    ev0 = ctx["ev0"]
    ev1 = ctx["ev1"]

    # A1: mismatched quote with explicit evidence_id saves verbatim and keeps backlink
    a1 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={
            "evidence_id": ev0["evidence_id"],
            "kind": "support",
            "comment": "个人批注与证据引文不同",
            "quote": "  用户手选 OCR\n断行—引文  ",
            "locator": {"page_index": ev0["page_index"], "rects": [[0.1, 0.2, 0.5, 0.25]]},
        },
    )
    assert a1.status_code == 201, a1.text
    a1_data = a1.json()
    assert a1_data["quote"] == "用户手选 OCR\n断行—引文"
    assert a1_data["evidence_id"] == ev0["evidence_id"]

    # A2: no evidence hit, no evidence_id, multi-rect same page
    a2 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={
            "kind": "question",
            "comment": "跨块自由批注",
            "quote": "不存在于证据库中的用户选区",
            "locator": {"page_index": 0, "rects": [[0.1, 0.1, 0.4, 0.14], [0.1, 0.15, 0.3, 0.19]]},
        },
    )
    assert a2.status_code == 201, a2.text
    assert a2.json()["evidence_id"] is None
    assert len(a2.json()["locator"]["rects"]) == 2

    # A3: empty comment with non-empty quote -> 201
    a3 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"kind": "definition", "comment": "", "quote": "只高亮不写备注", "locator": {"page_index": 0}},
    )
    assert a3.status_code == 201, a3.text
    assert a3.json()["comment"] == ""

    # A4: page-only annotation with empty quote -> 201
    a4 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"kind": "support", "comment": "扫描页纯备注", "quote": "", "locator": {"page_index": 0}},
    )
    assert a4.status_code == 201, a4.text
    assert a4.json()["quote"] == ""
    assert a4.json()["locator"]["page_index"] == 0

    # A6 / A11: omitting evidence_id never auto-attaches even on exact match or multi-hit
    a11 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"kind": "support", "comment": "精确引文不传 evidence_id", "quote": ev0["quote"]},
    )
    assert a11.status_code == 201, a11.text
    assert a11.json()["evidence_id"] is None

    # A7: nonexistent evidence_id saves annotation and drops backlink
    a7 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"evidence_id": "ev_does_not_exist", "kind": "refute", "comment": "失效链接仍保存", "quote": "用户文本"},
    )
    assert a7.status_code == 201, a7.text
    assert a7.json()["evidence_id"] is None
    assert a7.json()["comment"] == "失效链接仍保存"

    # A8: cross-project and cross-document evidence_id with empty content -> 422 ownership error before VALIDATION_FAILED
    cross_proj_doc = client.post(
        f"/api/v1/projects/{other_project['id']}/imports",
        files=[("files", (corpus[0].name, corpus[0].read_bytes(), "application/pdf"))],
    ).json()["files"][0]["document_id"]

    db: Database = live_server["app"].state.db
    with db.session() as session:
        before_ann = len(session.execute(select(Annotation)).scalars().all())
        before_ev = len(session.execute(select(Evidence)).scalars().all())
        before_docs = len(session.execute(select(Document)).scalars().all())
        before_proj = len(session.execute(select(Project)).scalars().all())

    cross_doc = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"evidence_id": ev1["evidence_id"], "comment": "", "quote": ""},
    )
    assert cross_doc.status_code == 422
    assert cross_doc.json()["code"] == "EVIDENCE_OUT_OF_SCOPE"

    # Also test cross-project ownership precedes empty content
    cross_proj = client.post(
        f"/api/v1/documents/{cross_proj_doc}/annotations",
        json={"evidence_id": ev0["evidence_id"], "comment": "", "quote": ""},
    )
    assert cross_proj.status_code == 422
    assert cross_proj.json()["code"] == "EVIDENCE_CROSS_PROJECT"

    # Empty content without ownership error -> 422 VALIDATION_FAILED
    empty_ann = client.post(f"/api/v1/documents/{doc0}/annotations", json={"kind": "support", "comment": "  ", "quote": " "})
    assert empty_ann.status_code == 422
    assert empty_ann.json()["code"] == "VALIDATION_FAILED"

    with db.session() as session:
        assert len(session.execute(select(Annotation)).scalars().all()) == before_ann
        assert len(session.execute(select(Evidence)).scalars().all()) == before_ev
        assert len(session.execute(select(Document)).scalars().all()) == before_docs
        assert len(session.execute(select(Project)).scalars().all()) == before_proj

    # A12: page_index present and differs from evidence.page_index -> drops backlink
    wrong_page = ev0["page_index"] + 1
    a12 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"evidence_id": ev0["evidence_id"], "comment": "另一页批注", "locator": {"page_index": wrong_page}},
    )
    assert a12.status_code == 201, a12.text
    assert a12.json()["evidence_id"] is None
    assert a12.json()["locator"]["page_index"] == wrong_page

    # A13: omitted locator -> 201 document-level annotation without page_index=0
    a13 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"kind": "support", "comment": "文档级无 locator 批注"},
    )
    assert a13.status_code == 201, a13.text
    assert a13.json()["locator"] == {}

    # A14: omitted page_index + empty quote + explicit same-doc evidence_id -> retains backlink & document-level
    a14 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"evidence_id": ev0["evidence_id"], "kind": "support", "comment": "文档级空引文关联证据", "quote": ""},
    )
    assert a14.status_code == 201, a14.text
    assert a14.json()["evidence_id"] == ev0["evidence_id"]
    assert a14.json()["quote"] == ""
    assert "page_index" not in a14.json()["locator"]

    # A15: explicit page_index + empty quote + same-page evidence_id
    a15 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={
            "evidence_id": ev0["evidence_id"],
            "kind": "support",
            "comment": "页级空引文关联证据",
            "quote": "",
            "locator": {"page_index": ev0["page_index"]},
        },
    )
    assert a15.status_code == 201, a15.text
    assert a15.json()["evidence_id"] == ev0["evidence_id"]
    assert a15.json()["quote"] == ""
    assert a15.json()["locator"]["page_index"] == ev0["page_index"]

    # A5: reparse preserves all annotations verbatim
    reprocess = client.post(f"/api/v1/documents/{doc0}/reprocess", json={"stage": "parse"})
    assert reprocess.status_code == 202
    assert wait_task(client, reprocess.json()["task_id"])["state"] == "complete"
    listed_after = {
        item["id"]: item
        for item in client.get(f"/api/v1/projects/{ctx['project_id']}/annotations", params={"document_id": doc0}).json()["items"]
    }
    for created in (a1_data, a2.json(), a3.json(), a4.json(), a11.json(), a12.json(), a13.json(), a14.json(), a15.json()):
        assert created["id"] in listed_after
        assert listed_after[created["id"]]["quote"] == created["quote"]
        assert listed_after[created["id"]]["comment"] == created["comment"]
        assert listed_after[created["id"]]["locator"] == created["locator"]


def _download_export(client: httpx.Client, project_id: str, kind: str) -> bytes:
    resp = client.post("/api/v1/exports", json={"project_id": project_id, "kind": kind})
    assert resp.status_code == 201, resp.text
    export_id = resp.json()["export_id"]
    dl = client.get(f"/api/v1/exports/{export_id}/download")
    assert dl.status_code == 200, dl.text
    return dl.content


def _fresh_db(tmp_path: pathlib.Path) -> tuple[Database, Settings]:
    settings = Settings(mode="mock", data_dir=tmp_path / "restore_data", log_dir=tmp_path / "restore_logs")
    db = Database(settings)
    db.migrate()
    return db, settings


def test_a14_a15_export_import_quote_fidelity(
    client: httpx.Client,
    corpus: list[pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    ctx = _setup_project_with_two_docs(client, corpus)
    doc0 = ctx["doc0"]
    ev0 = ctx["ev0"]

    a14 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={"evidence_id": ev0["evidence_id"], "kind": "support", "comment": "A14 文档级空引文", "quote": ""},
    ).json()
    a15 = client.post(
        f"/api/v1/documents/{doc0}/annotations",
        json={
            "evidence_id": ev0["evidence_id"],
            "kind": "support",
            "comment": "A15 页级空引文",
            "quote": "",
            "locator": {"page_index": ev0["page_index"]},
        },
    ).json()

    archive_bytes = _download_export(client, ctx["project_id"], "json")
    archive = json.loads(archive_bytes)
    exported_anns = {item["id"]: item for item in archive["annotations"]}
    assert exported_anns[a14["id"]]["quote"] == ""
    assert exported_anns[a14["id"]]["evidence_id"] == ev0["evidence_id"]
    assert exported_anns[a14["id"]]["locator"] == {}
    assert exported_anns[a15["id"]]["quote"] == ""
    assert exported_anns[a15["id"]]["evidence_id"] == ev0["evidence_id"]
    assert exported_anns[a15["id"]]["locator"] == {"page_index": ev0["page_index"]}

    csv_bytes = _download_export(client, ctx["project_id"], "csv")
    csv_rows = {
        row["record_id"]: row
        for row in csv.DictReader(io.StringIO(csv_bytes.decode("utf-8")))
        if row["record_type"] == "annotation"
    }
    assert csv_rows[a14["id"]]["quote"] == ""
    assert csv_rows[a15["id"]]["quote"] == ""

    md_text = _download_export(client, ctx["project_id"], "markdown").decode("utf-8")
    ann_md = md_text.split("## 正文批注", 1)[1].split("## 精读报告", 1)[0]
    assert "A14 文档级空引文" in ann_md
    assert "A15 页级空引文" in ann_md
    assert f"原文：{ev0['quote']}" not in ann_md

    # Restore into fresh workspace via restore_archive
    fresh_db, fresh_settings = _fresh_db(tmp_path)
    try:
        with fresh_db.session() as session:
            result = restore_archive(session, fresh_settings, archive)
            assert result["status"] == "restored"
        with fresh_db.session() as session:
            restored_anns = {
                row.id: row
                for row in session.execute(
                    select(Annotation).where(
                        Annotation.project_id == ctx["project_id"],
                        Annotation.document_id == doc0,
                    )
                ).scalars()
            }
            assert restored_anns[a14["id"]].quote == ""
            assert restored_anns[a14["id"]].evidence_id == ev0["evidence_id"]
            assert restored_anns[a14["id"]].locator_json == {}
            assert restored_anns[a15["id"]].quote == ""
            assert restored_anns[a15["id"]].evidence_id == ev0["evidence_id"]
            assert restored_anns[a15["id"]].locator_json == {"page_index": ev0["page_index"]}
    finally:
        fresh_db.dispose()


def test_side_chat_isolation_branch_409_and_export_restore(
    client: httpx.Client,
    corpus: list[pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    ctx = _setup_project_with_two_docs(client, corpus)
    doc0 = ctx["doc0"]
    doc1 = ctx["doc1"]

    # Main conversation exists
    main_conv = client.post("/api/v1/conversations", json={"project_id": ctx["project_id"], "title": "主对话"}).json()

    # Resolving side-conversation is idempotent, creates no turns, and stays off main list
    sc0_first = client.post(f"/api/v1/documents/{doc0}/side-conversation")
    assert sc0_first.status_code == 200, sc0_first.text
    assert sc0_first.json()["created"] is True
    assert sc0_first.json()["document_id"] == doc0
    assert sc0_first.json()["project_id"] == ctx["project_id"]

    sc0_second = client.post(f"/api/v1/documents/{doc0}/side-conversation")
    assert sc0_second.status_code == 200
    assert sc0_second.json()["created"] is False
    assert sc0_second.json()["id"] == sc0_first.json()["id"]

    sc1 = client.post(f"/api/v1/documents/{doc1}/side-conversation")
    assert sc1.status_code == 200
    assert sc1.json()["id"] != sc0_first.json()["id"]

    # Zero messages created on open
    assert client.get(f"/api/v1/conversations/{sc0_first.json()['id']}/messages").json()["items"] == []

    # Main list excludes side chats; global conversation lookup ignores side chats
    listed = client.get("/api/v1/conversations").json()["items"]
    listed_ids = {item["id"] for item in listed}
    assert main_conv["id"] in listed_ids
    assert sc0_first.json()["id"] not in listed_ids
    assert sc1.json()["id"] not in listed_ids

    # Send a turn in doc0 side chat; verify D12 branch returns 409 CONFLICT
    conv_id = sc0_first.json()["id"]
    turn_resp = client.post(
        f"/api/v1/conversations/{conv_id}/turns",
        json={"question": "请总结这篇论文的方法。", "project_id": ctx["project_id"]},
    )
    assert turn_resp.status_code == 202, turn_resp.text
    import time

    deadline = time.time() + 30.0
    while time.time() < deadline:
        running = client.get(f"/api/v1/conversations/{conv_id}/turns", params={"status": "running"}).json()["items"]
        if not running:
            break
        time.sleep(0.1)
    side_messages = client.get(f"/api/v1/conversations/{conv_id}/messages").json()["items"]
    assert len(side_messages) >= 2

    branch_resp = client.post(
        "/api/v1/conversations",
        json={"parent_id": conv_id, "fork_from_message_id": side_messages[-1]["id"]},
    )
    assert branch_resp.status_code == 409, branch_resp.text
    assert branch_resp.json()["code"] == "CONFLICT"

    # Soft-delete doc1: side-conversation endpoint returns 404; export excludes doc1 side chat
    assert client.delete(f"/api/v1/documents/{doc1}").status_code == 200
    assert client.post(f"/api/v1/documents/{doc1}/side-conversation").status_code == 404

    archive_bytes = _download_export(client, ctx["project_id"], "json")
    archive = json.loads(archive_bytes)
    exported_conv_ids = {item["id"]: item for item in archive["conversations"]}
    assert sc0_first.json()["id"] in exported_conv_ids
    assert exported_conv_ids[sc0_first.json()["id"]]["document_id"] == doc0
    assert sc1.json()["id"] not in exported_conv_ids

    # Import into fresh workspace preserves doc0 side chat and its messages
    fresh_db, fresh_settings = _fresh_db(tmp_path)
    try:
        with fresh_db.session() as session:
            result = restore_archive(session, fresh_settings, archive)
            assert result["status"] == "restored"
        from app.models import Message
        from app.services.chat import get_or_create_side_conversation

        with fresh_db.session() as session:
            conv, created = get_or_create_side_conversation(session, doc0)
            assert created is False
            assert conv.id == sc0_first.json()["id"]
            assert conv.document_id == doc0
            restored_msgs = session.execute(
                select(Message).where(Message.conversation_id == conv.id)
            ).scalars().all()
            assert len(restored_msgs) == len(side_messages)

        # Unknown document_id in conversations must fail archive validation
        bad_unknown = json.loads(archive_bytes)
        bad_unknown["conversations"].append(
            {
                "id": "cnv_unknown_doc_side",
                "document_id": "doc_missing_999",
                "title": "坏侧聊",
                "parent_id": None,
                "fork_from_message_id": None,
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )
        from app.errors import CoScienceError
        from app.services.import_restore import validate_archive

        with pytest.raises(CoScienceError) as exc_unknown:
            validate_archive(bad_unknown)
        assert exc_unknown.value.code == "VALIDATION_FAILED"

        # Duplicate document_id across two side-chat conversations must fail validation
        bad_dup = json.loads(archive_bytes)
        bad_dup["conversations"].append(
            {
                "id": "cnv_dup_doc_side",
                "document_id": doc0,
                "title": "重复侧聊",
                "parent_id": None,
                "fork_from_message_id": None,
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )
        with pytest.raises(CoScienceError) as exc_dup:
            validate_archive(bad_dup)
        assert exc_dup.value.code == "VALIDATION_FAILED"
    finally:
        fresh_db.dispose()


def test_migration_0009_preserves_main_conversations(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    server_root = pathlib.Path(__file__).resolve().parents[1]
    cfg = Config(str(server_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(server_root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "0008_add_block_type")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO conversations(id, project_id, title, scope_json, created_at, updated_at) "
            "VALUES ('cnv_legacy_1', NULL, '历史主对话', '{}', '2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z')"
        )
        conn.commit()

    command.upgrade(cfg, "head")
    settings = Settings(data_dir=tmp_path, log_dir=tmp_path / "logs")
    # Point directly at db_path
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert "document_id" in cols
        row = conn.execute("SELECT id, document_id FROM conversations WHERE id='cnv_legacy_1'").fetchone()
        assert row == ("cnv_legacy_1", None)
    assert settings.database_url.startswith("sqlite:///")
    # Ensure Conversation model works against upgraded schema
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with Session(engine) as session:
        conv = session.get(Conversation, "cnv_legacy_1")
        assert conv is not None and conv.document_id is None
    engine.dispose()
