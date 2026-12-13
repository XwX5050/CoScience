"""Card/matrix cache validity closure.

The old generation path hashed the supplier response ``model_id`` and its own
``prompt_hash`` into ``validity_key``, while the task reuse check hashed the
artefact's stored ``prompt_hash`` again. That made staleness self-consistent:
changing the current schema, prompt or configured model could still reuse the
old artefact, and a response model id that differed from the configured request
model made an otherwise identical rerun look stale.

These tests lock the unified contract:

- ``validity_key`` is computed from the CURRENT stage fingerprint (current
  generation-contract prompt + current stage schema + explicit extraction/logic version),
  the CURRENT configured request model and the live research-profile hash;
- the supplier response model id and prompt hash stay provenance columns only;
- legacy projects without a ``ResearchProfile`` row use the same Project-field
  fallback for generation and for reuse checks;
- unchanged inputs still reuse without a model call.
"""

from __future__ import annotations

import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import Matrix, PaperCard, Project, ResearchProfile
from app.services.analysis import SUMMARY_SLOTS, generate_matrix, generate_paper_card
from app.services.tasks import TaskRunner
from app.services.validity import current_profile_hash
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

REQUEST_MODEL = "gpt-4o"
RESPONSE_MODEL = "gpt-4o-2024-08-06"


class _ValidityGateway:
    """Deterministic card/matrix model with a configurable response model id."""

    def __init__(self, settings: Settings, *, response_model: str = RESPONSE_MODEL) -> None:
        self.settings = settings
        self.response_model = response_model
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        if stage == "paper_card":
            self.card_calls += 1
            keys = [field["key"] for field in payload["template"]["fields"]]
            return {
                "_meta": {
                    "model_id": self.response_model,
                    "prompt_hash": f"response-prompt-hash-{stage}",
                    "provider_mode": "mock",
                    "model_call_id": f"mc-card-{self.card_calls}",
                },
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for slot in SUMMARY_SLOTS
                ],
                "template_fields": [
                    {"key": key, "text": f"{key} 的提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for key in keys
                ],
            }
        self.matrix_calls += 1
        documents = payload.get("documents", [])
        dimensions = [item["key"] for item in payload.get("dimensions", [])]
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimensions:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{document['paper_no']} 在 {key} 的观点。",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        return {
            "_meta": {
                "model_id": self.response_model,
                "prompt_hash": f"response-prompt-hash-{stage}",
                "provider_mode": "mock",
                "model_call_id": f"mc-matrix-{self.matrix_calls}",
            },
            "schema_version": "1.0",
            "dimensions": dimensions,
            "cells": cells,
            "difference_groups": [],
        }


    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        if contract.stage == "paper_card":
            self.card_calls += 1
            keys = [field["key"] for field in payload["template"]["fields"]]
            raw = {
                "_meta": {
                    "model_id": self.response_model,
                    "prompt_hash": "response-prompt-hash-paper_card",
                    "provider_mode": "mock",
                    "model_call_id": f"mc-card-{self.card_calls}",
                },
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct", "verification_note": ""}
                    for slot in SUMMARY_SLOTS
                ],
                **{
                    field: [{"text": f"{field} 的内容。", "evidence_ids": aliases[:1], "statement_type": "direct", "verification_note": ""}]
                    for field in (
                        "background_and_problem",
                        "core_contribution",
                        "theoretical_framework",
                        "methods",
                        "sample_and_data",
                        "main_results",
                        "conclusions",
                        "limitations",
                        "applicability",
                    )
                },
                "template_fields": [
                    {"key": key, "text": f"{key} 的提取。", "evidence_ids": aliases[:1], "statement_type": "direct", "verification_note": ""}
                    for key in keys
                ],
            }
            return card_group_arguments(raw, group, payload)
        if group["kind"] == "cells":
            if not self._matrix_generation_open:
                self.matrix_calls += 1
                self._matrix_generation_open = True
        else:
            self._matrix_generation_open = False
        self.matrix_group_calls += 1
        documents = payload.get("documents", [])
        dimensions = [item["key"] for item in payload.get("dimensions", [])]
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimensions:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{document['paper_no']} 在 {key} 的观点。",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        raw = {
            "_meta": {
                "model_id": self.response_model,
                "prompt_hash": "response-prompt-hash-matrix",
                "provider_mode": "mock",
                "model_call_id": f"mc-matrix-{self.matrix_calls}",
            },
            "schema_version": "1.0",
            "dimensions": dimensions,
            "cells": cells,
            "difference_groups": [],
        }
        return matrix_group_arguments(raw, group)

