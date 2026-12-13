"""PaperCard generation: strict 5-sentence summary and structured extraction.

The card is never requested as one JSON object. The first call and every
following call is one group from :mod:`app.ai.grouping`: summary, standard
field block, template block or a dependency wave. Each group has its own
contract schema, checkpoint and model call; the card is assembled and published
only after every group succeeded (design §8.5).
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ai.checkpoints import CheckpointStore
from ..ai.contracts import ContractContext, get_contract
from ..ai.grouping import (
    GroupPlan,
    bisect_card_group,
    group_hash,
    plan_card_groups,
)
from ..ai.schemas import canonical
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
from .analysis_shared import current_card, project_profile_hash, source_kind_for
from .evidence import AliasMap, clean_and_validate
from .keywords import keywords_for
from .numeric import rationale, verify_numbers
from .retrieval import candidates_for_document, filtered_evidence_with_kinds, negative_check, negative_check_result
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


def evidence_with_kinds(
    session: Session, project_id: str, document_id: str
) -> list[tuple[Evidence, str]]:
    """Filtered evidence snapshot for card source whitelists (captions allowed)."""
    return filtered_evidence_with_kinds(session, project_id, document_id, allow_caption=True)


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
    item = {key: value for key, value in item.items() if key != _SYNTHETIC_MISSING_EVIDENCE_NOTE}
    statement_type = item.get("statement_type")
    if not isinstance(statement_type, str) or not statement_type:
        statement_type = "direct"
    evidence_ids = [evidence_id for evidence_id in (item.get("evidence_ids") or []) if isinstance(evidence_id, str)]
    converted = statement_type == "direct" and not evidence_ids
    if converted:
        # A direct claim without evidence is not a verified statement.
        statement_type = "not_reported"
    normalized = {**item, "evidence_ids": evidence_ids, "statement_type": statement_type}
    if converted and not normalized.get("verification_note"):
        normalized["verification_note"] = SUMMARY_MISSING_EVIDENCE_NOTE
        normalized[_SYNTHETIC_MISSING_EVIDENCE_NOTE] = True
    return normalized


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
        converted = not evidence_ids and statement_type == "direct"
        if converted:
            statement_type = "not_reported"
        item = {
            "text": text.strip(),
            "evidence_ids": evidence_ids,
            "evidence_aliases": evidence_aliases,
            "statement_type": statement_type,
        }
        if raw_entry.get("verification_note"):
            item["verification_note"] = str(raw_entry["verification_note"])[:300]
        elif converted:
            item["verification_note"] = SUMMARY_MISSING_EVIDENCE_NOTE
            item[_SYNTHETIC_MISSING_EVIDENCE_NOTE] = True
        cleaned_map[key] = [item]
    return cleaned_map, violations


SUMMARY_MISSING_EVIDENCE_NOTE = "缺少可核验的证据引用，已标记为待核验。"
BLANK_TEXT_EVIDENCE_NOTE = "该字段有证据引用但缺少文本，已标记为待核验。"
_SYNTHETIC_MISSING_EVIDENCE_NOTE = "_synthetic_missing_evidence_note"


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


def _strip_synthetic_missing_evidence_notes(card: dict[str, Any]) -> None:
    def clean(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get(_SYNTHETIC_MISSING_EVIDENCE_NOTE):
                if item.get("verification_note") == SUMMARY_MISSING_EVIDENCE_NOTE:
                    item.pop("verification_note", None)
            item.pop(_SYNTHETIC_MISSING_EVIDENCE_NOTE, None)

    for field in CARD_FIELDS:
        clean(card.get(field))
    for items in (card.get("template_fields") or {}).values():
        clean(items)


def _item_needs_review(item: dict[str, Any], evidence_ids: list[str]) -> bool:
    statement_type = item.get("statement_type", "direct")
    text = item.get("text")
    blank_text = isinstance(text, str) and not text.strip()
    if item.get(_SYNTHETIC_MISSING_EVIDENCE_NOTE):
        return True
    if item.get("verification_note") or statement_type in ("unverified", "not_reported_conflict"):
        return True
    if blank_text and evidence_ids:
        return True
    if statement_type == "not_reported":
        return False
    return not evidence_ids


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
            converted = not evidence_ids and statement_type == "direct"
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
            elif converted:
                item["verification_note"] = SUMMARY_MISSING_EVIDENCE_NOTE
                item[_SYNTHETIC_MISSING_EVIDENCE_NOTE] = True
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
    sentence = {key: value for key, value in sentence.items() if key != _SYNTHETIC_MISSING_EVIDENCE_NOTE}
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

def _card_payload(
    session: Session,
    project: Project,
    document: Document,
    alias_map: AliasMap,
    limit: int = 12,
    run_id: str | None = None,
) -> dict[str, Any]:
    evidence_rows = candidates_for_document(
        session,
        project.id,
        document.id,
        limit=limit,
        run_id=run_id,
    )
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

@dataclass(frozen=True)
class _CardGroupContext:
    gateway: ModelGateway
    contract: Any
    base_payload: dict[str, Any]
    alias_map: AliasMap
    document_id: str
    project_id: str
    run_id: str | None
    task_step_id: str | None
    fault: str | None
    deadline_at: dt.datetime | None
    cancel_event: asyncio.Event | None
    checkpoint: CheckpointStore
    fields: list[dict[str, Any]]
    allowed_ids_by_field: dict[str, list[tuple[str, str]]]
    template_digest: str
    evidence_digest: str
    model_id: str



def _card_group_violation(
    *,
    document_id: str,
    message: str,
    errors: list[str],
) -> CoScienceError:
    return CoScienceError(
        "MODEL_SCHEMA_VIOLATION",
        message=message,
        detail={"errors": errors[:8]},
        scope={"stage": "paper_card", "document_id": document_id},
    )


def _card_group_payload(ctx: _CardGroupContext, plan: GroupPlan) -> dict[str, Any]:
    template = copy.deepcopy(ctx.base_payload.get("template") or {})
    if plan.group_kind in ("template", "deps"):
        wanted = set(plan.group_keys)
        template["fields"] = [
            {
                **entry,
                "depends_on_values": copy.deepcopy(plan.depends_on_values.get(entry["key"], {})),
            }
            for entry in ctx.base_payload["template"]["fields"]
            if entry["key"] in wanted
        ]
        template["affected_fields"] = list(plan.group_keys)
    else:
        # Only the owning group may generate template fields; every other
        # group receives an empty list so it cannot volunteer extras.
        template["fields"] = []
        template["affected_fields"] = []
    return {**ctx.base_payload, "template": template, "group": plan.descriptor()}


def _card_group_hash(ctx: _CardGroupContext, plan: GroupPlan, group_payload: dict[str, Any]) -> str:
    context = ContractContext(
        stage="paper_card",
        project_id=ctx.project_id,
        document_ids=(ctx.document_id,),
        alias_map=ctx.alias_map.as_dict(),
        payload=group_payload,
        group_key=plan.group_key,
        template=group_payload.get("template"),
        group_kind=plan.group_kind,
        group_keys=plan.group_keys,
    )
    schema_hash = hashlib.sha256(canonical(ctx.contract.build_schema(context)).encode("utf-8")).hexdigest()
    prompt_hash = hashlib.sha256(ctx.contract.system_prompt(context).encode("utf-8")).hexdigest()
    return group_hash(
        "paper_card",
        contract_version=ctx.contract.version,
        group_key=plan.group_key,
        model_id=ctx.model_id,
        prompt_hash=prompt_hash,
        schema_hash=schema_hash,
        document_id=ctx.document_id,
        template_hash=ctx.template_digest,
        evidence_digest=ctx.evidence_digest,
        group_keys=list(plan.group_keys),
        depends_on_values=plan.depends_on_values,
    )


def _validate_card_group_result(
    ctx: _CardGroupContext,
    plan: GroupPlan,
    result: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """Validate one group's arguments and return cleaned template values.

    The runtime contract already checks the JSON shape. This layer enforces the
    group boundary (only its own keys), resolves aliases/evidence IDs and keeps
    wrong-source citations out of the final card. Template groups return their
    cleaned key -> items map so a dependency wave can pass concrete values.
    """
    if not isinstance(result, dict):
        raise _card_group_violation(
            document_id=ctx.document_id,
            message="分组结果必须是对象。",
            errors=[f"实际为 {type(result).__name__}"],
        )
    if result.get("document_id") != ctx.document_id:
        raise _card_group_violation(
            document_id=ctx.document_id,
            message="分组结果返回了其他论文的 document_id，已拒绝写入。",
            errors=[f"document_id 不匹配: {result.get('document_id')!r}"],
        )
    if plan.group_kind == "summary":
        expected_keys = frozenset({"document_id", "summary_sentences"})
    elif plan.group_kind == "fields":
        expected_keys = frozenset({"document_id", "fields"})
    elif plan.group_kind in ("template", "deps"):
        expected_keys = frozenset({"document_id", "template_fields"})
    unexpected = sorted(set(result) - expected_keys)
    if unexpected:
        raise _card_group_violation(
            document_id=ctx.document_id,
            message="分组结果包含本轮之外的字段。",
            errors=[f"本轮不允许字段: {key}" for key in unexpected],
        )

    if plan.group_kind == "summary":
        sentences = result.get("summary_sentences")
        if not isinstance(sentences, list) or len(sentences) != 5:
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="摘要分组必须返回恰好 5 句。",
                errors=[f"summary_sentences 实际为 {type(sentences).__name__}"],
            )
        slots: list[str] = []
        for index, sentence in enumerate(sentences, start=1):
            if not isinstance(sentence, dict):
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="摘要句子必须是对象。",
                    errors=[f"第 {index} 句不是对象"],
                )
            slot = sentence.get("slot")
            slots.append(slot if isinstance(slot, str) else "")
            if slot not in SUMMARY_SLOTS:
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="摘要 slot 不合法。",
                    errors=[f"第 {index} 句 slot 非法: {slot!r}"],
                )
            if not isinstance(sentence.get("text"), str):
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="摘要 text 必须是字符串。",
                    errors=[f"第 {index} 句 text 不是字符串"],
                )
            statement_type = sentence.get("statement_type", "direct")
            if statement_type not in SUMMARY_STATEMENT_TYPES:
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="摘要 statement_type 不合法。",
                    errors=[f"第 {index} 句 statement_type 非法: {statement_type!r}"],
                )
            evidence_ids = sentence.get("evidence_ids", [])
            if not isinstance(evidence_ids, list) or any(not isinstance(item, str) for item in evidence_ids):
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="摘要 evidence_ids 必须是字符串数组。",
                    errors=[f"第 {index} 句 evidence_ids 形状不合法"],
                )
            for alias in evidence_ids:
                if alias not in ctx.alias_map.mapping:
                    raise _card_group_violation(
                        document_id=ctx.document_id,
                        message="摘要引用了未提供的证据别名。",
                        errors=[f"第 {index} 句未知证据别名: {alias}"],
                    )
        if len(set(slots)) != 5 or set(slots) != set(SUMMARY_SLOTS):
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="摘要 slot 必须唯一覆盖五个槽位。",
                errors=[f"实际 slots: {slots}"],
            )
        return {}

    if plan.group_kind == "fields":
        fields = result.get("fields")
        if not isinstance(fields, dict) or set(fields) != set(plan.group_keys):
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="字段分组没有恰好覆盖本组字段。",
                errors=[
                    f"期望 {sorted(plan.group_keys)}，实际 {sorted(fields) if isinstance(fields, dict) else type(fields).__name__}"
                ],
            )
        for key in plan.group_keys:
            items = _normalize_card_field_items(key, fields[key], document_id=ctx.document_id)
            for item in items:
                for alias in item.get("evidence_ids") or []:
                    if alias not in ctx.alias_map.mapping:
                        raise _card_group_violation(
                            document_id=ctx.document_id,
                            message="标准字段引用了未提供的证据别名。",
                            errors=[f"字段 {key} 未知证据别名: {alias}"],
                        )
        return {}

    if plan.group_kind in ("template", "deps"):
        entries = result.get("template_fields")
        if not isinstance(entries, list):
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="模板分组必须返回 template_fields 数组。",
                errors=[f"template_fields 实际为 {type(entries).__name__}"],
            )
        keys = [entry.get("key") for entry in entries if isinstance(entry, dict)]
        if len(keys) != len(entries) or len(set(keys)) != len(keys):
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="模板分组返回了重复或非对象条目。",
                errors=["template_fields 的 key 必须每项唯一且为对象"],
            )
        cleaned, violations = clean_template_phase_entries(
            entries,
            fields=ctx.fields,
            allowed_ids_by_field=ctx.allowed_ids_by_field,
            alias_map=ctx.alias_map,
        )
        if violations:
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="模板字段提取校验失败，已拒绝写入。",
                errors=violations,
            )
        if set(cleaned) != set(plan.group_keys):
            raise _card_group_violation(
                document_id=ctx.document_id,
                message="模板分组没有恰好覆盖本组字段。",
                errors=[f"期望 {sorted(plan.group_keys)}，实际 {sorted(cleaned)}"],
            )
        return cleaned

    raise _card_group_violation(
        document_id=ctx.document_id,
        message="未知的卡片分组类型。",
        errors=[str(plan.group_kind)],
    )


def _checkpoint_record(
    *,
    kind: str,
    document_ids: tuple[str, ...],
    group_keys: tuple[str, ...],
    result: dict[str, Any],
    depends_on_values: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "group_kind": kind,
        "document_ids": list(document_ids),
        "group_keys": list(group_keys),
        "result": result,
    }
    if depends_on_values:
        record["depends_on_values"] = copy.deepcopy(depends_on_values)
    return record


def _dependency_view(items: Any, alias_map: AliasMap) -> list[dict[str, Any]]:
    """Model-facing dependency value: concrete text + aliases, never empty."""
    view: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        aliases = [alias for alias in (item.get("evidence_aliases") or []) if isinstance(alias, str)]
        if not aliases:
            for evidence_id in item.get("evidence_ids") or []:
                if not isinstance(evidence_id, str):
                    continue
                alias = alias_map.alias_for(evidence_id) or alias_map.add(evidence_id)
                aliases.append(alias)
        view.append(
            {
                "text": str(item.get("text") or ""),
                "evidence_ids": aliases,
                "statement_type": str(item.get("statement_type") or "direct"),
            }
        )
    if not view:
        view.append({"text": "", "evidence_ids": [], "statement_type": "not_reported"})
    return view


def _unwrap_checkpoint_record(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result = value.get("result")
    if not isinstance(result, dict):
        return None
    return value


def _plan_from_checkpoint_record(record: dict[str, Any], group_key: str) -> GroupPlan | None:
    kind = record.get("group_kind")
    document_ids = record.get("document_ids")
    group_keys = record.get("group_keys")
    if kind not in ("summary", "fields", "template", "deps"):
        return None
    if not isinstance(document_ids, list) or not document_ids:
        return None
    if not isinstance(group_keys, list) or not group_keys:
        return None
    depends = record.get("depends_on_values")
    return GroupPlan(
        stage="paper_card",
        group_key=group_key,
        group_kind=str(kind),
        tool_name="submit_card_summary" if kind == "summary" else "submit_card_group",
        document_ids=tuple(str(item) for item in document_ids),
        group_keys=tuple(str(item) for item in group_keys),
        depends_on_values=copy.deepcopy(depends) if isinstance(depends, dict) else {},
    )


def _checkpoint_template_values(
    ctx: _CardGroupContext,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Reuse succeeded template/deps groups when a task resumes.

    Returns both the dependency-ready values and the validated raw entries.
    The raw entries are what final assembly must publish: loading only the
    values would make the checkpointed fields disappear from the card and be
    silently replaced by empty ``not_reported`` rows.
    """
    detail = ctx.checkpoint.stage_detail("paper_card")
    groups = detail.get("groups")
    if not isinstance(groups, dict):
        return {}, []
    values: dict[str, list[dict[str, Any]]] = {}
    entries_by_key: dict[str, dict[str, Any]] = {}
    for group_key, record in groups.items():
        if not isinstance(record, dict) or record.get("state") != "succeeded":
            continue
        wrapped = _unwrap_checkpoint_record(record.get(record.get("result_key") or "result"))
        if wrapped is None or wrapped.get("group_kind") not in ("template", "deps"):
            continue
        plan = _plan_from_checkpoint_record(wrapped, str(group_key))
        if plan is None:
            continue
        group_payload = _card_group_payload(ctx, plan)
        if record.get("hash") != _card_group_hash(ctx, plan, group_payload):
            continue
        try:
            cleaned = _validate_card_group_result(ctx, plan, wrapped["result"])
        except CoScienceError:
            continue
        values.update({key: _dependency_view(value, ctx.alias_map) for key, value in cleaned.items()})
        for entry in wrapped["result"].get("template_fields") or []:
            if isinstance(entry, dict) and entry.get("key") in cleaned:
                entries_by_key[str(entry["key"])] = copy.deepcopy(entry)
    return values, list(entries_by_key.values())


