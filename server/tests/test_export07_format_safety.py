"""EXPORT07 formatter safety for the newly exported record types.

The new rows must reuse the existing defences: CSV cells cannot start a
spreadsheet formula and Markdown user/model text cannot inject headings, HTML
or table structure.
"""

from __future__ import annotations

import csv
import io
import types

from app.services.export_format import csv_payload, markdown_payload


def _data() -> dict:
    return {
        "project": types.SimpleNamespace(id="prj_safe", name="安全导出", research_direction="方向"),
        "documents": [],
        "cards": {},
        "claims": [],
        "links": [],
        "evidence": {},
        "all_evidence": {},
        "matrix": None,
        "cells": [],
        "cell_links": {},
        "difference_groups": [],
        "difference_sides": [],
        "materials": [],
        "reports": [],
        "notes": [],
        "note_links": [],
        "questions": [
            types.SimpleNamespace(
                id="qst_safe",
                document_id=None,
                body="=1+1",
                status="open",
                answer_note="# 答注标题",
                created_at=None,
                updated_at=None,
            )
        ],
        "question_links": [
            types.SimpleNamespace(
                id="ql_safe",
                question_id="qst_safe",
                target_type="evidence",
                target_id="ev_missing",
                created_at=None,
            )
        ],
        "conversations": [
            types.SimpleNamespace(
                id="cnv_safe",
                title="=HYPERLINK(\"http://example.invalid\")",
                parent_id=None,
                fork_from_message_id=None,
                created_at=None,
                updated_at=None,
            )
        ],
        "messages": [
            types.SimpleNamespace(
                id="msg_safe",
                conversation_id="cnv_safe",
                seq=1,
                role="user",
                status="complete",
                content_json={"text": "|管道|\n# 伪造标题\n<script>alert(1)</script>"},
                used_document_ids_json=[],
                run_id=None,
                created_at=None,
            )
        ],
        "message_evidence_links": [
            types.SimpleNamespace(
                id="mel_safe",
                message_id="msg_safe",
                evidence_id="ev_missing",
                support_level="unverified",
                citation_state="pending",
            )
        ],
        "annotations": [
            types.SimpleNamespace(
                id="ann_safe",
                document_id="doc_missing",
                evidence_id=None,
                kind="support",
                comment="=cmd|' /C calc'!A0",
                quote="# 原文标题",
                locator_json={"page_index": 0},
                created_at=None,
            )
        ],
    }


def test_new_csv_rows_keep_formula_injection_defence() -> None:
    rows = list(csv.DictReader(io.StringIO(csv_payload(_data()))))
    by_type = {row["record_type"]: row for row in rows}
    assert by_type["question"]["text"] == "'=1+1"
    assert by_type["question"]["note"] == "# 答注标题"
    assert by_type["conversation"]["text"].startswith("'=HYPERLINK")
    assert by_type["message"]["text"].startswith("|管道|")
    assert by_type["message_evidence_link"]["target_id"] == "ev_missing"
    assert by_type["annotation"]["text"] == "'=cmd|' /C calc'!A0"


def test_new_markdown_sections_escape_user_and_model_text() -> None:
    text = markdown_payload(_data())
    for heading in ("我的疑问", "项目对话", "正文批注"):
        assert f"## {heading}" in text
    assert "\\# 答注标题" in text
    assert "\\# 伪造标题" in text
    assert "&lt;script&gt;" in text
    project_section = text.split("## 项目对话", 1)[1].split("## 正文批注", 1)[0]
    assert "\\|管道|" in project_section
    assert "\n# 伪造标题" not in text
    assert "\n# 答注标题" not in text