def _project(client: httpx.Client, name: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": name,
            "research_direction": "反馈与学习效果",
            "research_question": "反馈如何影响学习？",
            "purpose": "综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _parsed_document(client: httpx.Client, project_id: str, corpus, index: int = 0) -> str:
    imported = import_corpus(client, project_id, [corpus[index]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_id


def _settings(tmp_path: pathlib.Path) -> Settings:
    return Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model=REQUEST_MODEL,
        task_deadline_seconds=120,
    )


async def _generate_card(
    db,
    gateway: _ValidityGateway,
    project_id: str,
    document_id: str,
) -> dict[str, Any]:
    return await generate_paper_card(db, gateway, project_id=project_id, document_id=document_id)


async def _generate_matrix(
    db,
    gateway: _ValidityGateway,
    project_id: str,
    document_ids: list[str],
) -> dict[str, Any]:
    return await generate_matrix(db, gateway, project_id=project_id, document_ids=document_ids)


# ---------------------------------------------------------------------------
# current stage fingerprint: only the live schema / system prompt invalidates
# ---------------------------------------------------------------------------


async def test_card_reuse_follows_current_stage_schema_and_system_prompt(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "卡片阶段指纹")
    document_id = _parsed_document(client, project["id"], corpus)
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings, response_model=REQUEST_MODEL)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)
    await _generate_card(db, gateway, project["id"], document_id)

    assert runner._card_reusable(document_id)[0] is True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.validity.stage_fingerprint", lambda stage: f"{stage}-stage-a")
        assert runner._card_reusable(document_id)[0] is False, "当前 paper_card 契约变化必须让旧卡片失效"
    assert runner._card_reusable(document_id)[0] is True, "撤销变更后应恢复可复用"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.validity.stage_fingerprint", lambda stage: f"{stage}-stage-b")
        assert runner._card_reusable(document_id)[0] is False, "当前 paper_card schema 变化必须让旧卡片失效"
    assert runner._card_reusable(document_id)[0] is True


async def test_matrix_reuse_follows_current_stage_schema_and_system_prompt(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "矩阵阶段指纹")
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(2)]
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings, response_model=REQUEST_MODEL)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)
    for document_id in document_ids:
        await _generate_card(db, gateway, project["id"], document_id)
    await _generate_matrix(db, gateway, project["id"], document_ids)

    assert runner._matrix_reusable(project["id"], document_ids)[0] is True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.validity.stage_fingerprint", lambda stage: f"{stage}-stage-a")
        assert runner._matrix_reusable(project["id"], document_ids)[0] is False, "当前 matrix 契约变化必须让旧矩阵失效"
    assert runner._matrix_reusable(project["id"], document_ids)[0] is True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.validity.stage_fingerprint", lambda stage: f"{stage}-stage-b")
        assert runner._matrix_reusable(project["id"], document_ids)[0] is False, "当前 matrix schema 变化必须让旧矩阵失效"
    assert runner._matrix_reusable(project["id"], document_ids)[0] is True


# ---------------------------------------------------------------------------
# request model vs supplier response model
# ---------------------------------------------------------------------------


async def test_card_reuses_when_response_model_differs_from_request_model(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "卡片请求响应模型")
    document_id = _parsed_document(client, project["id"], corpus)
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings, response_model=RESPONSE_MODEL)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)
    await _generate_card(db, gateway, project["id"], document_id)

    with db.session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
        ).scalar_one()
        assert card.model_id == RESPONSE_MODEL, "响应模型只作为 provenance 记录"
        assert card.prompt_hash == "response-prompt-hash-paper_card"
        assert card.validity_key

    reusable, expected_key = runner._card_reusable(document_id)
    assert reusable is True, "配置 gpt-4o、响应 gpt-4o-2024... 的相同输入必须复用"
    assert expected_key
    with db.session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
        ).scalar_one()
        assert card.validity_key == expected_key
        # Provenance columns are not inputs to the reuse decision: even when
        # they differ from the current request/config, the card stays reusable.
        card.prompt_hash = "edited-provenance-only"
        card.model_id = "another-served-model"
    assert runner._card_reusable(document_id)[0] is True, "旧卡片自身 prompt_hash/model_id 只作 provenance"


