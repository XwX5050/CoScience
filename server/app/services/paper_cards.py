"""PaperCard generation: strict 5-sentence summary and structured extraction.

All model output passes deterministic validation before it is stored: aliases
must exist in the per-call whitelist and evidence must belong to the target
paper. This module owns the single-paper card pipeline; cross-paper matrices
live in :mod:`app.services.matrices` and shared session helpers in
:mod:`app.services.analysis_shared`.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import Database
from ..errors import CoScienceError
from ..ids import new_id
from ..llm.gateway import ModelGateway
from ..models import (
    Artifact,
    Claim,
    Document,
    Evidence,
    EvidenceLink,
    Matrix,
    PaperCard,
    Project,
)
from ..parsing.pdf import PARSER_VERSION
from .analysis_shared import current_card, evidence_with_kinds, project_profile_hash, source_kind_for
from .evidence import AliasMap, clean_and_validate
from .keywords import keywords_for
from .numeric import rationale, verify_numbers
from .retrieval import candidates_for_document, negative_check, negative_check_result
from .templates import EXTRACTION_SEMANTICS_VERSION, content_hash, field_hash, resolve_template, template_fields
from .validity import card_validity_key, request_model_id

SUMMARY_SLOTS = ("problem", "method", "data", "result", "conclusion_limit")
SUMMARY_STATEMENT_TYPES = ("direct", "unverified", "not_reported")

PAPER_CARD_SCHEMA = """paper_card 任务必须严格按以下结构返回单个 JSON 对象（字段名完全一致，否则会被拒绝）：
- "summary_sentences": 恰好 5 个对象的数组，slot 依次为 problem、method、data、result、conclusion_limit（各一次）。每个对象含：
  {"slot": "problem", "text": "研究问题一句话", "evidence_ids": ["E1"], "statement_type": "direct"}
  有实质文本但无证据时：{"statement_type": "unverified", "verification_note": "说明缺少可核验证据"}
