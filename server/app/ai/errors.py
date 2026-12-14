"""AI runtime result/error types and the one centralized error mapping.

Appendix B of the migration design fixes every runtime code's Python
``CoScienceError``, HTTP status and retryability. Services must never repeat
this mapping with local if/else branches: they catch ``CoScienceError`` exactly
as before, and the gateway converts ``AiRuntimeError`` through
:func:`map_runtime_error`.

Error details are whitelisted. A provider or runtime message, prompt,
tool arguments, headers or key can never be copied into a user-visible problem
or the ledger.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import CoScienceError

RUNTIME_ERROR_CODES: tuple[str, ...] = (
    "AUTH_FAILED",
    "NOT_CONFIGURED",
    "RATE_LIMITED",
    "TIMEOUT",
    "ABORTED",
    "LENGTH",
    "PROVIDER_REJECTED",
    "CONTEXT_TOO_LARGE",
    "EMPTY_RESPONSE",
    "INVALID_JSON",
    "TOOL_NOT_CALLED",
    "TOOL_ARGUMENTS_INVALID",
    "TOOL_PROTOCOL_VIOLATION",
    "STRICT_SCHEMA_UNSUPPORTED",
    "DEFERRED_UNSUPPORTED",
    "OVERLOADED",
    "CONFIG_STALE",
    "CONFIG_CONFLICT",
    "INVALID_REQUEST",
    "INTERNAL",
)

TRANSPORT_ERROR_CODES: tuple[str, ...] = (
    "UNAUTHORIZED",
    "FORBIDDEN",
    "REQUEST_NOT_FOUND",
    "REQUEST_IN_FLIGHT",
    "PAYLOAD_TOO_LARGE",
    "PROTOCOL_MISMATCH",
    "NOT_READY",
)

# Python codes that AiRuntimeError may already carry (local configuration or
# transport failures); they pass through the mapper unchanged.
PYTHON_PASSTHROUGH: frozenset[str] = frozenset(
    {"SIDECAR_UNAVAILABLE", "SIDECAR_UNAUTHORIZED", "PAYLOAD_TOO_LARGE"}
)

_SAFE_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "provider_status",
        "retry_after_ms",
        "cancel_reason",
        "finish_reason",
        "reason",
        "violations",
        "has_reasoning_content",
        "outcome",
        "reconciliation",
        "tool_name",
        "tool_calls",
        "group_key",
        "protocol_version",
    }
)

_SAFE_REASONS: frozenset[str] = frozenset(
    {
        "empty_response",
        "invalid_json",
        "tool_not_called",
        "tool_arguments_invalid",
        "tool_protocol_violation",
        "runtime_error",
        "stream_encoding",
        "stream_frame_too_large",
        "stream_too_large",
        "envelope",
        "sse_data",
        "contract_schema_too_large",
        "contract_missing_document_ids",
        "request_id_mismatch",
        "ai_group_detail_too_large",
        "fake_missing_script",
        "fake_empty_script",
    }
)
_SAFE_CANCEL_REASONS: frozenset[str] = frozenset({"user", "deadline", "shutdown"})
_SAFE_OUTCOMES: frozenset[str] = frozenset({"unknown", "cancelled"})
_SAFE_RECONCILIATION: frozenset[str] = frozenset(
    {"running", "unknown", "completed_no_payload", "completed", "failed", "cancelled", "http_error", "state_lost"}
)
_KNOWN_CODES: frozenset[str] = frozenset(RUNTIME_ERROR_CODES) | frozenset(TRANSPORT_ERROR_CODES) | PYTHON_PASSTHROUGH
_SECRET_MARKERS: tuple[str, ...] = (
    "sk-",
    "canary",
    "bearer",
    "authorization",
    "api_key",
    "x-api-key",
    "secret",
)
_MAX_VIOLATIONS = 8
_MAX_DETAIL_BYTES = 4096
_MAX_COUNTER = 1_000_000
SQLITE_MAX_INT = 2**63 - 1
MAX_COST_USD = 1_000_000.0
_MAX_STATUS = 599

# Key-aware credential lookup: remove separators and lowercase, so ``apiKey``,
# ``API_KEY``, ``x-api-key`` and ``X-CoScience-Token`` all match.
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "apikey",
        "xapikey",
        "authorization",
        "xcosciencetoken",
        "xcoscienceaitoken",
        "token",
        "accesstoken",
        "refreshtoken",
        "secret",
        "clientsecret",
        "apisecret",
        "password",
        "passwd",
        "privatekey",
        "credential",
        "credentials",
    }
)
# Compound names such as ``provider_api_key`` or ``user_token`` must be
# sensitive too. Normalization removes separators, so a suffix check catches
# the common provider/user prefix; a component check catches names like
# ``authorization_header``.
_SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "apikey",
    "apikeys",
    "token",
    "tokens",
    "secret",
    "secrets",
    "password",
    "passwords",
    "passwd",
    "credential",
    "credentials",
    "privatekey",
    "privatekeys",
)
_SENSITIVE_KEY_COMPONENTS: frozenset[str] = frozenset(
    {
        "apikey",
        "apikeys",
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "authorization",
        "credential",
        "credentials",
        "privatekey",
        "privatekeys",
    }
)
_KEY_SEPARATORS = re.compile(r"[^a-z0-9]+")
# Credential assignments embedded in free text: ``apiKey=plain``,
# ``token: plain``, ``Authorization: Bearer ...``.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(api[_-]?key|x[_-]?api[_-]?key|authorization|x[_-]?coscience[a-z_-]*token|"
    r"access[_-]?token|refresh[_-]?token|token|secret|password)\s*[:=]\s*\S+"
)
# Content that must never be copied out of an error detail, even under a
# whitelisted key. Keys are compared after removing separators and lowercasing.
# Exact names are listed for clarity; the suffix/component rules below also
# cover compound forms such as provider_body, evidence_text, raw_prompt and
# provider_response.
_CONTENT_KEYS: frozenset[str] = frozenset(
    {
        "text",
        "quote",
        "quoteraw",
        "content",
        "prompt",
        "prompttext",
        "systemprompt",
        "providermessage",
        "providerbody",
        "providerresponse",
        "providerpayload",
        "rawbody",
        "rawprompt",
        "rawresponse",
        "rawproviderbody",
        "evidencetext",
        "evidencequote",
        "evidencecontent",
        "rawevidencetext",
        "body",
        "response",
        "message",
        "messages",
        "payload",
        "responsebody",
        "pagetext",
    }
)
_CONTENT_SUFFIXES: tuple[str, ...] = (
    "text",
    "quote",
    "quoteraw",
    "content",
    "prompt",
    "prompttext",
    "body",
    "response",
    "message",
    "messages",
    "payload",
)
_CONTENT_COMPONENTS: frozenset[str] = frozenset(
    {
        "text",
        "quote",
        "content",
        "prompt",
        "body",
        "response",
        "message",
        "messages",
        "payload",
    }
)
# Identifier/metric names that happen to contain a content word are safe.
_CONTENT_SAFE_SUFFIXES: tuple[str, ...] = (
    "id",
    "ids",
    "hash",
    "type",
    "length",
    "size",
    "bytes",
    "count",
    "ratio",
    "status",
    "ok",
    "verified",
    "code",
    "name",
    "version",
    "index",
    "ms",
    "at",
)
_CONTENT_SAFE_KEYS: frozenset[str] = frozenset(
    {
        "hasreasoningcontent",
        "contenthash",
        "contenttype",
    }
)
_SAFE_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_STAGE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
# Keys with a shape/enum rule. Any other allowed key is sanitized generically
# (recursive redaction plus bounds) by :func:`sanitize_error_detail`.
_FIELD_RULE_KEYS: frozenset[str] = frozenset(
    {
        "provider_status",
        "retry_after_ms",
        "cancel_reason",
        "finish_reason",
        "reason",
        "violations",
        "has_reasoning_content",
        "outcome",
        "reconciliation",
        "tool_name",
        "tool_calls",
        "group_key",
        "protocol_version",
        "stage",
        "attempts",
        "errors",
        "status",
        "recovery_attempted",
        "truncated",
        "deadline_limited",
        "verified",
        "structure_ok",
        "summaries_ok",
        "needs_review_count",
        "matrix_complete",
        "acceptance_requirement_met",
        "requires_matrix",
        "documents",
        "dimensions",
        "matrix_cells",
        "genuine_difference_groups",
        "required_genuine_differences",
        "matrix_id",
        "matrix_status",
        "required_genuine_differences_source",
        "summaries",
    }
)
# Bounding priority: lower index survives longer. Unknown keys are dropped first.
_DETAIL_KEY_PRIORITY: tuple[str, ...] = (
    "runtime_code",
    "request_attempted",
    "attempts",
    "latency_ms",
    "stage",
    "group_key",
    "reason",
    "verified",
    "structure_ok",
    "provider_status",
    "finish_reason",
    "outcome",
    "reconciliation",
    "cancel_reason",
    "deadline_limited",
    "status",
    "matrix_status",
    "matrix_complete",
    "summaries_ok",
    "needs_review_count",
    "acceptance_requirement_met",
    "requires_matrix",
    "documents",
    "dimensions",
    "matrix_cells",
    "genuine_difference_groups",
    "required_genuine_differences",
    "required_genuine_differences_source",
    "matrix_id",
    "retry_after_ms",
    "tool_name",
    "tool_calls",
    "protocol_version",
    "has_reasoning_content",
    "recovery_attempted",
    "truncated",
    "violations",
    "errors",
    "summaries",
    "usage",
)
_DETAIL_CORE_KEYS: frozenset[str] = frozenset(
    {
        "runtime_code",
        "request_attempted",
        "attempts",
        "latency_ms",
        "stage",
        "group_key",
        "reason",
        "verified",
        "structure_ok",
    }
)
_LIST_DETAIL_KEYS: tuple[str, ...] = ("violations", "errors", "summaries")


def sqlite_safe_int(value: Any, *, maximum: int = SQLITE_MAX_INT) -> int:
    """Non-negative integer that SQLite can always store; invalid/oversized -> 0."""
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if parsed < 0 or parsed > maximum:
        return 0
    return parsed


def sqlite_safe_status(value: Any) -> int | None:
    """Only a real HTTP status may reach the provider_status column."""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if 100 <= parsed <= _MAX_STATUS else None


def sqlite_safe_cost(value: Any) -> float | None:
    """Finite, non-negative, bounded cost; anything else is NULL."""
    if isinstance(value, bool):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if cost != cost or cost < 0 or cost > MAX_COST_USD:
        return None
    return cost


@dataclass(frozen=True)
class AiUsage:
    """Aggregated usage of one top-level runtime request (all attempts)."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None

    @classmethod
    def from_payload(cls, payload: Any) -> AiUsage:
        if not isinstance(payload, dict):
            return cls()

        input_tokens = sqlite_safe_int(payload.get("input"))
        output_tokens = sqlite_safe_int(payload.get("output"))
        total = sqlite_safe_int(payload.get("total_tokens"))
        if not total:
            total = min(input_tokens + output_tokens, SQLITE_MAX_INT)
        return cls(
            input=input_tokens,
            output=output_tokens,
            cache_read=sqlite_safe_int(payload.get("cache_read")),
            cache_write=sqlite_safe_int(payload.get("cache_write")),
            reasoning=sqlite_safe_int(payload.get("reasoning")),
            total_tokens=total,
            cost_usd=sqlite_safe_cost(payload.get("cost_usd")),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "reasoning": self.reasoning,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
        }