def _checkpoint_card_results(
    ctx: _CardGroupContext,
) -> tuple[dict[str, Any] | None, dict[str, list[dict[str, Any]]]]:
    """Reuse succeeded summary/field groups (including bisected children)."""
    detail = ctx.checkpoint.stage_detail("paper_card")
    groups = detail.get("groups")
    summary: dict[str, Any] | None = None
    fields: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(groups, dict):
        return summary, fields
    for group_key, record in groups.items():
        if not isinstance(record, dict) or record.get("state") != "succeeded":
            continue
        wrapped = _unwrap_checkpoint_record(record.get(record.get("result_key") or "result"))
        if wrapped is None or wrapped.get("group_kind") not in ("summary", "fields"):
            continue
        plan = _plan_from_checkpoint_record(wrapped, str(group_key))
        if plan is None:
            continue
        group_payload = _card_group_payload(ctx, plan)
        if record.get("hash") != _card_group_hash(ctx, plan, group_payload):
            continue
        try:
            _validate_card_group_result(ctx, plan, wrapped["result"])
        except CoScienceError:
            continue
        if plan.group_kind == "summary":
            summary = wrapped["result"]
        else:
            for key, items in (wrapped["result"].get("fields") or {}).items():
                if isinstance(items, list):
                    fields[key] = items
    return summary, fields


