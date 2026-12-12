"""Round-4 review: matrix carry validity, document scope and snapshot safety.

These tests close the gap between "carried cells" and "the current model /
stage fingerprint / profile / document set". A previous matrix may be rebuilt
without a model call when its stored ``validity_key`` still matches the current
non-template inputs and every current active (document, dimension) pair has a
signature-identical carried cell; a stale matrix qualifies, a partial one does
not. Model/prompt/profile changes must clear carried cells instead of stamping
old outputs as valid for the new contract.
"""

from __future__ import annotations

import copy
import pathlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.ids import new_id
from app.models import (
    Claim,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    PaperCard,
    ResearchProfile,
    Template,
)
from app.services import matrices as matrices_module
from app.services.analysis import SUMMARY_SLOTS, generate_matrix, generate_paper_card
from app.services.validity import matrix_validity_key
from app.services.views import matrix_view
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

MODEL_A = "matrix-model-a"
MODEL_B = "matrix-model-b"


class _RecordingGateway:
    """Deterministic card/matrix gateway with a settable model and text tag."""

    def __init__(self, settings: Settings | None = None, *, tag: str = "v1") -> None:
        self.settings = settings
        self.tag = tag
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False
        self.matrix_dimensions: list[list[str]] = []
        self.matrix_document_ids: list[set[str]] = []

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        if stage == "paper_card":
            self.card_calls += 1
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            keys = [field["key"] for field in payload["template"]["fields"]]
            return {
                "_meta": {
                    "model_id": self.settings.llm_model if self.settings else "card-fake",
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
                    {
                        "key": key,
                        "text": f"{key} 的卡片提取。",
                        "evidence_ids": aliases[:1],
                        "statement_type": "direct",
                    }
                    for key in keys
                ],
            }
        self.matrix_calls += 1
        dimensions = [item["key"] for item in payload.get("dimensions", [])]
        documents = payload.get("documents", [])
        self.matrix_dimensions.append(dimensions)
        self.matrix_document_ids.append({document["document_id"] for document in documents})
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimensions:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{self.tag}-{self.matrix_calls}-{document['paper_no']}-{key}",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        return {
            "_meta": {
                "model_id": self.settings.llm_model if self.settings else "matrix-fake",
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
        if contract.stage == "paper_card":
            self.card_calls += 1
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            keys = [field["key"] for field in payload["template"]["fields"]]
            raw = {
                "_meta": {
                    "model_id": self.settings.llm_model if self.settings else "card-fake",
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
                    {"key": key, "text": f"{key} 的卡片提取。", "evidence_ids": aliases[:1], "statement_type": "direct", "verification_note": ""}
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
        dimensions = [item["key"] for item in payload.get("dimensions", [])]
        documents = payload.get("documents", [])
        self.matrix_dimensions.append(dimensions)
        self.matrix_document_ids.append({document["document_id"] for document in documents})
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimensions:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{self.tag}-{self.matrix_calls}-{document['paper_no']}-{key}",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        groups = []
        raw = {
            "_meta": {
                "model_id": self.settings.llm_model if self.settings else "matrix-fake",
                "prompt_hash": "response-prompt-hash-matrix",
                "provider_mode": "mock",
                "model_call_id": f"mc-matrix-{self.matrix_calls}",
            },
            "schema_version": "1.0",
            "dimensions": dimensions,
            "cells": cells,
            "difference_groups": groups,
        }
        return matrix_group_arguments(raw, group)


def _settings(tmp_path: pathlib.Path, model: str = MODEL_A) -> Settings:
    return Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model=model,
        task_deadline_seconds=120,
    )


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


def _parsed_document(client: httpx.Client, project_id: str, corpus, index: int) -> str:
    imported = import_corpus(client, project_id, [corpus[index]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_id


async def _prepare(
    client: httpx.Client,
    live_server,
    corpus,
    tmp_path: pathlib.Path,
    *,
    name: str,
    count: int = 2,
    model: str = MODEL_A,
) -> dict[str, Any]:
    project = _project(client, name)
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(count)]
    gateway = _RecordingGateway(_settings(tmp_path, model))
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)
    return {"project": project, "documents": document_ids, "gateway": gateway, "db": db, "tmp_path": tmp_path}


async def _matrix(env: dict[str, Any]) -> dict[str, Any]:
    return await generate_matrix(
        env["db"],
        env["gateway"],
        project_id=env["project"]["id"],
        document_ids=env["documents"],
    )


def _view(client: httpx.Client, matrix_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/matrices/{matrix_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _verify_all_cells(db, matrix_id: str) -> dict[tuple[str, str], tuple[str | None, str]]:
    snapshot: dict[tuple[str, str], tuple[str | None, str]] = {}
    with db.session() as session:
        for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)).scalars():
            cell.review_state = "verified"
            snapshot[(cell.document_id, cell.dimension_key)] = (cell.claim_id, cell.text)
    return snapshot


def _add_card_version(db, document_id: str, mutate=None) -> int:
    """Create a newer current card version, optionally changing its fields."""
    with db.session() as session:
        current = session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
            .order_by(PaperCard.artifact_version.desc())
        ).scalars().first()
        assert current is not None
        fields_json = copy.deepcopy(current.fields_json)
        if mutate is not None:
            mutate(fields_json)
        version = int(
            session.execute(select(func.max(PaperCard.artifact_version)).where(PaperCard.document_id == document_id)).scalar()
            or 0
        ) + 1
        session.execute(PaperCard.__table__.update().where(PaperCard.document_id == document_id).values(is_current=False))
        session.add(
            PaperCard(
                id=new_id("card"),
                project_id=current.project_id,
                document_id=document_id,
                artifact_version=version,
                fields_json=fields_json,
                research_profile_hash=current.research_profile_hash,
                model_id=current.model_id,
                prompt_hash=current.prompt_hash,
                provider_mode=current.provider_mode,
                validity_key=current.validity_key,
                is_current=True,
            )
        )
    return version


def _template_fields(card: PaperCard) -> dict[str, Any]:
    return dict(card.fields_json.get("template_fields") or {})


def _current_card(db, document_id: str) -> PaperCard:
    with db.session() as session:
        card = session.execute(
            select(PaperCard)
            .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
            .order_by(PaperCard.artifact_version.desc())
        ).scalars().first()
        assert card is not None
        return card


# ---------------------------------------------------------------------------
# validity key normalisation
# ---------------------------------------------------------------------------


def test_matrix_validity_key_deduplicates_document_ids() -> None:
    common = {
        "parser_version": "parser-1",
        "model_id": MODEL_A,
        "profile_hash": "profile-1",
        "template_hash": "template-1",
        "card_versions": {"d1": 1, "d2": 2},
    }
    assert matrix_validity_key(document_ids=["d1", "d1", "d2"], **common) == matrix_validity_key(
        document_ids=["d2", "d1"], **common
    )


# ---------------------------------------------------------------------------
# matrix inputs: model / stage fingerprint / profile
# ---------------------------------------------------------------------------


async def test_model_change_forces_matrix_regeneration(client: httpx.Client, live_server, corpus, tmp_path) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="模型切换矩阵")
    first = await _matrix(env)
    _verify_all_cells(env["db"], first["matrix_id"])
    with env["db"].session() as session:
        first_key = session.get(Matrix, first["matrix_id"]).validity_key
        assert session.get(Matrix, first["matrix_id"]).model_id == MODEL_A

    env["gateway"].settings = _settings(tmp_path, MODEL_B)
    env["gateway"].tag = "model-b"
    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "模型 A 切模型 B 必须重新调用矩阵模型"
    assert second["model_call_id"] == "mc-matrix-2"
    assert second["carried_cells"] == 0, "旧模型的单元格不得作为当前模型的有效结果携带"
    view = _view(client, second["matrix_id"])
    assert all(cell["review_state"] != "verified" for cell in view["cells"])
    assert all(cell["text"].startswith("model-b-") for cell in view["cells"] if cell["stance"] == "reported")
    with env["db"].session() as session:
        matrix = session.get(Matrix, second["matrix_id"])
        assert matrix.model_id == MODEL_B
        assert matrix.validity_key != first_key


