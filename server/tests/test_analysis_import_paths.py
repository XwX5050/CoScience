"""Compatibility contract for the analysis.py split.

These tests lock the public surface and the observable behaviour of paper-card
and matrix generation BEFORE the implementation moves out of
``app.services.analysis`` into ``paper_cards``/``matrices``. They must keep
passing unchanged after the move: same import path, same signatures, same
model-call counts, same stored rows.
"""

from __future__ import annotations

import inspect

import httpx
from sqlalchemy import func, select

from tests.conftest import import_corpus, wait_task
from tests.test_ai_card_matrix_integration import card_group_arguments, matrix_group_arguments

CARD_FIELD_KEYS = [
    "background_and_problem",
    "core_contribution",
    "theoretical_framework",
    "methods",
    "sample_and_data",
    "main_results",
    "conclusions",
    "limitations",
    "applicability",
]

CARD_RESULT_KEYS = {
    "document_id",
    "artifact_version",
    "card",
    "model_call_id",
    "provider_mode",
    "violations",
    "used_evidence",
}

MATRIX_RESULT_KEYS = {
    "matrix_id",
    "artifact_version",
    "status",
    "template_id",
    "template_version",
    "cells",
    "carried_cells",
    "difference_groups",
    "genuine_difference_groups",
    "total_difference_groups",
    "missing_documents",
    "violations",
    "model_call_id",
}

def _project(client: httpx.Client, name: str) -> dict:
    return client.post(
        "/api/v1/projects",
        json={"name": name, "research_direction": "反馈与学习效果", "research_question": "反馈如何影响学习？", "purpose": "综述"},
    ).json()