async def _await_with_deadline(awaitable: Any, deadline_at: dt.datetime | None) -> Any:
    """Never let one structured call outlive the task's remaining budget."""
    if deadline_at is None:
        return await awaitable
    deadline = deadline_at if deadline_at.tzinfo is not None else deadline_at.replace(tzinfo=dt.UTC)
    remaining = (deadline - dt.datetime.now(dt.UTC)).total_seconds()
    if remaining <= 0.1:
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise CoScienceError("DEADLINE_EXCEEDED")
    try:
        return await asyncio.wait_for(awaitable, timeout=remaining)
    except TimeoutError:
        raise CoScienceError("DEADLINE_EXCEEDED") from None


def _invalidate_card_checkpoints(ctx: _CardGroupContext) -> None:
    """A final evidence failure must not leave reusable success checkpoints."""
    detail = ctx.checkpoint.stage_detail("paper_card")
    groups = detail.get("groups")
    if not isinstance(groups, dict):
        return
    for group_key, record in groups.items():
        if not isinstance(record, dict) or record.get("state") != "succeeded":
            continue
        ctx.checkpoint.record_failure(
            "paper_card",
            str(group_key),
            group_hash=str(record.get("hash") or ""),
            error_code="MODEL_SCHEMA_VIOLATION",
            contract_version=str(record.get("contract_version") or ctx.contract.version),
            model_id=str(record.get("model_id") or ctx.model_id),
            request_id=str(record.get("request_id") or ""),
        )


