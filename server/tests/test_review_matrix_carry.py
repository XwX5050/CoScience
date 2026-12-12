"""Matrix carry contract: forced-all reuse, active-document counting, groups.

A previous matrix may be rebuilt from carried cells without a model call when
the non-template contract (current model / stage fingerprint / profile /
parser) is unchanged and every current active (document, dimension) pair is
covered by a signature-identical carried cell. Card version upgrades, soft
deletes and template reorders must therefore not force a full model call whose
result is then discarded. Only genuinely missing pairs may be sent to the
model, and unchanged dimensions keep their difference groups.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx
from sqlalchemy import func, select

from app.config import Settings
from app.ids import new_id
from app.models import (
    Document,
    EvidenceLink,
    Matrix,
    MatrixCell,
    PaperCard,
    Template,
)
from app.parsing.pdf import PARSER_VERSION
from app.services.analysis import SUMMARY_SLOTS, generate_matrix, generate_paper_card
from app.services.templates import content_hash, template_fields
from app.services.validity import current_profile_hash, matrix_validity_key
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

MODEL_A = "matrix-carry-a"
MODEL_B = "matrix-carry-b"

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
    {"key": "intervention", "label": "干预措施", "source": "body", "depends_on": []},
]


class _CarryGateway:
    """Deterministic card/matrix gateway that also emits difference groups."""

    def __init__(self, settings: Settings | None = None, *, tag: str = "v1") -> None:
        self.settings = settings
        self.tag = tag
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False
        self.matrix_dimensions: list[list[str]] = []
        self.matrix_document_ids: list[set[str]] = []
        self.extra_group_dimensions: list[str] = []
        self.group_side_mode = "first"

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
        group_dimensions = list(dimensions)
        for key in self.extra_group_dimensions:
            if key not in group_dimensions:
                group_dimensions.append(key)
        groups = []
        for key in group_dimensions:
            chosen = documents[-2:] if self.group_side_mode == "last" else documents[:2]
            sides = []
            for document in chosen:
                doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
                if not doc_aliases:
                    continue
                sides.append(
                    {
                        "document_id": document["document_id"],
                        "position": f"{document['paper_no']} 在 {key} 的立场",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
            if len(sides) < 2:
                continue
            duplicate = key in self.extra_group_dimensions and key not in dimensions
            groups.append(
                {
                    "dimension_key": key,
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": (
                        f"{self.tag}-模型重复组-{key}" if duplicate else f"{self.tag}-差异-{key}-{self.matrix_calls}"
                    ),
                    "sides": sides,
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
            "difference_groups": groups,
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
        group_dimensions = list(dimensions)
        for key in self.extra_group_dimensions:
            if key not in group_dimensions:
                group_dimensions.append(key)
        for key in group_dimensions:
            chosen = documents[-2:] if self.group_side_mode == "last" else documents[:2]
            sides = []
            for document in chosen:
                doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
                if not doc_aliases:
                    continue
                sides.append(
                    {
                        "document_id": document["document_id"],
                        "position": f"{document['paper_no']} 在 {key} 的立场",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
            if len(sides) < 2:
                continue
            duplicate = key in self.extra_group_dimensions and key not in dimensions
            groups.append(
                {
                    "dimension_key": key,
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": (
                        f"{self.tag}-模型重复组-{key}" if duplicate else f"{self.tag}-差异-{key}-{self.matrix_calls}"
                    ),
                    "sides": sides,
                }
            )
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


def _settings(tmp_path, model: str = MODEL_A) -> Settings:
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


def _template(client: httpx.Client, project_id: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
    response = client.post(f"/api/v1/projects/{project_id}/templates", json={"name": "携带模板", "fields": fields})
    assert response.status_code == 201, response.text
    return response.json()


async def _prepare(
    client: httpx.Client,
    live_server,
    corpus,
    tmp_path,
    *,
    name: str,
    count: int = 2,
    fields: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    project = _project(client, name)
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(count)]
    template = _template(client, project["id"], fields) if fields is not None else None
    gateway = _CarryGateway(_settings(tmp_path))
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(
            db,
            gateway,
            project_id=project["id"],
            document_id=document_id,
            template_id=template["id"] if template else None,
        )
    return {
        "project": project,
        "documents": document_ids,
        "template": template,
        "gateway": gateway,
        "db": db,
        "tmp_path": tmp_path,
    }


async def _matrix(env: dict[str, Any]) -> dict[str, Any]:
    return await generate_matrix(
        env["db"],
        env["gateway"],
        project_id=env["project"]["id"],
        document_ids=env["documents"],
        template_id=env["template"]["id"] if env["template"] else None,
    )


def _view(client: httpx.Client, matrix_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/matrices/{matrix_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _cell_snapshot(db, matrix_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    with db.session() as session:
        cells = list(session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)).scalars())
        claim_ids = {cell.claim_id for cell in cells if cell.claim_id}
        links_by_claim: dict[str, list[str]] = {}
        if claim_ids:
            for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id.in_(claim_ids))).scalars():
                links_by_claim.setdefault(link.claim_id, []).append(link.evidence_id)
        return {
            (cell.document_id, cell.dimension_key): {
                "text": cell.text,
                "stance": cell.stance,
                "review_state": cell.review_state,
                "claim_id": cell.claim_id,
                "evidence_ids": links_by_claim.get(cell.claim_id or "", []),
            }
            for cell in cells
        }


def _verify_all_cells(db, matrix_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    with db.session() as session:
        for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)).scalars():
            cell.review_state = "verified"
    return _cell_snapshot(db, matrix_id)


def _groups_by_dimension(view: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for group in view["difference_groups"]:
        grouped.setdefault(group["dimension_key"], []).append(
            {
                "relation": group["relation"],
                "comparability": group["comparability"],
                "rationale": group["rationale"],
                "sides": [
                    {
                        "document_id": side["document_id"],
                        "position": side["position"],
                        "evidence_ids": side["evidence_ids"],
                    }
                    for side in group["sides"]
                ],
            }
        )
    return grouped


def _expected_validity_key(
    db,
    *,
    project_id: str,
    template_id: str,
    document_ids: list[str],
    model_id: str = MODEL_A,
) -> str:
    with db.session() as session:
        template = session.get(Template, template_id)
        assert template is not None
        versions: dict[str, int] = {}
        for document_id in document_ids:
            card = (
                session.execute(
                    select(PaperCard)
                    .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                    .order_by(PaperCard.artifact_version.desc())
                )
                .scalars()
                .first()
            )
            assert card is not None
            versions[document_id] = card.artifact_version
        return matrix_validity_key(
            parser_version=PARSER_VERSION,
            model_id=model_id,
            profile_hash=current_profile_hash(session, project_id),
            template_hash=content_hash(template_fields(template)),
            document_ids=document_ids,
            card_versions=versions,
        )


def _add_card_version(db, document_id: str, mutate) -> int:
    with db.session() as session:
        current = (
            session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            )
            .scalars()
            .first()
        )
        assert current is not None
        fields_json = copy.deepcopy(current.fields_json)
        mutate(fields_json)
        version = (
            int(
                session.execute(
                    select(func.max(PaperCard.artifact_version)).where(PaperCard.document_id == document_id)
                ).scalar()
                or 0
            )
            + 1
        )
        session.execute(
            PaperCard.__table__.update().where(PaperCard.document_id == document_id).values(is_current=False)
        )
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


async def test_card_version_upgrade_with_identical_signature_rebuilds_without_model_call(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="签名一致携带", count=2)
    first = await _matrix(env)
    assert env["gateway"].matrix_calls == 1
    first_snapshot = _verify_all_cells(env["db"], first["matrix_id"])
    first_view = _view(client, first["matrix_id"])
    first_groups = _groups_by_dimension(first_view)
    assert set(first_groups) == set(first_view["dimensions"][i]["key"] for i in range(len(first_view["dimensions"])))
    template_id = first_view["template_id"]

    # regenerating the card takes the normal production path, which also marks
    # the previous matrix stale; its signature is identical to the snapshot it
    # was built from, so every column may be carried.
    await generate_paper_card(
        env["db"],
        env["gateway"],
        project_id=env["project"]["id"],
        document_id=env["documents"][0],
    )
    with env["db"].session() as session:
        stale = session.get(Matrix, first["matrix_id"])
        assert stale is not None
        assert stale.status == "stale"
        assert stale.is_current is False

    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 1, "签名一致的卡片版本升级不得新增矩阵模型调用"
    assert second["model_call_id"] is None
    assert second["matrix_id"] != first["matrix_id"]
    assert second["artifact_version"] == first["artifact_version"] + 1
    assert second["status"] == "complete"
    assert second["carried_cells"] == len(env["documents"]) * len(first_view["dimensions"])
    second_view = _view(client, second["matrix_id"])
    assert [dimension["key"] for dimension in second_view["dimensions"]] == [
        dimension["key"] for dimension in first_view["dimensions"]
    ]
    assert _cell_snapshot(env["db"], second["matrix_id"]) == first_snapshot
    assert all(cell["review_state"] == "verified" for cell in second_view["cells"])
    assert _groups_by_dimension(second_view) == first_groups
    assert all(len(groups) == 1 for groups in _groups_by_dimension(second_view).values())

    with env["db"].session() as session:
        matrix = session.get(Matrix, second["matrix_id"])
        assert matrix is not None
        assert matrix.is_current is True
        assert matrix.validity_key == _expected_validity_key(
            env["db"],
            project_id=env["project"]["id"],
            template_id=template_id,
            document_ids=env["documents"],
        )
        assert session.get(Matrix, first["matrix_id"]).is_current is False

    # A real non-template change still forces the model: the no-call path must
    # not let a stale, fully carried matrix bypass the fingerprint check.
    env["gateway"].settings = _settings(tmp_path, MODEL_B)
    env["gateway"].tag = "model-b"
    third = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "模型变化后必须重新调用矩阵模型"
    assert third["carried_cells"] == 0
    assert all(cell["review_state"] != "verified" for cell in _view(client, third["matrix_id"])["cells"])
    assert all(
        cell["text"].startswith("model-b-")
        for cell in _view(client, third["matrix_id"])["cells"]
        if cell["stance"] == "reported"
    )


async def test_soft_delete_rebuilds_only_active_pairs_without_model_call(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="软删除携带", count=3)
    env["gateway"].group_side_mode = "last"
    first = await _matrix(env)
    assert env["gateway"].matrix_calls == 1
    _verify_all_cells(env["db"], first["matrix_id"])
    first_view = _view(client, first["matrix_id"])
    dimensions = [dimension["key"] for dimension in first_view["dimensions"]]
    deleted = env["documents"][2]

    response = client.delete(f"/api/v1/documents/{deleted}")
    assert response.status_code == 200, response.text

    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 1, "软删除后全部剩余 pair 可携带时不得调用矩阵模型"
    assert second["model_call_id"] is None
    assert second["status"] == "complete"
    assert second["carried_cells"] == 2 * len(dimensions), "carried_cells 只统计当前 active 文档"
    view = _view(client, second["matrix_id"])
    assert {document["id"] for document in view["documents"]} == set(env["documents"][:2])
    assert {cell["document_id"] for cell in view["cells"]} == set(env["documents"][:2])
    assert len(view["cells"]) == 2 * len(dimensions)
    assert all(cell["review_state"] == "verified" for cell in view["cells"])

    grouped = _groups_by_dimension(view)
    assert set(grouped) == set(dimensions)
    for groups in grouped.values():
        assert len(groups) == 1
        group = groups[0]
        assert {side["document_id"] for side in group["sides"]} <= set(env["documents"][:2])
        assert deleted not in {side["document_id"] for side in group["sides"]}
        # the deleted paper's side is gone, so the group is no longer a
        # two-paper comparison
        assert group["relation"] == "insufficient_evidence"

    with env["db"].session() as session:
        matrix = session.get(Matrix, second["matrix_id"])
        assert matrix is not None
        assert matrix.validity_key == _expected_validity_key(
            env["db"],
            project_id=env["project"]["id"],
            template_id=view["template_id"],
            document_ids=env["documents"][:2],
        )


async def test_template_reorder_rebuilds_all_columns_without_model_call(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="模板重排携带", count=2, fields=FIELDS)
    first = await _matrix(env)
    assert env["gateway"].matrix_calls == 1
    first_snapshot = _verify_all_cells(env["db"], first["matrix_id"])
    first_view = _view(client, first["matrix_id"])
    original_keys = [field["key"] for field in first_view["dimensions"]]
    assert original_keys == [field["key"] for field in FIELDS]
    first_groups = _groups_by_dimension(first_view)
    with env["db"].session() as session:
        stale = session.get(Matrix, first["matrix_id"])
        assert stale is not None
        stale.status = "stale"
        stale.is_current = False

    reordered_fields = [FIELDS[2], FIELDS[0], FIELDS[1]]
    response = client.patch(f"/api/v1/templates/{env['template']['id']}", json={"fields": reordered_fields})
    assert response.status_code == 200, response.text
    reordered = response.json()
    assert reordered["affected"] == {"added": [], "removed": [], "modified": []}
    env["template"] = reordered

    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 1, "纯模板重排不得调用矩阵模型"
    assert second["model_call_id"] is None
    assert second["status"] == "complete"
    assert second["carried_cells"] == len(env["documents"]) * len(FIELDS)
    view = _view(client, second["matrix_id"])
    assert [field["key"] for field in view["dimensions"]] == [field["key"] for field in reordered_fields]
    assert _cell_snapshot(env["db"], second["matrix_id"]) == first_snapshot
    assert all(cell["review_state"] == "verified" for cell in view["cells"])
    assert _groups_by_dimension(view) == first_groups

    with env["db"].session() as session:
        matrix = session.get(Matrix, second["matrix_id"])
        assert matrix is not None
        assert matrix.template_id == reordered["id"]
        assert matrix.validity_key == _expected_validity_key(
            env["db"],
            project_id=env["project"]["id"],
            template_id=reordered["id"],
            document_ids=env["documents"],
        )


async def test_partial_pairs_send_only_affected_dimension_and_keep_carried_groups(
    client: httpx.Client, live_server, corpus, tmp_path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="部分 pair 携带", count=3, fields=FIELDS)
    first = await _matrix(env)
    assert env["gateway"].matrix_calls == 1
    first_snapshot = _verify_all_cells(env["db"], first["matrix_id"])
    first_view = _view(client, first["matrix_id"])
    first_groups = _groups_by_dimension(first_view)
    changed_dimension, carried_dimension = "core_claim", "limitation"
    deleted = env["documents"][2]

    # status-only deletion (no deleted_at) must be filtered as well
    with env["db"].session() as session:
        document = session.get(Document, deleted)
        assert document is not None
        assert document.deleted_at is None
        document.status = "deleted"

    def change_text(fields_json: dict[str, Any]) -> None:
        fields_json["template_fields"][changed_dimension][0]["text"] = "重新抽取后的核心论点"

    version = _add_card_version(env["db"], env["documents"][0], change_text)
    assert version == 2
    env["gateway"].tag = "v2"
    env["gateway"].extra_group_dimensions = [carried_dimension]

    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2
    assert env["gateway"].matrix_dimensions[-1] == [changed_dimension], "payload 只应包含缺失 pair 所在维度"
    assert env["gateway"].matrix_document_ids[-1] == set(env["documents"][:2])
    assert second["status"] == "complete"
    assert second["carried_cells"] == 2 * len(FIELDS) - 1, "仅缺失的 pair 需要模型，carried 只计 active 文档"
    view = _view(client, second["matrix_id"])
    assert {document["id"] for document in view["documents"]} == set(env["documents"][:2])
    assert len(view["cells"]) == 2 * len(FIELDS)
    cells = {(cell["document_id"], cell["dimension_key"]): cell for cell in view["cells"]}
    assert all(deleted not in pair for pair in cells)

    for document_id in env["documents"][:2]:
        for dimension in FIELDS:
            key = dimension["key"]
            pair = (document_id, key)
            cell = cells[pair]
            old = first_snapshot[pair]
            if document_id == env["documents"][0] and key == changed_dimension:
                assert cell["text"].startswith("v2-")
                assert cell["review_state"] == "unreviewed"
            else:
                assert cell["text"] == old["text"]
                assert cell["review_state"] == "verified"
                assert cell["evidence_ids"] == old["evidence_ids"]

    grouped = _groups_by_dimension(view)
    assert set(grouped) == {field["key"] for field in FIELDS}
    assert grouped[changed_dimension][0]["rationale"].startswith("v2-差异-core_claim")
    assert grouped[carried_dimension] == first_groups[carried_dimension], "模型重复组不得覆盖 carried 组"
