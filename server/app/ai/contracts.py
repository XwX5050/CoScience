"""Generation contracts: the only prompt/schema/validation surface per stage.

Design references: §7.1 (registry), §7.2 (schema rules), §8 (stage contracts)
and appendix A (tool schemas). Production only accepts the fixed
``tool_v1``/``agent_v1``/``text_v1`` versions below; there is no legacy JSON
contract and no per-stage switch back to one.

The runtime never sees Python domain rules: it receives a JSON Schema and the
sorted alias/document/dimension enums. L2 structural validation lives in the
``validate`` callables; evidence/project ownership (L3) remains in the service
layer because it needs the local evidence tables.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..errors import CoScienceError
from ..llm.smalltalk import SMALLTALK_SYSTEM_PROMPT
from ..services.evidence import FORBIDDEN_MODEL_FIELDS
from .schemas import arr, canonical, enum, evidence_ids, obj, string

ContractMode = Literal["structured", "agent", "text", "json_text"]

STAGES: tuple[str, ...] = (
    "query_rewrite",
    "chat_text",
    "chat",
    "understanding",
    "paper_card",
    "matrix",
    "materials",
    "report",
)

DEFAULT_VERSIONS: dict[str, str] = {
    "query_rewrite": "query_rewrite.tool_v1",
    "chat_text": "chat_text.text_v1",
    "chat": "chat.agent_v1",
    "understanding": "understanding.agent_v1",
    "paper_card": "paper_card.tool_v1",
    "matrix": "matrix.tool_v1",
    "materials": "materials.tool_v1",
    "report": "report.tool_v1",
}

ALLOWED_VERSION_SUFFIXES: dict[str, str] = {
    "query_rewrite": "tool_v1",
    "chat_text": "text_v1",
    "chat": "agent_v1",
    "understanding": "agent_v1",
    "paper_card": "tool_v1",
    "matrix": "tool_v1",
    "materials": "tool_v1",
    "report": "tool_v1",
}

TOOL_NAMES_BY_STAGE: dict[str, tuple[str, ...]] = {
    "query_rewrite": ("submit_keywords",),
    "chat_text": (),
    "chat": ("submit_answer",),
    "understanding": ("submit_understanding",),
    "paper_card": ("submit_card_summary", "submit_card_group"),
    "matrix": ("submit_matrix_cells", "submit_matrix_differences"),
    "materials": ("submit_materials_cards", "submit_materials_summary"),
    "report": ("submit_report",),
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "submit_keywords": "提交本轮检索关键词。必须且只能调用一次。",
    "submit_answer": "提交最终研究回答。必须且只能调用一次。",
    "submit_understanding": "提交对用户理解的分析。必须且只能调用一次。",
    "submit_card_summary": "提交本论文的五句摘要。必须且只能调用一次。",
    "submit_card_group": "提交本组文献卡片字段。必须且只能调用一次。",
    "submit_matrix_cells": "提交本组论文与维度的单元格。必须且只能调用一次。",
    "submit_matrix_differences": "提交本组维度的差异分析。必须且只能调用一次。",
    "submit_materials_cards": "提交本批文献的研究材料卡片。必须且只能调用一次。",
    "submit_materials_summary": "提交研究材料总览与挑战。必须且只能调用一次。",
    "submit_report": "提交精读报告。必须且只能调用一次。",
}

# ``reasoning="settings"`` means "use settings.llm_reasoning_effort"; the other
# values are fixed by the stage contract (§8). It is a sentinel, not a model
# reasoning level, and never reaches the runtime.
REASONING_FROM_SETTINGS = "settings"

SUMMARY_SLOTS: tuple[str, ...] = ("problem", "method", "data", "result", "conclusion_limit")
CARD_FIELDS: tuple[str, ...] = (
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
CARD_FIELD_GROUPS: tuple[tuple[str, ...], ...] = (
    CARD_FIELDS[:3],
    CARD_FIELDS[3:6],
    CARD_FIELDS[6:],
)
STATEMENT_TYPES: tuple[str, ...] = ("direct", "unverified", "not_reported")
ANSWER_STATUSES: tuple[str, ...] = ("answered", "not_reported", "insufficient_evidence")
MATRIX_STANCES: tuple[str, ...] = ("reported", "not_reported", "insufficient_evidence")
MATRIX_RELATIONS: tuple[str, ...] = (
    "consistent",
    "complementary",
    "genuine_difference",
    "conflict",
    "incomparable",
    "insufficient_evidence",
)
MATRIX_COMPARABILITY: tuple[str, ...] = ("comparable", "limited", "not_directly_comparable")
MATERIALS_RELEVANCE_LEVELS: tuple[str, ...] = ("high", "medium", "low", "")
REPORT_SECTION_KEYS: tuple[str, ...] = (
    "research_question",
    "argument_chain",
    "method_data",
    "results",
    "limitations",
)
REPORT_ORIGINS: tuple[str, ...] = ("source_statement", "agent_summary")


@dataclass(frozen=True)
class ContractContext:
    """Everything the schema, prompt and validator may know about one call."""

    stage: str
    project_id: str = ""
    document_ids: tuple[str, ...] = ()
    alias_map: Mapping[str, str] = field(default_factory=dict)
    allowed_document_ids: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict)
    group_key: str = ""
    template: Mapping[str, Any] | None = None
    evidence_index: Mapping[str, Any] = field(default_factory=dict)
    prior_group_values: Mapping[str, Any] = field(default_factory=dict)
    group_kind: str = ""
    group_keys: tuple[str, ...] = ()

    @property
    def aliases(self) -> tuple[str, ...]:
        return tuple(sorted(self.alias_map))

    def document_enum(self) -> tuple[str, ...]:
        if self.allowed_document_ids:
            return tuple(sorted(set(self.allowed_document_ids)))
        return tuple(sorted(set(self.document_ids)))


@dataclass(frozen=True)
class GenerationContract:
    stage: str
    version: str
    mode: ContractMode
    tool_name: str | None
    stream: bool
    max_tokens: int
    temperature: float
    reasoning: str
    timeout_seconds: float
    strict: Literal["prefer", "require"]
    repair_max_attempts: int
    length_recovery: bool
    build_schema: Callable[[ContractContext], dict[str, Any]]
    system_prompt: Callable[[ContractContext], str]
    validate: Callable[[dict[str, Any], ContractContext], dict[str, Any]]


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


class _Validator:
    """Collect structural violations and raise one MODEL_SCHEMA_VIOLATION."""

    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.violations: list[dict[str, Any]] = []

    def add(self, field_path: str, reason: str, **detail: Any) -> None:
        self.violations.append({"field": field_path, "reason": reason, **detail})

    def object(self, value: Any, field_path: str, keys: Iterable[str], *, allow_missing: bool = False) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            self.add(field_path, "object_expected")
            return None
        expected = list(keys)
        for key in list(value):
            if key in FORBIDDEN_MODEL_FIELDS and key not in expected:
                value.pop(key, None)
        missing = [key for key in expected if key not in value]
        if missing and not allow_missing:
            self.add(field_path, "missing_fields", fields=missing[:8])
        extra = [key for key in value if key not in expected]
        if extra:
            self.add(field_path, "unexpected_fields", fields=extra[:8])
        return value

    def array(self, value: Any, field_path: str, *, min_items: int = 0, max_items: int | None = None) -> list[Any]:
        if not isinstance(value, list):
            self.add(field_path, "array_expected")
            return []
        if len(value) < min_items:
            self.add(field_path, "too_few_items", minimum=min_items, actual=len(value))
        if max_items is not None and len(value) > max_items:
            self.add(field_path, "too_many_items", maximum=max_items, actual=len(value))
        return value

    def text(self, value: Any, field_path: str, *, min_length: int = 1, max_length: int = 800) -> str:
        if not isinstance(value, str):
            self.add(field_path, "string_expected")
            return ""
        if len(value) < min_length:
            self.add(field_path, "string_too_short", minimum=min_length, actual=len(value))
        if len(value) > max_length:
            self.add(field_path, "string_too_long", maximum=max_length, actual=len(value))
        return value

    def choice(self, value: Any, field_path: str, allowed: Sequence[str]) -> str:
        if not isinstance(value, str) or value not in allowed:
            self.add(field_path, "enum_invalid", allowed=list(allowed), actual=str(value)[:60])
            return ""
        return value

    def evidence(self, value: Any, field_path: str, *, min_items: int = 0, max_items: int = 6) -> list[str]:
        items = self.array(value, field_path, min_items=min_items, max_items=max_items)
        aliases: list[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, str):
                self.add(f"{field_path}[{index}]", "string_expected")
                continue
            aliases.append(item)
        return aliases

    def raise_if_any(self) -> None:
        if not self.violations:
            return
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="模型返回结构不符合契约，已拒绝写入结果。",
            detail={"violations": self.violations[:8]},
            scope={"stage": self.stage},
        )


def _expected_document_id(context: ContractContext) -> str:
    if len(context.document_ids) == 1:
        return context.document_ids[0]
    payload_id = context.payload.get("document_id") if isinstance(context.payload, dict) else None
    if isinstance(payload_id, str) and payload_id:
        return payload_id
    docs = context.document_enum()
    return docs[0] if len(docs) == 1 else ""


def _document_enum(context: ContractContext) -> dict[str, Any]:
    document_id = _expected_document_id(context)
    return enum([document_id] if document_id else [])


def _statement_object(
    validator: _Validator,
    item: Any,
    path: str,
    *,
    aliases: Iterable[str],
    text_max: int = 800,
) -> dict[str, Any] | None:
    if isinstance(item, dict) and ("verification_note" not in item or item.get("verification_note") is None):
        item["verification_note"] = ""
    value = validator.object(
        item,
        path,
        ("text", "evidence_ids", "statement_type", "verification_note"),
    )
    if value is None:
        return None
    validator.text(value.get("text"), f"{path}.text", min_length=1, max_length=text_max)
    validator.evidence(value.get("evidence_ids"), f"{path}.evidence_ids")
    validator.choice(value.get("statement_type"), f"{path}.statement_type", STATEMENT_TYPES)
    validator.text(value.get("verification_note"), f"{path}.verification_note", min_length=0, max_length=300)
    return value


def _statement_schema(aliases: Iterable[str], *, text_max: int = 800) -> dict[str, Any]:
    return obj(
        {
            "text": string(min_length=1, max_length=text_max),
            "evidence_ids": evidence_ids(aliases),
            "statement_type": enum(STATEMENT_TYPES),
            "verification_note": string(min_length=0, max_length=300),
        }
    )


# ---------------------------------------------------------------------------
# query_rewrite
# ---------------------------------------------------------------------------

_QUERY_PROMPT = (
    "你是 CoScience 的检索关键词改写器。只依据用户问题、研究方向和文献标题生成检索词。"
    "不得包含答案、数字、页码、Evidence ID 或解释；2-6 个简短检索关键词或短语。"
    "可以把中文研究问题中的通用词翻译成英文检索词。"
    "必须调用 submit_keywords，且只调用一次。"
)


def _query_schema(context: ContractContext) -> dict[str, Any]:
    return obj({"keywords": arr(string(min_length=1, max_length=60), min_items=2, max_items=6)})


def _query_prompt(context: ContractContext) -> str:
    return _QUERY_PROMPT


def _validate_query(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("query_rewrite")
    value = validator.object(data, "$", ("keywords",))
    if value is not None:
        items = validator.array(value.get("keywords"), "keywords", min_items=2, max_items=6)
        for index, item in enumerate(items):
            validator.text(item, f"keywords[{index}]", min_length=1, max_length=60)
    validator.raise_if_any()
    keywords = [item.strip() for item in data["keywords"] if isinstance(item, str) and item.strip()]
    return {"keywords": keywords}


# ---------------------------------------------------------------------------
# chat / understanding
# ---------------------------------------------------------------------------

_CHAT_RULES = (
    "你是 CoScience 的文献分析引擎。你必须只依据提供的证据目录作答。\n"
    "硬性规则：\n"
    "1. 只能使用证据目录中的别名（如 E1、E2）引用证据；不得自行生成页码、引文或链接。\n"
    "2. 不要输出 quote、page 或 url 字段；后端会用本地证据库补齐原文与页码。\n"
    "3. 证据不足时使用 statement_type=not_reported 或 answer_status=insufficient_evidence，不得编造。\n"
)


def _chat_schema(context: ContractContext) -> dict[str, Any]:
    return obj(
        {
            "answer_status": enum(ANSWER_STATUSES),
            "statements": arr(_statement_schema(context.aliases, text_max=1200), min_items=0, max_items=12),
            "uncertainties": arr(string(min_length=0, max_length=300), min_items=0, max_items=6),
        }
    )


def _chat_prompt(context: ContractContext) -> str:
    return _CHAT_RULES + "必须调用 submit_answer 提交最终结果；不要直接输出 JSON 文本。"


def _validate_chat(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("chat")
    value = validator.object(data, "$", ("answer_status", "statements", "uncertainties"))
    if value is not None:
        validator.choice(value.get("answer_status"), "answer_status", ANSWER_STATUSES)
        statements = validator.array(value.get("statements"), "statements", min_items=0, max_items=12)
        for index, item in enumerate(statements):
            _statement_object(validator, item, f"statements[{index}]", aliases=context.aliases, text_max=1200)
        uncertainties = validator.array(value.get("uncertainties"), "uncertainties", min_items=0, max_items=6)
        for index, item in enumerate(uncertainties):
            validator.text(item, f"uncertainties[{index}]", min_length=0, max_length=300)
    validator.raise_if_any()
    return data


def _understanding_schema(context: ContractContext) -> dict[str, Any]:
    item = {
        "text": string(min_length=1, max_length=800),
        "evidence_ids": evidence_ids(context.aliases),
    }
    omissions_item = {
        "text": string(min_length=1, max_length=800),
        "evidence_ids": evidence_ids(context.aliases, min_items=1),
    }
    return obj(
        {
            "strengths": arr(obj(item), min_items=0, max_items=8),
            "omissions": arr(obj(omissions_item), min_items=0, max_items=8),
            "misconceptions": arr(obj(item), min_items=0, max_items=8),
            "follow_up": arr(string(min_length=1, max_length=300), min_items=0, max_items=4),
        }
    )


def _understanding_prompt(context: ContractContext) -> str:
    return (
        _CHAT_RULES
        + "请分析学生对文献的理解：strengths（有证据支持的优点）、omissions（遗漏且必须带证据）、"
        "misconceptions（误解）与 follow_up（追问）。"
        "必须调用 submit_understanding 提交最终结果；不要直接输出 JSON 文本。"
    )


def _validate_understanding(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("understanding")
    keys = ("strengths", "omissions", "misconceptions", "follow_up")
    value = validator.object(data, "$", keys)
    if value is not None:
        for field_name in ("strengths", "omissions", "misconceptions"):
            minimum = 1 if field_name == "omissions" else 0
            items = validator.array(value.get(field_name), field_name, min_items=0, max_items=8)
            for index, item in enumerate(items):
                path = f"{field_name}[{index}]"
                entry = validator.object(item, path, ("text", "evidence_ids"))
                if entry is None:
                    continue
                validator.text(entry.get("text"), f"{path}.text", min_length=1, max_length=800)
                validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids", min_items=minimum)
        follow_up = validator.array(value.get("follow_up"), "follow_up", min_items=0, max_items=4)
        for index, item in enumerate(follow_up):
            validator.text(item, f"follow_up[{index}]", min_length=1, max_length=300)
    validator.raise_if_any()
    return data


# ---------------------------------------------------------------------------
# paper_card
# ---------------------------------------------------------------------------


def _card_item_schema(aliases: Iterable[str], *, with_key: bool = False, keys: Iterable[str] = ()) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "text": string(min_length=1, max_length=800),
        "evidence_ids": evidence_ids(aliases),
        "statement_type": enum(STATEMENT_TYPES),
        "verification_note": string(min_length=0, max_length=300),
    }
    if with_key:
        properties = {"key": enum(keys), **properties}
    return obj(properties)


def _card_summary_schema(context: ContractContext) -> dict[str, Any]:
    sentence = obj(
        {
            "slot": enum(SUMMARY_SLOTS),
            "text": string(min_length=1, max_length=800),
            "evidence_ids": evidence_ids(context.aliases),
            "statement_type": enum(STATEMENT_TYPES),
            "verification_note": string(min_length=0, max_length=300),
        }
    )
    return obj(
        {
            "document_id": _document_enum(context),
            "summary_sentences": arr(sentence, min_items=5, max_items=5),
        }
    )


def _card_fields_schema(context: ContractContext) -> dict[str, Any]:
    keys = list(context.group_keys)
    fields = obj({key: arr(_card_item_schema(context.aliases), min_items=0, max_items=8) for key in keys})
    return obj({"document_id": _document_enum(context), "fields": fields})


def _card_template_schema(context: ContractContext) -> dict[str, Any]:
    keys = list(context.group_keys)
    item = _card_item_schema(context.aliases, with_key=True, keys=keys)
    return obj(
        {
            "document_id": _document_enum(context),
            "template_fields": arr(item, min_items=len(keys), max_items=len(keys)),
        }
    )


def _card_schema(context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "summary":
        return _card_summary_schema(context)
    if context.group_kind in {"template", "deps"}:
        return _card_template_schema(context)
    return _card_fields_schema(context)


def _card_prompt(context: ContractContext) -> str:
    base = (
        "你是 CoScience 的文献卡片抽取引擎。只依据本论文的证据目录作答；"
        "只能使用证据别名，不得输出 quote、page 或 url。"
        "有实质内容但没有证据时使用 statement_type=unverified；只有论文明确未报告时才用 not_reported。"
    )
    if context.group_kind == "summary":
        return (
            base
            + "本轮只生成 summary_sentences，恰好 5 句，slot 依次覆盖 "
            "problem、method、data、result、conclusion_limit。必须调用 submit_card_summary，且只调用一次。"
        )
    if context.group_kind in {"template", "deps"}:
        return (
            base
            + "本轮只生成 template_fields 中列出的模板字段，key 必须与给定 enum 一一对应。"
            "必须调用 submit_card_group，且只调用一次。"
        )
    return (
        base
        + "本轮只生成 fields 中列出的标准字段，不得输出其他字段。"
        "必须调用 submit_card_group，且只调用一次。"
    )


def _validate_card_summary(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("paper_card")
    value = validator.object(data, "$", ("document_id", "summary_sentences"))
    expected_document = _expected_document_id(context)
    if value is not None:
        reported = value.get("document_id")
        if not isinstance(reported, str) or (expected_document and reported != expected_document):
            validator.add("document_id", "document_id_mismatch", expected=expected_document, actual=str(reported)[:60])
        sentences = validator.array(value.get("summary_sentences"), "summary_sentences", min_items=5, max_items=5)
        slots: list[str] = []
        for index, item in enumerate(sentences):
            path = f"summary_sentences[{index}]"
            if isinstance(item, dict) and ("verification_note" not in item or item.get("verification_note") is None):
                item["verification_note"] = ""
            entry = validator.object(
                item,
                path,
                ("slot", "text", "evidence_ids", "statement_type", "verification_note"),
            )
            if entry is None:
                continue
            slots.append(validator.choice(entry.get("slot"), f"{path}.slot", SUMMARY_SLOTS))
            validator.text(entry.get("text"), f"{path}.text", min_length=1, max_length=800)
            validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids")
            validator.choice(entry.get("statement_type"), f"{path}.statement_type", STATEMENT_TYPES)
            validator.text(entry.get("verification_note"), f"{path}.verification_note", min_length=0, max_length=300)
        if len(sentences) == 5:
            if len(set(slots)) != 5:
                validator.add("summary_sentences", "slot_not_unique", slots=slots)
            elif set(slots) != set(SUMMARY_SLOTS):
                validator.add("summary_sentences", "slot_coverage", expected=list(SUMMARY_SLOTS), actual=slots)
    validator.raise_if_any()
    return data


def _validate_card_fields(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("paper_card")
    value = validator.object(data, "$", ("document_id", "fields"))
    expected_document = _expected_document_id(context)
    keys = list(context.group_keys)
    if value is not None:
        reported = value.get("document_id")
        if not isinstance(reported, str) or (expected_document and reported != expected_document):
            validator.add("document_id", "document_id_mismatch", expected=expected_document, actual=str(reported)[:60])
        fields = validator.object(value.get("fields"), "fields", keys)
        if fields is not None:
            for key in keys:
                path = f"fields.{key}"
                items = validator.array(fields.get(key), path, min_items=0, max_items=8)
                for index, item in enumerate(items):
                    _statement_object(validator, item, f"{path}[{index}]", aliases=context.aliases)
    validator.raise_if_any()
    return data


def _validate_card_template(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("paper_card")
    value = validator.object(data, "$", ("document_id", "template_fields"))
    expected_document = _expected_document_id(context)
    keys = list(context.group_keys)
    if value is not None:
        reported = value.get("document_id")
        if not isinstance(reported, str) or (expected_document and reported != expected_document):
            validator.add("document_id", "document_id_mismatch", expected=expected_document, actual=str(reported)[:60])
        entries = validator.array(
            value.get("template_fields"), "template_fields", min_items=len(keys), max_items=len(keys)
        )
        seen: list[str] = []
        for index, item in enumerate(entries):
            path = f"template_fields[{index}]"
            if isinstance(item, dict) and ("verification_note" not in item or item.get("verification_note") is None):
                item["verification_note"] = ""
            entry = validator.object(
                item,
                path,
                ("key", "text", "evidence_ids", "statement_type", "verification_note"),
            )
            if entry is None:
                continue
            seen.append(validator.choice(entry.get("key"), f"{path}.key", keys))
            validator.text(entry.get("text"), f"{path}.text", min_length=1, max_length=800)
            validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids")
            validator.choice(entry.get("statement_type"), f"{path}.statement_type", STATEMENT_TYPES)
            validator.text(entry.get("verification_note"), f"{path}.verification_note", min_length=0, max_length=300)
        if len(entries) == len(keys) and (len(set(seen)) != len(keys) or set(seen) != set(keys)):
            validator.add("template_fields", "template_key_coverage", expected=keys, actual=seen)
    validator.raise_if_any()
    return data


def _validate_card(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "summary":
        return _validate_card_summary(data, context)
    if context.group_kind in {"template", "deps"}:
        return _validate_card_template(data, context)
    return _validate_card_fields(data, context)


# ---------------------------------------------------------------------------
# matrix
# ---------------------------------------------------------------------------


def _matrix_cells_schema(context: ContractContext) -> dict[str, Any]:
    cell = obj(
        {
            "document_id": enum(context.document_ids),
            "dimension_key": enum(context.group_keys),
            "text": string(min_length=0, max_length=1200),
            "stance": enum(MATRIX_STANCES),
            "evidence_ids": evidence_ids(context.aliases),
        }
    )
    count = len(context.document_ids) * len(context.group_keys)
    return obj({"cells": arr(cell, min_items=count, max_items=count)})


def _matrix_diffs_schema(context: ContractContext) -> dict[str, Any]:
    side = obj(
        {
            "document_id": enum(context.document_enum()),
            "position": string(min_length=0, max_length=800),
            "evidence_ids": evidence_ids(context.aliases),
        }
    )
    group = obj(
        {
            "dimension_key": enum(context.group_keys),
            "relation": enum(MATRIX_RELATIONS),
            "comparability": enum(MATRIX_COMPARABILITY),
            "rationale": string(min_length=0, max_length=800),
            "sides": arr(side, min_items=2, max_items=2),
        }
    )
    return obj({"groups": arr(group, min_items=0, max_items=8)})


def _matrix_schema(context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "diffs":
        return _matrix_diffs_schema(context)
    return _matrix_cells_schema(context)


def _matrix_prompt(context: ContractContext) -> str:
    base = (
        "你是 CoScience 的文献对比矩阵引擎。只依据给定论文与证据别名作答，不得编造证据或页码。"
        "未报告的维度用 not_reported 而不是留空或编造；没有真实差异时不要伪造 conflict。"
    )
    if context.group_kind == "diffs":
        return (
            base
            + "本轮只提交本组维度的差异分析：sides 必须是来自不同论文的两侧，每侧带证据。"
            "必须调用 submit_matrix_differences，且只调用一次。"
        )
    return (
        base
        + "本轮只提交给定论文 × 维度的单元格，必须恰好覆盖全部组合，每格一次。"
        "必须调用 submit_matrix_cells，且只调用一次。"
    )


def _validate_matrix_cells(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("matrix")
    value = validator.object(data, "$", ("cells",))
    documents = list(context.document_ids)
    dimensions = list(context.group_keys)
    expected = {(document_id, dimension) for document_id in documents for dimension in dimensions}
    if value is not None:
        cells = validator.array(value.get("cells"), "cells", min_items=len(expected), max_items=len(expected))
        seen: list[tuple[str, str]] = []
        for index, item in enumerate(cells):
            path = f"cells[{index}]"
            entry = validator.object(
                item,
                path,
                ("document_id", "dimension_key", "text", "stance", "evidence_ids"),
            )
            if entry is None:
                continue
            document_id = validator.choice(entry.get("document_id"), f"{path}.document_id", documents)
            dimension = validator.choice(entry.get("dimension_key"), f"{path}.dimension_key", dimensions)
            text = validator.text(entry.get("text"), f"{path}.text", min_length=0, max_length=1200)
            stance = validator.choice(entry.get("stance"), f"{path}.stance", MATRIX_STANCES)
            validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids")
            if stance == "not_reported":
                entry["text"] = ""
                entry["evidence_ids"] = []
            elif stance == "reported" and not text.strip():
                entry["stance"] = "insufficient_evidence"
                entry["text"] = ""
                entry["evidence_ids"] = []
            seen.append((document_id, dimension))
        if len(cells) == len(expected):
            if len(set(seen)) != len(seen):
                validator.add("cells", "cell_duplicate")
            elif set(seen) != expected:
                validator.add("cells", "cell_coverage", expected=len(expected), actual=len(set(seen)))
    validator.raise_if_any()
    return data


def _validate_matrix_diffs(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("matrix")
    value = validator.object(data, "$", ("groups",))
    dimensions = list(context.group_keys)
    if value is not None:
        groups = validator.array(value.get("groups"), "groups", min_items=0, max_items=8)
        seen: list[str] = []
        for index, item in enumerate(groups):
            path = f"groups[{index}]"
            entry = validator.object(
                item,
                path,
                ("dimension_key", "relation", "comparability", "rationale", "sides"),
            )
            if entry is None:
                continue
            seen.append(validator.choice(entry.get("dimension_key"), f"{path}.dimension_key", dimensions))
            validator.choice(entry.get("relation"), f"{path}.relation", MATRIX_RELATIONS)
            validator.choice(entry.get("comparability"), f"{path}.comparability", MATRIX_COMPARABILITY)
            validator.text(entry.get("rationale"), f"{path}.rationale", min_length=0, max_length=800)
            sides = validator.array(entry.get("sides"), f"{path}.sides", min_items=2, max_items=2)
            side_docs: list[str] = []
            for side_index, side in enumerate(sides):
                side_path = f"{path}.sides[{side_index}]"
                side_entry = validator.object(side, side_path, ("document_id", "position", "evidence_ids"))
                if side_entry is None:
                    continue
                side_docs.append(
                    validator.choice(side_entry.get("document_id"), f"{side_path}.document_id", context.document_enum())
                )
                validator.text(side_entry.get("position"), f"{side_path}.position", min_length=0, max_length=800)
                validator.evidence(side_entry.get("evidence_ids"), f"{side_path}.evidence_ids", min_items=1)
            if len(sides) == 2 and len(set(side_docs)) != 2:
                validator.add(f"{path}.sides", "sides_must_differ")
        if len(set(seen)) != len(seen):
            validator.add("groups", "dimension_duplicate")
    validator.raise_if_any()
    return data


def _validate_matrix(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "diffs":
        return _validate_matrix_diffs(data, context)
    return _validate_matrix_cells(data, context)


# ---------------------------------------------------------------------------
# materials
# ---------------------------------------------------------------------------


def _materials_cards_schema(context: ContractContext) -> dict[str, Any]:
    card = obj(
        {
            "document_id": enum(context.document_ids),
            "paper_no": string(min_length=0, max_length=20),
            "relevance": string(min_length=1, max_length=600),
            "relevance_level": enum(MATERIALS_RELEVANCE_LEVELS),
            "usable_content": arr(
                obj(
                    {
                        "text": string(min_length=1, max_length=600),
                        "evidence_ids": evidence_ids(context.aliases),
                    }
                ),
                min_items=0,
                max_items=6,
            ),
            "purpose": string(min_length=0, max_length=400),
            "boundary": string(min_length=0, max_length=400),
            "deep_read": string(min_length=0, max_length=400),
        }
    )
    return obj({"cards": arr(card, min_items=1, max_items=4)})


def _materials_summary_schema(context: ContractContext) -> dict[str, Any]:
    return obj(
        {
            "summary": obj(
                {
                    "text": string(min_length=1, max_length=800),
                    "evidence_ids": evidence_ids(context.aliases, max_items=8),
                }
            ),
            "challenges": arr(
                obj(
                    {
                        "text": string(min_length=1, max_length=600),
                        "evidence_ids": evidence_ids(context.aliases),
                    }
                ),
                min_items=0,
                max_items=8,
            ),
        }
    )


def _materials_schema(context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "summary":
        return _materials_summary_schema(context)
    return _materials_cards_schema(context)


def _materials_prompt(context: ContractContext) -> str:
    base = (
        "你是 CoScience 的研究材料提炼引擎。只依据给定文献与证据别名作答，不得编造证据或页码。"
        "每张卡片的证据必须来自本卡论文；无法判断相关度时 relevance_level 用空字符串。"
    )
    if context.group_kind == "summary":
        return base + "本轮提交研究材料总览 summary 与 challenges。必须调用 submit_materials_summary。"
    return base + "本轮为本批每篇文献提交恰好一张卡片。必须调用 submit_materials_cards。"


def _validate_materials_cards(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("materials")
    value = validator.object(data, "$", ("cards",))
    documents = list(context.document_ids)
    if value is not None:
        cards = validator.array(value.get("cards"), "cards", min_items=1, max_items=4)
        seen: list[str] = []
        for index, item in enumerate(cards):
            path = f"cards[{index}]"
            entry = validator.object(
                item,
                path,
                (
                    "document_id",
                    "paper_no",
                    "relevance",
                    "relevance_level",
                    "usable_content",
                    "purpose",
                    "boundary",
                    "deep_read",
                ),
            )
            if entry is None:
                continue
            seen.append(validator.choice(entry.get("document_id"), f"{path}.document_id", documents))
            validator.text(entry.get("paper_no"), f"{path}.paper_no", min_length=0, max_length=20)
            validator.text(entry.get("relevance"), f"{path}.relevance", min_length=1, max_length=600)
            validator.choice(entry.get("relevance_level"), f"{path}.relevance_level", MATERIALS_RELEVANCE_LEVELS)
            usable = validator.array(entry.get("usable_content"), f"{path}.usable_content", min_items=0, max_items=6)
            for item_index, content in enumerate(usable):
                content_path = f"{path}.usable_content[{item_index}]"
                content_entry = validator.object(content, content_path, ("text", "evidence_ids"))
                if content_entry is None:
                    continue
                validator.text(content_entry.get("text"), f"{content_path}.text", min_length=1, max_length=600)
                validator.evidence(content_entry.get("evidence_ids"), f"{content_path}.evidence_ids")
            for field_name, maximum in (("purpose", 400), ("boundary", 400), ("deep_read", 400)):
                validator.text(entry.get(field_name), f"{path}.{field_name}", min_length=0, max_length=maximum)
        if len(set(seen)) != len(seen):
            validator.add("cards", "document_duplicate")
        elif documents and set(seen) != set(documents):
            validator.add("cards", "document_coverage", expected=documents, actual=seen)
    validator.raise_if_any()
    return data


def _validate_materials_summary(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("materials")
    value = validator.object(data, "$", ("summary", "challenges"))
    if value is not None:
        summary = validator.object(value.get("summary"), "summary", ("text", "evidence_ids"))
        if summary is not None:
            validator.text(summary.get("text"), "summary.text", min_length=1, max_length=800)
            validator.evidence(summary.get("evidence_ids"), "summary.evidence_ids", max_items=8)
        challenges = validator.array(value.get("challenges"), "challenges", min_items=0, max_items=8)
        for index, item in enumerate(challenges):
            path = f"challenges[{index}]"
            entry = validator.object(item, path, ("text", "evidence_ids"))
            if entry is None:
                continue
            validator.text(entry.get("text"), f"{path}.text", min_length=1, max_length=600)
            validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids")
    validator.raise_if_any()
    return data


def _validate_materials(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    if context.group_kind == "summary":
        return _validate_materials_summary(data, context)
    return _validate_materials_cards(data, context)


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def _report_section_schema(context: ContractContext, keys: Sequence[str]) -> dict[str, Any]:
    paragraph = obj(
        {
            "text": string(min_length=1, max_length=1200),
            "evidence_ids": evidence_ids(context.aliases),
        }
    )
    section = obj(
        {
            "key": enum(keys),
            "title": string(min_length=1, max_length=80),
            "origin": enum(REPORT_ORIGINS),
            "paragraphs": arr(paragraph, min_items=1, max_items=8),
        }
    )
    return section


def _report_include_key_quotes(context: ContractContext) -> bool:
    return context.group_kind != "report_first"


def _report_schema(context: ContractContext) -> dict[str, Any]:
    keys = list(context.group_keys or REPORT_SECTION_KEYS)
    properties: dict[str, Any] = {
        "document_id": _document_enum(context),
        "sections": arr(_report_section_schema(context, keys), min_items=len(keys), max_items=len(keys)),
    }
    if _report_include_key_quotes(context):
        properties["key_quotes"] = arr(
            obj({"evidence_ids": evidence_ids(context.aliases, min_items=1)}),
            min_items=0,
            max_items=8,
        )
    return obj(properties)


def _report_prompt(context: ContractContext) -> str:
    return (
        "你是 CoScience 的精读报告生成引擎。只依据给定论文与证据别名作答，不得编造证据或页码。"
        "sections 必须按给定 key 齐全且唯一；段落 text 必填，有证据时只能使用别名。"
        "必须调用 submit_report 提交最终结果，且只调用一次。"
    )


def _validate_report(data: dict[str, Any], context: ContractContext) -> dict[str, Any]:
    validator = _Validator("report")
    keys = list(context.group_keys or REPORT_SECTION_KEYS)
    required = ["document_id", "sections"]
    if _report_include_key_quotes(context):
        required.append("key_quotes")
    value = validator.object(data, "$", required)
    expected_document = _expected_document_id(context)
    if value is not None:
        reported = value.get("document_id")
        if not isinstance(reported, str) or (expected_document and reported != expected_document):
            validator.add("document_id", "document_id_mismatch", expected=expected_document, actual=str(reported)[:60])
        sections = validator.array(value.get("sections"), "sections", min_items=len(keys), max_items=len(keys))
        seen: list[str] = []
        for index, item in enumerate(sections):
            path = f"sections[{index}]"
            entry = validator.object(item, path, ("key", "title", "origin", "paragraphs"))
            if entry is None:
                continue
            seen.append(validator.choice(entry.get("key"), f"{path}.key", keys))
            validator.text(entry.get("title"), f"{path}.title", min_length=1, max_length=80)
            validator.choice(entry.get("origin"), f"{path}.origin", REPORT_ORIGINS)
            paragraphs = validator.array(entry.get("paragraphs"), f"{path}.paragraphs", min_items=1, max_items=8)
            for paragraph_index, paragraph in enumerate(paragraphs):
                paragraph_path = f"{path}.paragraphs[{paragraph_index}]"
                paragraph_entry = validator.object(paragraph, paragraph_path, ("text", "evidence_ids"))
                if paragraph_entry is None:
                    continue
                validator.text(paragraph_entry.get("text"), f"{paragraph_path}.text", min_length=1, max_length=1200)
                validator.evidence(paragraph_entry.get("evidence_ids"), f"{paragraph_path}.evidence_ids")
        if len(sections) == len(keys) and (len(set(seen)) != len(keys) or set(seen) != set(keys)):
            validator.add("sections", "section_key_coverage", expected=keys, actual=seen)
        if _report_include_key_quotes(context):
            quotes = validator.array(value.get("key_quotes"), "key_quotes", min_items=0, max_items=8)
            for index, item in enumerate(quotes):
                path = f"key_quotes[{index}]"
                entry = validator.object(item, path, ("evidence_ids",))
                if entry is not None:
                    validator.evidence(entry.get("evidence_ids"), f"{path}.evidence_ids", min_items=1)
    validator.raise_if_any()
    return data


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


def _make_contracts() -> dict[str, GenerationContract]:
    return {
        "query_rewrite": GenerationContract(
            "query_rewrite",
            DEFAULT_VERSIONS["query_rewrite"],
            "structured",
            "submit_keywords",
            False,
            400,
            0.0,
            "",
            20.0,
            "prefer",
            1,
            False,
            _query_schema,
            _query_prompt,
            _validate_query,
        ),
        "chat_text": GenerationContract(
            "chat_text",
            DEFAULT_VERSIONS["chat_text"],
            "text",
            None,
            True,
            400,
            0.0,
            "",
            60.0,
            "prefer",
            0,
            True,
            lambda context: {},
            lambda context: SMALLTALK_SYSTEM_PROMPT,
            lambda data, context: {"text": str(data.get("text") or "")},
        ),
        "chat": GenerationContract(
            "chat",
            DEFAULT_VERSIONS["chat"],
            "agent",
            "submit_answer",
            True,
            4000,
            0.0,
            REASONING_FROM_SETTINGS,
            90.0,
            "prefer",
            1,
            True,
            _chat_schema,
            _chat_prompt,
            _validate_chat,
        ),
        "understanding": GenerationContract(
            "understanding",
            DEFAULT_VERSIONS["understanding"],
            "agent",
            "submit_understanding",
            False,
            4000,
            0.0,
            REASONING_FROM_SETTINGS,
            90.0,
            "prefer",
            1,
            True,
            _understanding_schema,
            _understanding_prompt,
            _validate_understanding,
        ),
        "paper_card": GenerationContract(
            "paper_card",
            DEFAULT_VERSIONS["paper_card"],
            "structured",
            "submit_card_summary",
            False,
            4000,
            0.0,
            "low",
            90.0,
            "prefer",
            1,
            False,
            _card_schema,
            _card_prompt,
            _validate_card,
        ),
        "matrix": GenerationContract(
            "matrix",
            DEFAULT_VERSIONS["matrix"],
            "structured",
            "submit_matrix_cells",
            False,
            8000,
            0.0,
            "low",
            120.0,
            "prefer",
            1,
            False,
            _matrix_schema,
            _matrix_prompt,
            _validate_matrix,
        ),
        "materials": GenerationContract(
            "materials",
            DEFAULT_VERSIONS["materials"],
            "structured",
            "submit_materials_cards",
            False,
            4000,
            0.0,
            REASONING_FROM_SETTINGS,
            90.0,
            "prefer",
            1,
            False,
            _materials_schema,
            _materials_prompt,
            _validate_materials,
        ),
        "report": GenerationContract(
            "report",
            DEFAULT_VERSIONS["report"],
            "structured",
            "submit_report",
            False,
            6000,
            0.0,
            REASONING_FROM_SETTINGS,
            90.0,
            "prefer",
            1,
            False,
            _report_schema,
            _report_prompt,
            _validate_report,
        ),
    }


_CONTRACTS: dict[str, GenerationContract] = _make_contracts()


def get_contract(stage: str, version: str | None = None) -> GenerationContract:
    contract = _CONTRACTS.get(stage)
    if contract is None:
        raise ValueError(f"unknown generation stage: {stage}")
    if version is not None and version != contract.version:
        raise ValueError(f"unknown contract version for {stage}: {version}")
    return contract


def all_contracts() -> tuple[GenerationContract, ...]:
    return tuple(_CONTRACTS[stage] for stage in STAGES)


def validate_registry() -> None:
    """Startup guard: every stage exists with its one production version."""
    if set(_CONTRACTS) != set(STAGES):
        raise RuntimeError("generation contract registry is incomplete")
    for stage, contract in _CONTRACTS.items():
        expected = f"{stage}.{ALLOWED_VERSION_SUFFIXES[stage]}"
        if contract.version != expected:
            raise RuntimeError(f"invalid contract version for {stage}: {contract.version}")
        if contract.mode == "structured" and not TOOL_NAMES_BY_STAGE[stage]:
            raise RuntimeError(f"structured stage {stage} has no tool")
        if contract.mode == "text" and TOOL_NAMES_BY_STAGE[stage]:
            raise RuntimeError(f"text stage {stage} must not expose tools")


def tool_for_context(stage: str, context: ContractContext) -> str | None:
    contract = get_contract(stage)
    if stage == "paper_card":
        return "submit_card_summary" if context.group_kind == "summary" else "submit_card_group"
    if stage == "matrix":
        return "submit_matrix_differences" if context.group_kind == "diffs" else "submit_matrix_cells"
    if stage == "materials":
        return "submit_materials_summary" if context.group_kind == "summary" else "submit_materials_cards"
    return contract.tool_name


def build_tool(contract: GenerationContract, context: ContractContext) -> dict[str, Any]:
    name = tool_for_context(contract.stage, context)
    if name is None:
        raise ValueError(f"stage {contract.stage} has no tool")
    return {
        "name": name,
        "description": TOOL_DESCRIPTIONS[name],
        "parameters": contract.build_schema(context),
        "constrained_sampling": {"type": "json_schema", "strict": contract.strict},
    }


def _skeleton_context(stage: str, *, group_kind: str = "", group_keys: Sequence[str] = ()) -> ContractContext:
    return ContractContext(
        stage=stage,
        group_kind=group_kind,
        group_keys=tuple(group_keys),
    )


def _skeleton_variants(stage: str) -> list[tuple[str, ContractContext]]:
    """Every fixed schema/prompt variant, with only dynamic enums emptied.

    Standard card fields and report section keys are static contract material,
    so their real keys stay in the hash. Aliases, document ids, template keys
    and matrix dimensions are request data and stay empty.
    """
    if stage == "paper_card":
        variants: list[tuple[str, ContractContext]] = [
            ("summary", _skeleton_context(stage, group_kind="summary", group_keys=SUMMARY_SLOTS))
        ]
        for index, group in enumerate(CARD_FIELD_GROUPS):
            variants.append(
                (f"fields:{index}", _skeleton_context(stage, group_kind="fields", group_keys=group))
            )
        variants.append(("template", _skeleton_context(stage, group_kind="template")))
        variants.append(("deps", _skeleton_context(stage, group_kind="deps")))
        return variants
    if stage == "matrix":
        return [
            ("cells", _skeleton_context(stage, group_kind="cells")),
            ("diffs", _skeleton_context(stage, group_kind="diffs")),
        ]
    if stage == "materials":
        return [
            ("cards", _skeleton_context(stage, group_kind="cards")),
            ("summary", _skeleton_context(stage, group_kind="summary")),
        ]
    if stage == "report":
        return [
            ("full", _skeleton_context(stage, group_kind="report", group_keys=REPORT_SECTION_KEYS)),
            ("first", _skeleton_context(stage, group_kind="report_first", group_keys=REPORT_SECTION_KEYS[:3])),
            ("second", _skeleton_context(stage, group_kind="report_second", group_keys=REPORT_SECTION_KEYS[3:])),
        ]
    return [("default", _skeleton_context(stage))]


def _schema_skeleton(contract: GenerationContract) -> dict[str, Any]:
    return {
        name: contract.build_schema(context)
        for name, context in _skeleton_variants(contract.stage)
    }


def _prompt_skeleton(contract: GenerationContract) -> Any:
    variants = _skeleton_variants(contract.stage)
    if len(variants) == 1:
        return contract.system_prompt(variants[0][1])
    return {name: contract.system_prompt(context) for name, context in variants}


def contract_hash(stage: str, version: str | None = None) -> str:
    contract = get_contract(stage, version)
    payload = {
        "stage": contract.stage,
        "version": contract.version,
        "tool_names": list(TOOL_NAMES_BY_STAGE[contract.stage]),
        "system_prompt": _prompt_skeleton(contract),
        "schema_skeleton": _schema_skeleton(contract),
    }
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def system_prompt_hash(stage: str, version: str | None = None) -> str:
    contract = get_contract(stage, version)
    return hashlib.sha256(canonical(_prompt_skeleton(contract)).encode("utf-8")).hexdigest()


def stage_fingerprint(stage: str) -> str:
    """Cache identity fragment derived from the versioned generation contract."""
    return contract_hash(stage)


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse one JSON object from ``json_text`` output; never a repair loop."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.startswith("json"):
            stripped = stripped[4:]
        stripped = stripped.strip()
    try:
        value = json.loads(stripped)
    except ValueError as exc:
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            detail={"reason": "invalid_json"},
        ) from exc
    if not isinstance(value, dict):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "invalid_json"})
    return value


# An invalid version/tool set must fail at import/startup, not at first call.
validate_registry()