@dataclass
class AiRuntimeError(Exception):
    """A generation/transport failure raised by an ``AiRuntimeClient``.

    ``request_attempted`` is the ledger's crash-safety signal: only a dispatched
    provider request may be recorded as a possibly-billed ``unknown`` outcome.
    """

    code: str
    message: str = ""
    retryable: bool = False
    detail: dict[str, Any] = field(default_factory=dict)
    request_attempted: bool = False
    provider_status: int | None = None
    usage: AiUsage | None = None
    attempts: int = 0
    latency_ms: int = 0

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message or self.code)


_RUNTIME_TARGETS: dict[str, str] = {
    "AUTH_FAILED": "MODEL_AUTH_FAILED",
    "NOT_CONFIGURED": "MODEL_AUTH_FAILED",
    "RATE_LIMITED": "MODEL_RATE_LIMITED",
    "LENGTH": "MODEL_OUTPUT_TRUNCATED",
    "CONTEXT_TOO_LARGE": "CONTEXT_TOO_LARGE",
    "EMPTY_RESPONSE": "MODEL_SCHEMA_VIOLATION",
    "INVALID_JSON": "MODEL_SCHEMA_VIOLATION",
    "TOOL_NOT_CALLED": "MODEL_SCHEMA_VIOLATION",
    "TOOL_ARGUMENTS_INVALID": "MODEL_SCHEMA_VIOLATION",
    "TOOL_PROTOCOL_VIOLATION": "MODEL_SCHEMA_VIOLATION",
    "STRICT_SCHEMA_UNSUPPORTED": "MODEL_REQUEST_REJECTED",
    "DEFERRED_UNSUPPORTED": "MODEL_REQUEST_REJECTED",
    "OVERLOADED": "SIDECAR_UNAVAILABLE",
    "CONFIG_STALE": "SIDECAR_UNAVAILABLE",
    "CONFIG_CONFLICT": "SIDECAR_UNAVAILABLE",
    "INVALID_REQUEST": "INTERNAL_ERROR",
    "INTERNAL": "INTERNAL_ERROR",
    "UNAUTHORIZED": "SIDECAR_UNAUTHORIZED",
    "FORBIDDEN": "SIDECAR_UNAUTHORIZED",
    "REQUEST_NOT_FOUND": "SIDECAR_UNAVAILABLE",
    "REQUEST_IN_FLIGHT": "SIDECAR_UNAVAILABLE",
    "PAYLOAD_TOO_LARGE": "PAYLOAD_TOO_LARGE",
    "PROTOCOL_MISMATCH": "SIDECAR_UNAVAILABLE",
    "NOT_READY": "SIDECAR_UNAVAILABLE",
}

