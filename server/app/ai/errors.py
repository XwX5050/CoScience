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

        def _int(key: str) -> int:
            value = payload.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return 0
            return value

        cost = payload.get("cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
            cost = None
        total = _int("total_tokens")
        if not total:
            total = _int("input") + _int("output")
        return cls(
            input=_int("input"),
            output=_int("output"),
            cache_read=_int("cache_read"),
            cache_write=_int("cache_write"),
            reasoning=_int("reasoning"),
            total_tokens=total,
            cost_usd=float(cost) if cost is not None else None,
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


def _safe_detail(exc: AiRuntimeError) -> dict[str, Any]:
    detail = {
        "runtime_code": exc.code,
        "request_attempted": exc.request_attempted,
        "attempts": exc.attempts,
        "latency_ms": exc.latency_ms,
    }
    if exc.provider_status is not None:
        detail["provider_status"] = exc.provider_status
    for key, value in exc.detail.items():
        if key in _SAFE_DETAIL_KEYS:
            detail[key] = value
    if exc.usage is not None:
        detail["usage"] = exc.usage.as_dict()
    return detail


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
        reason = str(exc.detail.get("cancel_reason") or "")
        if reason == "deadline":
            target = "DEADLINE_EXCEEDED"
        elif reason == "shutdown":
            target = "SIDECAR_UNAVAILABLE"
        else:
            target = "CANCELLED"
        detail["cancel_reason"] = reason or "user"
    elif code == "PROVIDER_REJECTED":
        status = exc.provider_status or 0
        target = "MODEL_TIMEOUT" if status >= 500 else "MODEL_REQUEST_REJECTED"
    else:
        target = _RUNTIME_TARGETS.get(code, "INTERNAL_ERROR")
        if target == "INTERNAL_ERROR" and code not in {"INVALID_REQUEST", "INTERNAL"}:
            detail["runtime_code"] = code

    if target == "MODEL_SCHEMA_VIOLATION":
        detail.setdefault("reason", _SCHEMA_VIOLATION_REASONS.get(code, "runtime_error"))
    retryable = _FIXED_RETRYABILITY.get(target)
    if code in {"INVALID_REQUEST", "PROTOCOL_MISMATCH"}:
        # A request Python built illegally or a protocol mismatch is not
        # transient: retrying cannot help.
        retryable = False
    return CoScienceError(target, detail=detail, retryable=retryable)


def is_unknown_outcome(exc: AiRuntimeError) -> bool:
    """True when the runtime may have billed a request but lost the outcome."""
    if not exc.request_attempted:
        return False
    reconciliation = str(exc.detail.get("reconciliation") or "")
    if exc.code == "SIDECAR_UNAVAILABLE":
        return True
    return exc.detail.get("outcome") == "unknown" or reconciliation in {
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