- 结构化字段（每个都是对象数组，对象只含 "text" 与 "evidence_ids"）：background_and_problem、core_contribution、theoretical_framework、methods、sample_and_data、main_results、conclusions、limitations、applicability。
- "template_fields": 按 payload.template.fields 提取的数组，每项含 "key"、"text"、"evidence_ids"、"statement_type"。
硬性要求：
1. 文本一律用 "text" 字段；证据引用一律用 "evidence_ids"（数组，只含证据目录中的别名 E1、E2…）。不要使用 value、content、evidence、evidence_aliases 等其他字段名。
2. summary_sentences 必须恰好 5 句，slot 覆盖 problem/method/data/result/conclusion_limit。
3. summary_sentences：有实质文本但 evidence_ids 为空时，必须用 "statement_type": "unverified"，并在 "verification_note" 中说明缺少可核验证据；只有明确声称论文未报告该维度时，才用 "statement_type": "not_reported"（evidence_ids 为空数组，会触发负向检索）。不得把有实质内容的句子标成 not_reported。
4. 结构化字段与 template_fields：没有证据时用 "statement_type": "not_reported"，evidence_ids 置为空数组；不得编造证据别名。
"""

CARD_FIELDS = [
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


@dataclass(frozen=True)
class _EvidenceInfo:
    evidence_id: str
    kind: str
    page_index: int
    char_start: int
    quote_raw: str


class _CardEvidenceIndex:
    """Request-scoped evidence snapshot for one card generation.

    Source whitelists used to be rebuilt per field (and after the model call),
    scanning the same evidence rows again and sorting them with a nested
    ``next(...)`` lookup. The index loads the document's rows once, resolves
    each source's alias list once, and keeps alias numbering identical to the
    previous per-field calls (first template field per source wins).
    """

    def __init__(self, session: Session, project_id: str, document_id: str, alias_map: AliasMap) -> None:
        self.alias_map = alias_map
        infos = [
            _EvidenceInfo(
                evidence_id=evidence.id,
                kind=kind or "text",
                page_index=evidence.page_index,
                char_start=evidence.char_start,
                quote_raw=evidence.quote_raw,
            )
            for evidence, kind in evidence_with_kinds(session, project_id, document_id)
        ]
        self.by_id = {info.evidence_id: info for info in infos}
        self.ids_by_kind: dict[str, list[str]] = {}
        for info in infos:
            self.ids_by_kind.setdefault(info.kind, []).append(info.evidence_id)
        for ids in self.ids_by_kind.values():
            ids.sort(key=lambda evidence_id: (self.by_id[evidence_id].page_index, self.by_id[evidence_id].char_start))
        self.kind_by_id = {info.evidence_id: info.kind for info in infos}
        self._aliases_by_source: dict[str, list[str]] = {}
        self._allowed_ids_by_source: dict[str, list[tuple[str, str]]] = {}

    def allowed_aliases(self, source: str, *, limit_per_source: int = 6) -> list[str]:
        key = source or "body"
        cached = self._aliases_by_source.get(key)
        if cached is not None:
            return list(cached)
        aliases: list[str] = []
        seen: set[str] = set()
        for evidence_id in self.ids_by_kind.get(source_kind_for(key), [])[:limit_per_source]:
            alias = self.alias_map.add(evidence_id)
            if alias not in seen:
                aliases.append(alias)
                seen.add(alias)
        self._aliases_by_source[key] = aliases
        return list(aliases)

    def allowed_ids(self, source: str) -> list[tuple[str, str]]:
        key = source or "body"
        cached = self._allowed_ids_by_source.get(key)
        if cached is not None:
            return list(cached)
        allowed = [
            (self.alias_map.mapping[alias], self.kind_by_id.get(self.alias_map.mapping[alias], "text"))
            for alias in self.allowed_aliases(key)
        ]
        self._allowed_ids_by_source[key] = allowed
        return list(allowed)

    def catalog_entry(self, alias: str) -> dict[str, Any] | None:
        evidence_id = self.alias_map.mapping.get(alias)
        info = self.by_id.get(evidence_id) if evidence_id else None
        if info is None:
            return None
        return {"alias": alias, "page_index": info.page_index, "text": info.quote_raw}


def _template_entries(value: Any, *, document_id: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="template_fields 必须是对象数组。",
            detail={"errors": [f"template_fields 实际为 {type(value).__name__}"]},
            scope={"stage": "paper_card", "document_id": document_id},
        )
    return list(value)


def _normalize_statement_item(item: dict[str, Any]) -> dict[str, Any]:
    statement_type = item.get("statement_type")
    if not isinstance(statement_type, str) or not statement_type:
        statement_type = "direct"
    evidence_ids = [evidence_id for evidence_id in (item.get("evidence_ids") or []) if isinstance(evidence_id, str)]
    if statement_type == "direct" and not evidence_ids:
        # A direct claim without evidence is not a verified statement.
        statement_type = "not_reported"
    return {**item, "evidence_ids": evidence_ids, "statement_type": statement_type}


def _normalize_card_field_items(field: str, value: Any, *, document_id: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message=f"字段 {field} 必须是对象数组。",
            detail={"errors": [f"{field} 实际为 {type(value).__name__}"]},
            scope={"stage": "paper_card", "document_id": document_id},
        )
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            errors.append(f"{field} 第 {index} 项不是对象")
            continue
        text = item.get("text", "")
        if not isinstance(text, str):
            errors.append(f"{field} 第 {index} 项 text 不是字符串")
            continue
        statement_type = item.get("statement_type", "direct")
        if statement_type is not None and not isinstance(statement_type, str):
            errors.append(f"{field} 第 {index} 项 statement_type 不是字符串")
            continue
        evidence_ids = item.get("evidence_ids")
        if evidence_ids is None:
            evidence_ids = []
        if not isinstance(evidence_ids, list) or any(not isinstance(evidence_id, str) for evidence_id in evidence_ids):
            errors.append(f"{field} 第 {index} 项 evidence_ids 必须是字符串数组")
            continue
        normalized = _normalize_statement_item(
            {
                **item,
                "text": text,
                "evidence_ids": evidence_ids,
                "statement_type": statement_type or "direct",
            }
        )
        if not text.strip() and normalized["evidence_ids"] and normalized["statement_type"] == "direct":
            # Evidence without any text cannot be a verified direct statement.
            normalized["statement_type"] = "unverified"
            if not normalized.get("verification_note"):
                normalized["verification_note"] = BLANK_TEXT_EVIDENCE_NOTE
        items.append(normalized)
    if errors:
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message=f"字段 {field} 结构不符合契约。",
            detail={"errors": errors[:8]},
            scope={"stage": "paper_card", "document_id": document_id},
        )
    return items


def clean_template_phase_entries(
    raw_entries: Any,
    *,
    fields: list[dict[str, Any]],
    allowed_ids_by_field: dict[str, list[tuple[str, str]]],
    alias_map: AliasMap,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Validate one extraction phase against the alias-only whitelist.

    Both phases (first call and depends_on follow-up) use this same rule: the
    model may only cite aliases from the request's alias map. A raw Evidence ID
    is rejected even when it belongs to the field's source, keeping phase one
    consistent with the final ``clean_and_validate`` alias resolution.
    """
    cleaned_map: dict[str, list[dict[str, Any]]] = {}
    violations: list[str] = []
    if raw_entries is None:
        return cleaned_map, violations
    if not isinstance(raw_entries, list):
        return cleaned_map, ["template_fields 必须是对象数组"]
    fields_by_key = {field["key"]: field for field in fields}
    for index, raw_entry in enumerate(raw_entries, start=1):
        if not isinstance(raw_entry, dict):
            violations.append(f"template_fields 第 {index} 项不是对象")
            continue
        key = raw_entry.get("key")
        if not isinstance(key, str) or key not in fields_by_key:
            violations.append(f"template_fields 引用了模板外字段: {key!r}")
            continue
        field_spec = fields_by_key[key]
        text = raw_entry.get("text", "")
        if not isinstance(text, str):
            violations.append(f"字段 {key} 的 text 不是字符串")
            text = ""
        statement_type = raw_entry.get("statement_type", "direct")
        if not isinstance(statement_type, str):
            violations.append(f"字段 {key} 的 statement_type 不是字符串")
            statement_type = "direct"
        raw_cited = raw_entry.get("evidence_ids")
        if raw_cited is None:
            raw_cited = []
        cited: list[str] = []
        if not isinstance(raw_cited, list):
            violations.append(f"字段 {key} 的 evidence_ids 必须是字符串数组")
        else:
            for item in raw_cited:
                if not isinstance(item, str):
                    violations.append(f"字段 {key} 的 evidence_ids 含非字符串项: {item!r}")
                    continue
                cited.append(item)
        permitted = {evidence_id for evidence_id, _kind in allowed_ids_by_field.get(key, [])}
        evidence_ids: list[str] = []
        evidence_aliases: list[str] = []
        for alias in cited:
            evidence_id = alias_map.mapping.get(alias)
            if evidence_id is None:
                violations.append(f"字段 {key} 引用了未提供的证据别名: {alias}")
                continue
            if evidence_id not in permitted:
                violations.append(
                    f"字段 {key} 的 source={field_spec.get('source')} 不允许引用该证据: {alias}"
                )
                continue
            evidence_ids.append(evidence_id)
            evidence_aliases.append(alias)
        if not evidence_ids and statement_type == "direct":
            statement_type = "not_reported"
        item = {
            "text": text.strip(),
            "evidence_ids": evidence_ids,
            "evidence_aliases": evidence_aliases,
            "statement_type": statement_type,
        }
        if raw_entry.get("verification_note"):
            item["verification_note"] = str(raw_entry["verification_note"])[:300]
        cleaned_map[key] = [item]
    return cleaned_map, violations


SUMMARY_MISSING_EVIDENCE_NOTE = "缺少可核验的证据引用，已标记为待核验。"
BLANK_TEXT_EVIDENCE_NOTE = "该字段有证据引用但缺少文本，已标记为待核验。"