async def test_stage_fingerprint_change_forces_matrix_regeneration(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="阶段指纹矩阵")
    first = await _matrix(env)
    _verify_all_cells(env["db"], first["matrix_id"])
    env["gateway"].tag = "stage-b"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "app.services.validity.stage_fingerprint",
            lambda stage: f"{stage}-changed-contract",
        )
        second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "当前阶段指纹变化必须重新调用矩阵模型"
    assert second["model_call_id"] == "mc-matrix-2"
    assert second["carried_cells"] == 0
    view = _view(client, second["matrix_id"])
    assert all(cell["review_state"] != "verified" for cell in view["cells"])
    assert all(cell["text"].startswith("stage-b-") for cell in view["cells"] if cell["stance"] == "reported")


async def test_profile_change_forces_matrix_regeneration(client: httpx.Client, live_server, corpus, tmp_path) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="研究画像矩阵")
    first = await _matrix(env)
    _verify_all_cells(env["db"], first["matrix_id"])
    env["gateway"].tag = "profile-b"

    with env["db"].session() as session:
        profile = session.execute(
            select(ResearchProfile).where(
                ResearchProfile.project_id == env["project"]["id"], ResearchProfile.is_current.is_(True)
            )
        ).scalars().first()
        assert profile is not None
        profile.direction_hash = "changed-profile-hash"

    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "研究画像变化必须重新调用矩阵模型"
    assert second["model_call_id"] == "mc-matrix-2"
    assert second["carried_cells"] == 0
    assert all(cell["review_state"] != "verified" for cell in _view(client, second["matrix_id"])["cells"])


