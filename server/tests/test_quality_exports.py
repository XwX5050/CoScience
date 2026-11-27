"""Export data and format integrity.

These tests pin the last correctness findings of the export surface:

- soft-deleted documents must never make a matrix silently lose cells or
  difference groups without a corresponding omission;
- materials use ``relevance_level`` when present, CSV has one row per usable
  content item with all of that item's evidence ids, and Markdown renders the
  summary/challenges instead of dropping them;
- ``provider_mode`` flows from the export scope (and artifact metadata) into the
  JSON payload/report/manifest instead of a hard-coded ``mock``;
- Markdown escapes user/model text so table pipes, newlines, headings, HTML and
  links cannot inject structure;
- an unreadable materials artifact is reported as an IO error, never as a
  missing file.
"""

from __future__ import annotations

import csv
import io
import json
import pathlib
import types
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.errors import CoScienceError
from app.ids import new_id
from app.models import Artifact, DifferenceSide, Matrix, MatrixCell
from app.services.export_collect import collect_export_data
from app.services.export_format import csv_payload, markdown_payload
from app.services.exports import create_export
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str) -> dict[str, Any]:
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


def _parsed_project(
    client: httpx.Client, corpus: list[pathlib.Path], count: int = 1
) -> tuple[dict[str, Any], list[str]]:
    project = _project(client, f"导出质量项目{new_id('t')[-6:]}")
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        finished = wait_task(client, task["task_id"])
        assert finished["state"] == "complete", finished
    return project, document_ids


def _analysed_project(
    client: httpx.Client, corpus: list[pathlib.Path], count: int = 2
) -> tuple[dict[str, Any], list[str]]:
    project = _project(client, f"导出质量项目{new_id('t')[-6:]}")
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project, document_ids


def _report(client: httpx.Client, document_id: str, focus: str) -> dict[str, Any]:
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": focus})
    assert response.status_code == 200, response.text
    return response.json()


