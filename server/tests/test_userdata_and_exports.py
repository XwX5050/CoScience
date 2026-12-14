"""Stage D/E: user data durability, materials, reports, exports, templates, progress."""

from __future__ import annotations

import pathlib
from typing import Any

import httpx
import pytest

from tests.conftest import import_corpus, wait_task


@pytest.fixture(scope="module")
def analysed(client: httpx.Client, corpus: list[pathlib.Path]) -> dict[str, Any]:
    project = client.post(
        "/api/v1/projects",
        json={"name": "用户数据项目", "research_direction": "反馈机制", "research_question": "反馈如何影响学习", "purpose": "综述"},
    ).json()
    imported = import_corpus(client, project["id"], corpus[:2])
    docs = [f["document_id"] for f in imported["files"]]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": docs}).json()
    wait_task(client, task["task_id"])
    evidence = client.get(f"/api/v1/evidence?project_id={project['id']}&document_id={docs[0]}&limit=3").json()["results"]
    return {"project": project, "docs": docs, "evidence": evidence}


def test_annotation_survives_reprocessing(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    document_id = analysed["docs"][0]
    evidence_id = analysed["evidence"][0]["evidence_id"]
    created = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"evidence_id": evidence_id, "kind": "support", "comment": "这条证据支持我的假设", "quote": analysed["evidence"][0]["quote"]},
    )
    assert created.status_code == 201, created.text
    annotation_id = created.json()["id"]

    task = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": [document_id]}).json()
    wait_task(client, task["task_id"])

    listed = client.get(f"/api/v1/projects/{project_id}/annotations?document_id={document_id}").json()["items"]
    assert any(item["id"] == annotation_id and item["evidence_id"] == evidence_id for item in listed)


def test_note_links_and_questions(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    evidence_id = analysed["evidence"][0]["evidence_id"]
    note = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={"body": "待核对：反馈层级与迁移效果的关系", "links": [{"type": "evidence", "id": evidence_id}]},
    )
    assert note.status_code == 201
    notes = client.get(f"/api/v1/projects/{project_id}/notes").json()["items"]
    assert any(n["id"] == note.json()["id"] and n["links"][0]["id"] == evidence_id for n in notes)

    question = client.post(f"/api/v1/projects/{project_id}/questions", json={"body": "样本是否具有代表性？"}).json()
    assert question["status"] == "open"
    updated = client.patch(f"/api/v1/questions/{question['id']}", json={"status": "partial", "reason": "已核对方法部分"}).json()
    assert updated["status"] == "partial"
    final = client.patch(f"/api/v1/questions/{question['id']}", json={"status": "resolved"}).json()
    assert final["status"] == "resolved"
    filtered = client.get(f"/api/v1/projects/{project_id}/questions?status=resolved").json()["items"]
    assert any(q["id"] == question["id"] for q in filtered)