def _template_value_reusable(
    key: str,
    field: dict[str, Any],
    *,
    previous_values: dict[str, Any],
    previous_hashes: dict[str, str],
    semantics_current: bool,
    allowed_ids_by_field: dict[str, list[tuple[str, str]]],
) -> bool:
    """The single carry-over predicate for a value AND its reused Claim.

    A previous value may only be carried when its field spec is unchanged, the
    card was written under the current extraction semantics, every shape is
    sane, and every cited Evidence ID is still active inside that field's
    source whitelist. A blank direct statement is not reusable: it has to be
    re-extracted (or becomes an explicit not_reported value).
    """
    if not semantics_current:
        return False
    if previous_hashes.get(key) != field_hash(field):
        return False
    value = previous_values.get(key)
    if not isinstance(value, list):
        return False
    permitted = {evidence_id for evidence_id, _kind in allowed_ids_by_field.get(key, [])}
    for item in value:
        if not isinstance(item, dict):
            return False
        evidence_ids = item.get("evidence_ids")
        if evidence_ids is None:
            evidence_ids = []
        if not isinstance(evidence_ids, list):
            return False
        for evidence_id in evidence_ids:
            if not isinstance(evidence_id, str) or evidence_id not in permitted:
                return False
        text = item.get("text")
        if evidence_ids and not (isinstance(text, str) and text.strip()):
            return False
        if not isinstance(item.get("statement_type", "direct"), str):
            return False
    return True


def _item_needs_review(item: dict[str, Any], evidence_ids: list[str]) -> bool:
    text = item.get("text")
    blank_text = isinstance(text, str) and not text.strip()
    return (
        bool(item.get("verification_note"))
        or item.get("statement_type") in ("unverified", "not_reported_conflict")
        or not evidence_ids
        or (blank_text and bool(evidence_ids))
    )


