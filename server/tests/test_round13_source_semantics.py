"""Round-13 cards & matrix: template ``source`` must actually filter evidence.

Covers:
- card payload gives each field its own allowed_evidence_aliases by block kind;
- the model citing a wrong-source alias for a field is REJECTED (not trusted
  by its own claim), and a missing source yields an explicit not_reported;
- the matrix payload carries per-document template_fields with their
  source-matched evidence (even outside the generic top-6 candidates);
- old unverified non-body values are never blindly reused via field-hash;
- depends_on fields provide their completed values as context.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from app.ids import new_id
from app.models import Block, Claim, Evidence, Page, PaperCard
from app.parsing.pdf import normalize_quote, quote_hash
from app.services.analysis import generate_matrix, generate_paper_card
from app.services.evidence import build_evidence_id
from app.services.templates import EXTRACTION_SEMANTICS_VERSION
from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments
from tests.test_round12_merge_questions import _project

DEFAULT_KEYS = ["research_question", "core_claim", "theory_method", "sample_data", "key_evidence", "main_conclusion", "applicability", "limitation"]
FIGURE_FIELD = {"key": "figure_takeaway", "label": "核心图示要点", "source": "figure_caption", "depends_on": []}
TABLE_FIELD = {"key": "sample_table", "label": "样本表格", "source": "table", "depends_on": []}


class _SourceAwareGateway:
    """A gateway the tests fully control: records payloads; returns field
    citations chosen from allowed aliases, or deliberately wrong ones."""

    def __init__(self, *, mode: str = "valid") -> None:
        self.mode = mode
        self.card_payloads: list[dict] = []
        self.matrix_payloads: list[dict] = []
        self.alias_maps: list[dict] = []

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        self.alias_maps.append(dict(alias_map))
        if stage == "paper_card":
            self.card_payloads.append(dict(payload))
            template = payload.get("template") or {}
            fields = [f for f in template.get("fields", []) if isinstance(f, dict)]
            custom = [f for f in fields if f.get("key") not in set(DEFAULT_KEYS)]
            from app.services.analysis import SUMMARY_SLOTS

            summary_evidence = payload.get("evidence", [])[:5]
            template_fields = []
            for field in custom:
                allowed = field.get("allowed_evidence_aliases") or []
                if self.mode == "wrong_source":
                    # cite a body alias even though the field asks for a figure/table
                    body_alias = next(
                        (item["alias"] for item in payload.get("evidence", []) if item.get("alias") and item.get("alias") not in allowed),
                        None,
                    )
                    template_fields.append(
                        {"key": field["key"], "text": "故意引用错误来源。", "evidence_ids": [body_alias] if body_alias else [], "statement_type": "direct"}
                    )
                elif self.mode == "no_source":
                    template_fields.append({"key": field["key"], "text": "论文未报告该来源。", "evidence_ids": [], "statement_type": "direct"})
                else:
                    if not allowed:
                        template_fields.append({"key": field["key"], "text": "该来源无可用证据。", "evidence_ids": [], "statement_type": "not_reported"})
                    else:
                        template_fields.append(
                            {"key": field["key"], "text": f"{field.get('label')}：来自对应来源。", "evidence_ids": [allowed[0]], "statement_type": "direct"}
                        )
            return {
                "_meta": {"model_id": "src-fake", "prompt_hash": "src-hash", "provider_mode": "mock", "model_call_id": "mc-src"},
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": [item["alias"]] if item.get("alias") else []}
                    for slot, item in zip(SUMMARY_SLOTS, summary_evidence + [None] * 5, strict=False)
                ],
                "template_fields": template_fields,
            }
        # matrix
        self.matrix_payloads.append(dict(payload))
        documents = payload.get("documents", [])
        dimensions = [d["key"] for d in payload.get("dimensions", [])]
        cells = []
        for doc in documents:
            doc_evidence = [e for e in doc.get("evidence", []) if e.get("alias")]
            for key in dimensions:
                # cells cite evidence that this column's source allows, preferring
                # the template-field evidence if present
                cell_evidence = []
                field_values = doc.get("template_fields") or {}
                if key in field_values:
                    cell_evidence = field_values[key][0].get("evidence_ids", [])
                elif doc_evidence:
                    cell_evidence = [doc_evidence[0]["alias"]]
                cells.append(
                    {"document_id": doc["document_id"], "dimension_key": key, "text": f"{doc.get('paper_no')} 的 {key}。", "stance": "reported", "evidence_ids": cell_evidence}
                )
        groups = []
        if len(documents) >= 2 and dimensions:
            left, right = documents[0], documents[1]
            left_alias = next((alias for item in left.get("template_fields", {}).get(dimensions[0], []) for alias in item.get("evidence_ids", [])), None)
            right_alias = next((alias for item in right.get("template_fields", {}).get(dimensions[0], []) for alias in item.get("evidence_ids", [])), None)
            if left_alias and right_alias:
                groups.append(
                    {
                        "dimension_key": dimensions[0],
                        "relation": "genuine_difference",
                        "comparability": "comparable",
                        "rationale": "两篇观点不同。",
                        "sides": [
                            {"document_id": left["document_id"], "position": "左", "evidence_ids": [left_alias]},
                            {"document_id": right["document_id"], "position": "右", "evidence_ids": [right_alias]},
                        ],
                    }
                )
        return {
            "_meta": {"model_id": "src-fake", "prompt_hash": "src-hash", "provider_mode": "mock", "model_call_id": "mc-src-matrix"},
            "schema_version": "1.0",
            "dimensions": dimensions,
            "cells": cells,
            "difference_groups": groups,
        }


    async def complete_structured(self, contract, payload, **kwargs):
        raw = await self.complete_json(
            stage=contract.stage,
            payload=payload,
            alias_map=kwargs.get("alias_map") or {},
            project_id=kwargs.get("project_id") or "",
        )
        group = payload["group"]
        if contract.stage == "paper_card":
            aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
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
            ):
                raw.setdefault(
                    field,
                    [
                        {
                            "text": f"{field} 的内容。",
                            "evidence_ids": aliases[:1],
                            "statement_type": "direct",
                            "verification_note": "",
                        }
                    ],
                )
            existing = {
                entry.get("key")
                for entry in raw.get("template_fields") or []
                if isinstance(entry, dict)
            }
            for entry in (payload.get("template") or {}).get("fields", []):
                key = entry.get("key")
                if key and key not in existing:
                    raw["template_fields"].append(
                        {
                            "key": key,
                            "text": f"{key} 的提取。",
                            "evidence_ids": aliases[:1],
                            "statement_type": "direct",
                            "verification_note": "",
                        }
                    )
            return card_group_arguments(raw, group, payload)
        return matrix_group_arguments(raw, group)

def _parsed_docs(client: httpx.Client, project_id: str, corpus, count: int) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_ids


def _figure_caption_evidence_id(db, document_id: str) -> str | None:
    with db.session() as session:
        rows = (
            session.execute(
                select(Evidence, Block).join(Block, Evidence.block_id == Block.id).where(Evidence.document_id == document_id, Block.kind == "figure_caption")
            ).all()
        )
        return rows[0][0].id if rows else None


async def test_card_payload_restricts_aliases_per_source(client: httpx.Client, live_server, corpus) -> None:
    """Uses the real P2 paper so a genuine figure_caption block exists."""
    import pathlib

    real_p2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    if not real_p2.exists():
        pytest.skip("real P2 fixture missing")
    project = client.post(
        "/api/v1/projects",
        json={"name": "来源约束项目", "research_direction": "反馈", "research_question": "反?", "purpose": "综述"},
    ).json()
    imported = import_corpus(client, project["id"], [real_p2])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    db = live_server["app"].state.db
    figure_id = _figure_caption_evidence_id(db, document_id)
    assert figure_id, "真实 P2 解析后必须存在 figure_caption 证据"

    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "图注模板", "fields": [FIGURE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()

    gateway = _SourceAwareGateway()
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])
    payload = next(
        item
        for item in gateway.card_payloads
        if any(field["key"] == "figure_takeaway" for field in item["template"]["fields"])
    )
    fields_by_key = {field["key"]: field for field in payload["template"]["fields"]}
    figure_field = fields_by_key["figure_takeaway"]
    assert "allowed_evidence_aliases" in figure_field, figure_field.keys()
    figure_aliases = figure_field["allowed_evidence_aliases"]
    assert figure_aliases, "图注字段必须获得图注证据的 alias 白名单"
    evidence_catalog = {item["alias"]: item for item in payload["evidence"]}
    assert all(alias in evidence_catalog for alias in figure_aliases), "每个允许 alias 都必须附带模型可读的原文，而不是空编号"
    with db.session() as session:
        figure_count = len(
            session.execute(
                select(Evidence).join(Block, Evidence.block_id == Block.id).where(Evidence.document_id == document_id, Block.kind == "figure_caption")
            ).scalars().all()
        )
    assert len(figure_aliases) == min(figure_count, 6), "图注白名单不能受通用前12条候选限制"
    # cross-check: the stored citation is the real figure evidence id
    card = result["card"]
    assert card["template_fields"]["figure_takeaway"][0]["evidence_ids"][0] == figure_id


async def test_wrong_source_citation_is_rejected_not_trusted(client: httpx.Client, live_server, corpus) -> None:
    import pathlib

    real_p2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    if not real_p2.exists():
        pytest.skip("real P2 fixture missing")
    project = _project(client, "错来源拒绝项目")
    imported = import_corpus(client, project["id"], [real_p2])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "错来源模板", "fields": [FIGURE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway(mode="wrong_source")
    db = live_server["app"].state.db
    with pytest.raises(Exception) as excinfo:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id, template_id=template["id"])
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


async def test_missing_source_is_not_reported_not_fabricated(client: httpx.Client, live_server, corpus) -> None:
    """A table field on a paper without ruled tables -> explicit not_reported."""
    project = _project(client, "无表格来源项目")
    document_ids = _parsed_docs(client, project["id"], corpus, 1)
    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "表格模板", "fields": [TABLE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway()
    db = live_server["app"].state.db
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_ids[0], template_id=template["id"])
    entry = result["card"]["template_fields"]["sample_table"][0]
    assert entry["statement_type"] == "not_reported", entry
    assert entry["evidence_ids"] == []


async def test_matrix_payload_carries_template_fields_and_source_evidence(client: httpx.Client, live_server, corpus) -> None:
    import pathlib

    real_p2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    if not real_p2.exists():
        pytest.skip("real P2 fixture missing")
    project = _project(client, "矩阵来源项目")
    imported = import_corpus(client, project["id"], [real_p2, corpus[0]])
    real_doc, other_doc = imported["files"][0]["document_id"], imported["files"][1]["document_id"]
    for document_id in (real_doc, other_doc):
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "图注矩阵模板", "fields": [FIGURE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway()
    db = live_server["app"].state.db
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=real_doc, template_id=template["id"])
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=other_doc, template_id=template["id"])
    matrix = await generate_matrix(db, gateway, project_id=project["id"], document_ids=[real_doc, other_doc], template_id=template["id"])

    payload = gateway.matrix_payloads[-1]
    real_row = next(doc for doc in payload["documents"] if doc["document_id"] == real_doc)
    assert "template_fields" in real_row, real_row.keys()
    figure_entry = real_row["template_fields"].get("figure_takeaway")
    assert figure_entry, real_row["template_fields"].keys()
    assert figure_entry[0].get("evidence_ids"), "矩阵载荷的图注字段必须携带自身证据 alias"

    view = client.get(f"/api/v1/matrices/{matrix['matrix_id']}").json()
    figure_cells = [cell for cell in view["cells"] if cell["dimension_key"] == "figure_takeaway" and cell["document_id"] == real_doc]
    assert figure_cells, view["cells"][:2]
    assert figure_cells[0]["evidence_ids"], "矩阵图注列必须引用 figure_caption 证据"
    figure_id_in_matrix = figure_cells[0]["evidence_ids"][0]
    assert figure_id_in_matrix == _figure_caption_evidence_id(db, real_doc)


async def test_matrix_keeps_referenced_evidence_beyond_the_candidate_limit(client: httpx.Client, live_server, corpus) -> None:
    import copy
    import pathlib

    real_p2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    project = _project(client, "矩阵候选上限项目")
    imported = import_corpus(client, project["id"], [real_p2, corpus[0]])
    real_doc, other_doc = imported["files"][0]["document_id"], imported["files"][1]["document_id"]
    for document_id in (real_doc, other_doc):
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "图注候选上限模板", "fields": [FIGURE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway()
    db = live_server["app"].state.db
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=real_doc, template_id=template["id"])
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=other_doc, template_id=template["id"])

    target_id = ""
    with db.session() as session:
        previous_page = session.execute(select(Page).where(Page.document_id == real_doc)).scalars().first()
        for offset in range(3):
            text = f"Figure {7 + offset}. Supplemental experiment detail"
            page = Page(id=new_id("pg"), document_id=real_doc, parse_run_id=previous_page.parse_run_id, pdf_page_index=6 + offset)
            session.add(page)
            session.flush()
            block = Block(
                id=new_id("blk"), document_id=real_doc, page_id=page.id, page_index=page.pdf_page_index,
                block_no=100 + offset, reading_order=100 + offset, kind="figure_caption", bbox_json=[0, 0, 1, 1],
                char_start=0, char_end=len(text), text=text, section="body", indexed=True,
            )
            session.add(block)
            session.flush()
            evidence = Evidence(
                id=build_evidence_id(project["id"], real_doc, page.pdf_page_index, block.block_no, text),
                project_id=project["id"], document_id=real_doc, block_id=block.id, page_id=page.id,
                page_index=page.pdf_page_index, quote_raw=text, quote_norm=normalize_quote(text),
                quote_hash=quote_hash(text), bbox_json=[0, 0, 1, 1], char_start=0, char_end=len(text),
                parser_version="1", state="active", confidence="high",
            )
            session.add(evidence)
            target_id = evidence.id
        card = session.execute(select(PaperCard).where(PaperCard.document_id == real_doc, PaperCard.is_current.is_(True))).scalar_one()
        fields_json = copy.deepcopy(card.fields_json)
        fields_json["template_fields"]["figure_takeaway"] = [{"text": "补充图注的要点", "evidence_ids": [target_id], "statement_type": "direct"}]
        card.fields_json = fields_json
        session.flush()

    await generate_matrix(db, gateway, project_id=project["id"], document_ids=[real_doc, other_doc], template_id=template["id"])
    row = next(doc for doc in gateway.matrix_payloads[-1]["documents"] if doc["document_id"] == real_doc)
    target_alias = next(alias for alias, evidence_id in gateway.alias_maps[-1].items() if evidence_id == target_id)
    assert any(item["alias"] == target_alias and item["text"].startswith("Figure 9.") for item in row["evidence"])


async def test_matrix_rejects_a_body_alias_for_a_figure_column(client: httpx.Client, live_server, corpus) -> None:
    import pathlib

    real_p2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    project = _project(client, "矩阵错来源拒绝项目")
    imported = import_corpus(client, project["id"], [real_p2, corpus[0]])
    real_doc, other_doc = imported["files"][0]["document_id"], imported["files"][1]["document_id"]
    for document_id in (real_doc, other_doc):
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "矩阵错来源模板", "fields": [FIGURE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway()
    db = live_server["app"].state.db
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=real_doc, template_id=template["id"])
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=other_doc, template_id=template["id"])
    original_complete = gateway.complete_json

    async def wrong_matrix_source(*, stage, payload, alias_map, project_id, **kwargs):
        result = await original_complete(stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs)
        if stage == "matrix":
            row = next(doc for doc in payload["documents"] if doc["document_id"] == real_doc)
            allowed = row["template_fields"]["figure_takeaway"][0]["evidence_ids"]
            wrong_alias = next(item["alias"] for item in row["evidence"] if item["alias"] not in allowed)
            for cell in result["cells"]:
                if cell["document_id"] == real_doc and cell["dimension_key"] == "figure_takeaway":
                    cell["evidence_ids"] = [wrong_alias]
        return result

    gateway.complete_json = wrong_matrix_source
    with pytest.raises(Exception) as excinfo:
        await generate_matrix(db, gateway, project_id=project["id"], document_ids=[real_doc, other_doc], template_id=template["id"])
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"


async def test_old_unverified_non_body_values_are_not_reused_by_hash(client: httpx.Client, live_server, corpus) -> None:
    """A card written before source validation must not be blindly reused."""
    project = _project(client, "语义版本项目")
    document_ids = _parsed_docs(client, project["id"], corpus, 1)
    template = client.post(
        f"/api/v1/projects/{project['id']}/templates",
        json={"name": "语义模板", "fields": [TABLE_FIELD, *({"key": key, "label": key} for key in DEFAULT_KEYS)]},
    ).json()
    gateway = _SourceAwareGateway(mode="no_source")
    db = live_server["app"].state.db
    await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_ids[0], template_id=template["id"])
    # simulate a legacy card: drop the semantics marker but keep the value hash
    with db.session() as session:
        card = (
            session.execute(select(PaperCard).where(PaperCard.document_id == document_ids[0], PaperCard.is_current.is_(True))).scalars().first()
        )
        fields_json = dict(card.fields_json)
        fields_json["template"]["extraction_semantics_version"] = "0"
        card.fields_json = fields_json
        session.flush()

    # generating again must NOT reuse the legacy table value (no table source here)
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_ids[0], template_id=template["id"])
    entry = result["card"]["template_fields"]["sample_table"][0]
    assert entry["statement_type"] == "not_reported"
    assert result["card"]["template"]["extraction_semantics_version"] == EXTRACTION_SEMANTICS_VERSION


async def test_depends_on_fields_provide_completed_context(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "依赖上下文项目")
    document_ids = _parsed_docs(client, project["id"], corpus, 1)
    fields = [
        {"key": "study_design", "label": "研究设计", "source": "body", "depends_on": []},
        {"key": "intervention", "label": "干预措施", "source": "body", "depends_on": ["study_design"]},
    ]
    template = client.post(f"/api/v1/projects/{project['id']}/templates", json={"name": "依赖模板", "fields": fields}).json()
    gateway = _SourceAwareGateway()
    db = live_server["app"].state.db
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_ids[0], template_id=template["id"])
    template_calls = [
        (payload, alias_map)
        for payload, alias_map in zip(gateway.card_payloads, gateway.alias_maps, strict=False)
        if any(field["key"] == "study_design" for field in payload["template"]["fields"])
    ]
    deps_calls = [
        (payload, alias_map)
        for payload, alias_map in zip(gateway.card_payloads, gateway.alias_maps, strict=False)
        if any(field["key"] == "intervention" for field in payload["template"]["fields"])
    ]
    assert len(template_calls) == 1, "前置字段必须只在前置组请求"
    assert len(deps_calls) == 1, "依赖字段必须在依赖组请求"
    assert {field["key"] for field in template_calls[0][0]["template"]["fields"]} == {"study_design"}
    intervention = next(
        field for field in deps_calls[0][0]["template"]["fields"] if field["key"] == "intervention"
    )
    actual = intervention["depends_on_values"]["study_design"][0]
    expected = result["card"]["template_fields"]["study_design"][0]
    assert actual["text"] == expected["text"]
    assert actual["statement_type"] == expected["statement_type"]
    cited = actual["evidence_ids"][0]
    assert deps_calls[0][1].get(cited, cited) == expected["evidence_ids"][0]


async def test_real_caption_evidence_is_not_reused_for_body_dimensions(client: httpx.Client, live_server, corpus) -> None:
    import pathlib

    papers = sorted((pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers").glob("*.pdf"))
    project = _project(client, "真实图注与正文隔离项目")
    imported = import_corpus(client, project["id"], papers)
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    db = live_server["app"].state.db
    gateway = live_server["app"].state.gateway
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)
    with db.session() as session:
        for document_id in document_ids:
            statuses = session.execute(select(Claim.status).where(Claim.document_id == document_id, Claim.kind == "summary")).scalars().all()
            assert statuses == ["ok"] * 5
    matrix = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids)
    cells = client.get(f"/api/v1/matrices/{matrix['matrix_id']}").json()["cells"]
    assert len(cells) == 48
    with db.session() as session:
        for cell in cells:
            for evidence_id in cell["evidence_ids"]:
                kind = session.execute(select(Block.kind).join(Evidence, Evidence.block_id == Block.id).where(Evidence.id == evidence_id)).scalar_one()
                assert kind == "text", f"正文列 {cell['dimension_key']} 不应引用 {kind}"
