"""Contract registry, strict schemas, stable hashes and L2 validators."""

from __future__ import annotations

import dataclasses

import pytest

import app.ai.contracts as contracts_module
from app.ai.contracts import (
    ALLOWED_VERSION_SUFFIXES,
    ANSWER_STATUSES,
    CARD_FIELD_GROUPS,
    CARD_FIELDS,
    DEFAULT_VERSIONS,
    MATRIX_COMPARABILITY,
    MATRIX_RELATIONS,
    MATRIX_STANCES,
    REPORT_SECTION_KEYS,
    STAGES,
    SUMMARY_SLOTS,
    TOOL_NAMES_BY_STAGE,
    ContractContext,
    all_contracts,
    contract_hash,
    get_contract,
    parse_json_object,
    stage_fingerprint,
    system_prompt_hash,
    tool_for_context,
    validate_registry,
)
from app.ai.schemas import canonical, walk_objects
from app.errors import CoScienceError

FORBIDDEN_SCHEMA_KEYS = (
    "$ref",
    "definitions",
    "oneOf",
    "anyOf",
    "allOf",
    "patternProperties",
    "format",
    "pattern",
    "const",
)


def context(stage: str, **overrides: object) -> ContractContext:
    defaults: dict[str, object] = {
        "stage": stage,
        "project_id": "p1",
        "document_ids": ("doc_1",),
        "alias_map": {"E2": "ev2", "E1": "ev1"},
        "allowed_document_ids": ("doc_1",),
        "payload": {},
        "group_key": "",
        "group_kind": "",
        "group_keys": (),
    }
    defaults.update(overrides)
    return ContractContext(**defaults)  # type: ignore[arg-type]


def stage_context(stage: str) -> ContractContext:
    if stage == "paper_card":
        return context(
            stage,
            group_kind="summary",
            group_keys=SUMMARY_SLOTS,
        )
    if stage == "matrix":
        return context(
            stage,
            group_kind="cells",
            document_ids=("doc_1", "doc_2"),
            allowed_document_ids=("doc_1", "doc_2"),
            group_keys=("research_question", "core_claim"),
        )
    if stage == "materials":
        return context(stage, group_kind="cards", document_ids=("doc_1", "doc_2"))
    if stage == "report":
        return context(stage, group_kind="report", group_keys=REPORT_SECTION_KEYS)
    return context(stage)


SCHEMA_STAGES = ("query_rewrite", "chat", "understanding", "paper_card", "matrix", "materials", "report")


def test_all_contract_schemas_are_strict_and_stable() -> None:
    validate_registry()
    for stage in SCHEMA_STAGES:
        contract = get_contract(stage)
        schema = contract.build_schema(stage_context(stage))
        assert schema["type"] == "object", stage
        assert schema["additionalProperties"] is False, stage
        assert set(schema["required"]) == set(schema["properties"]), stage
        for obj in walk_objects(schema):
            assert obj["additionalProperties"] is False, (stage, obj)
            assert set(obj["required"]) == set(obj["properties"]), (stage, obj)
        encoded = canonical(schema)
        assert len(encoded.encode("utf-8")) <= 65536, stage
        for key in FORBIDDEN_SCHEMA_KEYS:
            assert key not in encoded, (stage, key)
        assert contract_hash(stage) == contract_hash(stage)
        assert len(contract_hash(stage)) == 64
        assert contract_hash(stage) == stage_fingerprint(stage)


def test_eight_stages_have_only_the_fixed_production_versions() -> None:
    assert set(STAGES) == set(DEFAULT_VERSIONS)
    assert set(STAGES) == {contract.stage for contract in all_contracts()}
    for stage in STAGES:
        expected = f"{stage}.{ALLOWED_VERSION_SUFFIXES[stage]}"
        assert get_contract(stage).version == expected
        with pytest.raises(ValueError):
            get_contract(stage, "legacy_json")
    with pytest.raises(ValueError):
        get_contract("unknown_stage")


