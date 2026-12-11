"""Independent card/matrix/material/report grouping and stable group hashes."""

from __future__ import annotations

import pytest

from app.ai.contracts import CARD_FIELDS, REPORT_SECTION_KEYS, SUMMARY_SLOTS
from app.ai.grouping import (
    MAX_CELLS_PER_CALL,
    MAX_DOCS_PER_BATCH,
    MAX_MATERIAL_CARDS_PER_GROUP,
    MAX_TEMPLATE_FIELDS_PER_GROUP,
    GroupPlan,
    bisect_card_group,
    bounded_detail,
    group_hash,
    output_budget,
    plan_card_groups,
    plan_materials_card_groups,
    plan_materials_summary_group,
    plan_matrix_cell_groups,
    plan_matrix_diff_groups,
    plan_report_groups,
    split_matrix_cell_group,
    split_report_group,
    template_hash,
)
from app.errors import CoScienceError


def template_fields(count: int, *, dependents: int = 0) -> list[dict[str, object]]:
    fields: list[dict[str, object]] = []
    for index in range(count):
        source = "body" if index % 2 else "methods"
        depends_on: list[str] = []
        if index >= count - dependents and count:
            depends_on = ["k0"]
        fields.append({"key": f"k{index}", "source": source, "depends_on": depends_on})
    return fields


def test_card_default_groups_never_request_the_whole_card() -> None:
    plans = plan_card_groups(document_id="doc_1")
    assert [plan.group_key for plan in plans] == ["summary", "fields:0", "fields:1", "fields:2"]
    assert plans[0].group_kind == "summary"
    assert plans[0].group_keys == SUMMARY_SLOTS
    assert plans[0].length_recovery is True
    standard = [key for plan in plans[1:] for key in plan.group_keys]
    assert standard == list(CARD_FIELDS)
    assert all(len(plan.group_keys) <= 3 for plan in plans[1:])
    assert all(plan.tool_name == "submit_card_group" for plan in plans[1:])


def test_card_carry_over_fields_and_values_are_skipped() -> None:
    template = template_fields(6)
    plans = plan_card_groups(
        document_id="doc_1",
        template_fields=template,
        carry_over_keys={"background_and_problem", "k1"},
        completed_values={"k1": {"text": "复用值"}},
    )
    grouped = {key for plan in plans for key in plan.group_keys}
    assert "background_and_problem" not in grouped
    assert "k1" not in grouped
    assert "core_contribution" in grouped


def test_card_large_template_is_bounded_by_fields_and_budget() -> None:
    plans = plan_card_groups(document_id="doc_1", template_fields=template_fields(24), model_max_output_tokens=8192)
    template_plans = [plan for plan in plans if plan.group_kind == "template"]
    keys = [key for plan in template_plans for key in plan.group_keys]
    assert sorted(keys) == sorted(f"k{index}" for index in range(24))
    assert all(len(plan.group_keys) <= MAX_TEMPLATE_FIELDS_PER_GROUP for plan in template_plans)
    assert len(template_plans) >= 3
    assert all(plan.tool_name == "submit_card_group" for plan in template_plans)


def test_card_budget_splits_standard_groups_to_single_fields() -> None:
    plans = plan_card_groups(document_id="doc_1", model_max_output_tokens=1000, max_tokens=1000)
    field_plans = [plan for plan in plans if plan.group_kind == "fields"]
    assert len(field_plans) == len(CARD_FIELDS)
    assert all(len(plan.group_keys) == 1 for plan in field_plans)
    assert all(plan.length_recovery for plan in field_plans)


