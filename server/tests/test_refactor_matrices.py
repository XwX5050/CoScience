"""Round-2 matrix refactor: carry-over, difference sides, stance and view.

These tests are owned by the matrix/difference group. They exercise the
production path through ``generate_matrix`` / ``matrix_view`` and the model
payload seen by the gateway; no other module's internals are patched.
"""

from __future__ import annotations

import copy
import pathlib
from typing import Any

import httpx
import pytest
from sqlalchemy import event, func, select

from app.errors import CoScienceError
from app.ids import new_id
from app.models import (
    Block,
    DifferenceGroup,
    DifferenceSide,
    Evidence,
    EvidenceLink,
    Matrix,
    MatrixCell,
    Page,
    PaperCard,
)
from app.parsing.pdf import normalize_quote, quote_hash
from app.services.analysis import SUMMARY_SLOTS, generate_matrix, generate_paper_card
from app.services.evidence import build_evidence_id
from app.services.matrices import MATRIX_SCHEMA
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
]
FIELD_KEYS = [field["key"] for field in FIELDS]
META = {"model_id": "matrix-fake", "prompt_hash": "matrix-hash", "provider_mode": "mock", "model_call_id": "mc-matrix"}


def _default_matrix(payload: dict[str, Any]) -> dict[str, Any]:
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
                    "text": f"{document.get('paper_no')} 在 {key} 的观点。",
                    "stance": "reported",
                    "evidence_ids": aliases[:1],
                }
            )
    groups = []
    if len(documents) >= 2 and dimensions:
        left, right = documents[0], documents[1]
        left_aliases = [item["alias"] for item in left.get("evidence", []) if item.get("alias")]
        right_aliases = [item["alias"] for item in right.get("evidence", []) if item.get("alias")]
        if left_aliases and right_aliases:
            groups.append(
                {
                    "dimension_key": dimensions[0],
                    "relation": "genuine_difference",
                    "comparability": "comparable",
                    "rationale": "两篇论文的观点不同。",
                    "sides": [
                        {"document_id": left["document_id"], "position": "左方立场", "evidence_ids": left_aliases[:1]},
                        {"document_id": right["document_id"], "position": "右方立场", "evidence_ids": right_aliases[:1]},
                    ],
                }
            )
    return {
        "_meta": dict(META),
        "schema_version": "1.0",
        "dimensions": dimensions,
        "cells": cells,
        "difference_groups": groups,
    }


