"""Independent group planning for cards, matrices, materials and reports.

The runtime never receives a whole card or a whole ``documents × dimensions``
matrix in one request. Groups are planned from independent data slices before
the first call; no group ever receives another group's model output as
assistant/tool history. Each group is one runtime request with its own request
id, schema, intent row and checkpoint entry (design §6.11, §8.5–§8.8).

Every plan is a pure value; the service layer owns persistence and the actual
merging. ``group_hash`` is the cache/checkpoint identity: same group + same
inputs = reuse, changed evidence/template/card version = rerun the group.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ..errors import CoScienceError
from .contracts import (
    CARD_FIELD_GROUPS,
    REPORT_SECTION_KEYS,
    SUMMARY_SLOTS,
)
from .schemas import canonical

MAX_GROUP_DETAIL_BYTES = 64 * 1024

PER_STANDARD_FIELD_TOKENS = 350
PER_TEMPLATE_FIELD_TOKENS = 250
PER_GROUP_OVERHEAD_TOKENS = 300
OUTPUT_SAFETY_RATIO = 0.6
MAX_TEMPLATE_FIELDS_PER_GROUP = 8

MAX_DOCS_PER_BATCH = 8
MAX_CELLS_PER_CALL = 12
PER_CELL_OUTPUT_TOKENS = 220
PER_DIFF_DIMENSION_TOKENS = 250
MAX_DIFF_DIMENSIONS_PER_CALL = 4

PER_MATERIAL_CARD_TOKENS = 300
MAX_MATERIAL_CARDS_PER_GROUP = 4


@dataclass(frozen=True)
class GroupPlan:
    """One independent runtime request."""

    stage: str
    group_key: str
    group_kind: str
    tool_name: str
    document_ids: tuple[str, ...]
    group_keys: tuple[str, ...] = ()
    length_recovery: bool = False
    depends_on_values: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    include_key_quotes: bool = True

    def descriptor(self) -> dict[str, Any]:
        """The ``group`` envelope the gateway turns into a ContractContext."""
        payload: dict[str, Any] = {
            "kind": self.group_kind,
            "group_key": self.group_key,
            "keys": list(self.group_keys),
            "document_ids": list(self.document_ids),
            "length_recovery": self.length_recovery,
        }
        if self.depends_on_values:
            payload["depends_on_values"] = {
                key: dict(values) for key, values in self.depends_on_values.items()
            }
        if self.stage == "report":
            payload["include_key_quotes"] = self.include_key_quotes
        return payload


def output_budget(max_tokens: int, model_max_output_tokens: int) -> int:
    """Reserve 40% of the smaller output budget for safety (design §8.5.2)."""
    return int(min(max_tokens, model_max_output_tokens) * OUTPUT_SAFETY_RATIO)


def _chunks(keys: Sequence[str], size: int) -> list[tuple[str, ...]]:
    size = max(1, size)
    return [tuple(keys[index : index + size]) for index in range(0, len(keys), size)]


def _bounded_chunks(keys: Sequence[str], per_item_tokens: int, budget: int, *, max_items: int) -> list[tuple[str, ...]]:
    max_len = max(1, min(max_items, (budget - PER_GROUP_OVERHEAD_TOKENS) // per_item_tokens))
    return _chunks(keys, max_len)


# ---------------------------------------------------------------------------
# paper_card
# ---------------------------------------------------------------------------


def plan_card_groups(
    *,
    document_id: str,
    template_fields: Sequence[Mapping[str, Any]] = (),
    carry_over_keys: Collection[str] = (),
    completed_values: Mapping[str, Any] | None = None,
    model_max_output_tokens: int = 4000,
    max_tokens: int = 4000,
) -> list[GroupPlan]:
    """Plan summary + standard fields + template fields + dependency waves.

    ``carry_over_keys`` are fields whose previous value is reusable; they are
    never requested. No plan is a whole card. Dependency plans are ordered by
    topological wave: a service must finish wave N, merge its values into
    ``completed_values`` and re-plan before sending wave N+1, so a dependent
    field never receives ``None`` instead of its dependency value.
    """
    budget = output_budget(max_tokens, model_max_output_tokens)
    carried = set(carry_over_keys)
    completed = dict(completed_values or {})
    plans: list[GroupPlan] = [
        GroupPlan(
            stage="paper_card",
            group_key="summary",
            group_kind="summary",
            tool_name="submit_card_summary",
            document_ids=(document_id,),
            group_keys=SUMMARY_SLOTS,
            length_recovery=True,
        )
    ]

    for index, group in enumerate(CARD_FIELD_GROUPS):
        keys = [key for key in group if key not in carried]
        if not keys:
            continue
        chunks = _bounded_chunks(keys, PER_STANDARD_FIELD_TOKENS, budget, max_items=3)
        for chunk_index, chunk in enumerate(chunks):
            group_key = f"fields:{index}" if len(chunks) == 1 else f"fields:{index}:{chunk_index}"
            plans.append(
                GroupPlan(
                    stage="paper_card",
                    group_key=group_key,
                    group_kind="fields",
                    tool_name="submit_card_group",
                    document_ids=(document_id,),
                    group_keys=chunk,
                    length_recovery=len(chunk) == 1,
                )
            )

    ordered = [dict(field) for field in template_fields if isinstance(field, Mapping)]
    keys_by_field = [str(field.get("key") or "") for field in ordered]
    template_ready = [
        field
        for field in ordered
        if str(field.get("key") or "") not in carried and not field.get("depends_on")
    ]
    template_index = 0
    for source in _ordered_sources(template_ready):
        keys = [str(field["key"]) for field in template_ready if _source(field) == source and field.get("key")]
        if not keys:
            continue
        for chunk in _bounded_chunks(keys, PER_TEMPLATE_FIELD_TOKENS, budget, max_items=MAX_TEMPLATE_FIELDS_PER_GROUP):
            plans.append(
                GroupPlan(
                    stage="paper_card",
                    group_key=f"template:{template_index}",
                    group_kind="template",
                    tool_name="submit_card_group",
                    document_ids=(document_id,),
                    group_keys=chunk,
                    length_recovery=len(chunk) == 1,
                )
            )
            template_index += 1

    dependent = [
        field
        for field in ordered
        if str(field.get("key") or "") not in carried and field.get("depends_on")
    ]
    for level, fields in _dependency_waves(dependent, keys_by_field, set(carried) | set(completed)).items():
        index = 0
        for source in _ordered_sources(fields):
            keys = [str(field["key"]) for field in fields if _source(field) == source and field.get("key")]
            if not keys:
                continue
            for chunk in _bounded_chunks(keys, PER_TEMPLATE_FIELD_TOKENS, budget, max_items=MAX_TEMPLATE_FIELDS_PER_GROUP):
                dependency_values = {
                    str(field["key"]): {
                        str(dependency): completed.get(str(dependency))
                        for dependency in _depends_on(field)
                    }
                    for field in fields
                    if str(field.get("key") or "") in chunk
                }
                plans.append(
                    GroupPlan(
                        stage="paper_card",
                        group_key=f"deps:{level}:{index}",
                        group_kind="deps",
                        tool_name="submit_card_group",
                        document_ids=(document_id,),
                        group_keys=chunk,
                        length_recovery=len(chunk) == 1,
                        depends_on_values=dependency_values,
                    )
                )
                index += 1
    return plans


def _source(field: Mapping[str, Any]) -> str:
    return str(field.get("source") or "body")


def _ordered_sources(fields: Iterable[Mapping[str, Any]]) -> list[str]:
    sources: list[str] = []
    for item in fields:
        source = _source(item)
        if source not in sources:
            sources.append(source)
    return sources


def _depends_on(field: Mapping[str, Any]) -> list[str]:
    value = field.get("depends_on")
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def _dependency_waves(
    fields: Sequence[Mapping[str, Any]],
    all_keys: Sequence[str],
    completed: set[str],
) -> dict[int, list[Mapping[str, Any]]]:
    """Topological waves; deps already carried/completed are satisfied."""
    template_keys = set(all_keys)
    remaining = {str(field["key"]): field for field in fields if field.get("key")}
    waves: dict[int, list[Mapping[str, Any]]] = {}
    level = 0
    while remaining:
        remaining_keys = set(remaining)
        wave_keys = [
            key
            for key, field in remaining.items()
            if all(
                dep not in template_keys or dep in completed or dep not in remaining_keys
                for dep in _depends_on(field)
            )
        ]
        if not wave_keys:
            # A malformed dependency cycle must not hang planning; keep every
            # remaining field at this level and let the final card validation
            # reject an inconsistent template.
            wave_keys = list(remaining)
        waves[level] = [remaining[key] for key in wave_keys]
        for key in wave_keys:
            remaining.pop(key)
        level += 1
    return waves


def bisect_card_group(plan: GroupPlan) -> list[GroupPlan]:
    """Bisect a truncated group; a single field gets one length recovery."""
    if plan.group_kind == "summary":
        return []
    keys = list(plan.group_keys)
    if len(keys) > 1:
        middle = len(keys) // 2
        return [
            replace(plan, group_key=f"{plan.group_key}~0", group_keys=tuple(keys[:middle]), length_recovery=False),
            replace(plan, group_key=f"{plan.group_key}~1", group_keys=tuple(keys[middle:]), length_recovery=False),
        ]
    if plan.length_recovery:
        return []
    return [replace(plan, length_recovery=True)]


# ---------------------------------------------------------------------------
# matrix
# ---------------------------------------------------------------------------


def plan_matrix_cell_groups(
    *,
    document_ids: Sequence[str],
    dimension_keys: Sequence[str],
    model_max_output_tokens: int = 8000,
    max_tokens: int = 8000,
) -> list[GroupPlan]:
    """Plan cell batches; no response may contain all documents × dimensions.

    ``document_ids`` must already be ordered by ``paper_no``.
    """
    budget = output_budget(max_tokens, model_max_output_tokens)
    plans: list[GroupPlan] = []
    for batch_index, batch in enumerate(_chunks(list(document_ids), MAX_DOCS_PER_BATCH)):
        max_cells_per_doc = max(1, MAX_CELLS_PER_CALL // len(batch))
        by_budget = max(1, (budget - PER_GROUP_OVERHEAD_TOKENS) // (PER_CELL_OUTPUT_TOKENS * len(batch)))
        max_dims = max(1, min(max_cells_per_doc, by_budget, len(dimension_keys)))
        for dim_index, dimensions in enumerate(_chunks(list(dimension_keys), max_dims)):
            plans.append(
                GroupPlan(
                    stage="matrix",
                    group_key=f"cells:{batch_index}:{dim_index}",
                    group_kind="cells",
                    tool_name="submit_matrix_cells",
                    document_ids=batch,
                    group_keys=dimensions,
                    length_recovery=len(batch) == 1 and len(dimensions) == 1,
                )
            )
    return plans


def plan_matrix_diff_groups(
    *,
    document_ids: Sequence[str],
    dimension_keys: Sequence[str],
    model_max_output_tokens: int = 8000,
) -> list[GroupPlan]:
    """Plan difference groups for dimensions whose cells all succeeded."""
    diff_budget = output_budget(2000, model_max_output_tokens)
    dims_per_call = max(1, (diff_budget - 200) // PER_DIFF_DIMENSION_TOKENS)
    dims_per_call = min(dims_per_call, MAX_DIFF_DIMENSIONS_PER_CALL)
    plans: list[GroupPlan] = []
    dimensions = list(dimension_keys)
    for start in range(0, len(dimensions), dims_per_call):
        chunk = tuple(dimensions[start : start + dims_per_call])
        plans.append(
            GroupPlan(
                stage="matrix",
                group_key=f"diffs:{start}",
                group_kind="diffs",
                tool_name="submit_matrix_differences",
                document_ids=tuple(document_ids),
                group_keys=chunk,
            )
        )
    return plans


def split_matrix_cell_group(plan: GroupPlan) -> list[GroupPlan]:
    """Dimension bisection first, then document batch, then one recovery."""
    if len(plan.group_keys) > 1:
        middle = len(plan.group_keys) // 2
        return [
            replace(plan, group_key=f"{plan.group_key}~d0", group_keys=plan.group_keys[:middle], length_recovery=False),
            replace(plan, group_key=f"{plan.group_key}~d1", group_keys=plan.group_keys[middle:], length_recovery=False),
        ]
    if len(plan.document_ids) > 1:
        middle = len(plan.document_ids) // 2
        return [
            replace(plan, group_key=f"{plan.group_key}~doc0", document_ids=plan.document_ids[:middle], length_recovery=False),
            replace(plan, group_key=f"{plan.group_key}~doc1", document_ids=plan.document_ids[middle:], length_recovery=False),
        ]
    if plan.length_recovery:
        return []
    return [replace(plan, length_recovery=True)]


def split_matrix_diff_group(plan: GroupPlan) -> list[GroupPlan]:
    if len(plan.group_keys) <= 1:
        return []
    middle = len(plan.group_keys) // 2
    return [
        replace(plan, group_key=f"{plan.group_key}~0", group_keys=plan.group_keys[:middle]),
        replace(plan, group_key=f"{plan.group_key}~1", group_keys=plan.group_keys[middle:]),
    ]


# ---------------------------------------------------------------------------
# materials
# ---------------------------------------------------------------------------


def plan_materials_card_groups(
    *,
    document_ids: Sequence[str],
    model_max_output_tokens: int = 4000,
    max_tokens: int = 4000,
) -> list[GroupPlan]:
    """Batch documents for material cards; every document exactly once."""
    budget = output_budget(max_tokens, model_max_output_tokens)
    by_budget = max(1, (budget - PER_GROUP_OVERHEAD_TOKENS) // PER_MATERIAL_CARD_TOKENS)
    size = max(1, min(MAX_MATERIAL_CARDS_PER_GROUP, by_budget))
    plans: list[GroupPlan] = []
    for index, chunk in enumerate(_chunks(list(document_ids), size)):
        plans.append(
            GroupPlan(
                stage="materials",
                group_key=f"cards:{index}",
                group_kind="cards",
                tool_name="submit_materials_cards",
                document_ids=chunk,
                length_recovery=len(chunk) == 1,
            )
        )
    return plans


def plan_materials_summary_group(*, document_ids: Sequence[str]) -> GroupPlan:
    return GroupPlan(
        stage="materials",
        group_key="summary",
        group_kind="summary",
        tool_name="submit_materials_summary",
        document_ids=tuple(document_ids),
    )


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def plan_report_groups(*, document_id: str, split: bool = False) -> list[GroupPlan]:
    """One call by default; ``split`` returns the 3 + 2 length-recovery groups."""
    if not split:
        return [
            GroupPlan(
                stage="report",
                group_key="report",
                group_kind="report",
                tool_name="submit_report",
                document_ids=(document_id,),
                group_keys=REPORT_SECTION_KEYS,
                include_key_quotes=True,
            )
        ]
    return [
        GroupPlan(
            stage="report",
            group_key="report:0",
            group_kind="report_first",
            tool_name="submit_report",
            document_ids=(document_id,),
            group_keys=REPORT_SECTION_KEYS[:3],
            include_key_quotes=False,
        ),
        GroupPlan(
            stage="report",
            group_key="report:1",
            group_kind="report_second",
            tool_name="submit_report",
            document_ids=(document_id,),
            group_keys=REPORT_SECTION_KEYS[3:],
            include_key_quotes=True,
        ),
    ]


def split_report_group(plan: GroupPlan) -> list[GroupPlan]:
    if plan.group_kind != "report":
        # Already split: a 3-section or 2-section group that truncates again is
        # a terminal failure (design §8.8), not a recursive split.
        return []
    return plan_report_groups(document_id=plan.document_ids[0], split=True)


# ---------------------------------------------------------------------------
# hashing / bounded detail
# ---------------------------------------------------------------------------


def template_hash(fields: Sequence[Mapping[str, Any]]) -> str:
    return hashlib.sha256(canonical([dict(field) for field in fields]).encode("utf-8")).hexdigest()


def group_hash(
    stage: str,
    *,
    contract_version: str,
    group_key: str,
    model_id: str,
    prompt_hash: str,
    schema_hash: str,
    **identity: Any,
) -> str:
    """Stable checkpoint/reuse identity for one group (design §8.5.4/§8.6.6)."""
    payload = {
        "stage": stage,
        "contract_version": contract_version,
        "group_key": group_key,
        "model_id": model_id,
        "prompt_hash": prompt_hash,
        "schema_hash": schema_hash,
    }
    for key in sorted(identity):
        value = identity[key]
        if isinstance(value, tuple):
            value = list(value)
        payload[key] = value
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def bounded_detail(value: Any, *, limit: int = MAX_GROUP_DETAIL_BYTES) -> Any:
    """Reject a group result that cannot fit one checkpoint row (≤64 KiB)."""
    size = len(canonical(value).encode("utf-8"))
    if size > limit:
        raise CoScienceError(
            "INTERNAL_ERROR",
            message="AI 分组结果超过检查点容量，需要继续拆组。",
            detail={"reason": "ai_group_detail_too_large", "bytes": size, "limit": limit},
            retryable=False,
        )
    return value