_SCHEMA_VIOLATION_REASONS: dict[str, str] = {
    "EMPTY_RESPONSE": "empty_response",
    "INVALID_JSON": "invalid_json",
    "TOOL_NOT_CALLED": "tool_not_called",
    "TOOL_ARGUMENTS_INVALID": "tool_arguments_invalid",
    "TOOL_PROTOCOL_VIOLATION": "tool_protocol_violation",
}

_FIXED_RETRYABILITY: dict[str, bool] = {
    "MODEL_AUTH_FAILED": False,
    "MODEL_RATE_LIMITED": True,
    "MODEL_TIMEOUT": True,
    "MODEL_SCHEMA_VIOLATION": True,
    "MODEL_OUTPUT_TRUNCATED": True,
    "MODEL_REQUEST_REJECTED": False,
    "CONTEXT_TOO_LARGE": False,
    "DEADLINE_EXCEEDED": True,
    "CANCELLED": True,
    "SIDECAR_UNAVAILABLE": True,
    "SIDECAR_UNAUTHORIZED": False,
    "PAYLOAD_TOO_LARGE": False,
    "INTERNAL_ERROR": True,
}


def _raw_detail(exc: AiRuntimeError) -> dict[str, Any]:
    return exc.detail if isinstance(exc.detail, dict) else {}


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, parsed)


