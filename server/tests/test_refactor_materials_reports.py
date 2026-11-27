"""Focused regressions for materials/report cache identity and persistence.

Covers the compatibility refactor of ``app.services.materials``:
- Report.focus is normalized once for writes, cache identity and GET restore;
- relevance is a response filter only (never rewrites the model rating, never
  silently ignored on cache reuse);
- missing cards/sections and wrong document ids are MODEL_SCHEMA_VIOLATION and
  never leave a ready report/artifact;
- soft-deleted documents cannot generate reports;
- identity/artifact helpers keep the existing artifact key/identity formats.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import pathlib

import httpx
import pytest
from sqlalchemy import func, select

from app.ids import new_id
from app.llm.gateway import SYSTEM_PROMPT
from app.models import Artifact, ModelCall, Report
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str = "材料与报告重构项目") -> dict:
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


def _parsed_project(client: httpx.Client, corpus, count: int = 1) -> tuple[dict, list[str]]:
    project = _project(client)
    imported = import_corpus(client, project["id"], corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, document_ids


def _call_count(db, project_id: str, stage: str) -> int:
    with db.session() as session:
        return int(
            session.execute(
                select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project_id, ModelCall.stage == stage)
            ).scalar()
            or 0
        )


def _meta() -> dict:
    return {"model_id": "fake", "prompt_hash": "fake", "provider_mode": "mock", "model_call_id": "mc-fake"}


def _material_cards(payload: dict, *, levels: list[str | None], document_id: str | None = None) -> list[dict]:
    document = payload["documents"][0]
    aliases = [item["alias"] for item in document["evidence"]]
    cards = []
    for index, level in enumerate(levels):
        card = {
            "document_id": document_id or document["document_id"],
            "paper_no": document["paper_no"],
            "relevance": f"card-{index}",
            "usable_content": [{"text": f"可用内容 {index}", "evidence_ids": [aliases[index % len(aliases)]]}],
            "purpose": "实验设计",
            "boundary": "仅限原样本",
            "deep_read": "方法部分",
        }
        if level is not None:
            card["relevance_level"] = level
        cards.append(card)
    return cards


def _report_sections(payload: dict) -> list[dict]:
    alias = payload["evidence"][0]["alias"]
    return [
        {
            "key": "research_question",
            "title": "研究问题",
            "origin": "source_statement",
            "paragraphs": [{"text": "研究问题引文。", "evidence_ids": [alias]}],
        }
    ]


# ---------------------------------------------------------------------------
# 1) focus normalization across write / identity / GET
# ---------------------------------------------------------------------------


def test_report_focus_is_normalized_for_write_identity_and_restore(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    db = live_server["app"].state.db

    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "  方法与局限  "})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["reused"] is False

    with db.session() as session:
        row = session.execute(select(Report).where(Report.id == body["report_id"])).scalar_one()
        assert row.focus == "方法与局限"
        artifact = session.execute(select(Artifact).where(Artifact.id == body["artifact_id"])).scalar_one()
        assert artifact.key == f"{document_id}\x1f方法与局限"

    restored = client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "方法与局限"})
    assert restored.status_code == 200, restored.text
    assert restored.json()["report_id"] == body["report_id"]
    assert restored.json()["focus"] == "方法与局限"

    restored_with_spaces = client.get(
        f"/api/v1/documents/{document_id}/reports/current", params={"focus": "  方法与局限  "}
    )
    assert restored_with_spaces.status_code == 200, restored_with_spaces.text
    assert restored_with_spaces.json()["report_id"] == body["report_id"]

    repeated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "方法与局限"})
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["report_id"] == body["report_id"]
    assert repeated.json()["reused"] is True
    assert _call_count(db, project["id"], "report") == 1


# ---------------------------------------------------------------------------
# 2) relevance: response filter, cache re-use, original model rating kept
# ---------------------------------------------------------------------------


def test_relevance_filters_response_without_rewriting_model_rating(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    calls = 0

    async def model_with_levels(**kwargs):
        nonlocal calls
        calls += 1
        payload = kwargs["payload"]
        return {
            "_meta": _meta(),
            "schema_version": "1.0",
            "cards": _material_cards(payload, levels=[None, "high"]),
            "summary": {
                "text": "汇总。",
                "evidence_ids": [payload["documents"][0]["evidence"][0]["alias"]],
            },
            "challenges": [],
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", model_with_levels)

    first = client.post(f"/api/v1/projects/{project['id']}/materials", json={"relevance": "high"})
    assert first.status_code == 200, first.text
    assert first.json()["reused"] is False
    assert calls == 1
    first_cards = first.json()["content"]["cards"]
    assert [card["relevance"] for card in first_cards] == ["card-1"]

    stored = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert stored.status_code == 200, stored.text
    by_marker = {card["relevance"]: card for card in stored.json()["content"]["cards"]}
    assert by_marker["card-0"].get("relevance_level", "unrated") == "unrated"
    assert by_marker["card-1"]["relevance_level"] == "high"

    filtered_low = client.post(f"/api/v1/projects/{project['id']}/materials", json={"relevance": "low"})
    assert filtered_low.status_code == 200, filtered_low.text
    assert filtered_low.json()["reused"] is True
    assert filtered_low.json()["content"]["cards"] == []
    assert calls == 1, "relevance filtering must not trigger a new model call"

    restored_high = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "high"})
    assert restored_high.status_code == 200, restored_high.text
    assert [card["relevance"] for card in restored_high.json()["content"]["cards"]] == ["card-1"]

    restored_unrated = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "unrated"})
    assert restored_unrated.status_code == 200, restored_unrated.text
    assert [card["relevance"] for card in restored_unrated.json()["content"]["cards"]] == ["card-0"]


# ---------------------------------------------------------------------------
# 3) malformed model structures never survive as ready output
# ---------------------------------------------------------------------------


def test_materials_without_cards_is_schema_violation_and_writes_no_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)

    async def missing_cards(**kwargs):
        payload = kwargs["payload"]
        return {
            "_meta": _meta(),
            "schema_version": "1.0",
            "summary": {
                "text": "只有汇总。",
                "evidence_ids": [payload["documents"][0]["evidence"][0]["alias"]],
            },
            "challenges": [],
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", missing_cards)
    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


def test_materials_card_with_foreign_document_id_is_schema_violation(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)

    async def foreign_document(**kwargs):
        payload = kwargs["payload"]
        cards = _material_cards(payload, levels=["high"], document_id="doc_not_in_project")
        for card in cards:
            card["usable_content"] = []
        return {
            "_meta": _meta(),
            "schema_version": "1.0",
            "cards": cards,
            "summary": {
                "text": "汇总。",
                "evidence_ids": [payload["documents"][0]["evidence"][0]["alias"]],
            },
            "challenges": [],
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", foreign_document)
    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


def test_report_without_sections_is_schema_violation_without_ready_report(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def missing_sections(**kwargs):
        return {"_meta": _meta(), "schema_version": "1.0", "document_id": document_id, "key_quotes": []}

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", missing_sections)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "结构校验"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.artifact_id is None
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")
            ).scalars()
        )
    assert client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "结构校验"}).status_code == 404


def test_report_with_wrong_document_id_is_schema_violation_without_ready_report(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def wrong_document(**kwargs):
        payload = kwargs["payload"]
        return {
            "_meta": _meta(),
            "schema_version": "1.0",
            "document_id": "doc_from_another_paper",
            "sections": _report_sections(payload),
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", wrong_document)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "文档归属"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.artifact_id is None
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")
            ).scalars()
        )


def test_materials_card_with_non_list_evidence_ids_is_schema_violation(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)

    async def malformed_evidence_ids(**kwargs):
        payload = kwargs["payload"]
        cards = _material_cards(payload, levels=["high"])
        cards[0]["usable_content"] = [{"text": "证据字段不是列表。", "evidence_ids": "E1"}]
        return {
            "_meta": _meta(),
            "schema_version": "1.0",
            "cards": cards,
            "summary": {
                "text": "汇总。",
                "evidence_ids": [payload["documents"][0]["evidence"][0]["alias"]],
            },
            "challenges": [],
        }

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", malformed_evidence_ids)
    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


def test_report_paragraph_with_non_list_evidence_ids_is_schema_violation(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def malformed_evidence_ids(**kwargs):
        payload = kwargs["payload"]
        sections = _report_sections(payload)
        sections[0]["paragraphs"][0]["evidence_ids"] = "E1"
        return {"_meta": _meta(), "schema_version": "1.0", "document_id": document_id, "sections": sections}

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_json", malformed_evidence_ids)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "证据字段结构"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MODEL_SCHEMA_VIOLATION"
    with live_server["app"].state.db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.artifact_id is None


# ---------------------------------------------------------------------------
# 4) soft-deleted documents cannot generate reports
# ---------------------------------------------------------------------------


def test_soft_deleted_document_cannot_generate_report(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    deleted = client.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code in (200, 204), deleted.text

    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "删除后"})
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"
    with live_server["app"].state.db.session() as session:
        assert not list(session.execute(select(Report).where(Report.document_id == document_id)).scalars())
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")
            ).scalars()
        )
    assert _call_count(live_server["app"].state.db, project["id"], "report") == 0


# ---------------------------------------------------------------------------
# 5) refactor entry points: identity stability + atomic artifact store
# ---------------------------------------------------------------------------


def test_identity_helpers_keep_artifact_keys_and_identity_format() -> None:
    from app.services.materials_reports.identity import (
        MATERIALS_LOGIC_VERSION,
        RELEVANCE_LEVELS,
        REPORT_LOGIC_VERSION,
        materials_identity,
        materials_input_key,
        normalize_focus,
        report_identity,
        report_key,
    )

    assert (MATERIALS_LOGIC_VERSION, REPORT_LOGIC_VERSION) == ("1", "1")
    assert RELEVANCE_LEVELS == ("high", "medium", "low", "unrated")
    assert normalize_focus("  方法与局限  ") == "方法与局限"
    assert normalize_focus(None) == ""

    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()
    expected_report = "\x1e".join(
        [
            "report",
            "1",
            prompt_hash,
            "model-x",
            "doc-x",
            hashlib.sha256("方法与局限".encode()).hexdigest(),
            "evidence-digest",
        ]
    )
    assert report_identity(document_id="doc-x", focus=" 方法与局限 ", evidence_digest="evidence-digest", model_id="model-x") == expected_report
    assert report_key("doc-x", " 方法与局限 ") == "doc-x\x1f方法与局限"

    expected_materials = "\x1e".join(
        [
            "materials",
            "1",
            prompt_hash,
            "model-x",
            hashlib.sha256("\x1f".join(["方向", "问题", "目的"]).encode()).hexdigest(),
            hashlib.sha256("\x1f".join(["doc-a", "doc-b"]).encode()).hexdigest(),
            "evidence-digest",
        ]
    )
    assert (
        materials_identity(
            direction=" 方向 ",
            question=" 问题 ",
            purpose=" 目的 ",
            document_ids=["doc-b", "doc-a"],
            evidence_digest="evidence-digest",
            model_id="model-x",
        )
        == expected_materials
    )
    assert materials_input_key(" 方向 ", " 问题 ", " 目的 ", ["doc-b", "doc-a"]) == hashlib.sha256(
        "\x1f".join(["方向", "问题", "目的", "doc-a", "doc-b"]).encode()
    ).hexdigest()


def test_artifact_store_writes_atomically_and_rejects_tampered_content(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    from app.services.materials_reports import artifacts as store

    project, _ = _parsed_project(client, corpus)
    settings = live_server["app"].state.settings
    content = {"cards": [{"document_id": "doc-x", "relevance": "A"}]}
    path, digest, name = store.write_artifact(settings, project["id"], "materials", content)
    target = pathlib.Path(path)
    assert target.is_file()
    assert target.name.startswith("materials_") and target.name.endswith(".json")
    assert hashlib.sha256(target.read_text(encoding="utf-8").encode()).hexdigest() == digest
    directory = store.artifact_dir(settings, project["id"])
    assert not list(directory.glob("*.tmp"))

    with live_server["app"].state.db.session() as session:
        artifact = Artifact(
            id=new_id("art"),
            project_id=project["id"],
            kind="materials",
            key="key",
            path=path,
            content_hash=digest,
            validity_key="validity",
            is_current=True,
        )
        session.add(artifact)
        session.flush()
        assert store.load_artifact_json(session, artifact, project_id=project["id"], kind="materials") == content
        assert store.load_artifact_json(session, artifact, project_id="other-project", kind="materials") is None
        assert store.load_artifact_json(session, artifact, project_id=project["id"], kind="report") is None
        target.write_text(json.dumps({"cards": []}), encoding="utf-8")
        assert store.load_artifact_json(session, artifact, project_id=project["id"], kind="materials") is None

    before = set(directory.iterdir())

    def fail_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(store.os, "replace", fail_replace)
    with pytest.raises(OSError):
        store.write_artifact(settings, project["id"], "report", {"sections": []})
    monkeypatch.undo()
    assert set(directory.iterdir()) == before


def test_public_materials_report_entrypoints_keep_their_signatures() -> None:
    from app.services import materials

    assert materials.RELEVANCE_LEVELS == ("high", "medium", "low", "unrated")
    extract = inspect.signature(materials.extract_materials).parameters
    assert list(extract) == [
        "db",
        "gateway",
        "settings",
        "project_id",
        "direction",
        "question",
        "purpose",
        "document_ids",
        "relevance",
        "run_id",
        "task_step_id",
    ]
    assert extract["relevance"].default is None
    assert extract["document_ids"].default is None
    current = inspect.signature(materials.current_materials).parameters
    assert list(current) == ["session", "project_id", "direction", "question", "purpose", "document_ids", "model_id"]
    assert current["model_id"].default == ""
    report = inspect.signature(materials.generate_report).parameters
    assert list(report) == ["db", "gateway", "settings", "project_id", "document_id", "focus"]
    assert report["focus"].default == ""
    report_current = inspect.signature(materials.current_report).parameters
    assert list(report_current) == ["session", "document_id", "focus", "model_id"]
    assert report_current["model_id"].default == ""