def _export(client: httpx.Client, project_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    response = client.post("/api/v1/exports", json={"project_id": project_id, "kind": "json"})
    assert response.status_code == 201, response.text
    body = response.json()
    download = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert download.status_code == 200, download.text
    return body, json.loads(download.content)


def _evidence_row(
    evidence_id: str,
    quote: str,
    *,
    document_id: str = "doc_q1",
    page_index: int = 1,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=evidence_id,
        project_id="prj_q1",
        document_id=document_id,
        page_index=page_index,
        quote_raw=quote,
        bbox_json=[0.1, 0.2, 0.3, 0.4],
        state="active",
    )


def _minimal_export_data(
    *,
    project_name: str = "导出质量项目",
    research_direction: str = "反馈",
    document_title: str = "质量论文",
    summary_text: str = "摘要文本。",
    dimension_label: str = "维度",
    cell_text: str = "单元格文本。",
    material_cards: list[dict[str, Any]] | None = None,
    material_summary: dict[str, Any] | None = None,
    material_challenges: list[dict[str, Any]] | None = None,
    report_paragraph: str | list[str] = "报告正文。",
    note_title: str = "笔记标题",
    note_body: str = "笔记正文。",
    evidence_quote: str = "引用文本。",
) -> dict[str, Any]:
    document = types.SimpleNamespace(
        id="doc_q1",
        paper_no="P1",
        title=document_title,
        authors_json=["作者"],
        year=2024,
        doi=None,
    )
    evidence = {
        "ev_q1": _evidence_row("ev_q1", evidence_quote),
        "ev_q2": _evidence_row("ev_q2", "第二条引用。", page_index=2),
        "ev_q3": _evidence_row("ev_q3", "第三条引用。", page_index=3),
    }
    cards = material_cards if material_cards is not None else [
        {
            "document_id": "doc_q1",
            "relevance": "旧相关度",
            "relevance_level": "high",
            "purpose": "用途",
            "boundary": "边界",
            "usable_content": [
                {"text": "可用内容一", "evidence_ids": ["ev_q1", "ev_q2"]},
                {"text": "可用内容二", "evidence_ids": ["ev_q3"]},
            ],
        }
    ]
    materials = []
    if material_cards is None or material_cards:
        materials.append(
            {
                "artifact": types.SimpleNamespace(
                    id="art_materials_q1",
                    metadata_json={"provider_mode": "replay", "documents": 1},
                ),
                "content": {
                    "cards": cards,
                    "summary": material_summary
                    if material_summary is not None
                    else {"text": "汇总文本。", "evidence_ids": ["ev_q1"]},
                    "challenges": material_challenges
                    if material_challenges is not None
                    else [{"text": "挑战文本。", "evidence_ids": ["ev_q2"]}],
                },
            }
        )
    report_paragraphs = (
        report_paragraph if isinstance(report_paragraph, list) else [report_paragraph]
    )
    report = types.SimpleNamespace(id="rpt_q1", document_id="doc_q1", focus="焦点")
    reports = [
        {
            "report": report,
            "artifact": types.SimpleNamespace(id="art_report_q1", metadata_json={"provider_mode": "live"}),
            "content": {
                "document_id": "doc_q1",
                "sections": [
                    {
                        "key": "section_q1",
                        "title": "报告章节",
                        "paragraphs": [
                            {"text": text, "evidence_ids": ["ev_q1"]} for text in report_paragraphs
                        ],
                    }
                ],
                "key_quotes": [],
            },
        }
    ]
    note = types.SimpleNamespace(id="note_q1", title=note_title, body=note_body)
    return {
        "project": types.SimpleNamespace(id="prj_q1", name=project_name, research_direction=research_direction),
        "documents": [document],
        "cards": {
            "doc_q1": types.SimpleNamespace(
                fields_json={
                    "summary_sentences": [
                        {"slot": "s1", "text": summary_text, "evidence_ids": ["ev_q1"]}
                    ]
                }
            )
        },
        "claims": [],
        "links": [],
        "evidence": evidence,
        "all_evidence": dict(evidence),
        "matrix": types.SimpleNamespace(id="mtx_q1", status="complete"),
        "cells": [
            types.SimpleNamespace(
                id="cell_q1",
                matrix_id="mtx_q1",
                claim_id=None,
                document_id="doc_q1",
                dimension_key="dim_q1",
                text=cell_text,
                stance="reported",
                evidence_count=1,
            )
        ],
        "cell_links": {},
        "difference_groups": [],
        "difference_sides": [],
        "materials": materials,
        "reports": reports,
        "notes": [note],
        "note_links": [types.SimpleNamespace(note_id="note_q1", target_type="evidence", target_id="ev_q1")],
        "dimensions": [{"key": "dim_q1", "label": dimension_label}],
        "omissions": [],
    }


def test_soft_delete_reports_each_trimmed_matrix_cell_and_group(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, documents = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    archived_document = documents[1]

    db = live_server["app"].state.db
    with db.session() as session:
        matrix = (
            session.execute(select(Matrix).where(Matrix.project_id == project_id, Matrix.is_current.is_(True)))
            .scalars()
            .first()
        )
        assert matrix is not None
        matrix_id = matrix.id
        archived_cells = {
            (cell.document_id, cell.dimension_key)
            for cell in session.execute(
                select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)
            ).scalars()
            if cell.document_id == archived_document
        }
        sides = list(session.execute(select(DifferenceSide)).scalars())
        archived_group_ids = {
            side.group_id for side in sides if side.document_id == archived_document
        }

    assert archived_cells
    assert archived_group_ids

    deleted = client.delete(f"/api/v1/documents/{archived_document}")
    assert deleted.status_code == 200, deleted.text

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True, checks["issues"]
    matrix_payload = payload["matrix"]
    assert matrix_payload is not None
    assert {cell["document_id"] for cell in matrix_payload["cells"]} == {documents[0]}
    assert all(
        side["document_id"] != archived_document
        for group in matrix_payload["difference_groups"]
        for side in group["sides"]
    )

    omissions = checks["omissions"]
    assert checks["warnings"] == omissions
    omitted_cells = {
        (entry.get("document_id"), entry.get("dimension_key"))
        for entry in omissions
        if entry.get("product") == "matrix"
        and entry.get("reason") == "documents_archived"
        and entry.get("item") == "cell"
    }
    assert archived_cells <= omitted_cells
    omitted_groups = {
        entry.get("group_id")
        for entry in omissions
        if entry.get("product") == "matrix"
        and entry.get("reason") == "documents_archived"
        and entry.get("item") == "difference_group"
    }
    assert archived_group_ids <= omitted_groups
    assert matrix_id


def test_soft_delete_omits_matrix_entirely_when_no_cell_remains(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]

    db = live_server["app"].state.db
    with db.session() as session:
        matrix = Matrix(
            id=new_id("mtx"),
            project_id=project_id,
            template_id=None,
            status="complete",
            is_current=True,
        )
        session.add(matrix)
        session.flush()
        session.add(
            MatrixCell(
                id=new_id("cell"),
                matrix_id=matrix.id,
                project_id=project_id,
                document_id=document_id,
                dimension_key="research_question",
                text="将要随文献删除的单元格。",
                stance="not_reported",
                evidence_count=0,
            )
        )
        matrix_id = matrix.id

    deleted = client.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True, checks["issues"]
    assert payload["matrix"] is None
    assert any(
        entry.get("product") == "matrix"
        and entry.get("reason") == "documents_archived"
        and entry.get("item") == "matrix"
        and entry.get("matrix_id") == matrix_id
        for entry in checks["omissions"]
    )


def test_csv_materials_emit_one_row_per_usable_content_with_all_evidence_ids() -> None:
    data = _minimal_export_data(
        material_cards=[
            {
                "document_id": "doc_q1",
                "relevance": "旧相关度",
                "relevance_level": "high",
                "purpose": "用途",
                "boundary": "边界",
                "usable_content": [
                    {"text": "可用内容一", "evidence_ids": ["ev_q1", "ev_q2"]},
                    {"text": "可用内容二", "evidence_ids": ["ev_q3"]},
                ],
            },
            {
                "document_id": "doc_q1",
                "relevance": "仅旧字段",
                "purpose": "用途",
                "boundary": "边界",
                "usable_content": [{"text": "回退内容", "evidence_ids": ["ev_q1"]}],
            },
            {
                "document_id": "doc_q1",
                "relevance_level": "low",
                "purpose": "空卡片",
                "boundary": "无内容",
                "usable_content": [],
            },
        ]
    )

    rows = list(csv.DictReader(io.StringIO(csv_payload(data))))
    material_rows = [row for row in rows if row["record_type"] == "material"]
    item_rows = [row for row in material_rows if row["slot_or_key"] == "usable_content"]
    assert [row["text"] for row in item_rows] == ["可用内容一", "可用内容二", "回退内容"]
    assert [row["evidence_ids"] for row in item_rows] == ["ev_q1;ev_q2", "ev_q3", "ev_q1"]
    assert [row["note"] for row in item_rows] == ["high", "high", "仅旧字段"]
    card_rows = [row for row in material_rows if row["slot_or_key"] == "relevance"]
    assert len(card_rows) == 1
    assert card_rows[0]["text"] == "low"


def test_markdown_materials_show_relevance_level_summary_and_challenges() -> None:
    data = _minimal_export_data(
        material_summary={"text": "跨论文汇总。", "evidence_ids": ["ev_q1"]},
        material_challenges=[{"text": "值得进一步验证的挑战。", "evidence_ids": ["ev_q2"]}],
    )

    markdown = markdown_payload(data)
    assert "相关度：high" in markdown
    assert "相关度：旧相关度" not in markdown
    assert "可用内容一" in markdown
    assert "跨论文汇总。" in markdown
    assert "值得进一步验证的挑战。" in markdown
    assert "ev_q2" in markdown


def test_markdown_table_cells_escape_pipes_and_newlines() -> None:
    data = _minimal_export_data(
        dimension_label="维度|A",
        cell_text="cell | value\nsecond # line",
    )

    markdown = markdown_payload(data)
    lines = markdown.splitlines()
    assert "| 维度 | P1 |" in lines
    assert "| 维度\\|A | cell \\| value second \\# line |" in lines
    assert sum(1 for line in lines if line.startswith("|")) == 3


def test_markdown_blocks_heading_html_and_link_injection() -> None:
    data = _minimal_export_data(
        project_name="# 项目 <script>alert(1)</script>",
        research_direction="方向\n## 注入",
        document_title="论文 | [click](https://evil.example)\n# 假标题",
        summary_text="摘要 <img src=x>\n### 摘要注入",
        note_title="# 笔记注入",
        note_body="<script>alert(2)</script>",
        report_paragraph="段落 [x](y)\n## 报告注入",
        evidence_quote="引用 | <b>bold</b>\n# 引用注入",
    )

    markdown = markdown_payload(data)
    lines = markdown.splitlines()
    assert "<script>" not in markdown
    assert "<img" not in markdown
    assert "<b>" not in markdown
    assert "[click](https://evil.example)" not in markdown
    assert "[x](y)" not in markdown
    assert "&lt;script&gt;" in markdown
    assert "\\[click\\]" in markdown
    assert not any(line.strip() == "## 注入" for line in lines)
    assert not any(line.startswith("# 假标题") for line in lines)
    assert not any(line.startswith("### 摘要注入") for line in lines)
    assert not any(line.startswith("## 报告注入") for line in lines)


def test_markdown_blocks_setext_heading_and_leading_table_row_injection() -> None:
    data = _minimal_export_data(
        report_paragraph="===",
        note_body="| a | b |",
    )

    markdown = markdown_payload(data)
    lines = markdown.splitlines()
    assert not any(line.strip() == "===" for line in lines)
    assert not any(line.startswith("| a | b |") for line in lines)

    table_data = _minimal_export_data(report_paragraph=["a | b", ":--- | ---"])
    table_markdown = markdown_payload(table_data)
    table_lines = table_markdown.splitlines()
    assert not any(line.startswith(":--- | ---") for line in table_lines)


def test_provider_mode_flows_from_scope_to_json_and_manifest(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _analysed_project(client, corpus, 1)
    project_id = project["id"]
    report = _report(client, document_id, "provider 模式")
    assert report["artifact_id"]

    db = live_server["app"].state.db
    with db.session() as session:
        result = create_export(
            live_server["settings"],
            session,
            project_id,
            "json",
            {"provider_mode": "live"},
        )

    payload = json.loads(pathlib.Path(result["content_path"]).read_text(encoding="utf-8"))
    manifest = json.loads(pathlib.Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert payload["provider_mode"] == "live"
    assert manifest["provider_mode"] == "live"
    assert payload["reports"]
    assert payload["reports"][0]["provider_mode"] == "mock"


def test_materials_artifact_io_error_is_reported_as_io_not_missing(
    client: httpx.Client, live_server, monkeypatch, tmp_path: pathlib.Path
) -> None:
    project = _project(client, f"材料IO项目{new_id('t')[-6:]}")
    project_id = project["id"]
    io_path = tmp_path / "materials_io_error.json"
    io_path.write_text('{"cards": []}', encoding="utf-8")
    missing_path = tmp_path / "materials_missing.json"
    io_artifact_id = new_id("art")
    missing_artifact_id = new_id("art")

    db = live_server["app"].state.db
    with db.session() as session:
        session.add(
            Artifact(
                id=missing_artifact_id,
                project_id=project_id,
                kind="materials",
                key="missing",
                path=str(missing_path),
                content_hash="0" * 64,
                is_current=True,
                metadata_json={"provider_mode": "mock", "documents": 1},
            )
        )

    with db.session() as session:
        data = collect_export_data(session, project_id)
    missing_omissions = [entry for entry in data["omissions"] if entry.get("artifact_id") == missing_artifact_id]
    assert missing_omissions
    assert missing_omissions[0].get("reason") == "artifact_unavailable"

    with db.session() as session:
        session.add(
            Artifact(
                id=io_artifact_id,
                project_id=project_id,
                kind="materials",
                key="io",
                path=str(io_path),
                content_hash="0" * 64,
                is_current=True,
                metadata_json={"provider_mode": "mock", "documents": 1},
            )
        )

    real_read_text = pathlib.Path.read_text

    def flaky_read_text(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if str(self) == str(io_path):
            raise PermissionError("permission denied for test")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", flaky_read_text)

    with pytest.raises(CoScienceError) as raised:
        with db.session() as session:
            collect_export_data(session, project_id)
    assert raised.value.code == "INTERNAL_ERROR"
    assert raised.value.detail["artifact_id"] == io_artifact_id
    assert raised.value.detail["error"] == "PermissionError"