def _safe_detail(exc: AiRuntimeError) -> dict[str, Any]:
    runtime_code = exc.code if exc.code in _KNOWN_CODES else "INTERNAL"
    detail: dict[str, Any] = {
        "runtime_code": runtime_code,
        "request_attempted": bool(exc.request_attempted),
        "attempts": _bounded_int(exc.attempts),
        "latency_ms": _bounded_int(exc.latency_ms),
    }
    provider_status = _safe_provider_status(exc.provider_status)
    if provider_status is not None:
        detail["provider_status"] = provider_status
    for key, value in _raw_detail(exc).items():
        if key not in _SAFE_DETAIL_KEYS or key == "provider_status":
            continue
        sanitized = _sanitize_detail_field(key, value, service_diagnostics=False)
        if sanitized is not None:
            detail[key] = sanitized
    if isinstance(exc.usage, AiUsage):
        detail["usage"] = _safe_usage(exc.usage)
    return detail


def _text_field(value: Any) -> str | None:
    """Only a real string is a diagnostic text; objects must not be stringified."""
    return _redact_text(value) if isinstance(value, str) else None


def _sanitize_detail_field(key: str, value: Any, *, service_diagnostics: bool = False) -> Any:
    """Shape/enum check plus recursive redaction for one whitelisted field.

    ``service_diagnostics`` is an explicit task/verification opt-in. The
    default keeps M17 runtime semantics: a fixed reason enum and object-only
    violations. Service failures may additionally carry a snake_case reason
    code and plain-string violation messages.
    """
    if key == "reason":
        text = _text_field(value)
        if text in _SAFE_REASONS:
            return text
        if service_diagnostics and text and _SAFE_REASON_PATTERN.fullmatch(text):
            return text
        return "runtime_error"
    if key == "cancel_reason":
        text = _text_field(value)
        return text if text in _SAFE_CANCEL_REASONS else "user"
    if key == "outcome":
        text = _text_field(value)
        return text if text in _SAFE_OUTCOMES else None
    if key == "reconciliation":
        text = _text_field(value)
        return text if text in _SAFE_RECONCILIATION else None
    if key in {"violations", "errors"}:
        return _sanitize_violations(value, allow_strings=service_diagnostics)
    if key == "provider_status":
        return _safe_provider_status(value)
    if key in {"retry_after_ms", "tool_calls", "protocol_version"}:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 600000:
            return None
        return value
    if key in {"has_reasoning_content", "recovery_attempted", "truncated", "deadline_limited"}:
        return value if isinstance(value, bool) else None
    if key in {"tool_name", "group_key"}:
        text = _text_field(value)
        return text[:120] if text else None
    if key == "finish_reason":
        return _text_field(value)
    if key == "stage":
        text = _text_field(value)
        return text if text and _SAFE_STAGE_PATTERN.fullmatch(text) else None
    if key == "attempts":
        return _bounded_detail_int(value)
    if key == "status":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return _safe_provider_status(value)
        text = _text_field(value)
        return text[:120] if text else None
    if key in {
        "verified",
        "structure_ok",
        "summaries_ok",
        "needs_review_count",
        "matrix_complete",
        "acceptance_requirement_met",
        "requires_matrix",
    }:
        return value if isinstance(value, bool) else None
    if key in {
        "documents",
        "dimensions",
        "matrix_cells",
        "genuine_difference_groups",
        "required_genuine_differences",
        "needs_review_count",
    }:
        return _bounded_detail_int(value)
    if key in {"matrix_id", "matrix_status", "required_genuine_differences_source"}:
        text = _text_field(value)
        return text[:120] if text else None
    if key == "summaries":
        return _sanitize_value(value)
    return None


