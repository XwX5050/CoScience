"""Shape validation for model-authored materials and report payloads.

Evidence aliases are validated separately by ``services.evidence``. These checks
cover the container structure a cached/ready artifact must have: the expected
top-level lists, object items, document ownership and the fixed report section
contract. A malformed model reply must never be stored as a ready artifact.
"""

from __future__ import annotations

from typing import Any

from ...ai.contracts import REPORT_ORIGINS, REPORT_SECTION_KEYS
from ...errors import CoScienceError
from .identity import RELEVANCE_LEVELS

_MATERIAL_CARD_TEXT_FIELDS = ("paper_no", "relevance", "purpose", "boundary", "deep_read")
_STORED_RELEVANCE_LEVELS = (*RELEVANCE_LEVELS, "")


def _violation(code: str, **detail: Any) -> dict[str, Any]:
    return {"code": code, **detail}


def _evidence_ids_shape_violations(value: Any, path: str) -> list[dict[str, Any]]:
    """Every evidence_ids field must be a list so alias cleaning can iterate it."""
    violations: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if key == "evidence_ids":
                if not isinstance(item, list):
                    violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=child))
                continue
            violations.extend(_evidence_ids_shape_violations(item, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            violations.extend(_evidence_ids_shape_violations(item, f"{path}[{index}]"))
    return violations


def _raise(message: str, violations: list[dict[str, Any]], *, scope: dict[str, Any]) -> None:
    raise CoScienceError(
        "MODEL_SCHEMA_VIOLATION",
        message=message,
        detail={"violations": violations[:8]},
        scope=scope,
    )


def _text_field_violations(value: dict[str, Any], field: str, path: str, *, required: bool) -> list[dict[str, Any]]:
    if field not in value:
        return [_violation("MODEL_SCHEMA_MISSING_FIELD", field=f"{path}.{field}")] if required else []
    item = value[field]
    if not isinstance(item, str):
        return [_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{path}.{field}")]
    return []


def materials_shape_violations(raw: Any, *, allowed_document_ids: set[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return [_violation("MODEL_SCHEMA_INVALID_SHAPE", field="$")]
    violations: list[dict[str, Any]] = []
    cards = raw.get("cards")
    if not isinstance(cards, list):
        return [_violation("MODEL_SCHEMA_MISSING_FIELD", field="cards")]
    if not cards:
        return [_violation("MODEL_SCHEMA_EMPTY_FIELD", field="cards")]
    summary = raw.get("summary")
    if "summary" not in raw:
        violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field="summary"))
    elif not isinstance(summary, dict):
        violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field="summary"))
    else:
        violations.extend(_text_field_violations(summary, "text", "summary", required=True))
    challenges = raw.get("challenges")
    if "challenges" not in raw:
        violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field="challenges"))
    elif not isinstance(challenges, list):
        violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field="challenges"))
    else:
        for index, challenge in enumerate(challenges):
            path = f"challenges[{index}]"
            if not isinstance(challenge, dict):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=path))
                continue
            violations.extend(_text_field_violations(challenge, "text", path, required=True))
    violations.extend(_evidence_ids_shape_violations(raw, "$"))
    seen_documents: list[str] = []
    for index, card in enumerate(cards):
        field = f"cards[{index}]"
        if not isinstance(card, dict):
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=field))
            continue
        for name in _MATERIAL_CARD_TEXT_FIELDS:
            violations.extend(_text_field_violations(card, name, field, required=True))
        level = card.get("relevance_level")
        if not isinstance(level, str) or level not in _STORED_RELEVANCE_LEVELS:
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.relevance_level"))
        document_id = card.get("document_id")
        if not isinstance(document_id, str) or document_id not in allowed_document_ids:
            violations.append(
                _violation(
                    "MODEL_SCHEMA_INVALID_DOCUMENT_ID",
                    field=f"{field}.document_id",
                    document_id=document_id,
                )
            )
        else:
            seen_documents.append(document_id)
        usable_content = card.get("usable_content")
        if not isinstance(usable_content, list):
            violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field=f"{field}.usable_content"))
            continue
        for item_index, item in enumerate(usable_content):
            item_path = f"{field}.usable_content[{item_index}]"
            if not isinstance(item, dict):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=item_path))
                continue
            violations.extend(_text_field_violations(item, "text", item_path, required=True))
            if "evidence_ids" not in item:
                violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field=f"{item_path}.evidence_ids"))
    if len(set(seen_documents)) != len(seen_documents):
        violations.append(_violation("MODEL_SCHEMA_DUPLICATE_DOCUMENT", field="cards"))
    missing = sorted(allowed_document_ids - set(seen_documents))
    if missing:
        violations.append(
            _violation(
                "MODEL_SCHEMA_DOCUMENT_COVERAGE",
                field="cards",
                missing_documents=missing[:8],
            )
        )
    return violations