class _ScriptedGateway:
    """Card gateway plus a matrix response the test controls."""

    def __init__(self) -> None:
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False
        self.matrix_payloads: list[dict[str, Any]] = []
        self.alias_maps: list[dict[str, str]] = []
        self.matrix_builder = None

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        if stage == "paper_card":
            self.card_calls += 1
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            fields = [field["key"] for field in payload["template"]["fields"]]
            return {
                "_meta": {"model_id": "card-fake", "prompt_hash": "card-hash", "provider_mode": "mock", "model_call_id": "mc-card"},
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for slot in SUMMARY_SLOTS
                ],
                "template_fields": [
                    {"key": key, "text": f"{key} 的卡片提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for key in fields
                ],
            }
        self.matrix_calls += 1
        self.matrix_payloads.append(copy.deepcopy(payload))
        self.alias_maps.append(dict(alias_map))
        if self.matrix_builder is not None:
            return self.matrix_builder(payload)
        return _default_matrix(payload)

    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        alias_map = dict(kwargs.get("alias_map") or {})
        if contract.stage == "paper_card":
            self.card_calls += 1
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
            fields = [field["key"] for field in payload["template"]["fields"]]
            raw = {
                "_meta": {"model_id": "card-fake", "prompt_hash": "card-hash", "provider_mode": "mock", "model_call_id": "mc-card"},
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
                    for key in fields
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
        self.alias_maps.append(dict(alias_map))
        raw = self.matrix_builder(payload) if self.matrix_builder is not None else _default_matrix(payload)
        return matrix_group_arguments(raw, group)


def _import_parsed(client: httpx.Client, project_id: str, path: pathlib.Path) -> str:
    imported = import_corpus(client, project_id, [path])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_id


async def _prepare(
    client: httpx.Client,
    live_server,
    corpus: list[pathlib.Path],
    *,
    name: str,
    count: int = 2,
    fields: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    project = client.post(
        "/api/v1/projects",
        json={"name": name, "research_direction": "反馈与学习效果", "research_question": "反馈如何影响学习？", "purpose": "综述"},
    ).json()
    document_ids = [_import_parsed(client, project["id"], path) for path in corpus[:count]]
    template = None
    if fields is not None:
        template = client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": f"{name}模板", "fields": fields}).json()
    db = live_server["app"].state.db
    gateway = _ScriptedGateway()
    for document_id in document_ids:
        await generate_paper_card(
            db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"] if template else None
        )
    return {"project": project, "documents": document_ids, "template": template, "db": db, "gateway": gateway}


def _matrix_view(client: httpx.Client, matrix_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/matrices/{matrix_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _count(db, model, **filters) -> int:
    with db.session() as session:
        statement = select(func.count()).select_from(model)
        for key, value in filters.items():
            statement = statement.where(getattr(model, key) == value)
        return int(session.execute(statement).scalar() or 0)


async def _generate(client: httpx.Client, env: dict[str, Any], *, template_id: str | None = None, document_ids: list[str] | None = None) -> dict[str, Any]:
    return await generate_matrix(
        env["db"],
        env["gateway"],
        project_id=env["project"]["id"],
        document_ids=document_ids or env["documents"],
        template_id=template_id or (env["template"]["id"] if env["template"] else None),
    )


# ---------------------------------------------------------------------------
# carry-over: a newly added paper must reach the model for every missing pair
# ---------------------------------------------------------------------------


async def test_added_document_missing_pairs_enter_model_input_and_old_cells_carry(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="新增论文矩阵", fields=FIELDS)
    first = await _generate(client, env)
    assert first["status"] == "complete", first

    with env["db"].session() as session:
        cell = session.execute(
            select(MatrixCell).where(
                MatrixCell.matrix_id == first["matrix_id"],
                MatrixCell.document_id == env["documents"][0],
                MatrixCell.dimension_key == "core_claim",
            )
        ).scalar_one()
        cell.text = "人工核验保留的单元格"
        cell.review_state = "verified"
        original_claim_id = cell.claim_id
        original_evidence_ids = [
            link.evidence_id
            for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == original_claim_id)).scalars()
        ]
        assert original_evidence_ids

    third = _import_parsed(client, env["project"]["id"], corpus[2])
    await generate_paper_card(
        env["db"], env["gateway"], project_id=env["project"]["id"], document_id=third, template_id=env["template"]["id"]
    )
    before = env["gateway"].matrix_calls
    second = await _generate(client, env, document_ids=[*env["documents"], third])

    assert env["gateway"].matrix_calls == before + 1
    payload = env["gateway"].matrix_payloads[-1]
    assert {document["document_id"] for document in payload["documents"]} == {*env["documents"], third}
    # the added paper has no carried cell, so every dimension must be requested
    assert [dimension["key"] for dimension in payload["dimensions"]] == FIELD_KEYS
    assert second["status"] == "complete", second
    assert second["carried_cells"] == len(env["documents"]) * len(FIELD_KEYS)

    view = _matrix_view(client, second["matrix_id"])
    assert {document["id"] for document in view["documents"]} == {*env["documents"], third}
    assert len(view["cells"]) == 3 * len(FIELD_KEYS)
    with env["db"].session() as session:
        carried = session.execute(
            select(MatrixCell).where(
                MatrixCell.matrix_id == second["matrix_id"],
                MatrixCell.document_id == env["documents"][0],
                MatrixCell.dimension_key == "core_claim",
            )
        ).scalar_one()
        assert carried.text == "人工核验保留的单元格"
        assert carried.review_state == "verified"
        assert carried.claim_id == original_claim_id
        links = [link.evidence_id for link in session.execute(select(EvidenceLink).where(EvidenceLink.claim_id == carried.claim_id)).scalars()]
        assert links == original_evidence_ids

    new_cells = [cell for cell in view["cells"] if cell["document_id"] == third]
    assert {cell["dimension_key"] for cell in new_cells} == set(FIELD_KEYS)
    assert all(cell["stance"] == "reported" for cell in new_cells), new_cells
    for cell in new_cells:
        assert cell["evidence_ids"]
        for evidence_id in cell["evidence_ids"]:
            detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
            assert detail["document_id"] == third


# ---------------------------------------------------------------------------
# cells may only cite evidence of their own paper
# ---------------------------------------------------------------------------


async def test_cross_paper_cell_evidence_is_rejected(client: httpx.Client, live_server, corpus: list[pathlib.Path]) -> None:
    env = await _prepare(client, live_server, corpus, name="跨论文单元格证据", fields=FIELDS)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        left, right = payload["documents"][0], payload["documents"][1]
        right_alias = next(item["alias"] for item in right.get("evidence", []) if item.get("alias"))
        for cell in result["cells"]:
            if cell["document_id"] == left["document_id"] and cell["dimension_key"] == "core_claim":
                cell["evidence_ids"] = [right_alias]
        return result

    env["gateway"].matrix_builder = builder
    with env["db"].session() as session:
        before = int(session.execute(select(func.count()).select_from(Matrix)).scalar() or 0)
    try:
        await _generate(client, env)
    except CoScienceError as error:
        assert error.code == "MODEL_SCHEMA_VIOLATION", error
        assert any("EVIDENCE" in str(violation) or "单元格" in str(violation) for violation in (error.detail or {}).get("violations", []))
    else:  # pragma: no cover - explicit failure message
        raise AssertionError("跨论文单元格证据必须被拒绝")
    assert _count(env["db"], Matrix) == before


# ---------------------------------------------------------------------------
# difference sides: deduplicate documents before selecting two papers
# ---------------------------------------------------------------------------


async def test_three_sided_difference_group_is_a_schema_violation(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="差异侧越界", fields=FIELDS)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        left, right = payload["documents"][0], payload["documents"][1]
        left_aliases = [item["alias"] for item in left.get("evidence", []) if item.get("alias")]
        right_alias = next(item["alias"] for item in right.get("evidence", []) if item.get("alias"))
        result["difference_groups"] = [
            {
                "dimension_key": "core_claim",
                "relation": "genuine_difference",
                "comparability": "comparable",
                "rationale": "三侧超出契约。",
                "sides": [
                    {"document_id": left["document_id"], "position": "A 第一次", "evidence_ids": left_aliases[:1]},
                    {"document_id": left["document_id"], "position": "A 第二次", "evidence_ids": left_aliases[1:2] or left_aliases[:1]},
                    {"document_id": right["document_id"], "position": "B 唯一", "evidence_ids": [right_alias]},
                ],
            }
        ]
        return result

    env["gateway"].matrix_builder = builder
    before = _count(env["db"], Matrix)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, env)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert _count(env["db"], Matrix) == before


async def test_one_sided_difference_group_is_a_schema_violation(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="单边差异组", fields=FIELDS)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        left = payload["documents"][0]
        left_alias = next(item["alias"] for item in left.get("evidence", []) if item.get("alias"))
        result["difference_groups"] = [
            {
                "dimension_key": "core_claim",
                "relation": "insufficient_evidence",
                "comparability": "limited",
                "rationale": "只有一侧可比较。",
                "sides": [{"document_id": left["document_id"], "position": "单边立场", "evidence_ids": [left_alias]}],
            }
        ]
        return result

    env["gateway"].matrix_builder = builder
    before = _count(env["db"], Matrix)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, env)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert _count(env["db"], Matrix) == before