def test_stage_metadata_matches_the_design_table() -> None:
    expected = {
        "query_rewrite": ("structured", 400, 0.0, "", 20.0, False, False),
        "chat_text": ("text", 400, 0.0, "", 60.0, True, True),
        "chat": ("agent", 4000, 0.0, "settings", 90.0, True, True),
        "understanding": ("agent", 4000, 0.0, "settings", 90.0, False, True),
        "paper_card": ("structured", 4000, 0.0, "low", 90.0, False, False),
        "matrix": ("structured", 8000, 0.0, "low", 120.0, False, False),
        "materials": ("structured", 4000, 0.0, "settings", 90.0, False, False),
        "report": ("structured", 6000, 0.0, "settings", 90.0, False, False),
    }
    for stage, (mode, max_tokens, temperature, reasoning, timeout, stream, length_recovery) in expected.items():
        contract = get_contract(stage)
        assert contract.mode == mode
        assert contract.max_tokens == max_tokens
        assert contract.temperature == temperature
        assert contract.reasoning == reasoning
        assert contract.timeout_seconds == timeout
        assert contract.stream is stream
        assert contract.length_recovery is length_recovery
        assert contract.strict == "prefer"
        assert contract.repair_max_attempts == (0 if stage == "chat_text" else 1)
        assert contract.tool_name == (TOOL_NAMES_BY_STAGE[stage][0] if TOOL_NAMES_BY_STAGE[stage] else None)


def test_evidence_enum_is_sorted_and_bounded() -> None:
    schema = get_contract("chat").build_schema(context("chat", alias_map={"E3": "c", "E1": "a", "E2": "b"}))
    statement = schema["properties"]["statements"]["items"]
    assert statement["properties"]["evidence_ids"]["items"]["enum"] == ["E1", "E2", "E3"]
    assert statement["properties"]["evidence_ids"]["maxItems"] == 3
    empty = get_contract("chat").build_schema(context("chat", alias_map={}))
    assert empty["properties"]["statements"]["items"]["properties"]["evidence_ids"]["maxItems"] == 0
    assert "enum" not in empty["properties"]["statements"]["items"]["properties"]["evidence_ids"]["items"]


def test_card_schemas_are_group_scoped() -> None:
    summary = get_contract("paper_card").build_schema(
        context("paper_card", group_kind="summary", group_keys=SUMMARY_SLOTS)
    )
    assert summary["required"] == ["document_id", "summary_sentences"]
    sentences = summary["properties"]["summary_sentences"]
    assert sentences["minItems"] == sentences["maxItems"] == 5
    assert sentences["items"]["properties"]["slot"]["enum"] == sorted(SUMMARY_SLOTS)

    keys = CARD_FIELD_GROUPS[0]
    fields = get_contract("paper_card").build_schema(
        context("paper_card", group_kind="fields", group_keys=keys)
    )
    assert set(fields["properties"]["fields"]["properties"]) == set(keys)
    assert fields["properties"]["fields"]["required"] == list(keys)

    template = get_contract("paper_card").build_schema(
        context("paper_card", group_kind="template", group_keys=("k1", "k2"))
    )
    template_fields = template["properties"]["template_fields"]
    assert template_fields["minItems"] == template_fields["maxItems"] == 2
    assert template_fields["items"]["properties"]["key"]["enum"] == ["k1", "k2"]


def test_matrix_schema_covers_exactly_the_group_cells() -> None:
    ctx = stage_context("matrix")
    schema = get_contract("matrix").build_schema(ctx)
    cells = schema["properties"]["cells"]
    assert cells["minItems"] == cells["maxItems"] == 4
    assert cells["items"]["properties"]["document_id"]["enum"] == ["doc_1", "doc_2"]
    assert cells["items"]["properties"]["dimension_key"]["enum"] == ["core_claim", "research_question"]
    assert cells["items"]["properties"]["stance"]["enum"] == sorted(MATRIX_STANCES)

    diffs = get_contract("matrix").build_schema(
        context("matrix", group_kind="diffs", document_ids=("doc_1", "doc_2"), group_keys=("research_question",))
    )
    group = diffs["properties"]["groups"]["items"]
    assert group["properties"]["sides"]["minItems"] == group["properties"]["sides"]["maxItems"] == 2
    assert group["properties"]["relation"]["enum"] == sorted(MATRIX_RELATIONS)
    assert group["properties"]["comparability"]["enum"] == sorted(MATRIX_COMPARABILITY)


