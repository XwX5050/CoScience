"""Export read-side selection: active documents, current artifacts, valid evidence.

Regression tests for the exports refactor:
- merged/soft-deleted documents contribute neither content nor blocking issues;
- a regenerated report for the same focus replaces the historical ready row;
- superseded evidence and artifacts built on it never enter the export;
- explicit allow_unverified still returns checks.ok=false with the issue list;
- downloaded files must live under the project's exports directory.
"""

from __future__ import annotations

import csv
import hashlib
import inspect
import io
import json
import pathlib
import types
from typing import Any

import httpx
from sqlalchemy import select

from app.models import DifferenceGroup, DifferenceSide, Document, Evidence, Export
from app.services.retrieval import candidates_for_document
from tests.conftest import import_corpus, wait_task


def _analysed_project(client: httpx.Client, corpus: list[pathlib.Path], count: int) -> tuple[dict[str, Any], list[str]]:
    project = client.post(
        "/api/v1/projects",
        json={
            "name": f"导出重构项目{count}",
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    ).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project, document_ids


def _export(client: httpx.Client, project_id: str, kind: str = "json", scope: dict[str, Any] | None = None) -> tuple[dict[str, Any], bytes]:
    payload: dict[str, Any] = {"project_id": project_id, "kind": kind}
    if scope is not None:
        payload["scope"] = scope
    response = client.post("/api/v1/exports", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    download = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert download.status_code == 200, download.text
    assert hashlib.sha256(download.content).hexdigest() == body["checksum"]
    return body, download.content


def _report(client: httpx.Client, document_id: str, focus: str) -> dict[str, Any]:
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": focus})
    assert response.status_code == 200, response.text
    return response.json()


def _material_documents(payload: dict[str, Any]) -> set[str]:
    return {
        card["document_id"]
        for entry in payload["materials"]
        for card in entry["content"].get("cards", [])
    }


def _evidence_ids_for(session, document_id: str) -> set[str]:
    return set(session.execute(select(Evidence.id).where(Evidence.document_id == document_id)).scalars())


def test_public_export_entry_points_keep_signatures() -> None:
    from app.services import exports

    assert list(inspect.signature(exports.create_export).parameters) == ["db_settings", "session", "project_id", "kind", "scope"]
    assert list(inspect.signature(exports.evidence_check).parameters) == ["session", "project_id"]
    assert list(inspect.signature(exports.export_path).parameters) == ["session", "settings", "export_id"]
    assert exports._safe_cell("=1+1") == "'=1+1"


def test_merge_exports_only_active_documents_and_current_outputs(client: httpx.Client, live_server, corpus) -> None:
    project, documents = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    assert client.post(f"/api/v1/projects/{project_id}/materials", json={}).status_code == 200
    kept_report = _report(client, documents[0], "合并保留")
    archived_report = _report(client, documents[1], "合并归档")

    db = live_server["app"].state.db
    with db.session() as session:
        archived_evidence = _evidence_ids_for(session, documents[1])
        assert archived_evidence

    merged = client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": documents[0], "merged_ids": [documents[1]]},
    )
    assert merged.status_code == 200, merged.text

    body, content = _export(client, project_id)
    payload = json.loads(content)
    assert body["checks"]["ok"] is True
    assert payload["checks"]["ok"] is True
    assert [document["id"] for document in payload["documents"]] == [documents[0]]
    assert payload["matrix"] is None

    exported_evidence = {entry["id"] for entry in payload["evidence"]}
    assert exported_evidence.isdisjoint(archived_evidence)
    assert all(entry["document_id"] == documents[0] for entry in payload["evidence"])
    for entry in payload["materials"]:
        summary_ids = set((entry["content"].get("summary") or {}).get("evidence_ids") or [])
        assert summary_ids.isdisjoint(archived_evidence)

    assert {report["report_id"] for report in payload["reports"]} == {kept_report["report_id"]}
    assert all(report["document_id"] == documents[0] for report in payload["reports"])
    assert _material_documents(payload) == {documents[0]}
    assert archived_report["report_id"] not in {report["report_id"] for report in payload["reports"]}


def test_soft_deleted_document_is_excluded_without_blocking_export(client: httpx.Client, live_server, corpus) -> None:
    project, documents = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    assert client.post(f"/api/v1/projects/{project_id}/materials", json={}).status_code == 200
    kept_report = _report(client, documents[0], "删除保留")
    deleted_report = _report(client, documents[1], "删除归档")

    db = live_server["app"].state.db
    with db.session() as session:
        deleted_evidence = _evidence_ids_for(session, documents[1])
        assert deleted_evidence

    deleted = client.delete(f"/api/v1/documents/{documents[1]}")
    assert deleted.status_code == 200, deleted.text

    body, content = _export(client, project_id)
    payload = json.loads(content)
    assert body["checks"]["ok"] is True
    assert [document["id"] for document in payload["documents"]] == [documents[0]]
    exported_evidence = {entry["id"] for entry in payload["evidence"]}
    assert exported_evidence.isdisjoint(deleted_evidence)
    assert all(entry["document_id"] == documents[0] for entry in payload["evidence"])
    assert {report["report_id"] for report in payload["reports"]} == {kept_report["report_id"]}
    assert deleted_report["report_id"] not in {report["report_id"] for report in payload["reports"]}
    assert _material_documents(payload) == {documents[0]}
    assert all(cell["document_id"] == documents[0] for cell in payload["matrix"]["cells"])
    assert payload["matrix"]["difference_groups"] == []


def test_regenerated_focus_exports_only_current_report(client: httpx.Client, live_server, corpus) -> None:
    project, documents = _analysed_project(client, corpus, 1)
    document_id = documents[0]
    first = _report(client, document_id, "方法与局限")

    db = live_server["app"].state.db
    with db.session() as session:
        evidence = candidates_for_document(session, project["id"], document_id, limit=1)[0]
        evidence.quote_raw += " 报告生成后的证据版本变化。"

    second = _report(client, document_id, "方法与局限")
    assert second["report_id"] != first["report_id"]

    _, content = _export(client, project["id"])
    payload = json.loads(content)
    assert [report["report_id"] for report in payload["reports"]] == [second["report_id"]]
    assert all(report["focus"] == "方法与局限" for report in payload["reports"])


def test_reparse_superseded_history_is_not_exported(client: httpx.Client, live_server, corpus) -> None:
    project, documents = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    assert client.post(f"/api/v1/projects/{project_id}/materials", json={}).status_code == 200
    stale_report = _report(client, documents[0], "重解析归档")

    db = live_server["app"].state.db
    with db.session() as session:
        stored_path = pathlib.Path(session.get(Document, documents[0]).stored_path)
    stored_path.write_bytes(pathlib.Path(corpus[2]).read_bytes())
    reprocess = client.post(f"/api/v1/documents/{documents[0]}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, reprocess["task_id"])["state"] == "complete"

    with db.session() as session:
        superseded = set(
            session.execute(
                select(Evidence.id).where(Evidence.document_id == documents[0], Evidence.state == "superseded")
            ).scalars()
        )
        assert superseded

    body, content = _export(client, project_id)
    payload = json.loads(content)
    assert body["checks"]["ok"] is True
    assert payload["checks"]["ok"] is True
    exported_evidence = {entry["id"] for entry in payload["evidence"]}
    assert exported_evidence.isdisjoint(superseded)
    assert stale_report["report_id"] not in {report["report_id"] for report in payload["reports"]}
    assert _material_documents(payload) == {documents[1]}
    assert payload["matrix"] is None

    _, markdown = _export(client, project_id, "markdown")
    markdown_text = markdown.decode("utf-8")
    for evidence_id in superseded:
        assert evidence_id not in markdown_text

    _, csv_content = _export(client, project_id, "csv")
    rows = list(csv.DictReader(io.StringIO(csv_content.decode("utf-8"))))
    assert {row["evidence_ids"] for row in rows if row["record_type"] == "evidence"}.isdisjoint(superseded)


def test_allow_unverified_returns_issue_list_without_blocking(client: httpx.Client, live_server, corpus) -> None:
    project, _ = _analysed_project(client, corpus, 2)
    db = live_server["app"].state.db
    with db.session() as session:
        group = session.execute(select(DifferenceGroup).where(DifferenceGroup.project_id == project["id"])).scalars().first()
        assert group is not None
        side = session.execute(select(DifferenceSide).where(DifferenceSide.group_id == group.id)).scalars().first()
        assert side is not None
        side.evidence_ids_json = []

    rejected = client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "json"})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "EVIDENCE_STALE"

    body, content = _export(client, project["id"], scope={"allow_unverified": True})
    checks = body["checks"]
    assert checks["ok"] is False
    assert any(issue["code"] == "DIFFERENCE_SIDE_WITHOUT_EVIDENCE" for issue in checks["issues"])
    assert json.loads(content)["checks"]["ok"] is False