def _stringify(value: Any) -> str:
    try:
        return str(value)
    except (ValueError, OverflowError):
        return "[truncated]"


def _normalized_key(key: Any) -> str:
    return _KEY_SEPARATORS.sub("", _stringify(key).lower())


def _is_sensitive_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    if normalized in _SENSITIVE_KEYS:
        return True
    if any(normalized.endswith(suffix) for suffix in _SENSITIVE_KEY_SUFFIXES):
        return True
    parts = {
        _KEY_SEPARATORS.sub("", part.lower())
        for part in re.split(r"[^A-Za-z0-9]+", _stringify(key))
        if part
    }
    return bool(parts & _SENSITIVE_KEY_COMPONENTS)


def _is_content_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    if normalized in _CONTENT_SAFE_KEYS:
        return False
    if normalized in _CONTENT_KEYS:
        return True
    if any(normalized.endswith(suffix) for suffix in _CONTENT_SAFE_SUFFIXES):
        return False
    if any(normalized.endswith(suffix) for suffix in _CONTENT_SUFFIXES):
        return True
    parts = {
        _KEY_SEPARATORS.sub("", part.lower())
        for part in re.split(r"[^A-Za-z0-9]+", _stringify(key))
        if part
    }
    return bool(parts & _CONTENT_COMPONENTS)