# ---------------------------------------------------------------------------
# relation vocabulary
# ---------------------------------------------------------------------------


def test_matrix_schema_declares_incomparable_relation() -> None:
    assert '"relation": "consistent|complementary|genuine_difference|conflict|incomparable"' in MATRIX_SCHEMA


def test_legacy_not_directly_comparable_relation_maps_to_incomparable() -> None:
    from app.services.matrices import normalize_relation

    assert normalize_relation("not_directly_comparable") == "incomparable"
    assert normalize_relation("incomparable") == "incomparable"


def test_no_raw_diagnostic_output_is_written() -> None:
    import app.services.matrices as matrices_module

    source = pathlib.Path(matrices_module.__file__).read_text(encoding="utf-8")
    assert "coscience-diag" not in source
    assert "/tmp/coscience" not in source


# ---------------------------------------------------------------------------
# matrix_view: documents derived from the matrix itself, batched links
# ---------------------------------------------------------------------------


async def test_matrix_view_documents_come_from_cells_and_sides_including_deleted(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="历史文档视图", fields=FIELDS)
    result = await _generate(client, env)
    # a later document that was never part of this matrix
    outsider = _import_parsed(client, env["project"]["id"], corpus[2])
    deleted = env["documents"][1]
    response = client.delete(f"/api/v1/documents/{deleted}")
    assert response.status_code == 200, response.text

    view = _matrix_view(client, result["matrix_id"])
    assert {document["id"] for document in view["documents"]} == set(env["documents"])
    assert outsider not in {document["id"] for document in view["documents"]}
    assert [document["paper_no"] for document in view["documents"]] == sorted(
        document["paper_no"] for document in view["documents"]
    )
    deleted_row = next(document for document in view["documents"] if document["id"] == deleted)
    assert deleted_row["title"]
    assert len(view["cells"]) == len(env["documents"]) * len(FIELD_KEYS)
    assert any(cell["document_id"] == deleted and cell["evidence_ids"] for cell in view["cells"])