def test_materials_and_on_demand_report(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    document_id = analysed["docs"][0]

    no_report = client.get(f"/api/v1/documents/{document_id}/reports/current")
    assert no_report.status_code == 404
    assert no_report.json()["code"] == "NOT_FOUND"

    report = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["content"]["sections"]
    for section in body["content"]["sections"]:
        for paragraph in section["paragraphs"]:
            assert paragraph["evidence_ids"]
    current = client.get(f"/api/v1/documents/{document_id}/reports/current?focus=方法与局限")
    assert current.status_code == 200

    materials = client.post(f"/api/v1/projects/{project_id}/materials", json={"purpose": "文献综述"})
    assert materials.status_code == 200, materials.text
    payload = materials.json()
    assert payload["document_count"] >= 1
    assert payload["content"]["cards"]
    for card in payload["content"]["cards"]:
        for item in card["usable_content"]:
            assert item["evidence_ids"]


def test_exports_have_checksum_and_manifest(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    for kind in ("json", "markdown", "csv"):
        response = client.post("/api/v1/exports", json={"project_id": project_id, "kind": kind})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["checks"].get("ok") is True
        download = client.get(f"/api/v1/exports/{body['export_id']}/download")
        assert download.status_code == 200
        import hashlib

        assert hashlib.sha256(download.content).hexdigest() == body["checksum"]
        assert download.headers["x-checksum-sha256"] == body["checksum"]


def test_template_versioning_and_progress(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    templates = client.get(f"/api/v1/projects/{project_id}/templates").json()["items"]
    assert templates and templates[0]["version"] == 1
    patched = client.patch(
        f"/api/v1/templates/{templates[0]['id']}",
        json={"fields": templates[0]["fields"] + [{"key": "extra", "label": "补充字段"}]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert "parse" not in patched.json()["impact"]["invalidated"]
    assert "matrix" in patched.json()["impact"]["invalidated"]

    document_id = analysed["docs"][0]
    client.put(f"/api/v1/documents/{document_id}/progress", json={"page_index": 2})
    progress = client.get(f"/api/v1/documents/{document_id}/progress").json()
    assert progress["last_page_index"] == 2
    assert progress["max_page_read"] == 2


def test_merge_preview_and_undo(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project = client.post("/api/v1/projects", json={"name": "合并项目"}).json()
    imported = import_corpus(client, project["id"], corpus[:2])
    docs = [f["document_id"] for f in imported["files"]]
    merge = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": docs[0], "merged_ids": [docs[1]]},
    )
    assert merge.status_code == 200, merge.text
    operation_id = merge.json()["operation_id"]
    remaining = client.get(f"/api/v1/projects/{project['id']}/documents").json()["items"]
    assert [d["id"] for d in remaining] == [docs[0]]
    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{operation_id}/undo")
    assert undo.status_code == 200
    restored = client.get(f"/api/v1/projects/{project['id']}/documents").json()["items"]
    assert {d["id"] for d in restored} == set(docs)


def test_live_mode_requires_key(client: httpx.Client) -> None:
    response = client.put("/api/v1/settings", json={"mode": "live"})
    assert response.status_code == 502
    assert response.json()["code"] == "MODEL_AUTH_FAILED"
    assert client.get("/api/v1/settings").json()["mode"] == "mock"


def test_csv_formula_injection_is_neutralised() -> None:
    from app.services.exports import _safe_cell

    assert _safe_cell("=cmd|' /C calc'!A0").startswith("'=")
    assert _safe_cell("+1+1").startswith("'+")
    assert _safe_cell("-2").startswith("'-")
    assert _safe_cell("@SUM(A1)").startswith("'@")
    assert _safe_cell("正常文本") == "正常文本"


def test_conversation_branch_shares_project_and_documents(client: httpx.Client, analysed: dict[str, Any]) -> None:
    project_id = analysed["project"]["id"]
    parent = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    messages = client.get(f"/api/v1/conversations/{parent['id']}/messages?limit=5").json()["items"]
    fork_point = messages[0]["id"] if messages else None
    branch = client.post(
        "/api/v1/conversations",
        json={"parent_id": parent["id"], "fork_from_message_id": fork_point, "title": "分支会话", "project_id": project_id},
    )
    assert branch.status_code == 201, branch.text
    payload = branch.json()
    assert payload["id"] != parent["id"]
    assert payload["parent_id"] == parent["id"]
    assert payload["fork_from_message_id"] == fork_point
    # A branch shares the project's PDFs; it does not copy documents.
    docs = client.get(f"/api/v1/projects/{project_id}/documents").json()["items"]
    assert len(docs) == len(analysed["docs"])


def test_annotation_quote_is_decoupled_from_evidence_lookup(client: httpx.Client, analysed: dict[str, Any]) -> None:
    document_id = analysed["docs"][0]
    evidence = analysed["evidence"][0]
    quote = evidence["quote"]

    # Omitting evidence_id must NOT auto-lookup or populate evidence_id even if quote matches.
    free = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"kind": "support", "comment": "按原文定位", "quote": quote, "locator": {"page_index": evidence["page_index"]}},
    )
    assert free.status_code == 201, free.text
    assert free.json()["evidence_id"] is None
    assert free.json()["quote"] == quote.strip()

    # Explicit evidence_id retains backlink without rejecting or rewriting quote.
    explicit = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={
            "evidence_id": evidence["evidence_id"],
            "kind": "support",
            "comment": "显式回链",
            "quote": quote,
            "locator": {"page_index": evidence["page_index"]},
        },
    )
    assert explicit.status_code == 201, explicit.text
    assert explicit.json()["evidence_id"] == evidence["evidence_id"]

    # Rewritten quote without evidence_id is saved cleanly with evidence_id=None.
    rewritten_quote = "这段文字被用户手动改写了，不需要在解析文本中定位。"
    rewritten = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"kind": "support", "comment": "改写过的引文", "quote": rewritten_quote},
    )
    assert rewritten.status_code == 201, rewritten.text
    assert rewritten.json()["evidence_id"] is None
    assert rewritten.json()["quote"] == rewritten_quote

    listed = client.get(f"/api/v1/projects/{analysed['project']['id']}/annotations", params={"document_id": document_id})
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["items"]} >= {free.json()["id"], explicit.json()["id"], rewritten.json()["id"]}