async def test_partial_previous_matrix_is_not_reused_locally(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="不完整旧矩阵")
    first = await _matrix(env)
    with env["db"].session() as session:
        previous = session.get(Matrix, first["matrix_id"])
        assert previous.status == "complete"
        template_id = previous.template_id
        fields = list(session.get(Template, template_id).fields_json)
        previous.status = "partial"

    reordered = client.patch(
        f"/api/v1/templates/{template_id}",
        json={"fields": [*fields[1:], fields[0]]},
    ).json()
    assert reordered["affected"] == {"added": [], "removed": [], "modified": []}

    env["gateway"].tag = "partial-b"
    second = await generate_matrix(
        env["db"],
        env["gateway"],
        project_id=env["project"]["id"],
        document_ids=env["documents"],
        template_id=reordered["id"],
    )

    assert env["gateway"].matrix_calls == 2, "不完整旧矩阵不得纯本地复用"
    assert second["model_call_id"] == "mc-matrix-2"
    assert second["status"] == "complete"


# ---------------------------------------------------------------------------
# document scope
# ---------------------------------------------------------------------------


def test_matrix_view_scopes_documents_to_its_project(client: httpx.Client, live_server, corpus) -> None:
    project_a = _project(client, "矩阵视图甲")
    project_b = _project(client, "矩阵视图乙")
    doc_a = import_corpus(client, project_a["id"], [corpus[0]])["files"][0]["document_id"]
    doc_b = import_corpus(client, project_b["id"], [corpus[1]])["files"][0]["document_id"]
    db = live_server["app"].state.db
    matrix_id = new_id("mtx")
    with db.session() as session:
        session.add(Matrix(id=matrix_id, project_id=project_a["id"], status="complete", is_current=True))
        session.flush()
        session.add_all(
            [
                MatrixCell(
                    id=new_id("cell"),
                    matrix_id=matrix_id,
                    project_id=project_a["id"],
                    document_id=doc_a,
                    dimension_key="core_claim",
                    text="本项目单元格",
                    stance="reported",
                    review_state="unreviewed",
                    evidence_count=0,
                ),
                MatrixCell(
                    id=new_id("cell"),
                    matrix_id=matrix_id,
                    project_id=project_a["id"],
                    document_id=doc_b,
                    dimension_key="limitation",
                    text="外部项目单元格",
                    stance="reported",
                    review_state="unreviewed",
                    evidence_count=0,
                ),
            ]
        )
    with db.session() as session:
        view = matrix_view(session, matrix_id)
    assert {document["id"] for document in view["documents"]} == {doc_a}


async def test_generate_matrix_excludes_soft_deleted_documents(client: httpx.Client, live_server, corpus, tmp_path) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="软删除矩阵", count=3)
    deleted = env["documents"][2]
    response = client.delete(f"/api/v1/documents/{deleted}")
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] is True

    result = await _matrix(env)

    assert all(ids == set(env["documents"][:2]) for ids in env["gateway"].matrix_document_ids)
    view = _view(client, result["matrix_id"])
    assert result["cells"] == len(env["documents"][:2]) * len(view["dimensions"])
    view = _view(client, result["matrix_id"])
    assert deleted not in {document["id"] for document in view["documents"]}
    assert deleted not in {cell["document_id"] for cell in view["cells"]}


# ---------------------------------------------------------------------------
# card snapshot signatures
# ---------------------------------------------------------------------------