def test_materials_and_report_schemas() -> None:
    cards = get_contract("materials").build_schema(stage_context("materials"))
    assert cards["properties"]["cards"]["maxItems"] == 4
    assert cards["properties"]["cards"]["items"]["properties"]["relevance_level"]["enum"] == sorted(
        ["high", "medium", "low", ""]
    )
    summary = get_contract("materials").build_schema(
        context("materials", group_kind="summary", document_ids=("doc_1", "doc_2"))
    )
    assert set(summary["properties"]) == {"summary", "challenges"}

    full = get_contract("report").build_schema(stage_context("report"))
    assert full["properties"]["sections"]["minItems"] == full["properties"]["sections"]["maxItems"] == 5
    assert set(full["properties"]) == {"document_id", "sections", "key_quotes"}
    first = get_contract("report").build_schema(
        context("report", group_kind="report_first", group_keys=REPORT_SECTION_KEYS[:3])
    )
    second = get_contract("report").build_schema(
        context("report", group_kind="report_second", group_keys=REPORT_SECTION_KEYS[3:])
    )
    assert set(first["properties"]) == {"document_id", "sections"}
    assert first["properties"]["sections"]["minItems"] == 3
    assert set(second["properties"]) == {"document_id", "sections", "key_quotes"}
    assert second["properties"]["sections"]["minItems"] == 2


def test_chat_text_contract_has_no_tool_schema() -> None:
    contract = get_contract("chat_text")
    assert contract.build_schema(context("chat_text")) == {}
    assert tool_for_context("chat_text", context("chat_text")) is None
    assert contract_hash("chat_text")


def test_contract_hash_changes_with_structure_not_with_aliases() -> None:
    before = contract_hash("chat")
    assert before == contract_hash("chat")
    # Dynamic aliases are only a request value; the contract identity is stable.
    schema_a = get_contract("chat").build_schema(context("chat", alias_map={"E1": "a"}))
    schema_b = get_contract("chat").build_schema(context("chat", alias_map={"E1": "a", "E2": "b"}))
    assert schema_a != schema_b
    assert len(system_prompt_hash("chat")) == 64


def _valid_query() -> dict:
    return {"keywords": ["反馈", "学习"]}


def _valid_chat() -> dict:
    return {"answer_status": "answered", "statements": [], "uncertainties": []}


def _valid_understanding() -> dict:
    return {"strengths": [], "omissions": [], "misconceptions": [], "follow_up": []}


def _card_statement() -> dict:
    return {
        "text": "内容",
        "evidence_ids": ["E1"],
        "statement_type": "direct",
        "verification_note": "",
    }


def _valid_card_summary() -> dict:
    return {
        "document_id": "doc_1",
        "summary_sentences": [
            {"slot": slot, **_card_statement()} for slot in SUMMARY_SLOTS
        ],
    }


def _valid_matrix_cells(ctx: ContractContext) -> dict:
    return {
        "cells": [
            {
                "document_id": document_id,
                "dimension_key": dimension,
                "text": "有报告的内容",
                "stance": "reported",
                "evidence_ids": ["E1"],
            }
            for document_id in ctx.document_ids
            for dimension in ctx.group_keys
        ]
    }


def test_validators_accept_valid_payloads() -> None:
    assert get_contract("query_rewrite").validate(_valid_query(), context("query_rewrite"))["keywords"] == [
        "反馈",
        "学习",
    ]
    assert get_contract("chat").validate(_valid_chat(), context("chat")) == _valid_chat()
    assert get_contract("understanding").validate(_valid_understanding(), context("understanding"))
    summary_ctx = context("paper_card", group_kind="summary", group_keys=SUMMARY_SLOTS)
    assert get_contract("paper_card").validate(_valid_card_summary(), summary_ctx)
    fields_ctx = context("paper_card", group_kind="fields", group_keys=CARD_FIELD_GROUPS[0])
    fields_payload = {"document_id": "doc_1", "fields": {key: [] for key in CARD_FIELD_GROUPS[0]}}
    assert get_contract("paper_card").validate(fields_payload, fields_ctx) == fields_payload
    template_ctx = context("paper_card", group_kind="template", group_keys=("k1", "k2"))
    template_payload = {
        "document_id": "doc_1",
        "template_fields": [{"key": "k1", **_card_statement()}, {"key": "k2", **_card_statement()}],
    }
    assert get_contract("paper_card").validate(template_payload, template_ctx)
    matrix_ctx = stage_context("matrix")
    assert get_contract("matrix").validate(_valid_matrix_cells(matrix_ctx), matrix_ctx)
    diffs_ctx = context(
        "matrix",
        group_kind="diffs",
        document_ids=("doc_1", "doc_2"),
        allowed_document_ids=("doc_1", "doc_2"),
        group_keys=("research_question",),
    )
    diffs_payload = {
        "groups": [
            {
                "dimension_key": "research_question",
                "relation": "consistent",
                "comparability": "comparable",
                "rationale": "两篇结论一致",
                "sides": [
                    {"document_id": "doc_1", "position": "A", "evidence_ids": ["E1"]},
                    {"document_id": "doc_2", "position": "A", "evidence_ids": ["E2"]},
                ],
            }
        ]
    }
    assert get_contract("matrix").validate(diffs_payload, diffs_ctx)
    materials_ctx = context("materials", group_kind="cards", document_ids=("doc_1", "doc_2"))
    cards_payload = {
        "cards": [
            {
                "document_id": document_id,
                "paper_no": f"P{index}",
                "relevance": "相关",
                "relevance_level": "high",
                "usable_content": [],
                "purpose": "",
                "boundary": "",
                "deep_read": "",
            }
            for index, document_id in enumerate(materials_ctx.document_ids, start=1)
        ]
    }
    assert get_contract("materials").validate(cards_payload, materials_ctx)
    summary_ctx = context("materials", group_kind="summary")
    summary_payload = {"summary": {"text": "总览", "evidence_ids": ["E1"]}, "challenges": []}
    assert get_contract("materials").validate(summary_payload, summary_ctx)
    report_ctx = context("report", group_kind="report", group_keys=REPORT_SECTION_KEYS)
    report_payload = {
        "document_id": "doc_1",
        "sections": [
            {
                "key": key,
                "title": key,
                "origin": "source_statement",
                "paragraphs": [{"text": "段落", "evidence_ids": ["E1"]}],
            }
            for key in REPORT_SECTION_KEYS
        ],
        "key_quotes": [{"evidence_ids": ["E1"]}],
    }
    assert get_contract("report").validate(report_payload, report_ctx)