def _merge_template_fields(
    raw_entries: Any,
    fields: list[dict[str, Any]],
    previous_values: dict[str, Any],
    *,
    reusable_keys: set[str],
    allowed_ids_by_field: dict[str, list[tuple[str, str]]] | None = None,
    kind_by_evidence_id: dict[str, str] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Merge the model extraction with the carried-over unchanged fields.

    Model entries must reference template keys. Every cited alias is checked
    against the field's source whitelist — wrong-source citations are
    REJECTED here (the model's own claim is never trusted) — and evidence-less
    entries are stored as not reported instead of fabricating links. Keys in
    ``reusable_keys`` are never taken from the model: the caller computed them
    with the same predicate that decides Claim reuse.
    """
    template_keys = {field["key"] for field in fields}
    extracted: dict[str, list[dict[str, Any]]] = {}
    violations: list[str] = []
    if raw_entries is not None and not isinstance(raw_entries, list):
        violations.append("template_fields 必须是对象数组")
    if isinstance(raw_entries, list):
        for index, entry in enumerate(raw_entries, start=1):
            if not isinstance(entry, dict):
                violations.append(f"template_fields 第 {index} 项不是对象")
                continue
            key = entry.get("key")
            if key not in template_keys:
                violations.append(f"template_fields 引用了模板外字段: {key!r}")
                continue
            if key in reusable_keys:
                # defensive: carried fields are filtered before phase cleaning
                continue
            field_spec = next((candidate for candidate in fields if candidate["key"] == key), None)
            raw_text = entry.get("text", "")
            text = raw_text.strip() if isinstance(raw_text, str) else ""
            cited = [item for item in (entry.get("evidence_ids") or []) if isinstance(item, str)]
            evidence_ids: list[str] = []
            if allowed_ids_by_field is not None and field_spec is not None:
                # clean_and_validate already resolved aliases to real evidence
                # ids and dropped unknown/stale ones; here we enforce SOURCE:
                # a cited id must belong to the field's whitelist (id + kind).
                permitted = {evidence_id for evidence_id, _kind in allowed_ids_by_field.get(str(key), [])}
                for evidence_id in cited:
                    if evidence_id in permitted:
                        evidence_ids.append(evidence_id)
                        continue
                    resolved_kind = (kind_by_evidence_id or {}).get(evidence_id, "?")
                    violations.append(
                        f"字段 {key} 的 source={field_spec.get('source')} 不允许引用该证据（实际类型 {resolved_kind}）: {evidence_id}"
                    )
            else:
                evidence_ids = cited
            raw_statement_type = entry.get("statement_type")
            statement_type = (
                raw_statement_type
                if isinstance(raw_statement_type, str) and raw_statement_type
                else "direct"
            )
            if not evidence_ids:
                # a result without evidence is recorded as not reported, never fabricated
                statement_type = "not_reported" if statement_type == "direct" else statement_type
            item = {
                "text": text,
                "evidence_ids": evidence_ids,
                "statement_type": statement_type,
            }
            if entry.get("verification_note"):
                item["verification_note"] = str(entry["verification_note"])[:300]
            if not text and evidence_ids and statement_type == "direct":
                # Evidence without text cannot be an "ok" direct statement.
                item["statement_type"] = "unverified"
                if not item.get("verification_note"):
                    item["verification_note"] = BLANK_TEXT_EVIDENCE_NOTE
            extracted[str(key)] = [item]
    merged: dict[str, list[dict[str, Any]]] = {}
    for field in fields:
        key = field["key"]
        if key in reusable_keys and isinstance(previous_values.get(key), list):
            merged[key] = copy.deepcopy(previous_values[key])
        elif key in extracted:
            merged[key] = extracted[key]
        else:
            merged[key] = [{"text": "", "evidence_ids": [], "statement_type": "not_reported"}]
    return merged, violations


def _without_carry_over_entries(entries: list[Any], carry_over_keys: set[str]) -> list[Any]:
    """Drop model output for fields that were carried and never requested."""
    return [
        entry
        for entry in entries
        if not (isinstance(entry, dict) and entry.get("key") in carry_over_keys)
    ]


def _normalize_summary_sentence(sentence: dict[str, Any]) -> dict[str, Any]:
    """Never launder an evidence-less ``direct`` statement into ``not_reported``.

    ``not_reported`` is a real claim ("the paper does not report this") and is
    the only statement type allowed to trigger a negative check. A direct
    statement whose text exists but cites no evidence is simply unverified: it
    keeps the model's text, carries a verification note and needs review.

    Only a list of strings is normalised. Any other ``evidence_ids`` shape is
    left untouched so downstream validation rejects it as a fatal model schema
    violation instead of a crash or a silently accepted value. An absent
    ``statement_type`` keeps the direct default; an explicitly malformed one is
    preserved for the same validation instead of being laundered.
    """
    # An absent statement_type keeps the historical default; an explicitly
    # malformed one is preserved here so validate_summary_sentences rejects it
    # instead of silently laundering it into a valid value.
    statement_type = sentence["statement_type"] if "statement_type" in sentence else "direct"
    raw_evidence_ids = sentence.get("evidence_ids")
    if raw_evidence_ids is None:
        evidence_ids: list[str] = []
    elif isinstance(raw_evidence_ids, list) and all(isinstance(item, str) for item in raw_evidence_ids):
        evidence_ids = raw_evidence_ids
    else:
        return {**sentence}
    if statement_type == "direct" and not evidence_ids:
        note = str(sentence.get("verification_note") or SUMMARY_MISSING_EVIDENCE_NOTE)[:300]
        return {
            **sentence,
            "evidence_ids": evidence_ids,
            "statement_type": "unverified",
            "verification_note": note,
        }
    if statement_type == "unverified" and not evidence_ids:
        return {
            **sentence,
            "evidence_ids": evidence_ids,
            "verification_note": str(sentence.get("verification_note") or SUMMARY_MISSING_EVIDENCE_NOTE)[:300],
        }
    return {**sentence, "evidence_ids": evidence_ids}


def validate_summary_sentences(sentences: Any) -> list[str]:
    """Structural rule: exactly 5 slots, no reliance on punctuation counting."""
    errors: list[str] = []
    if not isinstance(sentences, list):
        return ["summary_sentences 必须是数组"]
    if len(sentences) != 5:
        errors.append(f"摘要必须恰好 5 句，实际 {len(sentences)} 句")
    slots: list[str] = []
    for index, sentence in enumerate(sentences):
        if not isinstance(sentence, dict):
            errors.append(f"第 {index + 1} 句不是对象")
            continue
        slot = sentence.get("slot")
        if slot not in SUMMARY_SLOTS:
            errors.append(f"第 {index + 1} 句 slot 非法: {slot!r}")
        else:
            slots.append(slot)
        text = sentence.get("text")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"第 {index + 1} 句 text 必须是非空字符串")
        statement_type = sentence.get("statement_type", "direct")
        if not isinstance(statement_type, str) or statement_type not in SUMMARY_STATEMENT_TYPES:
            # Never let a list/dict reach Claim.statement_type (SQLite would
            # raise ProgrammingError) or silently store an unknown enum value.
            errors.append(f"第 {index + 1} 句 statement_type 非法: {statement_type!r}")
        elif statement_type not in ("not_reported", "unverified") and not sentence.get("evidence_ids"):
            errors.append(f"第 {index + 1} 句缺少 evidence_ids 且未标记 not_reported/unverified")
    if slots and sorted(slots) != sorted(SUMMARY_SLOTS):
        errors.append(f"摘要 slot 必须覆盖 {list(SUMMARY_SLOTS)}，实际 {slots}")
    return errors

def _card_payload(session: Session, project: Project, document: Document, alias_map: AliasMap, limit: int = 12) -> dict[str, Any]:
    evidence_rows = candidates_for_document(session, project.id, document.id, limit=limit)
    evidence_payload = []
    for evidence in evidence_rows:
        alias = alias_map.add(evidence.id)
        evidence_payload.append(
            {
                "alias": alias,
                "page_index": evidence.page_index,
                "text": evidence.quote_raw,
            }
        )
    return {
        "document_id": document.id,
        "paper_no": document.paper_no,
        "title": document.title,
        "research_direction": project.research_direction,
        "research_question": project.research_question,
        "purpose": project.purpose,
        "evidence": evidence_payload,
    }

_CARD_RECOVERY_GROUPS: list[tuple[str, ...]] = [
    ("summary_sentences",),
    tuple(CARD_FIELDS[:3]),
    tuple(CARD_FIELDS[3:6]),
    tuple(CARD_FIELDS[6:]),
    ("template_fields",),
]

# Ordinary card metadata that a group may legitimately return. Group fields
# and template_fields are deliberately absent: only the owning group may set
# them, so one group can never overwrite or pollute another.
_CARD_RECOVERY_METADATA = ("paper_no", "claims")


def _recovery_schema(keys: list[str]) -> str:
    return (
        PAPER_CARD_SCHEMA
        + "\n上述契约仅用于说明字段形状。本轮只能输出 document_id 和 generation_fields 列出的字段，"
        + "不得输出其他字段；只有本轮明确包含 summary_sentences 时才生成恰好 5 句摘要。\n"
        + "本轮字段：" + ", ".join(keys)
    )


async def _complete_card_in_groups(
    gateway: ModelGateway,
    *,
    payload: dict[str, Any],
    alias_map: AliasMap,
    document_id: str,
    project_id: str,
    run_id: str | None,
    task_step_id: str | None,
    fault: str | None,
    deadline_at: dt.datetime | None,
    cancel_event: asyncio.Event | None,
) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Recover a truncated first card response with bounded field groups.

    Each group asks for one bounded slice of the card so no single response can
    exhaust the output budget again. A group that is truncated anyway is not
    retried: its MODEL_OUTPUT_TRUNCATED propagates unchanged. The original
    payload is never mutated; every request gets its own top-level dict.
    """
    raw: dict[str, Any] = {
        "schema_version": "1.0",
        "document_id": document_id,
        "paper_no": payload.get("paper_no"),
        "title": payload.get("title"),
        "research_question": payload.get("research_question"),
    }
    meta: dict[str, Any] = {}
    template_fields = list((payload.get("template") or {}).get("fields") or [])
    call_count = 0
    for keys in _CARD_RECOVERY_GROUPS:
        if keys == ("template_fields",) and not template_fields:
            raw["template_fields"] = []
            continue
        group_payload = {
            **payload,
            "generation_fields": list(keys),
            "template": {
                **(payload.get("template") or {}),
                # Only the template group may generate template fields; every
                # other group gets an empty list so it cannot volunteer extras.
                "fields": copy.deepcopy(template_fields) if keys == ("template_fields",) else [],
            },
        }
        group = await gateway.complete_json(
            stage="paper_card",
            payload=group_payload,
            alias_map=alias_map.as_dict(),
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            fault=fault,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            extra_system=_recovery_schema(list(keys)),
        )
        call_count += 1
        meta = group.pop("_meta", {})
        if "document_id" in group and group["document_id"] != document_id:
            # A present-but-different id (including an empty string) is a
            # foreign card; an omitted id simply keeps the target id above.
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="分组恢复返回了其他论文的 document_id，已拒绝写入。",
                detail={"errors": [f"document_id 不匹配: {group['document_id']!r}"]},
                scope={"stage": "paper_card", "document_id": document_id},
            )
        missing = [key for key in keys if group.get(key) is None]
        if missing:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="分组恢复输出缺少必需字段，已拒绝写入。",
                detail={"errors": [f"分组输出缺少字段: {key}" for key in missing]},
                scope={"stage": "paper_card", "document_id": document_id},
            )
        for key in keys:
            raw[key] = group[key]
        for key in _CARD_RECOVERY_METADATA:
            if key not in raw and group.get(key) is not None:
                raw[key] = group[key]
    return raw, meta, call_count