def test_card_dependency_waits_for_completed_values_then_replans() -> None:
    fields = [
        {"key": "base", "source": "body", "depends_on": []},
        {"key": "dependent", "source": "body", "depends_on": ["base"]},
        {"key": "second", "source": "methods", "depends_on": ["base"]},
    ]
    first = plan_card_groups(document_id="doc_1", template_fields=fields)
    template_keys = [key for plan in first if plan.group_kind == "template" for key in plan.group_keys]
    assert template_keys == ["base"]
    assert [plan for plan in first if plan.group_kind == "deps"] == []

    completed = {"base": {"text": "基础值"}}
    second = plan_card_groups(document_id="doc_1", template_fields=fields, completed_values=completed)
    assert [key for plan in second if plan.group_kind == "template" for key in plan.group_keys] == []
    deps = [plan for plan in second if plan.group_kind == "deps"]
    assert [key for plan in deps for key in plan.group_keys] == ["dependent", "second"]
    for plan in deps:
        for _key, values in plan.depends_on_values.items():
            assert values == {"base": {"text": "基础值"}}
            assert all(value is not None for value in values.values())

    completed["dependent"] = {"text": "已完成"}
    third = plan_card_groups(document_id="doc_1", template_fields=fields, completed_values=completed)
    third_keys = [key for plan in third for key in plan.group_keys]
    assert "dependent" not in third_keys
    assert [key for plan in third if plan.group_kind == "deps" for key in plan.group_keys] == ["second"]


def test_card_dependency_wave_executes_after_earlier_group_values_arrive() -> None:
    fields = [
        {"key": "base", "source": "body", "depends_on": []},
        {"key": "dependent", "source": "body", "depends_on": ["base"]},
    ]
    completed: dict[str, dict[str, str]] = {}
    deps = []
    for _ in range(5):
        plans = plan_card_groups(document_id="doc_1", template_fields=fields, completed_values=completed)
        deps = [plan for plan in plans if plan.group_kind == "deps"]
        if deps:
            break
        template_plans = [plan for plan in plans if plan.group_kind == "template"]
        assert template_plans
        for plan in template_plans:
            for key in plan.group_keys:
                completed[key] = {"text": f"值是 {key}"}
    assert deps
    assert deps[0].group_key == "deps:1:0"
    assert deps[0].group_keys == ("dependent",)
    assert deps[0].depends_on_values == {"dependent": {"base": {"text": "值是 base"}}}


def test_card_multi_level_dependency_keys_follow_template_depth() -> None:
    fields = [
        {"key": "a", "source": "body", "depends_on": []},
        {"key": "b", "source": "body", "depends_on": ["a"]},
        {"key": "c", "source": "body", "depends_on": ["b"]},
    ]
    first = plan_card_groups(document_id="doc_1", template_fields=fields)
    assert [plan.group_key for plan in first if plan.group_kind == "template"] == ["template:0"]
    assert [plan for plan in first if plan.group_kind == "deps"] == []

    second = plan_card_groups(
        document_id="doc_1",
        template_fields=fields,
        completed_values={"a": {"text": "A"}},
    )
    assert [plan.group_key for plan in second if plan.group_kind == "deps"] == ["deps:1:0"]
    assert [plan.group_keys for plan in second if plan.group_kind == "deps"] == [("b",)]

    third = plan_card_groups(
        document_id="doc_1",
        template_fields=fields,
        completed_values={"a": {"text": "A"}, "b": {"text": "B"}},
    )
    assert [plan.group_key for plan in third if plan.group_kind == "deps"] == ["deps:2:0"]
    assert [plan.group_keys for plan in third if plan.group_kind == "deps"] == [("c",)]
    assert [plan.group_key for plan in third if plan.group_kind == "deps"] != [
        plan.group_key for plan in second if plan.group_kind == "deps"
    ]


def test_card_dependent_with_one_missing_dependency_is_not_scheduled() -> None:
    fields = [
        {"key": "a", "source": "body", "depends_on": []},
        {"key": "b", "source": "body", "depends_on": []},
        {"key": "combo", "source": "body", "depends_on": ["a", "b"]},
    ]
    partial = plan_card_groups(
        document_id="doc_1",
        template_fields=fields,
        completed_values={"a": {"text": "A"}},
    )
    assert [plan for plan in partial if plan.group_kind == "deps"] == []
    empty_value = plan_card_groups(
        document_id="doc_1",
        template_fields=fields,
        completed_values={"a": {"text": "A"}, "b": None},
    )
    assert [plan for plan in empty_value if plan.group_kind == "deps"] == []
    full = plan_card_groups(
        document_id="doc_1",
        template_fields=fields,
        completed_values={"a": {"text": "A"}, "b": {"text": "B"}},
    )
    deps = [plan for plan in full if plan.group_kind == "deps"]
    assert deps
    assert deps[0].group_keys == ("combo",)
    assert deps[0].depends_on_values == {"combo": {"a": {"text": "A"}, "b": {"text": "B"}}}