def _sanitize_keyed_value(key: Any, value: Any, depth: int = 0) -> Any:
    if _is_sensitive_key(key) or _is_content_key(key):
        return "[redacted]"
    return _sanitize_value(value, depth)


def _sanitize_violations(value: Any, *, allow_strings: bool = False) -> list[Any] | None:
    if not isinstance(value, list):
        return None
    cleaned: list[Any] = []
    for item in value[:_MAX_VIOLATIONS]:
        if isinstance(item, dict):
            entry: dict[str, Any] = {}
            for index, (key, raw) in enumerate(item.items()):
                if index >= 16:
                    break
                safe_key = _redact_text(key) or "field"
                if safe_key == "[redacted]":
                    # A key whose name was redacted must not leave its value
                    # behind under the placeholder.
                    entry[safe_key] = "[redacted]"
                else:
                    entry[safe_key] = _sanitize_keyed_value(key, raw)
            cleaned.append(entry)
        elif allow_strings and isinstance(item, str):
            # Service-level schema violations are frequently plain strings
            # (paper_cards/matrices), not runtime violation objects. This is an
            # explicit task/verification opt-in, never the runtime default.
            cleaned.append(_redact_text(item))
    return cleaned


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[truncated]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return max(-(2**31), min(2**31 - 1, value))
    if isinstance(value, float):
        return value if value == value and value not in {float("inf"), float("-inf")} else None
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value[:8]]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 16:
                break
            safe_key = _redact_text(key) or "key"
            if safe_key == "[redacted]":
                cleaned[safe_key] = "[redacted]"
            else:
                cleaned[safe_key] = _sanitize_keyed_value(key, item, depth + 1)
        return cleaned
    return "[truncated]"


def _redact_text(value: Any) -> str:
    text = _stringify(value)
    lowered = text.lower()
    if _CREDENTIAL_ASSIGNMENT.search(text):
        return "[redacted]"
    if any(marker in lowered for marker in _SECRET_MARKERS):
        return "[redacted]"
    return text[:300]


def _bounded_int(value: Any, *, maximum: int = _MAX_COUNTER) -> int:
    parsed = _non_negative_int(value)
    return min(parsed, maximum)


def _bounded_detail_int(value: Any, *, maximum: int = _MAX_COUNTER) -> int | None:
    """A whitelisted counter from raw detail: invalid values are dropped."""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if 0 <= parsed <= maximum else None


def _safe_provider_status(value: Any) -> int | None:
    return sqlite_safe_status(value)


def _safe_cost(value: Any) -> float | None:
    return sqlite_safe_cost(value)


def _safe_usage(usage: Any) -> dict[str, Any]:
    return {
        "input": _bounded_int(usage.input),
        "output": _bounded_int(usage.output),
        "cache_read": _bounded_int(usage.cache_read),
        "cache_write": _bounded_int(usage.cache_write),
        "reasoning": _bounded_int(usage.reasoning),
        "total_tokens": _bounded_int(usage.total_tokens),
        "cost_usd": _safe_cost(usage.cost_usd),
    }