async def generate_paper_card(
    db: Database,
    gateway: ModelGateway,
    *,
    project_id: str,
    document_id: str,
    run_id: str | None = None,
    task_step_id: str | None = None,
    fault: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
    template_id: str | None = None,
) -> dict[str, Any]:
    with db.session() as session:
        project = session.get(Project, project_id)
        document = session.get(Document, document_id)
        if project is None or document is None:
            raise CoScienceError("NOT_FOUND", scope={"project_id": project_id, "document_id": document_id})
        if document.deleted_at is not None or document.status == "deleted":
            # A soft-deleted document is hidden from every view; generating a
            # card would create an artifact nobody can see or clean up.
            raise CoScienceError("NOT_FOUND", scope={"project_id": project_id, "document_id": document_id})
        template = resolve_template(session, project_id, template_id)
        fields = template_fields(template)
        template_digest = content_hash(fields)
        previous = current_card(session, document_id)
        previous_json = dict(previous.fields_json or {}) if previous is not None else {}
        previous_hashes = dict((previous_json.get("template") or {}).get("field_hashes") or {}) if previous_json else {}
        previous_values = dict(previous_json.get("template_fields") or {}) if previous_json else {}
        # extraction semantics gate: values written before source validation
        # existed may hold wrong-source citations. They are never reused as
        # carry-over; the matching fields are treated as affected so the user
        # decides to re-extract them explicitly.
        previous_semantics = str((previous_json.get("template") or {}).get("extraction_semantics_version") or "0")
        semantics_current = previous is not None and previous_semantics == EXTRACTION_SEMANTICS_VERSION
        affected_fields = [field["key"] for field in fields if previous_hashes.get(field["key"]) != field_hash(field)]
        # claim ids of the previous card, keyed by template field: unchanged
        # fields keep pointing at the SAME claim rows (and their evidence
        # links with manual support_level/verified_by) instead of rebuilding.
        previous_claim_ids: dict[str, str] = {}
        if previous is not None:
            previous_claim_ids = _previous_template_claim_ids(session, previous, project_id=project_id, document_id=document_id)
        alias_map = AliasMap()
        payload = _card_payload(session, project, document, alias_map)
        if not payload["evidence"]:
            raise CoScienceError("PDF_NO_TEXT_LAYER", message="该论文没有可用于分析的文本证据。", scope={"document_id": document_id})
        # the template (with the custom fields to extract) is part of the model input
        # per-source candidate aliases: the model may ONLY cite aliases the
        # template's source declares for that field; every allowed alias also
        # appears in the evidence catalog with its readable text.
        evidence_index = _CardEvidenceIndex(session, project_id, document_id, alias_map)
        catalog_by_alias = {item["alias"]: item for item in payload["evidence"]}
        phase_allowed_ids: dict[str, list[tuple[str, str]]] = {
            field["key"]: evidence_index.allowed_ids(field.get("source", "body")) for field in fields
        }
        # Computed BEFORE the payload: an unchanged field whose old evidence is
        # no longer active/source-valid is re-extracted, not carried. The same
        # set drives the stored value, the reused Claim and used_evidence.
        carry_over_keys = {
            field["key"]
            for field in fields
            if _template_value_reusable(
                field["key"],
                field,
                previous_values=previous_values,
                previous_hashes=previous_hashes,
                semantics_current=semantics_current,
                allowed_ids_by_field=phase_allowed_ids,
            )
        }
        completed_values = {key: copy.deepcopy(previous_values[key]) for key in carry_over_keys}
        fields_with_constraints: list[dict[str, Any]] = []
        for field in fields:
            source = field.get("source", "body")
            allowed = evidence_index.allowed_aliases(source)
            for alias in allowed:
                if alias not in catalog_by_alias:
                    catalog_entry = evidence_index.catalog_entry(alias)
                    if catalog_entry is not None:
                        catalog_by_alias[alias] = catalog_entry
            entry = {**field, "allowed_evidence_aliases": allowed}
            if field.get("depends_on"):
                entry["depends_on_values"] = {dep: completed_values.get(dep) for dep in field["depends_on"]}
            fields_with_constraints.append(entry)
        payload["evidence"] = list(catalog_by_alias.values())
        payload["template"] = {
            "id": template.id,
            "version": template.version,
            "content_hash": template_digest,
            "fields": [
                entry
                for entry in fields_with_constraints
                if entry["key"] not in carry_over_keys
                and all(dep in completed_values for dep in entry.get("depends_on", []))
            ],
            "affected_fields": affected_fields,
            "extraction_semantics_version": EXTRACTION_SEMANTICS_VERSION,
        }
        allowed_docs = {document_id}
        profile_hash = project_profile_hash(session, project_id)
        file_hash = document.file_sha256

    meta: dict[str, Any]
    try:
        raw = await gateway.complete_json(
            stage="paper_card",
            payload=payload,
            alias_map=alias_map.as_dict(),
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            fault=fault,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            extra_system=PAPER_CARD_SCHEMA,
        )
        meta = raw.pop("_meta", {})
        dependency_call_count = 1
    except CoScienceError as exc:
        if exc.code != "MODEL_OUTPUT_TRUNCATED":
            raise
        # Only the first card request is recovered; a truncation inside a
        # recovery group is final and propagates without retrying that group.
        raw, meta, recovered_calls = await _complete_card_in_groups(
            gateway,
            payload=payload,
            alias_map=alias_map,
            document_id=document_id,
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            fault=fault,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
        )
        dependency_call_count = 1 + recovered_calls
    request_model = request_model_id(getattr(gateway, "settings", None), fallback=meta.get("model_id", ""))
    # Carried fields were never part of this request. If the model volunteers
    # one anyway (with or without a valid alias), it is ignored: it may neither
    # overwrite the carried value nor fail the whole card.
    template_field_results = _without_carry_over_entries(
        _template_entries(raw.get("template_fields"), document_id=document_id),
        carry_over_keys,
    )
    requested_keys = {entry["key"] for entry in payload["template"]["fields"]}
    phase_cleaned, phase_violations = clean_template_phase_entries(
        template_field_results,
        fields=fields,
        allowed_ids_by_field=phase_allowed_ids,
        alias_map=alias_map,
    )
    completed_values.update(
        {key: value for key, value in phase_cleaned.items() if key not in carry_over_keys}
    )
    while True:
        for key in requested_keys - set(completed_values):
            completed_values[key] = [{"text": "", "evidence_ids": [], "statement_type": "not_reported"}]
        next_fields = [
            entry
            for entry in fields_with_constraints
            if entry["key"] not in requested_keys
            and entry["key"] not in carry_over_keys
            and all(dep in completed_values for dep in entry.get("depends_on", []))
        ]
        if not next_fields:
            break
        for entry in next_fields:
            entry["depends_on_values"] = {
                dep: [
                    {
                        "text": item.get("text", ""),
                        "evidence_ids": item.get("evidence_aliases") or item.get("evidence_ids", []),
                        "statement_type": item.get("statement_type", "direct"),
                    }
                    for item in (completed_values.get(dep) or [])
                ]
                for dep in entry.get("depends_on", [])
            }
        payload = {
            **payload,
            "template": {
                **payload["template"],
                "fields": next_fields,
                "affected_fields": [entry["key"] for entry in next_fields],
            },
        }
        followup = await gateway.complete_json(
            stage="paper_card",
            payload=payload,
            alias_map=alias_map.as_dict(),
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            fault=fault,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            extra_system=PAPER_CARD_SCHEMA,
        )
        followup.pop("_meta", {})
        dependency_call_count += 1
        new_results = _without_carry_over_entries(
            _template_entries(followup.get("template_fields"), document_id=document_id),
            carry_over_keys,
        )
        requested_keys.update(entry["key"] for entry in next_fields)
        followup_cleaned, followup_violations = clean_template_phase_entries(
            new_results,
            fields=fields,
            allowed_ids_by_field=phase_allowed_ids,
            alias_map=alias_map,
        )
        template_field_results.extend(new_results)
        phase_violations.extend(followup_violations)
        completed_values.update(
            {key: value for key, value in followup_cleaned.items() if key not in carry_over_keys}
        )
    if phase_violations:
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="模板字段提取校验失败，已拒绝写入。",
            detail={"violations": phase_violations[:8]},
            scope={"stage": "paper_card", "document_id": document_id},
        )
    raw["template_fields"] = template_field_results
    raw_summary = raw.get("summary_sentences")
    if isinstance(raw_summary, list):
        # An evidence-less direct sentence is unverified, not a schema failure
        # and never a fabricated not_reported: keep the model's text, attach a
        # note, and let review decide. Explicit not_reported stays untouched.
        raw["summary_sentences"] = [
            _normalize_summary_sentence(sentence) if isinstance(sentence, dict) else sentence
            for sentence in raw_summary
        ]
    errors = validate_summary_sentences(raw.get("summary_sentences"))
    if raw.get("document_id") and raw["document_id"] != document_id:
        errors.append("模型返回的 document_id 与目标论文不一致")
    if errors:
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"errors": errors[:8]}, scope={"stage": "paper_card", "document_id": document_id})

    with db.session() as session:
        document_row = session.get(Document, document_id)
        if document_row is None or document_row.deleted_at is not None or document_row.status == "deleted":
            # The document may have been soft-deleted while the model call was
            # in flight. Nothing has been written yet, so reject before storing.
            raise CoScienceError("NOT_FOUND", scope={"project_id": project_id, "document_id": document_id})
        # Resolve against ACTIVE rows only: an Evidence superseded while the
        # model call was in flight must make its citation stale (and reject the
        # card), never be silently linked from a historical row.
        evidence_ids = {
            evidence.id: evidence
            for evidence in session.execute(
                select(Evidence).where(Evidence.document_id == document_id, Evidence.state == "active")
            )
            .scalars()
            .all()
        }
        cleaned, report = clean_and_validate(
            raw, alias_map=alias_map, evidence_by_id=evidence_ids, project_id=project_id, allowed_document_ids=allowed_docs
        )
        if not report.ok:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="模型引用校验失败，已拒绝写入。",
                detail={"violations": report.violations[:8]},
                scope={"stage": "paper_card", "document_id": document_id},
            )

        cleaned["document_id"] = document_id
        cleaned["paper_no"] = document_row.paper_no
        # Pair by slot, never by list position: a valid five-slot summary may
        # arrive in any order, but the stored/returned card is canonical.
        sentences_by_slot = {
            sentence.get("slot"): sentence
            for sentence in (cleaned.get("summary_sentences") or [])
            if isinstance(sentence, dict)
        }
        cleaned["summary_sentences"] = [
            _normalize_summary_sentence({**sentences_by_slot[slot], "slot": slot})
            for slot in SUMMARY_SLOTS
            if slot in sentences_by_slot
        ]
        for field in CARD_FIELDS:
            cleaned[field] = _normalize_card_field_items(field, cleaned.get(field), document_id=document_id)

        # template fields: merge model extraction with carry-over of unchanged specs
        kind_by_evidence_id = evidence_index.kind_by_id
        template_values, template_violations = _merge_template_fields(
            cleaned.pop("template_fields", None),
            fields,
            previous_values,
            reusable_keys=carry_over_keys,
            allowed_ids_by_field=phase_allowed_ids,
            kind_by_evidence_id=kind_by_evidence_id,
        )
        if template_violations:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="模板字段提取校验失败，已拒绝写入。",
                detail={"violations": template_violations[:8]},
                scope={"stage": "paper_card", "document_id": document_id},
            )
        stale_carried = sorted(
            {
                evidence_id
                for items in template_values.values()
                for item in items
                for evidence_id in (item.get("evidence_ids") or [])
                if isinstance(evidence_id, str) and evidence_id not in evidence_ids
            }
        )
        if stale_carried:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                message="模板字段引用的证据已失效，已拒绝写入。",
                detail={
                    "violations": [
                        {"code": "EVIDENCE_STALE", "evidence_id": evidence_id} for evidence_id in stale_carried[:8]
                    ]
                },
                scope={"stage": "paper_card", "document_id": document_id},
            )
        cleaned["template"] = {
            "id": template.id,
            "version": template.version,
            "content_hash": template_digest,
            "field_hashes": {field["key"]: field_hash(field) for field in fields},
            "extraction_semantics_version": EXTRACTION_SEMANTICS_VERSION,
            "dependency_call_count": dependency_call_count,
            "reused_claim_ids": {
                key: claim_id for key, claim_id in previous_claim_ids.items() if key in carry_over_keys
            },
        }
        cleaned["template_fields"] = template_values

        # Deterministic numeric support for summaries and structured fields.
        # A negative check is computed once per explicit not_reported slot and
        # the SAME result is reused when its claim is linked, so no intermediate
        # claim_id NULL row and no duplicate retrieval trace are left behind.
        negative_results: dict[str, Any] = {}
        for sentence in cleaned.get("summary_sentences", []):
            evidence_quotes = [
                evidence_ids[evidence_id].quote_raw
                for evidence_id in sentence.get("evidence_ids", [])
                if evidence_id in evidence_ids
            ]
            if evidence_quotes:
                numeric_report = verify_numbers(sentence.get("text", ""), evidence_quotes)
                if not numeric_report.ok:
                    sentence["statement_type"] = "unverified"
                    sentence["verification_note"] = rationale(numeric_report)
            if sentence.get("statement_type") in ("not_reported", "not_reported_conflict"):
                slot = str(sentence.get("slot", ""))
                result = negative_check_result(session, project_id, document_id, keywords_for(slot))
                negative_results[slot] = result
                if result.hit_count > 0:
                    sentence["statement_type"] = "not_reported_conflict"
                    sentence["verification_note"] = (
                        f"检索命中 {result.hit_count} 条相关证据，不能声称该维度未报告。"
                    )
        for field in CARD_FIELDS:
            for item in cleaned.get(field, []):
                evidence_quotes = [
                    evidence_ids[evidence_id].quote_raw
                    for evidence_id in item.get("evidence_ids", [])
                    if evidence_id in evidence_ids
                ]
                if not evidence_quotes:
                    continue
                numeric_report = verify_numbers(item.get("text", ""), evidence_quotes)
                if not numeric_report.ok:
                    item["statement_type"] = "unverified"
                    item["verification_note"] = rationale(numeric_report)

        version = (
            session.execute(select(func.max(PaperCard.artifact_version)).where(PaperCard.document_id == document_id)).scalar() or 0
        ) + 1
        session.execute(PaperCard.__table__.update().where(PaperCard.document_id == document_id).values(is_current=False))
        card = PaperCard(
            id=new_id("card"),
            project_id=project_id,
            document_id=document_id,
            artifact_version=version,
            fields_json=cleaned,
            research_profile_hash=profile_hash,
            model_id=meta.get("model_id", ""),
            prompt_hash=meta.get("prompt_hash", ""),
            provider_mode=meta.get("provider_mode", ""),
            validity_key=card_validity_key(
                file_hash=file_hash,
                parser_version=PARSER_VERSION,
                model_id=request_model,
                profile_hash=profile_hash,
                template_hash=template_digest,
            ),
            run_id=run_id,
            is_current=True,
        )
        session.add(card)
        session.flush()

        document_row.status = "analyzed"
        # A changed card invalidates downstream matrix/verify artifacts. They are
        # regenerated explicitly (multi-paper run) or remain absent (single-paper).
        session.execute(
            Matrix.__table__.update()
            .where(Matrix.project_id == project_id, Matrix.is_current.is_(True))
            .values(is_current=False, status="stale")
        )
        session.execute(
            Artifact.__table__.update()
            .where(Artifact.project_id == project_id, Artifact.kind == "verify", Artifact.is_current.is_(True))
            .values(is_current=False)
        )
        _store_summary_claims(
            session,
            project_id,
            document_id,
            cleaned,
            card.id,
            run_id,
            report,
            negative_results=negative_results,
        )
        _store_field_claims(session, project_id, document_id, cleaned, card.id, run_id, report)
        claim_id_mapping = _store_template_field_claims(session, project_id, document_id, cleaned, card.id, run_id, report)
        # One authoritative mapping (reused + newly created claims) is written
        # into the returned card AND the persistent row. Build a NEW dict and
        # never mutate the value committed above: JSON change detection compares
        # against that object, so in-place mutation would look unchanged.
        cleaned = {
            **cleaned,
            "template": {**(cleaned.get("template") or {}), "reused_claim_ids": claim_id_mapping},
        }
        card.fields_json = cleaned
        session.flush()

    return {
        "document_id": document_id,
        "artifact_version": version,
        "card": cleaned,
        "model_call_id": meta.get("model_call_id"),
        "provider_mode": meta.get("provider_mode"),
        "violations": report.violations,
        "used_evidence": report.used_evidence_ids,
    }