async def _execute_card_group(
    ctx: _CardGroupContext,
    plan: GroupPlan,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], int]:
    """Run one independent group, splitting a truncated group by field."""
    group_payload = _card_group_payload(ctx, plan)
    expected_hash = _card_group_hash(ctx, plan, group_payload)
    reused = ctx.checkpoint.reusable("paper_card", plan.group_key, expected_hash=expected_hash)
    if reused is not None:
        wrapped = _unwrap_checkpoint_record(reused)
        if wrapped is not None:
            try:
                cleaned = _validate_card_group_result(ctx, plan, wrapped["result"])
                return wrapped["result"], cleaned, 0
            except CoScienceError:
                # A corrupt/stale checkpoint is replaced by a real attempt.
                ctx.checkpoint.record_failure(
                    "paper_card",
                    plan.group_key,
                    group_hash=expected_hash,
                    error_code="MODEL_SCHEMA_VIOLATION",
                    contract_version=ctx.contract.version,
                    model_id=ctx.model_id,
                )

    attempts = 0
    while True:
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            raise CoScienceError("CANCELLED")
        if ctx.deadline_at is not None:
            deadline = ctx.deadline_at
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=dt.UTC)
            if dt.datetime.now(dt.UTC) >= deadline:
                raise CoScienceError("DEADLINE_EXCEEDED")
        attempts += 1
        try:
            result = await _await_with_deadline(
                ctx.gateway.complete_structured(
                    ctx.contract,
                    group_payload,
                    alias_map=ctx.alias_map.as_dict(),
                    project_id=ctx.project_id,
                    run_id=ctx.run_id,
                    task_step_id=ctx.task_step_id,
                    group_key=plan.group_key,
                    deadline_at=ctx.deadline_at,
                    **({"fault": ctx.fault} if ctx.fault else {}),
                    cancel_event=ctx.cancel_event,
                    length_recovery=plan.length_recovery,
                ),
                ctx.deadline_at,
            )
            if not isinstance(result, dict):
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="分组结果必须是对象。",
                    errors=[f"实际为 {type(result).__name__}"],
                )
            meta = result.pop("_meta", {})
            if not isinstance(meta, dict):
                raise _card_group_violation(
                    document_id=ctx.document_id,
                    message="分组 _meta 必须是对象。",
                    errors=[type(meta).__name__],
                )
            cleaned = _validate_card_group_result(ctx, plan, result)
            ctx.checkpoint.record_success(
                "paper_card",
                plan.group_key,
                group_hash=expected_hash,
                result=_checkpoint_record(
                    kind=plan.group_kind,
                    document_ids=plan.document_ids,
                    group_keys=plan.group_keys,
                    result=result,
                    depends_on_values=dict(plan.depends_on_values),
                ),
                contract_version=ctx.contract.version,
                model_id=str(meta.get("model_id") or ctx.model_id),
                request_id=str(meta.get("ai_request_id") or ""),
                model_call_id=str(meta.get("model_call_id") or ""),
                template_hash=ctx.template_digest,
                document_id=ctx.document_id,
                stage_meta={
                    "provider_mode": str(meta.get("provider_mode") or ""),
                    "prompt_hash": str(meta.get("prompt_hash") or ""),
                },
            )
            return result, cleaned, 1
        except CoScienceError as exc:
            if exc.code == "MODEL_OUTPUT_TRUNCATED":
                ctx.checkpoint.record_failure(
                    "paper_card",
                    plan.group_key,
                    group_hash=expected_hash,
                    error_code=exc.code,
                    contract_version=ctx.contract.version,
                    model_id=ctx.model_id,
                )
                children = bisect_card_group(plan)
                if not children:
                    raise
                merged: dict[str, Any] = {}
                merged_cleaned: dict[str, list[dict[str, Any]]] = {}
                calls = 0
                for child in children:
                    child_result, child_cleaned, child_calls = await _execute_card_group(ctx, child)
                    calls += child_calls
                    if plan.group_kind == "fields":
                        merged.setdefault("fields", {}).update(child_result.get("fields") or {})
                    elif plan.group_kind in ("template", "deps"):
                        merged.setdefault("template_fields", []).extend(child_result.get("template_fields") or [])
                    elif plan.group_kind == "summary":
                        merged = child_result
                    merged_cleaned.update(child_cleaned)
                merged["document_id"] = ctx.document_id
                return merged, merged_cleaned, calls
            if exc.code == "MODEL_SCHEMA_VIOLATION" and attempts == 1:
                # A malformed group gets exactly one retry with a new runtime
                # request id, but the same input hash.
                continue
            ctx.checkpoint.record_failure(
                "paper_card",
                plan.group_key,
                group_hash=expected_hash,
                error_code=exc.code,
                contract_version=ctx.contract.version,
                model_id=ctx.model_id,
            )
            raise