async def test_matrix_view_batches_evidence_link_queries(client: httpx.Client, live_server, corpus: list[pathlib.Path]) -> None:
    env = await _prepare(client, live_server, corpus, name="批量证据链接", fields=FIELDS)
    result = await _generate(client, env)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if statement.lstrip().upper().startswith("SELECT") and "evidence_links" in statement:
            statements.append(statement)

    event.listen(env["db"].engine, "before_cursor_execute", record)
    try:
        _matrix_view(client, result["matrix_id"])
    finally:
        event.remove(env["db"].engine, "before_cursor_execute", record)
    assert len(statements) == 1, statements


# ---------------------------------------------------------------------------
# carried data must not leak into the model's alias whitelist
# ---------------------------------------------------------------------------


async def test_carried_difference_evidence_is_not_in_model_alias_whitelist(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="携带证据别名隔离", fields=FIELDS)
    first = await _generate(client, env)
    payload = env["gateway"].matrix_payloads[-1]
    assert [item["key"] for item in payload["dimensions"]] == FIELD_KEYS

    with env["db"].session() as session:
        document_id = env["documents"][0]
        page = session.execute(select(Page).where(Page.document_id == document_id)).scalars().first()
        assert page is not None
        text = "仅被携带差异组引用的证据"
        block = Block(
            id=new_id("blk"),
            document_id=document_id,
            page_id=page.id,
            page_index=page.pdf_page_index,
            block_no=777,
            reading_order=777,
            kind="text",
            bbox_json=[0, 0, 1, 1],
            char_start=0,
            char_end=len(text),
            text=text,
            section="appendix",
            indexed=False,
        )
        session.add(block)
        session.flush()
        target = Evidence(
            id=build_evidence_id(env["project"]["id"], document_id, page.pdf_page_index, 777, text),
            project_id=env["project"]["id"],
            document_id=document_id,
            block_id=block.id,
            page_id=page.id,
            page_index=page.pdf_page_index,
            quote_raw=text,
            quote_norm=normalize_quote(text),
            quote_hash=quote_hash(text),
            bbox_json=[0, 0, 1, 1],
            char_start=0,
            char_end=len(text),
            parser_version="1",
            state="active",
            confidence="high",
        )
        session.add(target)
        session.flush()
        group = session.execute(select(DifferenceGroup).where(DifferenceGroup.matrix_id == first["matrix_id"])).scalars().first()
        assert group is not None
        side = session.execute(select(DifferenceSide).where(DifferenceSide.group_id == group.id)).scalars().first()
        assert side is not None
        side.evidence_ids_json = [target.id]
        target_id = target.id

    patched = client.patch(
        f"/api/v1/templates/{env['template']['id']}",
        json={"fields": [FIELDS[0], {**FIELDS[1], "label": "研究局限（改）"}]},
    ).json()
    second = await _generate(client, env, template_id=patched["id"])
    assert env["gateway"].matrix_calls == 2
    payload = env["gateway"].matrix_payloads[-1]
    visible_aliases = {item["alias"] for document in payload["documents"] for item in document.get("evidence", []) if item.get("alias")}
    assert set(env["gateway"].alias_maps[-1]) == visible_aliases
    assert target_id not in env["gateway"].alias_maps[-1].values()

    groups = _matrix_view(client, second["matrix_id"])["difference_groups"]
    carried = next(group for group in groups if group["dimension_key"] == "core_claim")
    assert target_id in {evidence_id for side in carried["sides"] for evidence_id in side["evidence_ids"]}


