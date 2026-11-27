"""Export review edge cases: archived note links, supplemental locators and omissions.

The export pre-flight must distinguish deliberate archive filters from real
evidence damage:

- a note link to evidence of a merged/soft-deleted paper is history, not a
  permanent blocking issue; it is dropped read-side and reported as a
  non-blocking omission.
- evidence of an *active* paper that was manually invalidated or superseded
  still blocks the default export (409).
- ``allow_unverified`` keeps the product references and supplements the
  evidence table with the real locator (id/document/page/quote/bbox/state) for
  every referenced stale/archived row, but never dumps unrelated history.
  Unknown ids get an explicit ``missing`` locator plus a check issue.
- partially dropped materials cards/summary/challenges are reported one by one
  even when other cards survive.
- a draft/partial matrix is not exported as a complete product; it is a
  non-blocking omission.
- a report whose artifact is missing or tampered never falls back to an older
  ready row with the same focus.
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
from app.models import Artifact, Matrix, MatrixCell, PaperCard, Report, Template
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
    project = _project(client, f"导出边界项目{new_id('t')[-6:]}")
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        finished = wait_task(client, task["task_id"])
        assert finished["state"] == "complete", finished
    return project, document_ids


def _evidence(client: httpx.Client, project_id: str, document_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=100")
    assert response.status_code == 200, response.text
    return response.json()["results"]


def _note(client: httpx.Client, project_id: str, links: list[dict[str, str]]) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={"title": f"导出边界笔记{new_id('t')[-6:]}", "body": "记录需要保留的引用关系。", "links": links},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _invalidate(client: httpx.Client, evidence_id: str) -> None:
    response = client.post(
        f"/api/v1/evidence/{evidence_id}/verify",
        json={"state": "invalid", "reason": "人工判定引用失效"},
    )
    assert response.status_code == 200, response.text


def _archive_document(client: httpx.Client, project_id: str, master_id: str, document_id: str, mode: str) -> None:
    if mode == "merge":
        merged = client.post(
            f"/api/v1/projects/{project_id}/merge",
            json={"master_document_id": master_id, "merged_ids": [document_id]},
        )
        assert merged.status_code == 200, merged.text
    else:
        deleted = client.delete(f"/api/v1/documents/{document_id}")
        assert deleted.status_code == 200, deleted.text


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


def _evidence_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in payload["evidence"]}


def _create_artifact(
    live_server,
    project_id: str,
    *,
    kind: str,
    content: dict[str, Any],
    key: str = "",
    digest: str | None = None,
    path: pathlib.Path | None = None,
) -> tuple[str, pathlib.Path, str]:
    settings = live_server["settings"]
    artifact_id = new_id("art")
    if path is None:
        directory = settings.projects_dir / project_id / "artifacts"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{artifact_id}.json"
        text = json.dumps(content, ensure_ascii=False)
        path.write_text(text, encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
    with live_server["app"].state.db.session() as session:
        session.add(
            Artifact(
                id=artifact_id,
                project_id=project_id,
                kind=kind,
                key=key,
                path=str(path),
                content_hash=digest or "",
                is_current=True,
                metadata_json={"provider_mode": "mock", "documents": 1},
            )
        )
    return artifact_id, path, digest or ""


def _add_report(
    live_server,
    *,
    project_id: str,
    document_id: str,
    focus: str,
    created_at: dt.datetime,
    artifact_id: str | None = None,
    evidence_ids: list[str] | None = None,
) -> str:
    report_id = new_id("rpt")
    content = {
        "document_id": document_id,
        "sections": [
            {
                "key": "edge",
                "title": "边界正文",
                "paragraphs": [{"text": "报告正文保留原始引用。", "evidence_ids": evidence_ids or []}],
            }
        ],
        "key_quotes": [],
    }
    with live_server["app"].state.db.session() as session:
        session.add(
            Report(
                id=report_id,
                project_id=project_id,
                document_id=document_id,
                artifact_id=artifact_id,
                focus=focus,
                status="ready",
                content_json=content,
                created_at=created_at,
            )
        )
    return report_id


@pytest.mark.parametrize("archive_mode", ["merge", "delete"])
def test_note_link_to_archived_document_evidence_is_non_blocking(
    client: httpx.Client, corpus: list[pathlib.Path], archive_mode: str
) -> None:
    project, (kept_document, archived_document) = _parsed_project(client, corpus, 2)
    project_id = project["id"]
    kept_evidence = _evidence(client, project_id, kept_document)[0]["evidence_id"]
    archived_evidence = _evidence(client, project_id, archived_document)[0]["evidence_id"]
    note = _note(
        client,
        project_id,
        [
            {"type": "evidence", "id": kept_evidence},
            {"type": "evidence", "id": archived_evidence},
        ],
    )

    _archive_document(client, project_id, kept_document, archived_document, archive_mode)

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True
    assert [document["id"] for document in payload["documents"]] == [kept_document]

    exported_note = next(entry for entry in payload["notes"] if entry["note_id"] == note["id"])
    assert {"type": "evidence", "id": kept_evidence} in exported_note["links"]
    assert all(link["id"] != archived_evidence for link in exported_note["links"])
    assert archived_evidence not in _evidence_by_id(payload)

    omission = next(
        entry
        for entry in _omissions(checks)
        if entry.get("product") == "note"
        and entry.get("reason") == "documents_archived"
        and entry.get("note_id") == note["id"]
        and entry.get("evidence_id") == archived_evidence
    )
    assert omission.get("document_id") == archived_document


def test_note_link_to_invalid_active_evidence_still_blocks_default_export(
    client: httpx.Client, corpus: list[pathlib.Path]
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    evidence_id = _evidence(client, project["id"], document_id)[0]["evidence_id"]
    _note(client, project["id"], [{"type": "evidence", "id": evidence_id}])
    _invalidate(client, evidence_id)

    _rejected(client, project["id"])
    body, payload = _export(client, project["id"], allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(
        issue.get("origin") == "note" and issue.get("evidence_id") == evidence_id
        for issue in body["checks"]["issues"]
    )
    note = payload["notes"][0]
    assert any(link.get("type") == "evidence" and link.get("id") == evidence_id for link in note["links"])
    locator = _evidence_by_id(payload)[evidence_id]
    assert locator["state"] == "invalid"
    assert locator["document_id"] == document_id


def test_allow_unverified_supplements_referenced_invalid_evidence_only(
    client: httpx.Client, corpus: list[pathlib.Path], live_server
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    evidence = _evidence(client, project_id, document_id)
    assert len(evidence) >= 2
    referenced = evidence[0]
    unreferenced = evidence[1]
    report_id = _add_report(
        live_server,
        project_id=project_id,
        document_id=document_id,
        focus="失效引用定位",
        created_at=dt.datetime.now(dt.UTC),
        evidence_ids=[referenced["evidence_id"]],
    )
    _invalidate(client, referenced["evidence_id"])
    _invalidate(client, unreferenced["evidence_id"])

    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(
        issue.get("origin") == "report"
        and issue.get("ref") == report_id
        and issue.get("evidence_id") == referenced["evidence_id"]
        for issue in body["checks"]["issues"]
    )

    assert [entry["report_id"] for entry in payload["reports"]] == [report_id]
    locator = _evidence_by_id(payload)[referenced["evidence_id"]]
    assert locator["document_id"] == document_id
    assert locator["page_index"] == referenced["page_index"]
    assert locator["page_number"] == referenced["page_index"] + 1
    assert locator["quote"] == referenced["quote"]
    assert locator["bbox"] == referenced["bbox"]
    assert locator["state"] == "invalid"
    assert locator.get("missing") is not True
    assert unreferenced["evidence_id"] not in _evidence_by_id(payload)


def test_allow_unverified_supplements_referenced_archived_evidence_only(
    client: httpx.Client, corpus: list[pathlib.Path], live_server
) -> None:
    project, (kept_document, archived_document) = _parsed_project(client, corpus, 2)
    project_id = project["id"]
    archived_evidence = _evidence(client, project_id, archived_document)
    referenced = archived_evidence[0]
    unreferenced = archived_evidence[1]
    _archive_document(client, project_id, kept_document, archived_document, "merge")
    report_id = _add_report(
        live_server,
        project_id=project_id,
        document_id=kept_document,
        focus="归档引用定位",
        created_at=dt.datetime.now(dt.UTC),
        evidence_ids=[referenced["evidence_id"]],
    )

    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(
        issue.get("origin") == "report"
        and issue.get("ref") == report_id
        and issue.get("evidence_id") == referenced["evidence_id"]
        for issue in body["checks"]["issues"]
    )

    locator = _evidence_by_id(payload)[referenced["evidence_id"]]
    assert locator["document_id"] == archived_document
    assert locator["page_number"] == referenced["page_index"] + 1
    assert locator["quote"] == referenced["quote"]
    assert locator["bbox"] == referenced["bbox"]
    assert locator["state"] == "active"
    assert unreferenced["evidence_id"] not in _evidence_by_id(payload)


def test_allow_unverified_missing_evidence_gets_explicit_missing_locator(
    client: httpx.Client, corpus: list[pathlib.Path], live_server
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    missing_id = f"ev_review_missing_{new_id('t')[-6:]}"
    report_id = _add_report(
        live_server,
        project_id=project_id,
        document_id=document_id,
        focus="缺失引用定位",
        created_at=dt.datetime.now(dt.UTC),
        evidence_ids=[missing_id],
    )

    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    checks = body["checks"]
    assert checks["ok"] is False
    issue = next(issue for issue in checks["issues"] if issue.get("evidence_id") == missing_id)
    assert issue.get("origin") == "report"
    assert issue.get("ref") == report_id
    assert issue.get("missing") is True

    locator = _evidence_by_id(payload)[missing_id]
    assert locator == {
        "id": missing_id,
        "document_id": None,
        "page_index": None,
        "page_number": None,
        "quote": "",
        "bbox": [],
        "state": "missing",
        "missing": True,
    }
    paragraph = payload["reports"][0]["content"]["sections"][0]["paragraphs"][0]
    assert paragraph["evidence_ids"] == [missing_id]


def test_card_summary_reference_without_claim_link_is_still_prechecked(
    client: httpx.Client, corpus: list[pathlib.Path], live_server
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    missing_id = f"ev_review_card_missing_{new_id('t')[-6:]}"
    with live_server["app"].state.db.session() as session:
        session.add(
            PaperCard(
                id=new_id("card"),
                project_id=project_id,
                document_id=document_id,
                fields_json={
                    "summary_sentences": [
                        {"slot": "s1", "text": "卡片摘要保留原始引用。", "evidence_ids": [missing_id]}
                    ]
                },
                is_current=True,
            )
        )

    _rejected(client, project_id)
    body, payload = _export(client, project_id, allow_unverified=True)
    assert body["checks"]["ok"] is False
    assert any(
        issue.get("evidence_id") == missing_id and issue.get("missing") is True
        for issue in body["checks"]["issues"]
    )
    assert _evidence_by_id(payload)[missing_id]["missing"] is True
    assert payload["documents"][0]["summary"][0]["evidence_ids"] == [missing_id]


def test_partial_materials_items_are_reported_individually(
    client: httpx.Client, corpus: list[pathlib.Path], live_server
) -> None:
    project, (kept_document, archived_document) = _parsed_project(client, corpus, 2)
    project_id = project["id"]
    kept_evidence = _evidence(client, project_id, kept_document)[0]["evidence_id"]
    archived_evidence = _evidence(client, project_id, archived_document)[0]["evidence_id"]
    content = {
        "cards": [
            {
                "document_id": kept_document,
                "relevance": "高",
                "purpose": "保留卡片",
                "boundary": "仅限本论文",
                "usable_content": [{"text": "保留的可用内容。", "evidence_ids": [kept_evidence]}],
            },
            {
                "document_id": archived_document,
                "relevance": "中",
                "purpose": "归档卡片",
                "boundary": "已合并",
                "usable_content": [{"text": "应随文献归档。", "evidence_ids": [archived_evidence]}],
            },
        ],
        "summary": {"text": "跨论文汇总。", "evidence_ids": [kept_evidence, archived_evidence]},
        "challenges": [
            {"text": "引用归档文献的挑战。", "evidence_ids": [archived_evidence]},
            {"text": "引用存活文献的挑战。", "evidence_ids": [kept_evidence]},
        ],
    }
    artifact_id, _, _ = _create_artifact(live_server, project_id, kind="materials", content=content)
    _archive_document(client, project_id, kept_document, archived_document, "merge")

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True, checks["issues"]
    assert payload["materials"][0]["artifact_id"] == artifact_id
    exported = payload["materials"][0]["content"]
    assert [card["document_id"] for card in exported["cards"]] == [kept_document]
    assert "summary" not in exported
    assert exported["challenges"] == [{"text": "引用存活文献的挑战。", "evidence_ids": [kept_evidence]}]

    omissions = [entry for entry in _omissions(checks) if entry.get("product") == "material"]
    assert any(
        entry.get("reason") == "documents_archived"
        and entry.get("artifact_id") == artifact_id
        and entry.get("item") == "card"
        and entry.get("index") == 1
        and entry.get("document_id") == archived_document
        for entry in omissions
    )
    summary_omission = next(entry for entry in omissions if entry.get("item") == "summary")
    assert summary_omission.get("reason") == "documents_archived"
    assert summary_omission.get("artifact_id") == artifact_id
    assert summary_omission.get("evidence_ids") == [kept_evidence, archived_evidence]
    assert any(
        entry.get("reason") == "documents_archived"
        and entry.get("item") == "challenge"
        and entry.get("index") == 0
        and entry.get("evidence_ids") == [archived_evidence]
        for entry in omissions
    )
    assert not any(entry.get("item") == "challenge" and entry.get("index") == 1 for entry in omissions)


@pytest.mark.parametrize("matrix_status", ["draft", "partial"])
def test_partial_or_draft_matrix_is_an_omission_not_a_complete_export(
    client: httpx.Client, corpus: list[pathlib.Path], live_server, matrix_status: str
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    with live_server["app"].state.db.session() as session:
        template = session.execute(select(Template).where(Template.project_id == project_id)).scalars().first()
        assert template is not None
        matrix = Matrix(
            id=new_id("mtx"),
            project_id=project_id,
            template_id=template.id,
            status=matrix_status,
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
                text="尚未完成的矩阵内容。",
                stance="not_reported",
                evidence_count=0,
            )
        )

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True
    assert payload["matrix"] is None
    omission = next(entry for entry in _omissions(checks) if entry.get("product") == "matrix")
    assert omission.get("reason") == matrix_status
    assert omission.get("matrix_id") == matrix.id


@pytest.mark.parametrize("damage", ["missing_artifact", "hash_error"])
def test_report_artifact_damage_never_falls_back_to_older_ready_report(
    client: httpx.Client, corpus: list[pathlib.Path], live_server, damage: str
) -> None:
    project, (document_id,) = _parsed_project(client, corpus, 1)
    project_id = project["id"]
    evidence_id = _evidence(client, project_id, document_id)[0]["evidence_id"]
    now = dt.datetime.now(dt.UTC)
    older_same_focus = _add_report(
        live_server,
        project_id=project_id,
        document_id=document_id,
        focus="同一焦点",
        created_at=now - dt.timedelta(hours=2),
        evidence_ids=[evidence_id],
    )
    other_focus = _add_report(
        live_server,
        project_id=project_id,
        document_id=document_id,
        focus="另一个焦点",
        created_at=now - dt.timedelta(hours=3),
        evidence_ids=[evidence_id],
    )

    artifact_id: str | None
    expected_reason: str
    if damage == "missing_artifact":
        artifact_id = f"art_review_missing_{new_id('t')[-6:]}"
        expected_reason = "artifact_missing"
    else:
        settings = live_server["settings"]
        path = settings.projects_dir / project_id / "artifacts" / f"{new_id('art')}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"document_id": document_id, "sections": [], "key_quotes": []}), encoding="utf-8")
        artifact_id, _, _ = _create_artifact(
            live_server,
            project_id,
            kind="report",
            content={},
            digest="0" * 64,
            path=path,
        )
        expected_reason = "artifact_unavailable"
    newer_same_focus = _add_report(
        live_server,
        project_id=project_id,
        document_id=document_id,
        focus="同一焦点",
        created_at=now,
        artifact_id=artifact_id,
        evidence_ids=[evidence_id],
    )

    body, payload = _export(client, project_id)
    checks = body["checks"]
    assert checks["ok"] is True, checks["issues"]
    assert [entry["report_id"] for entry in payload["reports"]] == [other_focus]
    assert older_same_focus not in {entry["report_id"] for entry in payload["reports"]}
    assert newer_same_focus not in {entry["report_id"] for entry in payload["reports"]}
    assert any(
        entry.get("product") == "report"
        and entry.get("reason") == expected_reason
        and entry.get("report_id") == newer_same_focus
        for entry in _omissions(checks)
    )
