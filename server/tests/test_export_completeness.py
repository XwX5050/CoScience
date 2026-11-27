from __future__ import annotations

import csv
import hashlib
import io
import json

import httpx
from sqlalchemy import func, select

from app.models import DifferenceGroup, DifferenceSide, ModelCall
from tests.conftest import import_corpus, wait_task


def _project_with_outputs(client: httpx.Client, corpus) -> tuple[dict, list[str], list[dict]]:
    project = client.post(
        "/api/v1/projects",
        json={"name": "完整导出项目", "research_direction": "反馈与学习", "research_question": "反馈如何影响学习？", "purpose": "文献综述"},
    ).json()
    imported = import_corpus(client, project["id"], corpus[:2])
    document_ids = [item["document_id"] for item in imported["files"]]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    materials = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert materials.status_code == 200, materials.text
    report = client.post(f"/api/v1/documents/{document_ids[0]}/reports", json={"focus": "方法与局限"})
    assert report.status_code == 200, report.text
    evidence = client.get(f"/api/v1/evidence?project_id={project['id']}&document_id={document_ids[0]}&limit=3").json()["results"]
    note = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"title": "待核对", "body": "比较两篇论文的反馈层级与证据边界。", "links": [{"type": "evidence", "id": evidence[0]["evidence_id"]}]},
    )
    assert note.status_code == 201, note.text
    return project, document_ids, evidence


def _download(client: httpx.Client, response: httpx.Response) -> tuple[dict, bytes]:
    assert response.status_code == 201, response.text
    body = response.json()
    downloaded = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert downloaded.status_code == 200, downloaded.text
    assert hashlib.sha256(downloaded.content).hexdigest() == body["checksum"]
    return body, downloaded.content


def _call_count(db, project_id: str) -> int:
    with db.session() as session:
        return int(session.execute(select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project_id)).scalar() or 0)


def test_json_export_contains_all_outputs_and_evidence_locators(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids, evidence = _project_with_outputs(client, corpus)
    before = _call_count(live_server["app"].state.db, project["id"])
    _, content = _download(client, client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "json"}))
    payload = json.loads(content)
    assert _call_count(live_server["app"].state.db, project["id"]) == before

    assert len(payload["documents"]) == 2
    assert all(len(document["summary"]) == 5 for document in payload["documents"])
    matrix = payload["matrix"]
    assert matrix["cells"]
    assert matrix["difference_groups"]
    assert all(cell["evidence_ids"] for cell in matrix["cells"] if cell["stance"] == "reported")
    for group in matrix["difference_groups"]:
        assert len(group["sides"]) == 2
        assert group["sides"][0]["document_id"] != group["sides"][1]["document_id"]
        assert all(side["evidence_ids"] for side in group["sides"])

    assert payload["materials"][0]["content"]["cards"]
    assert payload["reports"][0]["content"]["sections"]
    assert payload["notes"][0]["links"][0]["type"] == "evidence"
    evidence_by_id = {item["id"]: item for item in payload["evidence"]}
    for item in evidence:
        exported = evidence_by_id[item["evidence_id"]]
        assert exported["document_id"] == item["document_id"]
        assert exported["page_number"] == item["page_index"] + 1
        assert exported["quote"] == item["quote"]
        assert len(exported["bbox"]) == 4
    for document_id in document_ids:
        assert any(item["document_id"] == document_id for item in payload["evidence"])


def test_markdown_and_csv_include_research_outputs_and_citations(client: httpx.Client, corpus) -> None:
    project, _, evidence = _project_with_outputs(client, corpus)
    _, markdown = _download(client, client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "markdown"}))
    text = markdown.decode("utf-8")
    for heading in ("观点矩阵", "研究材料", "研究笔记", "精读报告", "证据"):
        assert heading in text
    assert evidence[0]["evidence_id"] in text
    assert evidence[0]["quote"] in text
    assert f"第 {evidence[0]['page_index'] + 1} 页" in text

    _, csv_content = _download(client, client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "csv"}))
    rows = list(csv.DictReader(io.StringIO(csv_content.decode("utf-8"))))
    record_types = {row["record_type"] for row in rows}
    assert {"summary", "matrix_cell", "difference_side", "material", "report", "note", "evidence"} <= record_types
    evidence_rows = {row["evidence_ids"]: row for row in rows if row["record_type"] == "evidence"}
    for item in evidence:
        exported = evidence_rows[item["evidence_id"]]
        assert exported["page_number"] == str(item["page_index"] + 1)
        assert exported["quote"] == item["quote"]
        assert exported["document_id"] == item["document_id"]


def test_export_preflight_rejects_missing_difference_evidence(client: httpx.Client, live_server, corpus) -> None:
    project, _, _ = _project_with_outputs(client, corpus)
    db = live_server["app"].state.db
    with db.session() as session:
        group = session.execute(select(DifferenceGroup).where(DifferenceGroup.project_id == project["id"])).scalars().first()
        assert group is not None
        side = session.execute(select(DifferenceSide).where(DifferenceSide.group_id == group.id)).scalars().first()
        assert side is not None
        side.evidence_ids_json = []

    rejected = client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "json"})
    assert rejected.json()["code"] == "EVIDENCE_STALE"
    allowed = client.post("/api/v1/exports", json={"project_id": project["id"], "kind": "json", "scope": {"allow_unverified": True}})
    assert allowed.status_code == 201, allowed.text
    checks = allowed.json()["checks"]
    assert checks["ok"] is False
    assert any(issue["code"] == "DIFFERENCE_SIDE_WITHOUT_EVIDENCE" for issue in checks["issues"])