# ---------------------------------------------------------------------------
# carry-over respects the current card version / extraction semantics
# ---------------------------------------------------------------------------


async def _mark_cells_as_old(db, matrix_id: str) -> None:
    with db.session() as session:
        for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)).scalars():
            cell.text = "旧矩阵内容"


async def test_newer_card_version_prevents_old_cells_from_being_carried(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="卡片版本携带门槛", fields=FIELDS)
    # the first matrix is built from a legacy-semantics card snapshot
    with env["db"].session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == env["documents"][0], PaperCard.is_current.is_(True))
        ).scalars().first()
        assert card is not None
        fields_json = dict(card.fields_json)
        fields_json["template"] = {**fields_json.get("template", {}), "extraction_semantics_version": "0"}
        card.fields_json = fields_json
    first = await _generate(client, env)
    await _mark_cells_as_old(env["db"], first["matrix_id"])
    # a newer card version is regenerated under the current semantics
    await generate_paper_card(
        env["db"], env["gateway"], project_id=env["project"]["id"], document_id=env["documents"][0], template_id=env["template"]["id"]
    )

    second = await _generate(client, env)
    assert env["gateway"].matrix_calls == 2
    payload = env["gateway"].matrix_payloads[-1]
    assert [dimension["key"] for dimension in payload["dimensions"]] == FIELD_KEYS
    assert second["carried_cells"] == len(FIELD_KEYS)
    view = _matrix_view(client, second["matrix_id"])
    regenerated = [cell for cell in view["cells"] if cell["document_id"] == env["documents"][0]]
    assert regenerated
    assert all(cell["text"] != "旧矩阵内容" for cell in regenerated)


async def test_legacy_card_semantics_prevents_old_cells_from_being_carried(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="卡片语义携带门槛", fields=FIELDS)
    first = await _generate(client, env)
    await _mark_cells_as_old(env["db"], first["matrix_id"])
    with env["db"].session() as session:
        card = session.execute(
            select(PaperCard).where(PaperCard.document_id == env["documents"][0], PaperCard.is_current.is_(True))
        ).scalars().first()
        assert card is not None
        fields_json = dict(card.fields_json)
        fields_json["template"] = {**fields_json.get("template", {}), "extraction_semantics_version": "0"}
        card.fields_json = fields_json

    second = await _generate(client, env)
    assert env["gateway"].matrix_calls == 2
    payload = env["gateway"].matrix_payloads[-1]
    assert [dimension["key"] for dimension in payload["dimensions"]] == FIELD_KEYS
    assert second["carried_cells"] == len(FIELD_KEYS)
    view = _matrix_view(client, second["matrix_id"])
    assert all(cell["text"] != "旧矩阵内容" for cell in view["cells"] if cell["document_id"] == env["documents"][0])


# ---------------------------------------------------------------------------
# stance rules
# ---------------------------------------------------------------------------


async def test_unknown_stance_is_a_schema_violation(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="非法立场", fields=FIELDS)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        result["cells"][0]["stance"] = "supported"
        return result

    env["gateway"].matrix_builder = builder
    before = _count(env["db"], Matrix)
    with pytest.raises(CoScienceError) as excinfo:
        await _generate(client, env)
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert _count(env["db"], Matrix) == before