def _card_plan_groups(
    *,
    document_id: str,
    template_fields: list[dict[str, Any]],
    carry_over_keys: set[str],
    completed_values: dict[str, Any],
    model_max_output_tokens: int,
    max_tokens: int,
) -> list[GroupPlan]:
    """Planner wrapper that keeps standard fields with a template key collision.

    A template may legitimately use a key such as ``applicability`` that is
    also a standard card field. ``plan_card_groups`` excludes every carried
    key from both sets, so a carried template ``applicability`` would silently
    drop the standard field. Re-add any standard field the planner omitted.
    """
    plans = plan_card_groups(
        document_id=document_id,
        template_fields=template_fields,
        carry_over_keys=carry_over_keys,
        completed_values=completed_values,
        model_max_output_tokens=model_max_output_tokens,
        max_tokens=max_tokens,
    )
    planned_standard = {
        key for plan in plans if plan.group_kind == "fields" for key in plan.group_keys
    }
    missing = [key for key in CARD_FIELDS if key not in planned_standard]
    for index in range(0, len(missing), 3):
        chunk = tuple(missing[index : index + 3])
        plans.append(
            GroupPlan(
                stage="paper_card",
                group_key=f"fields:collision:{index // 3}",
                group_kind="fields",
                tool_name="submit_card_group",
                document_ids=(document_id,),
                group_keys=chunk,
                length_recovery=len(chunk) == 1,
            )
        )
    return plans