def _store_summary_claims(
    session: Session,
    project_id: str,
    document_id: str,
    card: dict[str, Any],
    artifact_id: str,
    run_id: str | None,
    report,
    *,
    negative_results: dict[str, Any] | None = None,
) -> None:
    # Old summary claims stay untouched; document views select the current
    # card's artifact_id instead of mutating history.
    for ordinal, raw_sentence in enumerate(card.get("summary_sentences", []), start=1):
        sentence = _normalize_summary_sentence(raw_sentence)
        evidence_ids = [evidence_id for evidence_id in (sentence.get("evidence_ids") or []) if isinstance(evidence_id, str)]
        statement_type = sentence.get("statement_type", "direct")
        slot = str(sentence.get("slot", ""))
        # The negative check is only meaningful for a model-declared
        # not_reported statement; direct-with-evidence and unverified never
        # masquerade as one. Reuse the caller's single computation when given.
        check_result = (negative_results or {}).get(slot)
        if statement_type in ("not_reported", "not_reported_conflict") and check_result is None:
            check_result = negative_check_result(session, project_id, document_id, keywords_for(slot))
        needs_review = bool(sentence.get("verification_note")) or statement_type in ("unverified", "not_reported_conflict")
        claim = Claim(
            id=new_id("clm"),
            project_id=project_id,
            document_id=document_id,
            kind="summary",
            ordinal=ordinal,
            slot=sentence.get("slot"),
            text=sentence.get("text", ""),
            statement_type=statement_type,
            status="needs_review" if needs_review else ("not_reported" if statement_type == "not_reported" else "ok"),
            artifact_id=artifact_id,
            run_id=run_id,
        )
        session.add(claim)
        session.flush()
        if statement_type in ("not_reported", "not_reported_conflict"):
            check = negative_check(
                session,
                project_id,
                document_id,
                keywords_for(slot),
                claim_id=claim.id,
                result=check_result,
            )
            if check["hit_count"] > 0:
                claim.statement_type = "not_reported_conflict"
                claim.status = "needs_review"
        for evidence_id in evidence_ids:
            session.add(
                EvidenceLink(
                    id=new_id("el"),
                    claim_id=claim.id,
                    evidence_id=evidence_id,
                    relation="supports",
                    origin="model",
                    support_level="unverified",
                )
            )