def validate_materials_payload(raw: Any, *, allowed_document_ids: set[str]) -> dict[str, Any]:
    violations = materials_shape_violations(raw, allowed_document_ids=allowed_document_ids)
    if violations:
        _raise("研究材料结构校验失败。", violations, scope={"stage": "materials"})
    return raw


def report_shape_violations(raw: Any, *, document_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return [_violation("MODEL_SCHEMA_INVALID_SHAPE", field="$")]
    violations: list[dict[str, Any]] = []
    reported_document_id = raw.get("document_id")
    if reported_document_id != document_id:
        violations.append(
            _violation(
                "MODEL_SCHEMA_INVALID_DOCUMENT_ID",
                field="document_id",
                document_id=reported_document_id,
                expected=document_id,
            )
        )
    sections = raw.get("sections")
    if not isinstance(sections, list):
        violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field="sections"))
        return violations
    if not sections:
        violations.append(_violation("MODEL_SCHEMA_EMPTY_FIELD", field="sections"))
        return violations
    if len(sections) != len(REPORT_SECTION_KEYS):
        violations.append(
            _violation(
                "MODEL_SCHEMA_SECTION_COVERAGE",
                field="sections",
                expected=len(REPORT_SECTION_KEYS),
                actual=len(sections),
            )
        )
    violations.extend(_evidence_ids_shape_violations(raw, "$"))
    seen_keys: list[str] = []
    for index, section in enumerate(sections):
        field = f"sections[{index}]"
        if not isinstance(section, dict):
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=field))
            continue
        key = section.get("key")
        if not isinstance(key, str) or key not in REPORT_SECTION_KEYS:
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.key"))
        else:
            seen_keys.append(key)
        violations.extend(_text_field_violations(section, "title", field, required=True))
        origin = section.get("origin")
        if not isinstance(origin, str) or origin not in REPORT_ORIGINS:
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.origin"))
        paragraphs = section.get("paragraphs")
        if not isinstance(paragraphs, list) or not paragraphs:
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.paragraphs"))
            continue
        for paragraph_index, paragraph in enumerate(paragraphs):
            paragraph_path = f"{field}.paragraphs[{paragraph_index}]"
            if not isinstance(paragraph, dict):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=paragraph_path))
                continue
            violations.extend(_text_field_violations(paragraph, "text", paragraph_path, required=True))
            if "evidence_ids" not in paragraph:
                violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field=f"{paragraph_path}.evidence_ids"))
    if len(seen_keys) != len(set(seen_keys)):
        violations.append(_violation("MODEL_SCHEMA_DUPLICATE_SECTION", field="sections"))
    missing = [key for key in REPORT_SECTION_KEYS if key not in seen_keys]
    if missing:
        violations.append(_violation("MODEL_SCHEMA_SECTION_COVERAGE", field="sections", missing_keys=missing))
    key_quotes = raw.get("key_quotes")
    if "key_quotes" not in raw:
        violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field="key_quotes"))
    elif not isinstance(key_quotes, list):
        violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field="key_quotes"))
    else:
        for index, quote in enumerate(key_quotes):
            path = f"key_quotes[{index}]"
            if not isinstance(quote, dict):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=path))
            elif "evidence_ids" not in quote:
                violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field=f"{path}.evidence_ids"))
    return violations


def validate_report_payload(raw: Any, *, document_id: str) -> dict[str, Any]:
    violations = report_shape_violations(raw, document_id=document_id)
    if violations:
        _raise(
            "精读报告结构校验失败。",
            violations,
            scope={"stage": "report", "document_id": document_id},
        )
    return raw