@pytest.mark.parametrize(
    ("stage", "ctx", "payload"),
    [
        ("query_rewrite", context("query_rewrite"), {"keywords": ["只有一个"]}),
        ("chat", context("chat"), {"answer_status": "answered", "statements": []}),
        ("understanding", context("understanding"), {"strengths": [], "omissions": []}),
        (
            "paper_card",
            context("paper_card", group_kind="summary", group_keys=SUMMARY_SLOTS),
            {
                "document_id": "doc_1",
                "summary_sentences": [{"slot": SUMMARY_SLOTS[0], **_card_statement()}] * 5,
            },
        ),
        (
            "matrix",
            context(
                "matrix",
                group_kind="cells",
                document_ids=("doc_1", "doc_2"),
                group_keys=("research_question",),
            ),
            {"cells": []},
        ),
        (
            "materials",
            context("materials", group_kind="cards", document_ids=("doc_1", "doc_2")),
            {
                "cards": [
                    {
                        "document_id": "doc_1",
                        "paper_no": "P1",
                        "relevance": "x",
                        "relevance_level": "high",
                        "usable_content": [],
                        "purpose": "",
                        "boundary": "",
                        "deep_read": "",
                    }
                ]
            },
        ),
        (
            "report",
            context("report", group_kind="report", group_keys=REPORT_SECTION_KEYS),
            {"document_id": "doc_1", "sections": [], "key_quotes": []},
        ),
    ],
)
def test_validators_reject_structural_violations(stage: str, ctx: ContractContext, payload: dict) -> None:
    with pytest.raises(CoScienceError) as caught:
        get_contract(stage).validate(payload, ctx)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["violations"]


