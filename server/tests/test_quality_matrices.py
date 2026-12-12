"""Quality round: matrix concurrency, carry evidence validity and read-model scope.

Each test here was written first against the observed broken behaviour:

* a carried cell keeps EvidenceLink rows whose Evidence is stale/cross-document;
* the model may delete/merge a document while the matrix request is in flight;
* the matrix payload is built through a session that stays checked out across
  the gateway await;
* malformed cells/difference groups/sides are silently skipped or crash;
* ``matrix_view`` renders cross-project cells/sides/templates/claim links;
* ``paper_no`` sorts lexicographically (P10 before P2);
* evidence message/conversation/question backlinks are queried row by row.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import event, func, select

from app.config import Settings
from app.errors import CoScienceError
from app.ids import new_id
from app.models import (
    Claim,
    Conversation,
    DifferenceGroup,
    DifferenceSide,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    Message,
    MessageEvidenceLink,
    PaperCard,
    Question,
    QuestionLink,
    Template,
)
from app.services.analysis import SUMMARY_SLOTS, generate_matrix
from app.services.export_checks import evidence_check
from app.services.templates import EXTRACTION_SEMANTICS_VERSION, template_fields
from app.services.views import evidence_view, matrix_view
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

MODEL_A = "quality-matrix-a"
MODEL_B = "quality-matrix-b"

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
]


class _QualityGateway:
    """Deterministic card/matrix gateway with observable checkout state."""

    def __init__(self, settings: Settings | None = None, *, tag: str = "v1", db=None) -> None:
        self.settings = settings
        self.tag = tag
        self.db = db
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False
        self.matrix_payloads: list[dict[str, Any]] = []
        self.matrix_checkouts: list[int] = []
        self.matrix_builder = None
        self.before_return = None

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
                    {"key": key, "text": f"{key} 的卡片提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for key in keys
                ],
            }
        self.matrix_calls += 1
        self.matrix_payloads.append(copy.deepcopy(payload))
        if self.db is not None:
            self.matrix_checkouts.append(int(self.db.engine.pool.checkedout()))
        raw = _default_matrix(payload, tag=self.tag, call=self.matrix_calls)
        if self.matrix_builder is not None:
            raw = self.matrix_builder(payload, raw)
        if self.before_return is not None:
            self.before_return(payload, raw)
        return raw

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
        self.matrix_payloads.append(copy.deepcopy(payload))
        if self.db is not None:
            self.matrix_checkouts.append(int(self.db.engine.pool.checkedout()))
        raw = _default_matrix(payload, tag=self.tag, call=self.matrix_calls)
        if self.matrix_builder is not None:
            raw = self.matrix_builder(payload, raw)
        if self.before_return is not None:
            self.before_return(payload, raw)
        return matrix_group_arguments(raw, group)


def _default_matrix(payload: dict[str, Any], *, tag: str, call: int) -> dict[str, Any]:
    dimensions = [item["key"] for item in payload.get("dimensions", [])]
    documents = payload.get("documents", [])
    cells = []
    for document in documents:
        aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
        for key in dimensions:
            cells.append(
                {
                    "document_id": document["document_id"],
                    "dimension_key": key,
                    "text": f"{tag}-{call}-{document.get('paper_no')}-{key}",
                    "stance": "reported",
                    "evidence_ids": aliases[:1],
                }
            )
    groups = []
    if len(documents) >= 2 and dimensions:
        sides = []
        for document in documents[:2]:
            aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            if aliases:
                sides.append(
                    {"document_id": document["document_id"], "position": f"{document.get('paper_no')} 的立场", "evidence_ids": aliases[:1]}
                )
        if len(sides) == 2:
            groups.append(
                {
                    "dimension_key": dimensions[0],
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": f"{tag}-差异-{call}",
                    "sides": sides,
                }
            )
    return {
        "_meta": {
            "model_id": f"matrix-{tag}",
            "prompt_hash": f"matrix-hash-{tag}",
            "provider_mode": "mock",
            "model_call_id": f"mc-matrix-{tag}-{call}",
        },
        "schema_version": "1.0",
        "dimensions": dimensions,
        "cells": cells,
        "difference_groups": groups,
    }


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


def _insert_cards(db, project_id: str, document_ids: list[str]) -> None:
    """Card fixture with the same shape matrix generation reads.

    Cards are inserted directly so the matrix tests do not depend on the
    paper-card pipeline (which other domains own and test separately).
    """
    with db.session() as session:
        template = (
            session.execute(
                select(Template).where(Template.project_id == project_id, Template.is_active.is_(True)).order_by(Template.version.desc())
            )
            .scalars()
            .first()
        )
        assert template is not None
        keys = [field["key"] for field in template_fields(template)]
        for document_id in document_ids:
            evidence_ids = list(
                session.execute(
                    select(Evidence.id)
                    .where(Evidence.document_id == document_id, Evidence.state == "active")
                    .order_by(Evidence.page_index, Evidence.char_start)
                    .limit(6)
                ).scalars()
            )
            assert evidence_ids
            session.add(
                PaperCard(
                    id=new_id("card"),
                    project_id=project_id,
                    document_id=document_id,
                    artifact_version=1,
                    fields_json={
                        "template": {
                            "id": template.id,
                            "version": template.version,
                            "extraction_semantics_version": EXTRACTION_SEMANTICS_VERSION,
                        },
                        "summary_sentences": [
                            {
                                "slot": slot,
                                "text": f"{slot} 的卡片句子。",
                                "evidence_ids": evidence_ids[:1],
                                "statement_type": "direct",
                            }
                            for slot in SUMMARY_SLOTS
                        ],
                        "template_fields": {
                            key: [
                                {
                                    "text": f"{key} 的卡片提取。",
                                    "evidence_ids": evidence_ids[:1],
                                    "statement_type": "direct",
                                }
                            ]
                            for key in keys
                        },
                    },
                    model_id="fixture-model",
                    prompt_hash="fixture-prompt",
                    provider_mode="mock",
                    validity_key="fixture-validity",
                    is_current=True,
                )
            )


async def _prepare(
    client: httpx.Client,
    live_server,
    corpus,
    tmp_path: pathlib.Path,
    *,
    name: str,
    count: int = 2,
) -> dict[str, Any]:
    project = _project(client, name)
    document_ids = [_parsed_document(client, project["id"], corpus, index) for index in range(count)]
    db = live_server["app"].state.db
    _insert_cards(db, project["id"], document_ids)
    gateway = _QualityGateway(_settings(tmp_path), db=db)
    return {
        "project": project,
        "documents": document_ids,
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
    )


def _view(client: httpx.Client, matrix_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/matrices/{matrix_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _count(db, model, **filters) -> int:
    with db.session() as session:
        statement = select(func.count()).select_from(model)
        for key, value in filters.items():
            statement = statement.where(getattr(model, key) == value)
        return int(session.execute(statement).scalar() or 0)


# ---------------------------------------------------------------------------
# carried cells must still have usable evidence
# ---------------------------------------------------------------------------


async def test_carried_cell_with_stale_evidence_link_goes_to_model(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="携带失效证据")
    first = await _matrix(env)
    assert first["status"] == "complete", first

    with env["db"].session() as session:
        cell = (
            session.execute(
                select(MatrixCell)
                .where(MatrixCell.matrix_id == first["matrix_id"], MatrixCell.stance == "reported", MatrixCell.evidence_count > 0)
                .order_by(MatrixCell.id)
            )
            .scalars()
            .first()
        )
        assert cell is not None and cell.claim_id
        link = session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == cell.claim_id)).scalars().first()
        assert link is not None
        source = session.get(Evidence, link.evidence_id)
        assert source is not None
        stale = Evidence(
            id=f"EV-stale-{new_id('ev')}",
            project_id=source.project_id,
            document_id=source.document_id,
            block_id=source.block_id,
            page_id=source.page_id,
            page_index=source.page_index,
            quote_raw=f"{source.quote_raw}（已失效）",
            quote_norm=f"{source.quote_norm} stale",
            quote_hash=source.quote_hash,
            bbox_json=source.bbox_json,
            char_start=source.char_start,
            char_end=source.char_end,
            parser_version=source.parser_version,
            state="superseded",
            confidence=source.confidence,
        )
        session.add(stale)
        session.flush()
        link.evidence_id = stale.id
        target_document = cell.document_id
        target_dimension = cell.dimension_key
        stale_evidence_id = stale.id
    dimensions = [dimension["key"] for dimension in _view(client, first["matrix_id"])["dimensions"]]

    env["gateway"].tag = "v2"
    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "引用失效证据的单元格不得携带，必须重新调用模型"
    assert second["status"] == "complete"
    assert second["carried_cells"] == len(env["documents"]) * len(dimensions) - 1
    new_cell = next(
        cell
        for cell in _view(client, second["matrix_id"])["cells"]
        if cell["document_id"] == target_document and cell["dimension_key"] == target_dimension
    )
    assert new_cell["text"].startswith("v2-")
    assert stale_evidence_id not in new_cell["evidence_ids"]
    with env["db"].session() as session:
        check = evidence_check(session, env["project"]["id"])
    assert check["ok"], json.dumps(check["issues"], ensure_ascii=False)


async def test_carried_cell_with_another_papers_active_evidence_goes_to_model(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="携带跨论文证据")
    first = await _matrix(env)
    assert first["status"] == "complete", first

    with env["db"].session() as session:
        cell = (
            session.execute(
                select(MatrixCell)
                .where(MatrixCell.matrix_id == first["matrix_id"], MatrixCell.stance == "reported", MatrixCell.evidence_count > 0)
                .order_by(MatrixCell.id)
            )
            .scalars()
            .first()
        )
        assert cell is not None and cell.claim_id
        link = session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == cell.claim_id)).scalars().first()
        assert link is not None
        other_evidence = session.execute(
            select(Evidence.id).where(
                Evidence.project_id == env["project"]["id"],
                Evidence.document_id != cell.document_id,
                Evidence.state == "active",
            )
        ).scalars().first()
        assert other_evidence
        link.evidence_id = other_evidence
        target_document = cell.document_id
        target_dimension = cell.dimension_key
    dimensions = [dimension["key"] for dimension in _view(client, first["matrix_id"])["dimensions"]]

    env["gateway"].tag = "v2"
    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "引用其他论文证据的单元格不得携带"
    assert second["carried_cells"] == len(env["documents"]) * len(dimensions) - 1
    new_cell = next(
        cell
        for cell in _view(client, second["matrix_id"])["cells"]
        if cell["document_id"] == target_document and cell["dimension_key"] == target_dimension
    )
    assert new_cell["text"].startswith("v2-")


async def test_carried_reported_cell_without_evidence_links_goes_to_model(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="携带缺链单元格")
    first = await _matrix(env)
    assert first["status"] == "complete", first

    with env["db"].session() as session:
        cell = (
            session.execute(
                select(MatrixCell)
                .where(MatrixCell.matrix_id == first["matrix_id"], MatrixCell.stance == "reported", MatrixCell.evidence_count > 0)
                .order_by(MatrixCell.id)
            )
            .scalars()
            .first()
        )
        assert cell is not None and cell.claim_id
        links = list(session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == cell.claim_id)).scalars())
        assert links
        for link in links:
            session.delete(link)
        target_document = cell.document_id
        target_dimension = cell.dimension_key
    dimensions = [dimension["key"] for dimension in _view(client, first["matrix_id"])["dimensions"]]

    env["gateway"].tag = "v2"
    second = await _matrix(env)

    assert env["gateway"].matrix_calls == 2, "缺链的 reported 单元格不得携带"
    assert second["status"] == "complete"
    assert second["carried_cells"] == len(env["documents"]) * len(dimensions) - 1
    new_cell = next(
        cell
        for cell in _view(client, second["matrix_id"])["cells"]
        if cell["document_id"] == target_document and cell["dimension_key"] == target_dimension
    )
    assert new_cell["text"].startswith("v2-")
    assert new_cell["evidence_ids"]


# ---------------------------------------------------------------------------
# no session may stay checked out across the gateway await
# ---------------------------------------------------------------------------


async def test_matrix_payload_is_committed_before_gateway_await(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="模型等待连接")

    await _matrix(env)

    assert env["gateway"].matrix_payloads
    assert all(value == 0 for value in env["gateway"].matrix_checkouts), "gateway 调用期间不得持有数据库连接"


# ---------------------------------------------------------------------------
# documents deleted/merged while the model runs must never be published
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["delete", "merge"])
async def test_document_change_during_model_call_fails_without_publishing(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path, mode: str
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name=f"模型期间变更-{mode}")
    first = await _matrix(env)
    assert first["status"] == "complete"
    matrices_before = _count(env["db"], Matrix)
    target = env["documents"][0]

    def mutate_document(payload, raw) -> None:  # noqa: ARG001
        with env["db"].session() as session:
            document = session.get(Document, target)
            assert document is not None
            document.deleted_at = dt.datetime.now(dt.UTC)
            document.status = "deleted"
            if mode == "merge":
                document.merged_into = env["documents"][1]

    env["gateway"].before_return = mutate_document
    env["gateway"].settings = _settings(tmp_path, MODEL_B)
    env["gateway"].tag = "model-b"

    with pytest.raises(CoScienceError) as excinfo:
        await _matrix(env)

    assert excinfo.value.code == "CONFLICT"
    assert _count(env["db"], Matrix) == matrices_before, "受控失败不得写入新矩阵"
    with env["db"].session() as session:
        previous = session.get(Matrix, first["matrix_id"])
        assert previous is not None and previous.is_current is True


# ---------------------------------------------------------------------------
# malformed model shapes are one schema violation, never skipped or a crash
# ---------------------------------------------------------------------------


def _replace_cell(**changes) -> Any:
    def builder(payload: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        result["cells"][0].update(changes)
        return result

    return builder


def _replace_group(**changes) -> Any:
    def builder(payload: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        result["difference_groups"][0].update(changes)
        return result

    return builder


def _replace_side(**changes) -> Any:
    def builder(payload: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(raw)
        result["difference_groups"][0]["sides"][0].update(changes)
        return result

    return builder


MALFORMED_BUILDERS = [
    ("cell_not_object", lambda payload, raw: {**copy.deepcopy(raw), "cells": ["not-a-cell"]}),
    ("cell_document_id_not_string", _replace_cell(document_id=123)),
    ("cell_text_not_string", _replace_cell(text={"nested": "text"})),
    ("groups_not_list", lambda payload, raw: {**copy.deepcopy(raw), "difference_groups": {"bad": "shape"}}),
    ("group_not_object", lambda payload, raw: {**copy.deepcopy(raw), "difference_groups": ["not-a-group"]}),
    ("group_dimension_not_string", _replace_group(dimension_key=["core_claim"])),
    ("group_sides_not_list", _replace_group(sides={"bad": "shape"})),
    ("side_not_object", _replace_group(sides=["not-a-side"])),
    ("side_document_id_not_string", _replace_side(document_id=["doc"])),
    ("side_position_not_string", _replace_side(position={"nested": "position"})),
]


async def test_malformed_matrix_shapes_are_schema_violations(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="矩阵形状校验")
    matrices_before = _count(env["db"], Matrix)

    for name, builder in MALFORMED_BUILDERS:
        env["gateway"].matrix_builder = builder
        with pytest.raises(CoScienceError) as excinfo:
            await _matrix(env)
        assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION", name
        assert _count(env["db"], Matrix) == matrices_before, f"{name} 不得写入矩阵"


# ---------------------------------------------------------------------------
# matrix_view is a project-scoped read model
# ---------------------------------------------------------------------------


def test_matrix_view_filters_cells_sides_template_and_claim_links_by_project(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    project_a = _project(client, "视图隔离甲")
    project_b = _project(client, "视图隔离乙")
    doc_a = _parsed_document(client, project_a["id"], corpus, 0)
    doc_b = _parsed_document(client, project_b["id"], corpus, 1)
    db = live_server["app"].state.db
    matrix_id = new_id("mtx")

    with db.session() as session:
        evidence_a = session.execute(select(Evidence.id).where(Evidence.document_id == doc_a, Evidence.state == "active")).scalars().first()
        evidence_b = session.execute(select(Evidence.id).where(Evidence.document_id == doc_b, Evidence.state == "active")).scalars().first()
        assert evidence_a and evidence_b
        template_b = Template(
            id=new_id("tpl"),
            project_id=project_b["id"],
            name="外部项目模板",
            version=1,
            fields_json=[{"key": "secret_dimension", "label": "外部项目维度", "source": "body", "depends_on": []}],
            depends_on_json={},
            is_active=True,
        )
        claim_a = Claim(id=new_id("clm"), project_id=project_a["id"], document_id=doc_a, kind="matrix_cell", ordinal=1, text="本项目")
        claim_b = Claim(id=new_id("clm"), project_id=project_b["id"], document_id=doc_b, kind="matrix_cell", ordinal=1, text="外部项目")
        session.add_all([template_b, claim_a, claim_b])
        session.flush()
        matrix = Matrix(id=matrix_id, project_id=project_a["id"], template_id=template_b.id, status="complete", is_current=True)
        session.add(matrix)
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
                    evidence_count=2,
                    claim_id=claim_a.id,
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
                    claim_id=claim_b.id,
                ),
                MatrixCell(
                    id=new_id("cell"),
                    matrix_id=matrix_id,
                    project_id=project_b["id"],
                    document_id=doc_b,
                    dimension_key="core_claim",
                    text="外部项目本格",
                    stance="reported",
                    review_state="unreviewed",
                    evidence_count=0,
                ),
            ]
        )
        group_a = DifferenceGroup(
            id=new_id("dg"),
            matrix_id=matrix_id,
            project_id=project_a["id"],
            dimension_key="core_claim",
            relation="genuine_difference",
            comparability="comparable",
            rationale="本项目差异",
        )
        group_b = DifferenceGroup(
            id=new_id("dg"),
            matrix_id=matrix_id,
            project_id=project_b["id"],
            dimension_key="core_claim",
            relation="genuine_difference",
            comparability="comparable",
            rationale="外部项目差异",
        )
        session.add_all([group_a, group_b])
        session.flush()
        session.add_all(
            [
                DifferenceSide(
                    id=new_id("ds"),
                    group_id=group_a.id,
                    document_id=doc_a,
                    side=1,
                    position="本项目立场",
                    evidence_ids_json=[evidence_a],
                ),
                DifferenceSide(
                    id=new_id("ds"),
                    group_id=group_a.id,
                    document_id=doc_b,
                    side=2,
                    position="外部项目立场",
                    evidence_ids_json=[evidence_b],
                ),
                DifferenceSide(
                    id=new_id("ds"),
                    group_id=group_b.id,
                    document_id=doc_b,
                    side=1,
                    position="外部项目差异立场",
                    evidence_ids_json=[evidence_b],
                ),
                EvidenceLink(id=new_id("el"), claim_id=claim_a.id, evidence_id=evidence_a, relation="supports"),
                EvidenceLink(id=new_id("el"), claim_id=claim_a.id, evidence_id=evidence_b, relation="supports"),
                EvidenceLink(id=new_id("el"), claim_id=claim_b.id, evidence_id=evidence_b, relation="supports"),
            ]
        )

    with db.session() as session:
        view = matrix_view(session, matrix_id)

    serialized = json.dumps(view, ensure_ascii=False)
    assert "外部项目" not in serialized, serialized
    assert {cell["text"] for cell in view["cells"]} == {"本项目单元格"}
    assert {document["id"] for document in view["documents"]} == {doc_a}
    assert view["template_name"] is None
    assert "secret_dimension" not in {dimension["key"] for dimension in view["dimensions"]}
    assert [group["rationale"] for group in view["difference_groups"]] == ["本项目差异"]
    assert [side["position"] for group in view["difference_groups"] for side in group["sides"]] == ["本项目立场"]
    cell = view["cells"][0]
    assert cell["evidence_ids"] == [evidence_a]


# ---------------------------------------------------------------------------
# paper_no is a numeric display order, not a string order
# ---------------------------------------------------------------------------


async def test_paper_no_sorts_numerically_in_payload_and_view(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    env = await _prepare(client, live_server, corpus, tmp_path, name="论文编号排序")
    with env["db"].session() as session:
        documents = {
            document.id: document
            for document in session.execute(select(Document).where(Document.id.in_(env["documents"]))).scalars()
        }
        documents[env["documents"][0]].paper_no = "P10"
        documents[env["documents"][1]].paper_no = "P2"

    result = await _matrix(env)
    payload = env["gateway"].matrix_payloads[-1]
    assert [document["paper_no"] for document in payload["documents"]] == ["P2", "P10"]
    assert [document["paper_no"] for document in _view(client, result["matrix_id"])["documents"]] == ["P2", "P10"]


# ---------------------------------------------------------------------------
# evidence backlinks are resolved in batches
# ---------------------------------------------------------------------------


def test_evidence_view_batches_message_conversation_and_question_links(
    client: httpx.Client, live_server, corpus, tmp_path: pathlib.Path
) -> None:
    project = _project(client, "证据反向链接批量")
    document_id = _parsed_document(client, project["id"], corpus, 0)
    db = live_server["app"].state.db
    with db.session() as session:
        evidence_id = session.execute(select(Evidence.id).where(Evidence.document_id == document_id)).scalars().first()
        assert evidence_id
        conversations = [
            Conversation(id=new_id("conv"), project_id=project["id"], title=f"会话{index}") for index in range(2)
        ]
        session.add_all(conversations)
        session.flush()
        messages = [
            Message(
                id=new_id("msg"),
                conversation_id=conversation.id,
                project_id=project["id"],
                seq=1,
                role="assistant",
                content_json={"text": f"引用{index}"},
            )
            for index, conversation in enumerate(conversations)
        ]
        session.add_all(messages)
        session.flush()
        session.add_all(
            [
                MessageEvidenceLink(id=new_id("mel"), message_id=message.id, evidence_id=evidence_id)
                for message in messages
            ]
        )
        questions = [Question(id=new_id("q"), project_id=project["id"], body=f"问题{index}") for index in range(2)]
        session.add_all(questions)
        session.flush()
        session.add_all(
            [
                QuestionLink(id=new_id("ql"), question_id=question.id, target_type="message", target_id=message.id)
                for question, message in zip(questions, messages, strict=True)
            ]
        )
        expected_question_ids = {question.id for question in questions}

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001, ARG001
        statements.append(statement.lower())

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        with db.session() as session:
            view = evidence_view(session, evidence_id)
    finally:
        event.remove(db.engine, "before_cursor_execute", record)

    backlinks = [link for link in view["backlinks"] if link["type"] == "message"]
    assert len(backlinks) == 2
    assert {link["question_id"] for link in backlinks} == expected_question_ids
    assert sum("from messages" in statement for statement in statements) == 1, statements
    assert sum("from conversations" in statement for statement in statements) == 1, statements
    assert sum("from question_links" in statement for statement in statements) == 1, statements