class _RecordingGateway:
    """Returns deterministic card/matrix JSON and counts model calls."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.card_calls = 0
        self.matrix_calls = 0
        self.matrix_group_calls = 0
        self._matrix_generation_open = False

    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        self.calls.append({"stage": stage, "payload": payload, "alias_map": alias_map})
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        if stage == "paper_card":
            from app.services.analysis import SUMMARY_SLOTS

            self.card_calls += 1
            return {
                "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for slot in SUMMARY_SLOTS
                ],
                **{
                    field: [{"text": f"{field} 的内容。", "evidence_ids": aliases[:1], "statement_type": "direct"}]
                    for field in CARD_FIELD_KEYS
                },
                "template_fields": [
                    {"key": entry["key"], "text": f"{entry['key']} 的提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for entry in payload["template"]["fields"]
                ],
            }
        self.matrix_calls += 1
        documents = payload.get("documents", [])
        dimension_keys = [item["key"] for item in payload.get("dimensions", [])]
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimension_keys:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{document['paper_no']} 在 {key} 的观点。",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        groups = []
        if len(documents) >= 2:
            left, right = documents[0], documents[1]
            left_aliases = [item["alias"] for item in left.get("evidence", []) if item.get("alias")]
            right_aliases = [item["alias"] for item in right.get("evidence", []) if item.get("alias")]
            if left_aliases and right_aliases:
                groups.append(
                    {
                        "dimension_key": "main_conclusion",
                        "relation": "genuine_difference",
                        "comparability": "partially_comparable",
                        "rationale": "两篇观点不同。",
                        "sides": [
                            {"document_id": left["document_id"], "position": "左", "evidence_ids": left_aliases[:1]},
                            {"document_id": right["document_id"], "position": "右", "evidence_ids": right_aliases[:1]},
                        ],
                    }
                )
        return {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "dimensions": dimension_keys,
            "cells": cells,
            "difference_groups": groups,
        }



    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        self.calls.append({"stage": contract.stage, "payload": payload, "group": group})
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        if contract.stage == "paper_card":
            from app.services.analysis import SUMMARY_SLOTS

            self.card_calls += 1
            raw = {
                "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
                "schema_version": "1.0",
                "document_id": payload.get("document_id"),
                "summary_sentences": [
                    {"slot": slot, "text": f"{slot} 的句子。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for slot in SUMMARY_SLOTS
                ],
                **{
                    field: [{"text": f"{field} 的内容。", "evidence_ids": aliases[:1], "statement_type": "direct"}]
                    for field in CARD_FIELD_KEYS
                },
                "template_fields": [
                    {"key": entry["key"], "text": f"{entry['key']} 的提取。", "evidence_ids": aliases[:1], "statement_type": "direct"}
                    for entry in payload["template"]["fields"]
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
        dimension_keys = [item["key"] for item in payload.get("dimensions", [])]
        cells = []
        for document in documents:
            doc_aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for key in dimension_keys:
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": key,
                        "text": f"{document['paper_no']} 在 {key} 的观点。",
                        "stance": "reported",
                        "evidence_ids": doc_aliases[:1],
                    }
                )
        groups = []
        if len(documents) >= 2 and "main_conclusion" in dimension_keys:
            left, right = documents[0], documents[1]
            left_aliases = [item["alias"] for item in left.get("evidence", []) if item.get("alias")]
            right_aliases = [item["alias"] for item in right.get("evidence", []) if item.get("alias")]
            if left_aliases and right_aliases:
                groups.append(
                    {
                        "dimension_key": "main_conclusion",
                        "relation": "genuine_difference",
                        "comparability": "limited",
                        "rationale": "两篇观点不同。",
                        "sides": [
                            {"document_id": left["document_id"], "position": "左", "evidence_ids": left_aliases[:1]},
                            {"document_id": right["document_id"], "position": "右", "evidence_ids": right_aliases[:1]},
                        ],
                    }
                )
        raw = {
            "_meta": {"model_id": "fake-model", "prompt_hash": "fake-prompt-hash", "provider_mode": "mock", "model_call_id": "mc-fake"},
            "schema_version": "1.0",
            "dimensions": dimension_keys,
            "cells": cells,
            "difference_groups": groups,
        }
        return matrix_group_arguments(raw, group)

def _count(db, model, **filters) -> int:
    with db.session() as session:
        stmt = select(func.count()).select_from(model)
        for key, value in filters.items():
            stmt = stmt.where(getattr(model, key) == value)
        return int(session.execute(stmt).scalar() or 0)


def _count_project_links(db, project_id: str) -> int:
    from app.models import Claim, EvidenceLink

    with db.session() as session:
        return int(
            session.execute(
                select(func.count())
                .select_from(EvidenceLink)
                .join(Claim, EvidenceLink.claim_id == Claim.id)
                .where(Claim.project_id == project_id)
            ).scalar()
            or 0
        )


def _count_project_sides(db, project_id: str) -> int:
    from app.models import DifferenceGroup, DifferenceSide

    with db.session() as session:
        return int(
            session.execute(
                select(func.count())
                .select_from(DifferenceSide)
                .join(DifferenceGroup, DifferenceSide.group_id == DifferenceGroup.id)
                .where(DifferenceGroup.project_id == project_id)
            ).scalar()
            or 0
        )


def _signature_shape(function) -> list[tuple[str, str, object]]:
    return [
        (name, parameter.kind.name, parameter.default)
        for name, parameter in inspect.signature(function).parameters.items()
    ]


EMPTY = inspect.Parameter.empty
GENERATE_KW_ONLY = [
    ("project_id", "KEYWORD_ONLY", EMPTY),
    ("run_id", "KEYWORD_ONLY", None),
    ("task_step_id", "KEYWORD_ONLY", None),
    ("fault", "KEYWORD_ONLY", None),
    ("deadline_at", "KEYWORD_ONLY", None),
    ("cancel_event", "KEYWORD_ONLY", None),
    ("template_id", "KEYWORD_ONLY", None),
]
CARD_SIGNATURE = [
    ("db", "POSITIONAL_OR_KEYWORD", EMPTY),
    ("gateway", "POSITIONAL_OR_KEYWORD", EMPTY),
    ("project_id", "KEYWORD_ONLY", EMPTY),
    ("document_id", "KEYWORD_ONLY", EMPTY),
    *GENERATE_KW_ONLY[1:],
]
MATRIX_SIGNATURE = [
    ("db", "POSITIONAL_OR_KEYWORD", EMPTY),
    ("gateway", "POSITIONAL_OR_KEYWORD", EMPTY),
    ("project_id", "KEYWORD_ONLY", EMPTY),
    ("document_ids", "KEYWORD_ONLY", EMPTY),
    *GENERATE_KW_ONLY[1:],
]


# ---------------------------------------------------------------------------
# entry points: analysis.py stays the compatibility facade
# ---------------------------------------------------------------------------


def test_analysis_reexports_implementation_from_split_modules() -> None:
    import app.services.analysis as analysis
    import app.services.matrices as matrices
    import app.services.paper_cards as paper_cards

    assert analysis.generate_paper_card is paper_cards.generate_paper_card
    assert analysis.generate_matrix is matrices.generate_matrix
    assert analysis.validate_summary_sentences is paper_cards.validate_summary_sentences
    assert analysis.field_hash_by_key is paper_cards.field_hash_by_key
    assert inspect.getmodule(analysis.generate_paper_card).__name__ == "app.services.paper_cards"
    assert inspect.getmodule(analysis.generate_matrix).__name__ == "app.services.matrices"

    # constants are the very same objects, not copies that could drift
    assert analysis.SUMMARY_SLOTS is paper_cards.SUMMARY_SLOTS
    assert analysis.CARD_FIELDS is paper_cards.CARD_FIELDS
    assert analysis.PAPER_CARD_SCHEMA is paper_cards.PAPER_CARD_SCHEMA
    assert analysis.DIMENSIONS is matrices.DIMENSIONS
    assert analysis.DIMENSION_KEYS is matrices.DIMENSION_KEYS
    assert analysis.MATRIX_SCHEMA is matrices.MATRIX_SCHEMA
    assert analysis.ALLOWED_RELATIONS is matrices.ALLOWED_RELATIONS

    assert analysis.SUMMARY_SLOTS == ("problem", "method", "data", "result", "conclusion_limit")
    assert analysis.DIMENSION_KEYS == [dimension["key"] for dimension in analysis.DIMENSIONS]
    assert analysis.CARD_FIELDS == CARD_FIELD_KEYS


def test_generate_signatures_are_unchanged() -> None:
    from app.services.analysis import generate_matrix, generate_paper_card
    from app.services.matrices import generate_matrix as matrix_impl
    from app.services.paper_cards import generate_paper_card as card_impl

    assert _signature_shape(generate_paper_card) == CARD_SIGNATURE
    assert _signature_shape(generate_matrix) == MATRIX_SIGNATURE
    assert _signature_shape(card_impl) == CARD_SIGNATURE
    assert _signature_shape(matrix_impl) == MATRIX_SIGNATURE


def test_pure_helpers_keep_their_behaviour() -> None:
    from app.services.analysis import field_hash_by_key, validate_summary_sentences
    from app.services.templates import field_hash

    field = {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}
    fields = [field, {"key": "limitation", "label": "局限", "source": "body", "depends_on": []}]
    assert field_hash_by_key(fields, "core_claim") == field_hash(field)
    assert field_hash_by_key(fields, "missing") == ""

    valid = [
        {"slot": slot, "text": f"第{index}句。", "evidence_ids": ["E1"]}
        for index, slot in enumerate(("problem", "method", "data", "result", "conclusion_limit"))
    ]
    assert validate_summary_sentences(valid) == []
    assert validate_summary_sentences(valid[:4])
    assert validate_summary_sentences("not-a-list")


# ---------------------------------------------------------------------------
# behaviour: same calls, same rows, same result envelope
# ---------------------------------------------------------------------------


async def test_paper_card_generation_through_analysis_facade(client: httpx.Client, live_server, corpus) -> None:
    from app.models import Claim, PaperCard
    from app.services.analysis import generate_paper_card

    project = _project(client, "分析拆分卡片项目")
    imported = import_corpus(client, project["id"], [corpus[0]])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    gateway = _RecordingGateway()
    db = live_server["app"].state.db
    result = await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)

    assert set(result) == CARD_RESULT_KEYS
    assert result["document_id"] == document_id
    assert result["artifact_version"] == 1
    assert gateway.card_calls >= 4, "分组卡片只发送摘要/字段/模板组，不发送整卡"
    assert gateway.matrix_calls == 0
    card = result["card"]
    assert [sentence["slot"] for sentence in card["summary_sentences"]] == [
        "problem",
        "method",
        "data",
        "result",
        "conclusion_limit",
    ]
    assert list(card["template_fields"]) == [
        "research_question",
        "core_claim",
        "theory_method",
        "sample_data",
        "key_evidence",
        "main_conclusion",
        "applicability",
        "limitation",
    ]
    assert card["template"]["dependency_call_count"] >= 4
    assert card["template"]["extraction_semantics_version"] == "2"
    assert all(evidence_id.startswith("EV-") for evidence_id in result["used_evidence"])

    assert _count(db, PaperCard, document_id=document_id, is_current=True) == 1
    assert _count(db, Claim, document_id=document_id, kind="summary") == 5
    assert _count(db, Claim, document_id=document_id, kind="field") == 9
    assert _count(db, Claim, document_id=document_id, kind="template_field") == 8
    assert _count_project_links(db, project["id"]) == 5 + 9 + 8


async def test_matrix_generation_through_analysis_facade(client: httpx.Client, live_server, corpus) -> None:
    from app.models import Claim, DifferenceGroup, MatrixCell
    from app.services.analysis import generate_matrix, generate_paper_card

    project = _project(client, "分析拆分矩阵项目")
    imported = import_corpus(client, project["id"], [corpus[0], corpus[1]])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"

    gateway = _RecordingGateway()
    db = live_server["app"].state.db
    for document_id in document_ids:
        await generate_paper_card(db, gateway, project_id=project["id"], document_id=document_id)
    assert gateway.card_calls >= 8

    result = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids)

    assert set(result) == MATRIX_RESULT_KEYS
    assert result["status"] == "complete"
    assert result["cells"] == 16
    assert result["carried_cells"] == 0
    assert result["missing_documents"] == []
    assert result["difference_groups"] == 1
    assert result["genuine_difference_groups"] == 1
    assert result["total_difference_groups"] == 1
    assert gateway.matrix_calls == 1

    matrix_id = result["matrix_id"]
    assert _count(db, MatrixCell, matrix_id=matrix_id) == 16
    assert _count(db, Claim, artifact_id=matrix_id, kind="matrix_cell") == 16
    assert _count(db, DifferenceGroup, matrix_id=matrix_id) == 1
    assert _count_project_sides(db, project["id"]) == 2
    assert _count_project_links(db, project["id"]) == 2 * (5 + 9 + 8) + 16

    # identical template + same documents: the reuse path must not call the model
    again = await generate_matrix(db, gateway, project_id=project["id"], document_ids=document_ids)
    assert gateway.matrix_calls == 1
    assert again["cells"] == 16
    assert again["carried_cells"] == 16
    assert again["status"] == "complete"
    assert again["difference_groups"] == 1
    assert _count(db, MatrixCell, matrix_id=again["matrix_id"]) == 16
    # carried cells keep their previous claim rows instead of creating new ones
    assert _count(db, Claim, project_id=project["id"], kind="matrix_cell") == 16
    with db.session() as session:
        first_claims = {
            cell.claim_id
            for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == matrix_id)).scalars()
        }
        second_claims = {
            cell.claim_id
            for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == again["matrix_id"])).scalars()
        }
    assert first_claims == second_claims
