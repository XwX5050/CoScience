"""Stage A/B smoke: handshake, bootstrap, import, parse, page geometry, range reads."""

from __future__ import annotations

import pathlib

import httpx

from app.parsing.block_semantics import BLOCK_TYPES
from tests.conftest import import_corpus, wait_task


def test_health_is_public_but_api_requires_token(live_server) -> None:
    base = live_server["base"]
    assert httpx.get(f"{base}/health", timeout=5).status_code == 200
    response = httpx.get(f"{base}/api/v1/bootstrap", timeout=5)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "SIDECAR_UNAUTHORIZED"
    assert body["message"]


def test_invalid_origin_rejected(live_server) -> None:
    response = httpx.get(
        f"{live_server['base']}/api/v1/bootstrap",
        headers={"Origin": "https://evil.example", "X-CoScience-Token": live_server["token"]},
        timeout=5,
    )
    assert response.status_code == 403
    assert response.json()["code"] == "INVALID_ORIGIN"


def test_bootstrap_shape(client: httpx.Client) -> None:
    response = client.get("/api/v1/bootstrap")
    assert response.status_code == 200
    body = response.json()
    assert body["model_mode"] == "mock"
    assert "SIDECAR_UNAUTHORIZED" in body["errors"]
    assert body["parser_version"]


def test_settings_reports_the_active_parser(client: httpx.Client) -> None:
    response = client.get("/api/v1/settings")

    assert response.status_code == 200
    assert response.json()["parser"] == "mineru"


def test_import_parse_and_geometry(client: httpx.Client, project: dict, corpus: list[pathlib.Path]) -> None:
    result = import_corpus(client, project["id"], corpus[:1])
    assert result["imported"] == 1
    document = result["files"][0]
    assert document["status"] == "imported"
    assert len(document["sha256"]) == 64

    duplicate = import_corpus(client, project["id"], corpus[:1])
    assert duplicate["files"][0]["status"] == "duplicate"

    analyze = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document["document_id"]]})
    assert analyze.status_code == 202, analyze.text
    task = wait_task(client, analyze.json()["task_id"], timeout=120)
    assert task["state"] in ("complete", "partial"), task
    assert any(step["stage"] == "parse" and step["state"] == "succeeded" for step in task["steps"])

    detail = client.get(f"/api/v1/documents/{document['document_id']}").json()
    assert detail["status"] in ("parsed", "analyzed")
    assert detail["page_count"] >= 1
    assert detail["card"] is not None
    assert len(detail["summary"]) == 5
    assert [s["slot"] for s in detail["summary"]] == ["problem", "method", "data", "result", "conclusion_limit"]

    page = client.get(f"/api/v1/documents/{document['document_id']}/pages/0")
    assert page.status_code == 200
    payload = page.json()
    assert payload["blocks"], "expected text blocks"
    for block in payload["blocks"]:
        assert len(block["bbox"]) == 4
        assert all(0.0 <= v <= 1.0 for v in block["bbox"])
        assert block["block_type"] in BLOCK_TYPES
    assert payload["text_source"] == "mineru_native"

    ranged = client.get(f"/api/v1/documents/{document['document_id']}/file", headers={"Range": "bytes=0-99"})
    assert ranged.status_code == 206
    assert ranged.headers["content-range"].startswith("bytes 0-99/")
    assert ranged.content.startswith(b"%PDF")


def test_import_rejects_non_pdf(client: httpx.Client, project: dict) -> None:
    files = [("files", ("fake.pdf", b"not a pdf", "application/pdf"))]
    response = client.post(f"/api/v1/projects/{project['id']}/imports", files=files)
    assert response.status_code == 200
    assert response.json()["files"][0]["status"] == "failed"
    assert response.json()["files"][0]["error"]["code"] == "PDF_CORRUPTED"