def _serialize_detail(detail: dict[str, Any]) -> bytes:
    return json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _bounded_detail(detail: dict[str, Any], *, max_bytes: int = _MAX_DETAIL_BYTES) -> dict[str, Any]:
    if len(_serialize_detail(detail)) <= max_bytes:
        return detail
    bounded = dict(detail)
    bounded["truncated"] = True
    for limit in (4, 2, 1, 0):
        for key in _LIST_DETAIL_KEYS:
            value = bounded.get(key)
            if isinstance(value, list) and len(value) > limit:
                bounded[key] = value[:limit]
        if len(_serialize_detail(bounded)) <= max_bytes:
            return bounded
    priority = {key: index for index, key in enumerate(_DETAIL_KEY_PRIORITY)}
    droppable = sorted(
        (key for key in bounded if key not in _DETAIL_CORE_KEYS and key != "truncated"),
        key=lambda key: priority.get(key, len(_DETAIL_KEY_PRIORITY)),
        reverse=True,
    )
    for key in droppable:
        bounded.pop(key, None)
        if len(_serialize_detail(bounded)) <= max_bytes:
            return bounded
    # Last-resort minimal shape; every value is small and bounded.
    return {
        "runtime_code": str(bounded.get("runtime_code") or "INTERNAL")[:20],
        "request_attempted": bool(bounded.get("request_attempted")),
        "truncated": True,
    }


def _sanitize_allowed_field(key: str, value: Any, *, service_diagnostics: bool) -> Any:
    if key in _FIELD_RULE_KEYS:
        return _sanitize_detail_field(key, value, service_diagnostics=service_diagnostics)
    return _sanitize_value(value)


def sanitize_error_detail(
    detail: Mapping[str, Any] | None,
    *,
    allowed_keys: Iterable[str] | None = None,
    fallbacks: Mapping[str, Any] | None = None,
    max_bytes: int = _MAX_DETAIL_BYTES,
    service_diagnostics: bool = False,
) -> dict[str, Any]:
    """Whitelist, recursively redact and bound one error-detail payload.

    The runtime mapper and the task runner share this sanitizer's rules, so
    credentials, prompts, provider bodies and evidence text have exactly one
    boundary.
    ``allowed_keys`` defaults to the runtime whitelist; an allowed key without a
    shape rule is sanitized generically. ``fallbacks`` fills a key that was
    absent or invalid in the raw detail (for example the task step's stage).
    ``service_diagnostics=True`` is the explicit task/verification opt-in for
    snake_case reason codes and plain-string violation messages; the default
    preserves the M17 runtime enum and object-only violations.
    """
    raw = detail if isinstance(detail, Mapping) else {}
    allowed = frozenset(allowed_keys) if allowed_keys is not None else _SAFE_DETAIL_KEYS
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key not in allowed:
            continue
        if _is_sensitive_key(key) or _is_content_key(key):
            cleaned[key] = "[redacted]"
            continue
        sanitized = _sanitize_allowed_field(key, value, service_diagnostics=service_diagnostics)
        if sanitized is not None:
            cleaned[key] = sanitized
    if fallbacks:
        for key, value in fallbacks.items():
            if not isinstance(key, str) or key in cleaned or key not in allowed:
                continue
            if _is_sensitive_key(key) or _is_content_key(key):
                cleaned[key] = "[redacted]"
                continue
            sanitized = _sanitize_allowed_field(key, value, service_diagnostics=service_diagnostics)
            if sanitized is not None:
                cleaned[key] = sanitized
    return _bounded_detail(cleaned, max_bytes=max_bytes)