def _group_meta(meta: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key in ("model_call_id", "model_id", "provider_mode", "prompt_hash"):
        value = incoming.get(key)
        if value:
            meta[key] = value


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
        payload = _card_payload(session, project, document, alias_map, run_id=run_id)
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
        completed_values: dict[str, Any] = {}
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
        completed_values = {
            key: _dependency_view(previous_values[key], alias_map) for key in carry_over_keys
        }
        for items in completed_values.values():
            for item in items:
                for alias in item.get("evidence_ids") or []:
                    if alias not in catalog_by_alias:
                        catalog_entry = evidence_index.catalog_entry(alias)
                        if catalog_entry is not None:
                            catalog_by_alias[alias] = catalog_entry
        payload["evidence"] = list(catalog_by_alias.values())
        payload["template"] = {
            "id": template.id,
            "version": template.version,
            "content_hash": template_digest,
            "fields": fields_with_constraints,
            "affected_fields": affected_fields,
            "extraction_semantics_version": EXTRACTION_SEMANTICS_VERSION,
        }
        evidence_digest = hashlib.sha256(
            canonical(sorted(alias_map.mapping.items())).encode("utf-8")
        ).hexdigest()
        allowed_docs = {document_id}
        profile_hash = project_profile_hash(session, project_id)
        file_hash = document.file_sha256
        previous_model_id = previous.model_id if previous is not None else ""

    request_model = request_model_id(getattr(gateway, "settings", None), fallback=previous_model_id)
    contract = get_contract("paper_card")
    checkpoint = CheckpointStore(db, task_step_id)
    ctx = _CardGroupContext(
        gateway=gateway,
        contract=contract,
        base_payload=payload,
        alias_map=alias_map,
        document_id=document_id,
        project_id=project_id,
        run_id=run_id,
        task_step_id=task_step_id,
        fault=fault,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
        checkpoint=checkpoint,
        fields=fields,
        allowed_ids_by_field=phase_allowed_ids,
        template_digest=template_digest,
        evidence_digest=evidence_digest,
        model_id=request_model,
    )
    checkpoint_values, checkpoint_entries = _checkpoint_template_values(ctx)
    checkpoint_values = {
        key: value for key, value in checkpoint_values.items() if key not in carry_over_keys
    }
    checkpoint_entries = [
        entry for entry in checkpoint_entries if entry.get("key") not in carry_over_keys
    ]
    completed_values.update(checkpoint_values)
    summary_result, field_results = _checkpoint_card_results(ctx)
    plan_options = {
        "document_id": document_id,
        "template_fields": fields,
        "carry_over_keys": carry_over_keys,
        "completed_values": completed_values,
        "model_max_output_tokens": int(
            getattr(getattr(gateway, "settings", None), "llm_max_output_tokens", contract.max_tokens)
            or contract.max_tokens
        ),
        "max_tokens": contract.max_tokens,
    }
    plans = _card_plan_groups(**plan_options)
    queue = list(plans)
    seen_groups: set[str] = set()
    template_entries: list[Any] = list(checkpoint_entries)
    call_count = 0
    while queue:
        plan = queue.pop(0)
        if plan.group_kind == "summary":
            if summary_result is not None:
                continue
        elif plan.group_kind == "fields":
            remaining = [key for key in plan.group_keys if key not in field_results]
            if not remaining:
                continue
            if len(remaining) != len(plan.group_keys):
                plan = replace(
                    plan,
                    group_key=f"{plan.group_key}~resume",
                    group_keys=tuple(remaining),
                )
        elif plan.group_kind in ("template", "deps"):
            remaining = [key for key in plan.group_keys if key not in completed_values]
            if not remaining:
                continue
            if len(remaining) != len(plan.group_keys):
                plan = replace(
                    plan,
                    group_key=f"{plan.group_key}~resume",
                    group_keys=tuple(remaining),
                    length_recovery=len(remaining) == 1,
                    depends_on_values={
                        key: value
                        for key, value in plan.depends_on_values.items()
                        if key in remaining
                    },
                )
        if plan.group_key in seen_groups:
            continue
        seen_groups.add(plan.group_key)
        result, cleaned, calls = await _execute_card_group(ctx, plan)
        call_count += calls
        if plan.group_kind == "summary":
            summary_result = result
        elif plan.group_kind == "fields":
            field_results.update(result.get("fields") or {})
        else:
            template_entries.extend(result.get("template_fields") or [])
            completed_values.update(
                {key: _dependency_view(value, alias_map) for key, value in cleaned.items()}
            )
        # Re-plan after each group: newly completed dependency values release
        # the next wave; groups whose keys are already complete are skipped.
        queue.extend(_card_plan_groups(**{**plan_options, "completed_values": completed_values}))

    missing: list[str] = []
    if summary_result is None:
        missing.append("summary")
    missing.extend(field for field in CARD_FIELDS if field not in field_results)
    missing.extend(
        field["key"]
        for field in fields
        if field["key"] not in carry_over_keys and field["key"] not in completed_values
    )
    if missing:
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="卡片分组未全部成功，已拒绝发布。",
            detail={"errors": [f"缺少分组结果: {key}" for key in missing[:8]], "missing": missing[:8]},
            scope={"stage": "paper_card", "document_id": document_id},
        )

    raw: dict[str, Any] = {
        "schema_version": "1.0",
        "document_id": document_id,
        "paper_no": payload.get("paper_no"),
        "title": payload.get("title"),
        "research_question": payload.get("research_question"),
        "summary_sentences": summary_result.get("summary_sentences") if summary_result else [],
        **{field: field_results[field] for field in CARD_FIELDS},
        "template_fields": template_entries,
    }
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
        _invalidate_card_checkpoints(ctx)
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"errors": errors[:8]}, scope={"stage": "paper_card", "document_id": document_id})
    dependency_call_count = call_count
    stage_detail = checkpoint.stage_detail("paper_card")
    meta: dict[str, Any] = {
        "model_id": str(stage_detail.get("model_id") or ""),
        "provider_mode": str(stage_detail.get("provider_mode") or ""),
        "prompt_hash": str(stage_detail.get("prompt_hash") or ""),
        "model_call_id": "",
    }
    stage_groups = stage_detail.get("groups")
    if isinstance(stage_groups, dict):
        for record in stage_groups.values():
            if isinstance(record, dict) and record.get("state") == "succeeded" and record.get("model_call_id"):
                meta["model_call_id"] = str(record["model_call_id"])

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
            _invalidate_card_checkpoints(ctx)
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
            _invalidate_card_checkpoints(ctx)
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
            _invalidate_card_checkpoints(ctx)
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
        _strip_synthetic_missing_evidence_notes(cleaned)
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
            needs_review = _item_needs_review(item, evidence_ids)
            if statement_type == "direct" and not evidence_ids:
                statement_type = "not_reported"
            claim = Claim(
                id=new_id("clm"),
                project_id=project_id,
                document_id=document_id,
                kind="field",
                ordinal=ordinal,
                slot=field,
                text=item.get("text", ""),
                statement_type=statement_type,
                status=(
                    "needs_review"
                    if needs_review
                    else ("not_reported" if statement_type == "not_reported" else "ok")
                ),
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
                needs_review = _item_needs_review(item, evidence_ids)
                if statement_type == "direct" and not evidence_ids:
                    statement_type = "not_reported"
                claim = Claim(
                    id=new_id("clm"),
                    project_id=project_id,
                    document_id=document_id,
                    kind="template_field",
                    ordinal=ordinal,
                    slot=key,
                    text=item.get("text", ""),
                    statement_type=statement_type,
                    status=(
                        "needs_review"
                        if needs_review
                        else ("not_reported" if statement_type == "not_reported" else "ok")
                    ),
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
