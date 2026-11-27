"""Shape validation for model-authored materials and report payloads.

Evidence aliases are validated separately by ``services.evidence``. These checks
cover the container structure a cached/ready artifact must have: the expected
top-level lists, object items, and document ownership. A malformed model reply
must never be stored as a ready artifact.
"""

from __future__ import annotations

from typing import Any

from ...errors import CoScienceError
from .identity import RELEVANCE_LEVELS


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


def materials_shape_violations(raw: Any, *, allowed_document_ids: set[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return [_violation("MODEL_SCHEMA_INVALID_SHAPE", field="$")]
    violations: list[dict[str, Any]] = []
    cards = raw.get("cards")
    if not isinstance(cards, list):
        return [_violation("MODEL_SCHEMA_MISSING_FIELD", field="cards")]
    if not cards:
        return [_violation("MODEL_SCHEMA_EMPTY_FIELD", field="cards")]
    if "summary" not in raw:
        violations.append(_violation("MODEL_SCHEMA_MISSING_FIELD", field="summary"))
    elif not isinstance(raw["summary"], dict):
        violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field="summary"))
    if "challenges" in raw and not isinstance(raw["challenges"], list):
        violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field="challenges"))
    violations.extend(_evidence_ids_shape_violations(raw, "$"))
    for index, card in enumerate(cards):
        field = f"cards[{index}]"
        if not isinstance(card, dict):
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=field))
            continue
        level = card.get("relevance_level")
        if level is not None and (not isinstance(level, str) or level not in RELEVANCE_LEVELS):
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
        usable_content = card.get("usable_content")
        if usable_content is not None:
            if not isinstance(usable_content, list):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.usable_content"))
            else:
                for item_index, item in enumerate(usable_content):
                    if not isinstance(item, dict):
                        violations.append(
                            _violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.usable_content[{item_index}]")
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
    violations.extend(_evidence_ids_shape_violations(raw, "$"))
    for index, section in enumerate(sections):
        field = f"sections[{index}]"
        if not isinstance(section, dict):
            violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=field))
            continue
        paragraphs = section.get("paragraphs")
        if paragraphs is not None:
            if not isinstance(paragraphs, list):
                violations.append(_violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.paragraphs"))
            else:
                for paragraph_index, paragraph in enumerate(paragraphs):
                    if not isinstance(paragraph, dict):
                        violations.append(
                            _violation("MODEL_SCHEMA_INVALID_ITEM", field=f"{field}.paragraphs[{paragraph_index}]")
                        )
                        continue
                    if not isinstance(paragraph.get("text"), str):
                        violations.append(
                            _violation(
                                "MODEL_SCHEMA_INVALID_ITEM",
                                field=f"{field}.paragraphs[{paragraph_index}].text",
                            )
                        )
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