def map_runtime_error(exc: AiRuntimeError, *, deadline_limited: bool = False) -> CoScienceError:
    """Convert one runtime failure into the catalog error services already use."""
    code = exc.code
    detail = _safe_detail(exc)
    target: str
    if code in PYTHON_PASSTHROUGH:
        target = code
    elif code == "TIMEOUT":
        target = "DEADLINE_EXCEEDED" if deadline_limited else "MODEL_TIMEOUT"
        detail["deadline_limited"] = deadline_limited
    elif code == "ABORTED":
        reason = _sanitize_detail_field(
            "cancel_reason",
            _raw_detail(exc).get("cancel_reason"),
            service_diagnostics=False,
        )
        if reason == "deadline":
            target = "DEADLINE_EXCEEDED"
        elif reason == "shutdown":
            target = "SIDECAR_UNAVAILABLE"
        else:
            target = "CANCELLED"
        detail["cancel_reason"] = reason or "user"
    elif code == "PROVIDER_REJECTED":
        status = _safe_provider_status(exc.provider_status) or 0
        target = "MODEL_TIMEOUT" if status >= 500 else "MODEL_REQUEST_REJECTED"
    else:
        target = _RUNTIME_TARGETS.get(code, "INTERNAL_ERROR")

    if target == "MODEL_SCHEMA_VIOLATION":
        # Always override a runtime-supplied reason: an unknown value must not
        # survive into the user-visible problem.
        detail["reason"] = _SCHEMA_VIOLATION_REASONS.get(code, "runtime_error")
    retryable = _FIXED_RETRYABILITY.get(target)
    if code in {"INVALID_REQUEST", "PROTOCOL_MISMATCH"}:
        # A request Python built illegally or a protocol mismatch is not
        # transient: retrying cannot help.
        retryable = False
    return CoScienceError(target, detail=_bounded_detail(detail), retryable=retryable)


def is_unknown_outcome(exc: AiRuntimeError) -> bool:
    """True when the runtime may have billed a request but lost the outcome."""
    if not exc.request_attempted:
        return False
    raw = _raw_detail(exc)
    reconciliation = str(raw.get("reconciliation") or "")
    if exc.code == "SIDECAR_UNAVAILABLE":
        return True
    return raw.get("outcome") == "unknown" or reconciliation in {
        "running",
        "unknown",
        "completed_no_payload",
    }


def ledger_state_for(code: str, *, request_attempted: bool, outcome_unknown: bool = False) -> str:
    """Ledger state for a finished failure (design §9.4.2 lifecycle)."""
    if code == "CANCELLED":
        return "cancelled"
    if code == "DEADLINE_EXCEEDED":
        return "unknown" if request_attempted else "failed"
    if outcome_unknown and request_attempted:
        return "unknown"
    return "failed"


def http_status_error(status: int, body: Any = None) -> AiRuntimeError:
    """Classify a runtime HTTP status (appendix B transport rows)."""
    payload = body if isinstance(body, dict) else {}
    raw_code = ""
    error = payload.get("error")
    if isinstance(error, dict):
        raw_code = str(error.get("code") or "")
    code = str(payload.get("code") or raw_code or "")
    mapping = {
        400: "INVALID_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "REQUEST_NOT_FOUND",
        413: "PAYLOAD_TOO_LARGE",
        426: "PROTOCOL_MISMATCH",
        429: "OVERLOADED",
        503: "NOT_READY",
    }
    if status == 409:
        code = code if code in {"CONFIG_STALE", "CONFIG_CONFLICT", "REQUEST_IN_FLIGHT"} else "CONFIG_CONFLICT"
    else:
        code = mapping.get(status, code or "INTERNAL")
    # Generation-layer failures arrive as HTTP 200 (design §5.6). The listed
    # 4xx/429/503 responses mean the runtime rejected the request before any
    # provider call; an unclassified 5xx may have happened after dispatch, so it
    # keeps the possibly-billed unknown marker.
    pre_dispatch = status in {400, 401, 403, 404, 409, 413, 426, 429, 503}
    detail: dict[str, Any] = {"provider_status": status}
    if not pre_dispatch:
        detail["outcome"] = "unknown"
    return AiRuntimeError(
        code,
        detail=detail,
        provider_status=status,
        request_attempted=not pre_dispatch,
    )


def transport_error(*, request_attempted: bool, outcome_unknown: bool = False, reconciliation: str = "") -> AiRuntimeError:
    detail: dict[str, Any] = {"request_attempted": request_attempted}
    if outcome_unknown:
        detail["outcome"] = "unknown"
    if reconciliation:
        detail["reconciliation"] = reconciliation
    return AiRuntimeError(
        "SIDECAR_UNAVAILABLE",
        message="本地 AI runtime 连接中断。",
        retryable=True,
        detail=detail,
        request_attempted=request_attempted,
    )