def test_noop_reparse_keeps_current_products(client: httpx.Client, live_server, corpus) -> None:
    project, documents = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    assert client.post(f"/api/v1/projects/{project_id}/materials", json={}).status_code == 200
    report = _report(client, documents[0], "无变化重解析")

    reprocess = client.post(f"/api/v1/documents/{documents[0]}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, reprocess["task_id"])["state"] == "complete"

    db = live_server["app"].state.db
    with db.session() as session:
        superseded = session.execute(
            select(Evidence.id).where(Evidence.document_id == documents[0], Evidence.state == "superseded")
        ).scalars().all()
        assert superseded == []

    _, content = _export(client, project_id)
    payload = json.loads(content)
    assert {item["report_id"] for item in payload["reports"]} == {report["report_id"]}
    assert _material_documents(payload) == set(documents)
    assert payload["matrix"] is not None
    assert {cell["document_id"] for cell in payload["matrix"]["cells"]} == set(documents)


def test_export_download_must_stay_inside_exports_directory(client: httpx.Client, live_server) -> None:
    project = client.post("/api/v1/projects", json={"name": "导出路径限制项目"}).json()
    project_id = project["id"]
    settings = live_server["settings"]
    artifact_path = settings.projects_dir / project_id / "artifacts" / "leak.md"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text("not an export", encoding="utf-8")
    outside_path = settings.data_dir / "outside-export.md"
    outside_path.write_text("outside", encoding="utf-8")

    db = live_server["app"].state.db
    with db.session() as session:
        session.add(
            Export(
                id="exp_refactor_artifact_path",
                project_id=project_id,
                kind="markdown",
                status="ready",
                content_path=str(artifact_path),
                checksum="0" * 64,
            )
        )
        session.add(
            Export(
                id="exp_refactor_outside_path",
                project_id=project_id,
                kind="markdown",
                status="ready",
                content_path=str(outside_path),
                checksum="0" * 64,
            )
        )

    for export_id in ("exp_refactor_artifact_path", "exp_refactor_outside_path"):
        response = client.get(f"/api/v1/exports/{export_id}/download")
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_FAILED"

    created = client.post("/api/v1/exports", json={"project_id": project_id, "kind": "markdown"})
    assert created.status_code == 201, created.text
    assert client.get(f"/api/v1/exports/{created.json()['export_id']}/download").status_code == 200


def test_formatters_keep_evidence_locators_and_neutralise_formulas(tmp_path: pathlib.Path) -> None:
    from app.services.export_format import csv_payload, evidence_entries, json_payload, markdown_payload, safe_cell

    content = {"cards": [], "summary": {"text": "无", "evidence_ids": []}}
    artifact_file = tmp_path / "materials.json"
    artifact_file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    digest = hashlib.sha256(artifact_file.read_text(encoding="utf-8").encode()).hexdigest()

    evidence_row = types.SimpleNamespace(
        id="ev_refactor_1",
        document_id="doc_refactor",
        page_index=4,
        quote_raw="=SUM(A1:A2)",
        bbox_json=[0.1, 0.2, 0.3, 0.4],
    )
    data = {
        "project": types.SimpleNamespace(id="prj_refactor", name="导出格式项目", research_direction="反馈"),
        "documents": [
            types.SimpleNamespace(
                id="doc_refactor",
                paper_no="P1",
                title="格式论文",
                authors_json=[],
                year=2024,
                doi=None,
            )
        ],
        "cards": {},
        "claims": [],
        "links": [],
        "evidence": {evidence_row.id: evidence_row},
        "matrix": None,
        "cells": [],
        "cell_links": {},
        "difference_groups": [],
        "difference_sides": [],
        "materials": [
            {
                "artifact": types.SimpleNamespace(
                    id="art_refactor",
                    path=str(artifact_file),
                    content_hash=digest,
                    metadata_json={"provider_mode": "mock", "documents": 1},
                ),
                "content": content,
            }
        ],
        "reports": [],
        "notes": [],
        "note_links": [],
        "dimensions": [],
    }
    checks = {"ok": True, "issues": []}

    entries = evidence_entries(data)
    assert entries == [
        {
            "id": "ev_refactor_1",
            "document_id": "doc_refactor",
            "page_index": 4,
            "page_number": 5,
            "quote": "=SUM(A1:A2)",
            "bbox": [0.1, 0.2, 0.3, 0.4],
        }
    ]
    payload = json_payload(data, checks)
    assert payload["evidence"] == entries
    assert payload["checks"] == checks
    assert payload["materials"][0]["content"] == content

    rows = list(csv.DictReader(io.StringIO(csv_payload(data))))
    evidence_rows = [row for row in rows if row["record_type"] == "evidence"]
    assert evidence_rows[0]["page_number"] == "5"
    assert evidence_rows[0]["quote"] == "'=SUM(A1:A2)"
    assert evidence_rows[0]["evidence_ids"] == "ev_refactor_1"

    markdown = markdown_payload(data)
    assert "## 证据" in markdown
    assert "ev_refactor_1" in markdown
    assert "第 5 页" in markdown
    assert "=SUM(A1:A2)" in markdown
    assert safe_cell("=1+1") == "'=1+1"
    assert safe_cell("正常文本") == "正常文本"


def test_artifact_content_rejects_tampered_payload(tmp_path: pathlib.Path) -> None:
    from app.services.export_collect import artifact_content

    path = tmp_path / "artifact.json"
    path.write_text('{"cards": []}', encoding="utf-8")
    digest = hashlib.sha256(path.read_text(encoding="utf-8").encode()).hexdigest()
    good = types.SimpleNamespace(path=str(path), content_hash=digest)
    assert artifact_content(good) == {"cards": []}
    tampered = types.SimpleNamespace(path=str(path), content_hash="0" * 64)
    assert artifact_content(tampered) is None