def _store_field_claims(session: Session, project_id: str, document_id: str, card: dict[str, Any], artifact_id: str, run_id: str | None, report) -> None:
    ordinal = 100
    for field in CARD_FIELDS:
        for item in card.get(field, []):
            statement_type = item.get("statement_type", "direct")
            evidence_ids = [evidence_id for evidence_id in (item.get("evidence_ids") or []) if isinstance(evidence_id, str)]
            if statement_type == "direct" and not evidence_ids:
                statement_type = "not_reported"
            needs_review = _item_needs_review({**item, "statement_type": statement_type}, evidence_ids)
            claim = Claim(
                id=new_id("clm"),
                project_id=project_id,
                document_id=document_id,
                kind="field",
                ordinal=ordinal,
                slot=field,
                text=item.get("text", ""),
                statement_type=statement_type,
                status="needs_review" if needs_review else "ok",
                artifact_id=artifact_id,
                run_id=run_id,
            )
            session.add(claim)
            session.flush()
            for evidence_id in evidence_ids:
                session.add(
                    EvidenceLink(
                        id=new_id("el"),
                        claim_id=claim.id,
                        evidence_id=evidence_id,
                        relation="supports",
                        origin="model",
                        support_level="unverified",
                    )
                )
            ordinal += 1

def _store_template_field_claims(session: Session, project_id: str, document_id: str, card: dict[str, Any], artifact_id: str, run_id: str | None, report) -> None:
    ordinal = 200
    template_fields = card.get("template_fields") or {}
    reused_claim_ids: dict[str, str] = dict((card.get("template") or {}).get("reused_claim_ids") or {})
    claim_ids: dict[str, str] = {}
    for key, items in template_fields.items():
        if not isinstance(items, list):
            continue
        reuse_id = reused_claim_ids.get(key)
        existing = session.get(Claim, reuse_id) if reuse_id else None
        if (
            existing is not None
            and not (existing.project_id == project_id and existing.document_id == document_id and existing.kind == "template_field" and existing.slot == key)
        ):
            existing = None
        for item in items:
            if existing is not None:
                # unchanged field: leave the claim's provenance (artifact_id,
                # run_id, text, statement_type, status) and its evidence links
                # with manual support_level / verified_by untouched.
                claim = existing
            else:
                statement_type = item.get("statement_type", "direct")
                evidence_ids = [
                    evidence_id for evidence_id in (item.get("evidence_ids") or []) if isinstance(evidence_id, str)
                ]
                if statement_type == "direct" and not evidence_ids:
                    statement_type = "not_reported"
                needs_review = _item_needs_review({**item, "statement_type": statement_type}, evidence_ids)
                claim = Claim(
                    id=new_id("clm"),
                    project_id=project_id,
                    document_id=document_id,
                    kind="template_field",
                    ordinal=ordinal,
                    slot=key,
                    text=item.get("text", ""),
                    statement_type=statement_type,
                    status="needs_review" if needs_review else "ok",
                    artifact_id=artifact_id,
                    run_id=run_id,
                )
                session.add(claim)
                session.flush()
                for evidence_id in evidence_ids:
                    session.add(
                        EvidenceLink(
                            id=new_id("el"),
                            claim_id=claim.id,
                            evidence_id=evidence_id,
                            relation="supports",
                            origin="model",
                            support_level="unverified",
                        )
                    )
            claim_ids[key] = claim.id
            ordinal += 1
    # the authoritative mapping (reused + newly created) is returned so the
    # caller writes it into the persistent card row; mutating the nested dict
    # alone would not be tracked by SQLAlchemy JSON change detection.
    return claim_ids