async def test_matrix_reuses_when_response_model_differs_from_request_model(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "矩阵请求响应模型")
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(2)]
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings, response_model=RESPONSE_MODEL)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)
    for document_id in document_ids:
        await _generate_card(db, gateway, project["id"], document_id)
    await _generate_matrix(db, gateway, project["id"], document_ids)

    with db.session() as session:
        matrix = session.execute(select(Matrix).where(Matrix.project_id == project["id"], Matrix.is_current.is_(True))).scalar_one()
        assert matrix.model_id == RESPONSE_MODEL
        assert matrix.prompt_hash == "response-prompt-hash-matrix"

    reusable, expected_key = runner._matrix_reusable(project["id"], document_ids)
    assert reusable is True, "响应模型 id 不得让矩阵失效"
    assert expected_key
    with db.session() as session:
        matrix = session.execute(select(Matrix).where(Matrix.project_id == project["id"], Matrix.is_current.is_(True))).scalar_one()
        assert matrix.validity_key == expected_key
        matrix.prompt_hash = "edited-provenance-only"
        matrix.model_id = "another-served-model"
    assert runner._matrix_reusable(project["id"], document_ids)[0] is True, "旧矩阵自身 prompt_hash/model_id 只作 provenance"


# ---------------------------------------------------------------------------
# legacy project without ResearchProfile
# ---------------------------------------------------------------------------


async def test_legacy_project_profile_fallback_is_shared_by_generation_and_reuse(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "旧库 profile 回退")
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(2)]
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)

    with db.session() as session:
        for profile in session.execute(
            select(ResearchProfile).where(ResearchProfile.project_id == project["id"])
        ).scalars():
            session.delete(profile)
    with db.session() as session:
        assert session.execute(
            select(ResearchProfile).where(ResearchProfile.project_id == project["id"])
        ).scalars().first() is None
        project_row = session.get(Project, project["id"])
        assert project_row is not None
        expected_profile_hash = current_profile_hash(session, project["id"])
        assert expected_profile_hash, "旧库项目必须从 Project 字段计算 profile hash"

    for document_id in document_ids:
        await _generate_card(db, gateway, project["id"], document_id)
    await _generate_matrix(db, gateway, project["id"], document_ids)

    with db.session() as session:
        cards = list(
            session.execute(
                select(PaperCard).where(PaperCard.document_id.in_(document_ids), PaperCard.is_current.is_(True))
            ).scalars()
        )
        assert len(cards) == len(document_ids)
        assert all(card.research_profile_hash == expected_profile_hash for card in cards)

    for document_id in document_ids:
        reusable, _expected = runner._card_reusable(document_id)
        assert reusable is True, "legacy profile 的生成与复用必须使用同一回退"
    reusable_matrix, _expected_matrix = runner._matrix_reusable(project["id"], document_ids)
    assert reusable_matrix is True, "legacy profile 的矩阵生成与复用必须一致"


# ---------------------------------------------------------------------------
# normal identical input still reuses
# ---------------------------------------------------------------------------


async def test_identical_inputs_still_reuse_card_and_matrix(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    project = _project(client, "相同输入复用")
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(2)]
    settings = _settings(tmp_path)
    gateway = _ValidityGateway(settings, response_model=REQUEST_MODEL)
    db = live_server["app"].state.db
    runner = TaskRunner(db, settings, gateway)
    for document_id in document_ids:
        await _generate_card(db, gateway, project["id"], document_id)
    await _generate_matrix(db, gateway, project["id"], document_ids)

    for document_id in document_ids:
        assert runner._card_reusable(document_id)[0] is True
    assert runner._matrix_reusable(project["id"], document_ids)[0] is True

    # A second identical matrix build is pure local reuse: no new model call,
    # and the rebuilt matrix remains reusable under the same contract.
    again = await _generate_matrix(db, gateway, project["id"], document_ids)
    assert gateway.matrix_calls == 1, "相同输入不得多消耗矩阵模型调用"
    assert again["status"] == "complete"
    assert again["model_call_id"] is None
    assert runner._matrix_reusable(project["id"], document_ids)[0] is True
    reusable, expected = runner._card_reusable(document_ids[0])
    assert reusable is True
    with db.session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == document_ids[0], PaperCard.is_current.is_(True))
        ).scalar_one()
        assert card.validity_key == expected
    assert gateway.card_calls >= 2  # grouped cards: several calls per document
    assert gateway.matrix_calls == 1