async def test_reported_cell_without_evidence_is_downgraded_to_insufficient(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    env = await _prepare(client, live_server, corpus, name="缺证据立场", fields=FIELDS)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        documents = payload["documents"]
        for cell in result["cells"]:
            if cell["document_id"] == documents[1]["document_id"] and cell["dimension_key"] == "core_claim":
                cell["stance"] = "reported"
                cell["evidence_ids"] = []
        return result

    env["gateway"].matrix_builder = builder
    result = await _generate(client, env)
    cells = {
        (cell["document_id"], cell["dimension_key"]): cell
        for cell in _matrix_view(client, result["matrix_id"])["cells"]
    }
    assert cells[(env["documents"][1], "core_claim")]["stance"] == "insufficient_evidence"


async def test_not_reported_cell_is_stored_empty(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    fields = [*FIELDS, {"key": "unreported_probe", "label": "未测量维度", "source": "body", "depends_on": []}]
    env = await _prepare(client, live_server, corpus, name="未报告空值", fields=fields)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        document = payload["documents"][0]
        for cell in result["cells"]:
            if cell["document_id"] == document["document_id"] and cell["dimension_key"] == "unreported_probe":
                cell["stance"] = "not_reported"
                cell["text"] = ""
                cell["evidence_ids"] = []
        return result

    env["gateway"].matrix_builder = builder
    result = await _generate(client, env)
    cell = next(
        cell
        for cell in _matrix_view(client, result["matrix_id"])["cells"]
        if cell["document_id"] == env["documents"][0] and cell["dimension_key"] == "unreported_probe"
    )
    assert cell["stance"] == "not_reported"
    assert cell["text"] == ""
    assert cell["evidence_ids"] == []
    assert cell["evidence_count"] == 0


async def test_not_reported_cell_with_text_is_normalized_empty(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    fields = [*FIELDS, {"key": "unreported_probe", "label": "未测量维度", "source": "body", "depends_on": []}]
    env = await _prepare(client, live_server, corpus, name="未报告带文本归一化", fields=fields)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        document = payload["documents"][0]
        alias = next(item["alias"] for item in document.get("evidence", []) if item.get("alias"))
        for cell in result["cells"]:
            if cell["document_id"] == document["document_id"] and cell["dimension_key"] == "unreported_probe":
                cell["stance"] = "not_reported"
                cell["text"] = "这段文本不应导致整张矩阵失败。"
                cell["evidence_ids"] = [alias]
        return result

    env["gateway"].matrix_builder = builder
    result = await _generate(client, env)
    cell = next(
        cell
        for cell in _matrix_view(client, result["matrix_id"])["cells"]
        if cell["document_id"] == env["documents"][0] and cell["dimension_key"] == "unreported_probe"
    )
    assert cell["stance"] == "not_reported"
    assert cell["text"] == ""
    assert cell["evidence_ids"] == []
    assert cell["evidence_count"] == 0


async def test_insufficient_evidence_cell_keeps_explanation_and_blank_reported_downgrades(
    client: httpx.Client, live_server, corpus: list[pathlib.Path]
) -> None:
    fields = [*FIELDS, {"key": "unreported_probe", "label": "证据不足维度", "source": "body", "depends_on": []}]
    env = await _prepare(client, live_server, corpus, name="证据不足兼容", fields=fields)

    def builder(payload: dict[str, Any]) -> dict[str, Any]:
        result = _default_matrix(payload)
        doc0, doc1 = payload["documents"][0], payload["documents"][1]
        doc0_alias = next(item["alias"] for item in doc0.get("evidence", []) if item.get("alias"))
        for cell in result["cells"]:
            if cell["document_id"] == doc0["document_id"] and cell["dimension_key"] == "unreported_probe":
                cell["stance"] = "insufficient_evidence"
                cell["text"] = "仅在引言一笔带过，缺少实证依据。"
                cell["evidence_ids"] = [doc0_alias]
            if cell["document_id"] == doc1["document_id"] and cell["dimension_key"] == "unreported_probe":
                cell["stance"] = "reported"
                cell["text"] = "   "
                cell["evidence_ids"] = []
        return result

    env["gateway"].matrix_builder = builder
    result = await _generate(client, env)
    view_cells = {
        (cell["document_id"], cell["dimension_key"]): cell
        for cell in _matrix_view(client, result["matrix_id"])["cells"]
    }
    insufficient_cell = view_cells[(env["documents"][0], "unreported_probe")]
    assert insufficient_cell["stance"] == "insufficient_evidence"
    assert insufficient_cell["text"] == "仅在引言一笔带过，缺少实证依据。"
    assert insufficient_cell["evidence_count"] == 1

    blank_reported_cell = view_cells[(env["documents"][1], "unreported_probe")]
    assert blank_reported_cell["stance"] == "insufficient_evidence"
    assert blank_reported_cell["text"] == ""
    assert blank_reported_cell["evidence_count"] == 0