def test_card_bisection_halves_then_recovers_once() -> None:
    plan = GroupPlan(
        stage="paper_card",
        group_key="fields:0",
        group_kind="fields",
        tool_name="submit_card_group",
        document_ids=("doc_1",),
        group_keys=("a", "b", "c"),
    )
    children = bisect_card_group(plan)
    assert [child.group_keys for child in children] == [("a",), ("b", "c")]
    single = children[0]
    assert bisect_card_group(single)[0].length_recovery is True
    recovered = GroupPlan(
        stage="paper_card",
        group_key="fields:0",
        group_kind="fields",
        tool_name="submit_card_group",
        document_ids=("doc_1",),
        group_keys=("a",),
        length_recovery=True,
    )
    assert bisect_card_group(recovered) == []
    assert bisect_card_group(
        GroupPlan(
            stage="paper_card",
            group_key="summary",
            group_kind="summary",
            tool_name="submit_card_summary",
            document_ids=("doc_1",),
            group_keys=SUMMARY_SLOTS,
            length_recovery=True,
        )
    ) == []


@pytest.mark.parametrize(("documents", "dimensions"), [(2, 8), (6, 8), (12, 8)])
def test_matrix_cells_cover_every_pair_with_bounded_groups(documents: int, dimensions: int) -> None:
    docs = [f"doc_{index}" for index in range(documents)]
    dims = [f"dim_{index}" for index in range(dimensions)]
    plans = plan_matrix_cell_groups(document_ids=docs, dimension_keys=dims)
    cells = sum(len(plan.document_ids) * len(plan.group_keys) for plan in plans)
    assert cells == documents * dimensions
    for plan in plans:
        assert len(plan.document_ids) <= MAX_DOCS_PER_BATCH
        assert len(plan.document_ids) * len(plan.group_keys) <= MAX_CELLS_PER_CALL
        assert len(plan.document_ids) * len(plan.group_keys) < documents * dimensions
    assert len({plan.group_key for plan in plans}) == len(plans)
    covered = [(document_id, dimension) for plan in plans for document_id in plan.document_ids for dimension in plan.group_keys]
    assert len(covered) == len(set(covered)) == documents * dimensions
    assert sorted(covered) == sorted((document_id, dimension) for document_id in docs for dimension in dims)


def test_matrix_single_cell_groups_enable_length_recovery() -> None:
    single = plan_matrix_cell_groups(document_ids=["doc_0"], dimension_keys=["dim_0"])
    assert len(single) == 1
    assert len(single[0].document_ids) * len(single[0].group_keys) == 1
    assert single[0].length_recovery is True
    plans = plan_matrix_cell_groups(
        document_ids=[f"doc_{index}" for index in range(12)],
        dimension_keys=["dim_0"],
    )
    assert plans
    assert all(plan.length_recovery is False for plan in plans)


def test_matrix_diff_groups_are_chunked_by_dimension() -> None:
    dims = [f"dim_{index}" for index in range(8)]
    plans = plan_matrix_diff_groups(document_ids=["doc_1", "doc_2"], dimension_keys=dims)
    assert 1 <= len(plans) <= 4
    covered = [key for plan in plans for key in plan.group_keys]
    assert covered == dims
    assert all(plan.group_kind == "diffs" for plan in plans)
    assert all(plan.document_ids == ("doc_1", "doc_2") for plan in plans)
    assert max(len(plan.group_keys) for plan in plans) <= 4


def test_matrix_bisection_prefers_dimensions_then_documents_then_recovery() -> None:
    plan = GroupPlan(
        stage="matrix",
        group_key="cells:0:0",
        group_kind="cells",
        tool_name="submit_matrix_cells",
        document_ids=("doc_1", "doc_2"),
        group_keys=("dim_1", "dim_2"),
    )
    by_dimension = split_matrix_cell_group(plan)
    assert [child.group_keys for child in by_dimension] == [("dim_1",), ("dim_2",)]
    assert by_dimension[0].document_ids == ("doc_1", "doc_2")
    by_document = split_matrix_cell_group(by_dimension[0])
    assert [child.document_ids for child in by_document] == [("doc_1",), ("doc_2",)]
    assert by_document[0].length_recovery is False
    recovered = split_matrix_cell_group(by_document[0])
    assert len(recovered) == 1 and recovered[0].length_recovery is True
    assert split_matrix_cell_group(recovered[0]) == []