def test_matrix_stance_rules_and_side_uniqueness() -> None:
    ctx = context(
        "matrix",
        group_kind="cells",
        document_ids=("doc_1",),
        group_keys=("research_question",),
    )
    payload = {
        "cells": [
            {
                "document_id": "doc_1",
                "dimension_key": "research_question",
                "text": "",
                "stance": "not_reported",
                "evidence_ids": [],
            }
        ]
    }
    assert get_contract("matrix").validate(payload, ctx)
    payload["cells"][0]["text"] = "却有内容"
    payload["cells"][0]["evidence_ids"] = ["E1"]
    validated = get_contract("matrix").validate(payload, ctx)
    assert validated["cells"][0]["text"] == ""
    assert validated["cells"][0]["evidence_ids"] == []

    insufficient_payload = {
        "cells": [
            {
                "document_id": "doc_1",
                "dimension_key": "research_question",
                "text": "原文仅提及框架，未充分说明细节。",
                "stance": "insufficient_evidence",
                "evidence_ids": ["E1"],
            }
        ]
    }
    validated_insufficient = get_contract("matrix").validate(insufficient_payload, ctx)
    assert validated_insufficient["cells"][0]["text"] == "原文仅提及框架，未充分说明细节。"

    summary_ctx = context("paper_card", group_kind="summary", group_keys=SUMMARY_SLOTS)
    summary_with_forbidden = _valid_card_summary()
    summary_with_forbidden["summary_sentences"][0].pop("verification_note")
    summary_with_forbidden["summary_sentences"][1]["verification_note"] = None
    summary_with_forbidden["summary_sentences"][0]["quote"] = "model quote"
    summary_with_forbidden["summary_sentences"][0]["page"] = 3
    cleaned_summary = get_contract("paper_card").validate(summary_with_forbidden, summary_ctx)
    assert cleaned_summary["summary_sentences"][0]["verification_note"] == ""
    assert cleaned_summary["summary_sentences"][1]["verification_note"] == ""
    assert "quote" not in cleaned_summary["summary_sentences"][0]
    assert "page" not in cleaned_summary["summary_sentences"][0]

    diffs_ctx = context(
        "matrix",
        group_kind="diffs",
        document_ids=("doc_1", "doc_2"),
        allowed_document_ids=("doc_1", "doc_2"),
        group_keys=("research_question",),
    )
    bad = {
        "groups": [
            {
                "dimension_key": "research_question",
                "relation": "consistent",
                "comparability": "comparable",
                "rationale": "",
                "sides": [
                    {"document_id": "doc_1", "position": "A", "evidence_ids": ["E1"]},
                    {"document_id": "doc_1", "position": "B", "evidence_ids": ["E2"]},
                ],
            }
        ]
    }
    with pytest.raises(CoScienceError):
        get_contract("matrix").validate(bad, diffs_ctx)


def test_card_slot_and_template_key_coverage() -> None:
    ctx = context("paper_card", group_kind="summary", group_keys=SUMMARY_SLOTS)
    payload = _valid_card_summary()
    payload["summary_sentences"][4]["slot"] = "problem"
    with pytest.raises(CoScienceError):
        get_contract("paper_card").validate(payload, ctx)

    template_ctx = context("paper_card", group_kind="template", group_keys=("k1", "k2"))
    payload = {
        "document_id": "doc_1",
        "template_fields": [{"key": "k1", **_card_statement()}, {"key": "k1", **_card_statement()}],
    }
    with pytest.raises(CoScienceError):
        get_contract("paper_card").validate(payload, template_ctx)


def test_parse_json_object_is_strict_and_single_object() -> None:
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    for value in ("[1, 2]", "not json", '{"a": 1} trailing'):
        with pytest.raises(CoScienceError):
            parse_json_object(value)


def test_answer_status_enum_matches_design() -> None:
    schema = get_contract("chat").build_schema(context("chat"))
    assert schema["properties"]["answer_status"]["enum"] == sorted(ANSWER_STATUSES)


def test_card_fields_constant_is_complete() -> None:
    assert len(CARD_FIELDS) == 9
    assert [key for group in CARD_FIELD_GROUPS for key in group] == list(CARD_FIELDS)


def test_contract_hash_covers_card_standard_field_material(monkeypatch: pytest.MonkeyPatch) -> None:
    before = contract_hash("paper_card")
    monkeypatch.setattr(
        contracts_module,
        "CARD_FIELD_GROUPS",
        (
            ("background_and_problem", "renamed_core"),
            ("methods", "sample_and_data", "main_results"),
            ("conclusions", "limitations", "applicability"),
        ),
    )
    assert contract_hash("paper_card") != before


def test_contract_hash_covers_each_card_prompt_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    before = contract_hash("paper_card")
    contract = get_contract("paper_card")

    def altered(context: ContractContext) -> str:
        return contract.system_prompt(context) + " (mutated variant prompt)"

    monkeypatch.setitem(
        contracts_module._CONTRACTS,
        "paper_card",
        dataclasses.replace(contract, system_prompt=altered),
    )
    assert contract_hash("paper_card") != before


def test_contract_hash_covers_report_section_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    before = contract_hash("report")
    monkeypatch.setattr(
        contracts_module,
        "REPORT_SECTION_KEYS",
        ("research_question", "argument_chain", "method_data", "results", "renamed_limitations"),
    )
    assert contract_hash("report") != before


def test_contract_hash_ignores_dynamic_alias_and_template_values() -> None:
    before = contract_hash("paper_card")
    schema = get_contract("paper_card").build_schema(
        context(
            "paper_card",
            group_kind="template",
            group_keys=("template_a", "template_b"),
            alias_map={"E9": "ev9", "E1": "ev1"},
        )
    )
    assert schema["properties"]["template_fields"]["items"]["properties"]["key"]["enum"] == [
        "template_a",
        "template_b",
    ]
    assert contract_hash("paper_card") == before