def _previous_template_claim_ids(session: Session, previous: PaperCard, *, project_id: str, document_id: str) -> dict[str, str]:
    """Per-template-field claim ids of the previous card.

    The card's own mapping is authoritative (it covers reused and newly created
    claims); older cards without a mapping fall back to an artifact_id query.
    Every candidate is validated against project/document/kind/slot so a stale
    or foreign row can never be adopted.
    """
    mapping = dict((previous.fields_json or {}).get("template", {}).get("reused_claim_ids") or {})
    resolved: dict[str, str] = {}
    for key, claim_id in mapping.items():
        claim = session.get(Claim, claim_id) if isinstance(claim_id, str) else None
        if (
            claim is not None
            and claim.project_id == project_id
            and claim.document_id == document_id
            and claim.kind == "template_field"
            and claim.slot == key
        ):
            resolved[key] = claim.id
    if resolved:
        return resolved
    # compatibility fallback for cards written before the mapping existed
    for claim in session.execute(
        select(Claim).where(Claim.document_id == document_id, Claim.kind == "template_field", Claim.artifact_id == previous.id)
    ).scalars():
        if claim.project_id == project_id:
            resolved[claim.slot] = claim.id
    return resolved

def field_hash_by_key(fields: list[dict[str, Any]], key: str) -> str:
    for field in fields:
        if field["key"] == key:
            return field_hash(field)
    return ""
