"""Strict JSON Schema builders for generation contracts.

Every schema produced here follows the migration design §7.2:

* the root and every nested object is ``additionalProperties: false``;
* every property is listed in ``required`` (optional semantics use empty
  strings/arrays or ``null``), so OpenAI strict mode can enforce the shape;
* no ``$ref``/``definitions``/``oneOf``/``anyOf``/``allOf``/``not``/
  ``patternProperties``/``format``/``pattern``/``const``;
* dynamic enums (aliases, document ids, template keys) are sorted so the
  contract hash is stable;
* strings/arrays carry explicit upper bounds and numbers explicit ranges.

``canonical`` is the one canonical JSON serialisation used for hashes; it must
never be replaced by a different key order or whitespace policy.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

MAX_SCHEMA_BYTES = 64 * 1024


def canonical(value: Any) -> str:
    """Canonical JSON: UTF-8, sorted keys, compact separators, no ASCII escapes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_bytes(value: Any) -> bytes:
    return canonical(value).encode("utf-8")


def obj(
    properties: Mapping[str, dict[str, Any]],
    *,
    description: str = "",
    required: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Object schema with ``additionalProperties: false``.

    By default every property is required (design §7.2 rule 2). ``required``
    exists only for the rare schema that must express an absent group, such as
    a report split group that yields ``key_quotes`` in its second call.
    """
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties if required is None else required),
        "properties": dict(properties),
    }
    if description:
        schema["description"] = description
    return schema


def arr(
    items: dict[str, Any],
    *,
    min_items: int = 0,
    max_items: int | None = None,
) -> dict[str, Any]:
    if min_items < 0:
        raise ValueError("min_items must be >= 0")
    if max_items is not None and max_items < min_items:
        raise ValueError("max_items must be >= min_items")
    schema: dict[str, Any] = {"type": "array", "minItems": min_items, "items": items}
    if max_items is not None:
        schema["maxItems"] = max_items
    return schema


def enum(values: Iterable[str]) -> dict[str, Any]:
    """String enum with sorted, de-duplicated values (stable schema hashing)."""
    ordered = sorted({str(value) for value in values})
    return {"type": "string", "enum": ordered}


def evidence_ids(aliases: Iterable[str], *, max_items: int = 6, min_items: int = 0) -> dict[str, Any]:
    """Evidence alias array.

    An empty alias set produces ``maxItems: 0`` with a plain string item — an
    empty ``enum`` is not a legal JSON Schema (design appendix A.0). The
    minimum is reduced only in that empty case so the schema stays valid; a
    non-empty alias set always honours the requested minimum.
    """
    ordered = sorted({str(alias) for alias in aliases})
    if not ordered:
        return arr({"type": "string"}, min_items=0, max_items=0)
    upper = min(max_items, len(ordered))
    lower = min(min_items, upper)
    return arr({"type": "string", "enum": ordered}, min_items=lower, max_items=upper)


def string(*, min_length: int = 0, max_length: int = 800) -> dict[str, Any]:
    if min_length < 0 or max_length < min_length:
        raise ValueError("invalid string bounds")
    return {"type": "string", "minLength": min_length, "maxLength": max_length}


def integer(*, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "integer"}
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    return schema


def number(*, minimum: float | None = None, maximum: float | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "number"}
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    return schema


def boolean() -> dict[str, Any]:
    return {"type": "boolean"}


def nullable_string(*, max_length: int = 800) -> dict[str, Any]:
    return {"type": ["string", "null"], "maxLength": max_length}


def schema_size(schema: dict[str, Any]) -> int:
    return len(canonical_bytes(schema))


def ensure_schema_size(schema: dict[str, Any], *, limit: int = MAX_SCHEMA_BYTES) -> dict[str, Any]:
    """Reject a schema that must be split into smaller groups (design §7.2 rule 7)."""
    size = schema_size(schema)
    if size > limit:
        raise ValueError(f"schema is {size} bytes; limit is {limit}")
    return schema


def walk_objects(schema: Any):
    """Yield every ``type: object`` subschema; used by strictness tests."""
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from walk_objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from walk_objects(value)