def test_materials_batches_every_document_once() -> None:
    docs = [f"doc_{index}" for index in range(10)]
    plans = plan_materials_card_groups(document_ids=docs)
    covered = [document_id for plan in plans for document_id in plan.document_ids]
    assert covered == docs
    assert all(len(plan.document_ids) <= MAX_MATERIAL_CARDS_PER_GROUP for plan in plans)
    assert len({plan.group_key for plan in plans}) == len(plans)
    summary = plan_materials_summary_group(document_ids=docs)
    assert summary.group_key == "summary"
    assert summary.group_kind == "summary"
    assert summary.document_ids == tuple(docs)


def test_materials_budget_can_force_one_card_per_group() -> None:
    plans = plan_materials_card_groups(
        document_ids=[f"doc_{index}" for index in range(3)],
        model_max_output_tokens=500,
        max_tokens=500,
    )
    assert all(len(plan.document_ids) == 1 for plan in plans)
    assert sum(len(plan.document_ids) for plan in plans) == 3


def test_report_default_and_length_split() -> None:
    default = plan_report_groups(document_id="doc_1")
    assert len(default) == 1
    assert default[0].group_keys == REPORT_SECTION_KEYS
    assert default[0].include_key_quotes is True
    split = plan_report_groups(document_id="doc_1", split=True)
    assert [plan.group_key for plan in split] == ["report:0", "report:1"]
    assert split[0].group_keys == REPORT_SECTION_KEYS[:3]
    assert split[0].include_key_quotes is False
    assert split[1].group_keys == REPORT_SECTION_KEYS[3:]
    assert split[1].include_key_quotes is True
    assert split_report_group(default[0]) == split
    assert split_report_group(split[0]) == []


def test_output_budget_and_descriptor_shape() -> None:
    assert output_budget(8000, 4000) == 2400
    assert output_budget(1000, 8000) == 600
    plan = plan_report_groups(document_id="doc_1", split=True)[0]
    descriptor = plan.descriptor()
    assert descriptor["kind"] == "report_first"
    assert descriptor["keys"] == list(REPORT_SECTION_KEYS[:3])
    assert descriptor["include_key_quotes"] is False


def test_group_hash_is_stable_and_input_sensitive() -> None:
    first = group_hash(
        "paper_card",
        contract_version="paper_card.tool_v1",
        group_key="summary",
        model_id="m1",
        prompt_hash="p",
        schema_hash="s",
        document_id="doc_1",
        template_hash=template_hash([]),
        evidence_digest="e1",
    )
    second = group_hash(
        "paper_card",
        contract_version="paper_card.tool_v1",
        group_key="summary",
        model_id="m1",
        prompt_hash="p",
        schema_hash="s",
        document_id="doc_1",
        template_hash=template_hash([]),
        evidence_digest="e1",
    )
    assert first == second
    changed = group_hash(
        "paper_card",
        contract_version="paper_card.tool_v1",
        group_key="summary",
        model_id="m1",
        prompt_hash="p",
        schema_hash="s",
        document_id="doc_1",
        template_hash=template_hash([]),
        evidence_digest="e2",
    )
    assert changed != first
    matrix = group_hash(
        "matrix",
        contract_version="matrix.tool_v1",
        group_key="cells:0:0",
        model_id="m1",
        prompt_hash="p",
        schema_hash="s",
        document_ids=("doc_1", "doc_2"),
        dimension_keys=("dim_1",),
        card_versions={"doc_1": "v1", "doc_2": "v1"},
    )
    assert len(matrix) == 64


def test_bounded_detail_rejects_oversized_group_results() -> None:
    value = {"text": "x" * 100}
    assert bounded_detail(value) is value
    with pytest.raises(CoScienceError) as caught:
        bounded_detail({"text": "x" * (65 * 1024)})
    assert caught.value.code == "INTERNAL_ERROR"
    assert caught.value.detail["reason"] == "ai_group_detail_too_large"
    assert caught.value.detail["bytes"] > 64 * 1024
