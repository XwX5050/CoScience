"""Export freshness and pre-flight realism.

These tests pin two review findings:

- freshness must follow the latest *actual* invalidation event
  (``artifact.metadata.superseded > 0``), not "this document once had
  superseded evidence" plus the newest parse timestamp. A no-op reparse after
  the user regenerated materials/reports/matrix must not turn those products
  into history.
- products of active documents keep their original evidence references. A
  manually invalid/superseded/out-of-scope reference must reach
  ``evidence_check`` (default 409, ``allow_unverified`` returns the issue list)
  instead of the product being silently dropped with ``checks.ok=true``.
  Whole products omitted because of merge/stale/integrity problems are
  reported through additive ``warnings``/``omissions`` entries.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.ids import new_id
from app.models import Artifact, Document, Matrix, MatrixCell, Report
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
    project = _project(client, f"导出完整性项目{new_id('t')[-6:]}")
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
    project, document_ids = _parsed_project(client, corpus, count)
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished
    return project, document_ids


def _reparse(client: httpx.Client, document_id: str, source: pathlib.Path | None = None, *, live_server=None) -> None:
    if source is not None:
        assert live_server is not None
        with live_server["app"].state.db.session() as session:
            stored_path = pathlib.Path(session.get(Document, document_id).stored_path)
        stored_path.write_bytes(source.read_bytes())
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    finished = wait_task(client, task["task_id"])
    assert finished["state"] == "complete", finished


def _parse_superseded_counts(live_server, document_id: str) -> list[int]:
    with live_server["app"].state.db.session() as session:
        rows = list(
            session.execute(
                select(Artifact)
                .where(Artifact.kind == "parse", Artifact.key == document_id)
                .order_by(Artifact.created_at, Artifact.id)
            ).scalars()
        )
        return [int((row.metadata_json or {}).get("superseded") or 0) for row in rows]


def _materials(client: httpx.Client, project_id: str, document_ids: list[str] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if document_ids is not None:
        payload["document_ids"] = document_ids
    response = client.post(f"/api/v1/projects/{project_id}/materials", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _report(client: httpx.Client, document_id: str, focus: str) -> dict[str, Any]:
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": focus})
    assert response.status_code == 200, response.text
    return response.json()


def _evidence(client: httpx.Client, project_id: str, document_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=100")
    assert response.status_code == 200, response.text
    return response.json()["results"]


def _invalidate(client: httpx.Client, evidence_id: str) -> None:
    response = client.post(
        f"/api/v1/evidence/{evidence_id}/verify",
        json={"state": "invalid", "reason": "人工判定引用失效"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "invalid"


def _export(
    client: httpx.Client, project_id: str, *, allow_unverified: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload: dict[str, Any] = {"project_id": project_id, "kind": "json"}
    if allow_unverified:
        payload["scope"] = {"allow_unverified": True}
    response = client.post("/api/v1/exports", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    download = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert download.status_code == 200, download.text
    assert hashlib.sha256(download.content).hexdigest() == body["checksum"]
    return body, json.loads(download.content)


def _rejected(client: httpx.Client, project_id: str) -> dict[str, Any]:
    response = client.post("/api/v1/exports", json={"project_id": project_id, "kind": "json"})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "EVIDENCE_STALE"
    return response.json()


def _omissions(checks: dict[str, Any]) -> list[dict[str, Any]]:
    return list(checks.get("omissions") or checks.get("warnings") or [])


def _material_card_evidence_ids(content: dict[str, Any]) -> set[str]:
    return {
        evidence_id
        for card in content.get("cards") or []
        for item in card.get("usable_content") or []
        for evidence_id in item.get("evidence_ids") or []
    }


def test_noop_reparse_after_regeneration_keeps_materials_and_report(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    first_materials = _materials(client, project_id)
    first_report = _report(client, document_id, "失效后重生成")

    _reparse(client, document_id, corpus[1], live_server=live_server)
    counts = _parse_superseded_counts(live_server, document_id)
    assert counts and counts[-1] > 0

    # Simulate the user rebuilding both products after the invalidation: the
    # previous versions are demoted exactly as a real regeneration does.
    with live_server["app"].state.db.session() as session:
        for artifact_id in (first_materials["artifact_id"], first_report["artifact_id"]):
            artifact = session.get(Artifact, artifact_id)
            assert artifact is not None
            artifact.is_current = False
    second_materials = _materials(client, project_id)
    second_report = _report(client, document_id, "失效后重生成")
    assert second_materials["artifact_id"] != first_materials["artifact_id"]
    assert second_report["report_id"] != first_report["report_id"]

    # A no-op reparse only adds a parse artifact; it must not invalidate the
    # products generated after the real invalidation.
    _reparse(client, document_id, live_server=live_server)
    counts = _parse_superseded_counts(live_server, document_id)
    assert counts[-1] == 0

    body, payload = _export(client, project_id)
    assert body["checks"]["ok"] is True
    assert [entry["report_id"] for entry in payload["reports"]] == [second_report["report_id"]]
    exported_documents = {
        card["document_id"] for entry in payload["materials"] for card in entry["content"].get("cards") or []
    }
    assert exported_documents == {document_id}


def test_noop_reparse_after_invalidation_keeps_regenerated_matrix(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    _reparse(client, document_id, corpus[1], live_server=live_server)

    db = live_server["app"].state.db
    with db.session() as session:
        matrix = Matrix(
            id=new_id("mtx"),
            project_id=project["id"],
            template_id=None,
            status="complete",
            is_current=True,
            created_at=dt.datetime.now(dt.UTC),
        )
        session.add(matrix)
        session.flush()
        session.add(
            MatrixCell(
                id=new_id("cell"),
                matrix_id=matrix.id,
                project_id=project["id"],
                document_id=document_id,
                dimension_key="research_question",
                text="重生成后的矩阵内容。",
                stance="not_reported",
                evidence_count=0,
            )
        )

    _reparse(client, document_id, live_server=live_server)
    body, payload = _export(client, project["id"])
    assert body["checks"]["ok"] is True
    assert payload["matrix"] is not None
    assert {cell["document_id"] for cell in payload["matrix"]["cells"]} == {document_id}


def test_manual_invalid_evidence_blocks_and_keeps_product_references(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    materials = _materials(client, project_id)
    report = _report(client, document_id, "人工失效")
    evidence = _evidence(client, project_id, document_id)
    assert evidence
    note = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={
            "title": "失效引用笔记",
            "body": "这条笔记的人工核验引用不应被静默移除。",
            "links": [{"type": "evidence", "id": evidence[0]["evidence_id"]}],
        },
    )
    assert note.status_code == 201, note.text

    invalid_ids = {item["evidence_id"] for item in evidence}
    for evidence_id in invalid_ids:
        _invalidate(client, evidence_id)

    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    checks = body["checks"]
    assert checks["ok"] is False
    issues = checks["issues"]
    for origin in ("material", "report", "note"):
        assert any(issue.get("origin") == origin and issue.get("evidence_id") in invalid_ids for issue in issues)

    assert [entry["report_id"] for entry in payload["reports"]] == [report["report_id"]]
    assert invalid_ids & _material_card_evidence_ids(payload["materials"][0]["content"])
    note_links = payload["notes"][0]["links"]
    assert any(link["type"] == "evidence" and link["id"] in invalid_ids for link in note_links)
    assert materials["artifact_id"]


def test_materials_summary_and_challenges_keep_invalid_references(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    materials = _materials(client, project_id)
    card_ids = _material_card_evidence_ids(materials["content"])
    evidence = _evidence(client, project_id, document_id)
    invalid_id = next(item["evidence_id"] for item in evidence if item["evidence_id"] not in card_ids)

    db = live_server["app"].state.db
    with db.session() as session:
        artifact = session.get(Artifact, materials["artifact_id"])
        assert artifact is not None
        artifact_path = pathlib.Path(artifact.path)
        content = json.loads(artifact_path.read_text(encoding="utf-8"))
    content["summary"] = {"text": "汇总文本保留原引用。", "evidence_ids": [invalid_id]}
    content["challenges"] = [{"text": "挑战文本保留原引用。", "evidence_ids": [invalid_id]}]
    text = json.dumps(content, ensure_ascii=False, indent=2)
    artifact_path.write_text(text, encoding="utf-8")
    with db.session() as session:
        artifact = session.get(Artifact, materials["artifact_id"])
        artifact.content_hash = hashlib.sha256(text.encode()).hexdigest()

    _invalidate(client, invalid_id)
    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(issue.get("evidence_id") == invalid_id for issue in body["checks"]["issues"])
    exported = payload["materials"][0]["content"]
    assert exported["summary"]["evidence_ids"] == [invalid_id]
    assert exported["challenges"][0]["evidence_ids"] == [invalid_id]


def test_legacy_ready_report_without_artifact_exports_and_is_prechecked(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    evidence_id = _evidence(client, project_id, document_id)[0]["evidence_id"]
    report_id = new_id("rpt")
    db = live_server["app"].state.db
    with db.session() as session:
        session.add(
            Report(
                id=report_id,
                project_id=project_id,
                document_id=document_id,
                artifact_id=None,
                focus="旧版无产物报告",
                status="ready",
                content_json={
                    "document_id": document_id,
                    "sections": [
                        {
                            "key": "legacy",
                            "title": "旧版正文",
                            "paragraphs": [{"text": "旧版报告正文保留。", "evidence_ids": [evidence_id]}],
                        }
                    ],
                    "key_quotes": [],
                },
            )
        )

    body, payload = _export(client, project_id)
    assert body["checks"]["ok"] is True
    assert [entry["report_id"] for entry in payload["reports"]] == [report_id]
    assert payload["reports"][0]["content"]["sections"][0]["paragraphs"][0]["evidence_ids"] == [evidence_id]

    _invalidate(client, evidence_id)
    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(
        issue.get("origin") == "report" and issue.get("ref") == report_id
        for issue in body["checks"]["issues"]
    )
    assert payload["reports"][0]["content"]["sections"][0]["paragraphs"][0]["evidence_ids"] == [evidence_id]


@pytest.mark.parametrize("damage", ["deleted", "tampered"])
def test_report_artifact_missing_or_tampered_is_not_current_ready(
    client: httpx.Client, live_server, corpus: list[pathlib.Path], damage: str
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    report = _report(client, document_id, f"产物损坏-{damage}")
    db = live_server["app"].state.db
    with db.session() as session:
        artifact = session.get(Artifact, report["artifact_id"])
        assert artifact is not None
        artifact_path = pathlib.Path(artifact.path)
    if damage == "deleted":
        artifact_path.unlink()
    else:
        artifact_path.write_text('{"document_id": "tampered"}', encoding="utf-8")

    body, payload = _export(client, project["id"])
    assert body["checks"]["ok"] is True
    assert payload["reports"] == []
    assert any(
        entry.get("product") == "report" and entry.get("reason") == "artifact_unavailable"
        for entry in _omissions(body["checks"])
    )


def test_merge_reports_matrix_omission_without_warning_about_archived_reports(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, document_ids = _analysed_project(client, corpus, 2)
    project_id = project["id"]
    archived_report = _report(client, document_ids[1], "合并归档报告")
    archived_materials = _materials(client, project_id, [document_ids[1]])
    assert archived_materials["content"]["cards"]

    merged = client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": document_ids[0], "merged_ids": [document_ids[1]]},
    )
    assert merged.status_code == 200, merged.text

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True
    assert payload["matrix"] is None
    omissions = _omissions(checks)
    assert any(entry.get("product") == "matrix" and entry.get("reason") == "stale" for entry in omissions)
    assert any(
        entry.get("product") == "material" and entry.get("reason") == "documents_archived"
        for entry in omissions
    )
    assert checks["warnings"] == checks["omissions"]
    # The report of a merged paper is a legitimate archive exclusion.
    assert not any(entry.get("product") == "report" for entry in omissions)
    assert archived_report["report_id"] not in {entry["report_id"] for entry in payload["reports"]}


def test_superseded_reparse_omits_stale_products_with_warnings(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    _materials(client, project_id)
    _report(client, document_id, "重解析归档")

    _reparse(client, document_id, corpus[1], live_server=live_server)

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True
    assert payload["materials"] == []
    assert payload["reports"] == []
    omissions = _omissions(checks)
    assert any(
        entry.get("product") == "material" and entry.get("reason") == "superseded_evidence"
        for entry in omissions
    )
    assert any(
        entry.get("product") == "report" and entry.get("reason") == "superseded_evidence"
        for entry in omissions
    )