async def test_card_signature_change_recomputes_only_affected_dimension(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="卡片签名变化")
    first = await _matrix(env)
    first_view = _view(client, first["matrix_id"])
    dimensions = [dimension["key"] for dimension in first_view["dimensions"]]
    assert len(dimensions) >= 3
    _verify_all_cells(env["db"], first["matrix_id"])

    changed = dimensions[0]
    card1 = _current_card(env["db"], env["documents"][1])
    original_evidence = _template_fields(card1)[changed][0]["evidence_ids"]

    def change_text(fields_json: dict[str, Any]) -> None:
        fields_json["template_fields"][changed][0]["text"] = "改名后的字段内容"

    def change_evidence(fields_json: dict[str, Any]) -> None:
        with env["db"].session() as session:
            replacement = session.execute(
                select(Evidence.id).where(
                    Evidence.document_id == env["documents"][1],
                    Evidence.state == "active",
                    Evidence.id.not_in(original_evidence),
                )
            ).scalars().first()
        assert replacement, "需要另一条证据来模拟证据变化"
        fields_json["template_fields"][changed][0]["evidence_ids"] = [replacement]

    _add_card_version(env["db"], env["documents"][0], change_text)
    _add_card_version(env["db"], env["documents"][1], change_evidence)
    env["gateway"].tag = "signature-b"
    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2
    assert env["gateway"].matrix_dimensions[-1] == [changed], "只有签名变化的维度需要重算"
    assert second["carried_cells"] == len(env["documents"]) * (len(dimensions) - 1)
    view = _view(client, second["matrix_id"])
    for cell in view["cells"]:
        if cell["dimension_key"] == changed:
            assert cell["review_state"] == "unreviewed"
            assert cell["text"].startswith("signature-b-")
        else:
            assert cell["review_state"] == "verified", cell


async def test_card_version_upgrade_with_identical_signature_keeps_review_state_claim_links(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="卡片版本签名一致")
    first = await _matrix(env)
    snapshot = _verify_all_cells(env["db"], first["matrix_id"])
    target_document = env["documents"][0]
    dimension = "core_claim"
    old_claim_id, old_text = snapshot[(target_document, dimension)]
    assert old_claim_id
    with env["db"].session() as session:
        old_evidence_ids = [
            link.evidence_id
            for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == old_claim_id)).scalars()
        ]
        assert old_evidence_ids
        evidence_by_document = {
            document_id: session.execute(
                select(Evidence.id).where(Evidence.document_id == document_id, Evidence.state == "active")
            ).scalars().first()
            for document_id in env["documents"]
        }
        assert all(evidence_by_document.values())
        group_id = new_id("dg")
        session.add(
            DifferenceGroup(
                id=group_id,
                matrix_id=first["matrix_id"],
                project_id=env["project"]["id"],
                dimension_key=dimension,
                relation="genuine_difference",
                comparability="comparable",
                rationale="需要跨卡片版本保留的差异组",
            )
        )
        for side_no, document_id in enumerate(env["documents"], start=1):
            session.add(
                DifferenceSide(
                    id=new_id("ds"),
                    group_id=group_id,
                    document_id=document_id,
                    side=side_no,
                    position=f"{document_id} 的立场",
                    evidence_ids_json=[evidence_by_document[document_id]],
                )
            )

    version = _add_card_version(env["db"], target_document)
    env["gateway"].tag = "version-b"
    second = await _matrix(env)

    assert version == 2
    assert env["gateway"].matrix_calls == 1, "签名相同的卡片版本升级不得新增矩阵模型调用"
    assert second["model_call_id"] is None
    view = _view(client, second["matrix_id"])
    assert second["carried_cells"] == len(env["documents"]) * len(view["dimensions"])
    cell = next(
        item for item in view["cells"] if item["document_id"] == target_document and item["dimension_key"] == dimension
    )
    assert cell["text"] == old_text
    assert cell["review_state"] == "verified"
    assert cell["evidence_ids"] == old_evidence_ids
    with env["db"].session() as session:
        carried = session.execute(
            select(MatrixCell).where(MatrixCell.matrix_id == second["matrix_id"], MatrixCell.document_id == target_document, MatrixCell.dimension_key == dimension)
        ).scalar_one()
        assert carried.claim_id == old_claim_id
        assert session.get(Claim, old_claim_id) is not None
    retained_groups = [group for group in view["difference_groups"] if group["dimension_key"] == dimension]
    assert len(retained_groups) == 1, "未变化维度的差异组必须原样保留且不重复"
    assert retained_groups[0]["rationale"] == "需要跨卡片版本保留的差异组"
    assert retained_groups[0]["relation"] == "genuine_difference"
    assert {side["document_id"] for side in retained_groups[0]["sides"]} == set(env["documents"])
    assert all(side["evidence_ids"] for side in retained_groups[0]["sides"])


# ---------------------------------------------------------------------------
# snapshot timestamp safety
# ---------------------------------------------------------------------------


async def test_snapshot_without_created_at_never_carries(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="快照时间缺失", count=1)
    document_id = env["documents"][0]
    db = live_server["app"].state.db
    with db.session() as session:
        assert session.get(Document, document_id) is not None
        assert session.execute(select(PaperCard).where(PaperCard.document_id == document_id)).scalars().first() is not None
        snapshots = matrices_module._matrix_card_snapshots(
            session,
            SimpleNamespace(created_at=None),
            [SimpleNamespace(document_id=document_id)],
        )
    assert snapshots == {}, "矩阵快照时间缺失时必须保守地不携带"
