"""Appendix B error mapping and ledger outcome classification."""

from __future__ import annotations

import json

import pytest

from app.ai.errors import (
    RUNTIME_ERROR_CODES,
    TRANSPORT_ERROR_CODES,
    AiRuntimeError,
    AiUsage,
    http_status_error,
    is_unknown_outcome,
    ledger_state_for,
    map_runtime_error,
    sanitize_error_detail,
    transport_error,
)
from app.errors import ERROR_CATALOG


def runtime(code: str, **kwargs: object) -> AiRuntimeError:
    return AiRuntimeError(code, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("runtime_code", "python_code", "status", "retryable"),
    [
        ("AUTH_FAILED", "MODEL_AUTH_FAILED", 502, False),
        ("NOT_CONFIGURED", "MODEL_AUTH_FAILED", 502, False),
        ("RATE_LIMITED", "MODEL_RATE_LIMITED", 503, True),
        ("TIMEOUT", "MODEL_TIMEOUT", 504, True),
        ("ABORTED", "CANCELLED", 409, True),
        ("LENGTH", "MODEL_OUTPUT_TRUNCATED", 422, True),
        ("CONTEXT_TOO_LARGE", "CONTEXT_TOO_LARGE", 422, False),
        ("EMPTY_RESPONSE", "MODEL_SCHEMA_VIOLATION", 422, True),
        ("INVALID_JSON", "MODEL_SCHEMA_VIOLATION", 422, True),
        ("TOOL_NOT_CALLED", "MODEL_SCHEMA_VIOLATION", 422, True),
        ("TOOL_ARGUMENTS_INVALID", "MODEL_SCHEMA_VIOLATION", 422, True),
        ("TOOL_PROTOCOL_VIOLATION", "MODEL_SCHEMA_VIOLATION", 422, True),
        ("STRICT_SCHEMA_UNSUPPORTED", "MODEL_REQUEST_REJECTED", 422, False),
        ("DEFERRED_UNSUPPORTED", "MODEL_REQUEST_REJECTED", 422, False),
        ("OVERLOADED", "SIDECAR_UNAVAILABLE", 503, True),
        ("CONFIG_STALE", "SIDECAR_UNAVAILABLE", 503, True),
        ("CONFIG_CONFLICT", "SIDECAR_UNAVAILABLE", 503, True),
        ("INVALID_REQUEST", "INTERNAL_ERROR", 500, False),
        ("INTERNAL", "INTERNAL_ERROR", 500, True),
        ("UNAUTHORIZED", "SIDECAR_UNAUTHORIZED", 401, False),
        ("FORBIDDEN", "SIDECAR_UNAUTHORIZED", 401, False),
        ("REQUEST_NOT_FOUND", "SIDECAR_UNAVAILABLE", 503, True),
        ("REQUEST_IN_FLIGHT", "SIDECAR_UNAVAILABLE", 503, True),
        ("PROTOCOL_MISMATCH", "SIDECAR_UNAVAILABLE", 503, False),
        ("NOT_READY", "SIDECAR_UNAVAILABLE", 503, True),
        ("PAYLOAD_TOO_LARGE", "PAYLOAD_TOO_LARGE", 413, False),
    ],
)
def test_runtime_codes_map_to_the_catalog(runtime_code: str, python_code: str, status: int, retryable: bool) -> None:
    mapped = map_runtime_error(runtime(runtime_code))
    assert mapped.code == python_code
    assert mapped.http_status == status
    assert mapped.retryable is retryable
    assert mapped.detail["runtime_code"] == runtime_code
    assert mapped.detail["request_attempted"] is False


def test_timeout_maps_to_deadline_when_the_task_budget_limited_it() -> None:
    mapped = map_runtime_error(runtime("TIMEOUT", request_attempted=True), deadline_limited=True)
    assert mapped.code == "DEADLINE_EXCEEDED"
    assert mapped.detail["deadline_limited"] is True
    assert mapped.http_status == 504
    plain = map_runtime_error(runtime("TIMEOUT", request_attempted=True))
    assert plain.code == "MODEL_TIMEOUT"


@pytest.mark.parametrize(
    ("reason", "python_code"),
    [("user", "CANCELLED"), ("deadline", "DEADLINE_EXCEEDED"), ("shutdown", "SIDECAR_UNAVAILABLE"), ("", "CANCELLED")],
)
def test_aborted_uses_cancel_reason(reason: str, python_code: str) -> None:
    mapped = map_runtime_error(runtime("ABORTED", detail={"cancel_reason": reason}, request_attempted=True))
    assert mapped.code == python_code
    assert mapped.detail["cancel_reason"] == (reason or "user")


def test_provider_rejected_status_selects_rejection_or_timeout() -> None:
    rejected = map_runtime_error(runtime("PROVIDER_REJECTED", provider_status=400, request_attempted=True))
    assert rejected.code == "MODEL_REQUEST_REJECTED"
    assert rejected.http_status == 422
    upstream = map_runtime_error(runtime("PROVIDER_REJECTED", provider_status=503, request_attempted=True))
    assert upstream.code == "MODEL_TIMEOUT"
    assert upstream.http_status == 504


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("EMPTY_RESPONSE", "empty_response"),
        ("INVALID_JSON", "invalid_json"),
        ("TOOL_NOT_CALLED", "tool_not_called"),
        ("TOOL_ARGUMENTS_INVALID", "tool_arguments_invalid"),
        ("TOOL_PROTOCOL_VIOLATION", "tool_protocol_violation"),
    ],
)
def test_schema_violation_reasons(code: str, reason: str) -> None:
    mapped = map_runtime_error(runtime(code))
    assert mapped.code == "MODEL_SCHEMA_VIOLATION"
    assert mapped.detail["reason"] == reason


def test_error_details_are_whitelisted_and_never_include_prompts() -> None:
    exc = runtime(
        "RATE_LIMITED",
        message="Bearer sk-coscience-canary",
        request_attempted=True,
        provider_status=429,
        attempts=2,
        latency_ms=1800,
        usage=AiUsage(input=12, output=3, total_tokens=15, cost_usd=0.001),
        detail={
            "retry_after_ms": 5000,
            "prompt": "SECRET-PROMPT",
            "system_prompt": "SECRET-PROMPT",
            "api_key": "sk-coscience-canary",
            "raw_body": "provider raw text",
            "cancel_reason": "user",
        },
    )
    mapped = map_runtime_error(exc)
    text = repr(mapped.to_problem())
    assert "SECRET-PROMPT" not in text
    assert "sk-coscience-canary" not in text
    assert "provider raw text" not in text
    assert mapped.detail["retry_after_ms"] == 5000
    assert mapped.detail["cancel_reason"] == "user"
    assert mapped.detail["provider_status"] == 429
    assert mapped.detail["attempts"] == 2
    assert mapped.detail["usage"]["total_tokens"] == 15


def test_every_runtime_code_is_mapped_regardless_of_catalog_gaps() -> None:
    assert len(RUNTIME_ERROR_CODES) == 20
    for code in RUNTIME_ERROR_CODES:
        mapped = map_runtime_error(runtime(code))
        assert mapped.code in ERROR_CATALOG
    for code in TRANSPORT_ERROR_CODES:
        assert code in {"UNAUTHORIZED", "FORBIDDEN", "REQUEST_NOT_FOUND", "REQUEST_IN_FLIGHT", "PAYLOAD_TOO_LARGE", "PROTOCOL_MISMATCH", "NOT_READY"}


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "INVALID_REQUEST"),
        (401, "UNAUTHORIZED"),
        (403, "FORBIDDEN"),
        (404, "REQUEST_NOT_FOUND"),
        (413, "PAYLOAD_TOO_LARGE"),
        (426, "PROTOCOL_MISMATCH"),
        (429, "OVERLOADED"),
        (503, "NOT_READY"),
    ],
)
def test_http_status_classification(status: int, code: str) -> None:
    exc = http_status_error(status, {"error": {"code": "IGNORED"}})
    assert exc.code == code
    assert exc.provider_status == status
    assert exc.request_attempted is False
    assert "outcome" not in exc.detail


def test_unclassified_server_error_is_possibly_billed() -> None:
    exc = http_status_error(500, None)
    assert exc.code == "INTERNAL"
    assert exc.request_attempted is True
    assert exc.detail["outcome"] == "unknown"
    assert is_unknown_outcome(exc) is True


def test_http_conflict_uses_a_known_conflict_code() -> None:
    assert http_status_error(409, {"error": {"code": "CONFIG_STALE"}}).code == "CONFIG_STALE"
    assert http_status_error(409, {"error": {"code": "REQUEST_IN_FLIGHT"}}).code == "REQUEST_IN_FLIGHT"
    assert http_status_error(409, {"nonsense": True}).code == "CONFIG_CONFLICT"


def test_unknown_outcome_and_ledger_states() -> None:
    refused = transport_error(request_attempted=False)
    assert refused.code == "SIDECAR_UNAVAILABLE"
    assert is_unknown_outcome(refused) is False
    assert ledger_state_for("SIDECAR_UNAVAILABLE", request_attempted=False) == "failed"

    lost = transport_error(request_attempted=True, outcome_unknown=True, reconciliation="running")
    assert is_unknown_outcome(lost) is True
    assert ledger_state_for("SIDECAR_UNAVAILABLE", request_attempted=True, outcome_unknown=True) == "unknown"

    running = runtime("INTERNAL", detail={"outcome": "unknown"}, request_attempted=True)
    assert is_unknown_outcome(running) is True
    no_payload = transport_error(request_attempted=True, outcome_unknown=True, reconciliation="completed_no_payload")
    assert is_unknown_outcome(no_payload) is True

    assert ledger_state_for("CANCELLED", request_attempted=True) == "cancelled"
    assert ledger_state_for("DEADLINE_EXCEEDED", request_attempted=False) == "failed"
    assert ledger_state_for("DEADLINE_EXCEEDED", request_attempted=True) == "unknown"
    assert ledger_state_for("MODEL_RATE_LIMITED", request_attempted=True) == "failed"


def test_secret_reason_is_replaced_by_the_schema_enum() -> None:
    mapped = map_runtime_error(
        AiRuntimeError("INVALID_JSON", detail={"reason": "sk-coscience-canary"}, request_attempted=True)
    )
    assert mapped.code == "MODEL_SCHEMA_VIOLATION"
    assert mapped.detail["reason"] == "invalid_json"
    assert "canary" not in repr(mapped.to_problem())


def test_nested_violation_values_are_recursively_redacted() -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "TOOL_ARGUMENTS_INVALID",
            detail={
                "violations": [
                    {
                        "field": "statements[0].text",
                        "actual": "prefix sk-coscience-canary",
                        "nested": {"token": "canary-value", "count": 2},
                    }
                ]
            },
        )
    )
    assert "canary" not in repr(mapped.to_problem())
    violation = mapped.detail["violations"][0]
    assert violation["field"] == "statements[0].text"
    assert violation["actual"] == "[redacted]"
    assert violation["nested"]["token"] == "[redacted]"
    assert violation["nested"]["count"] == 2


def test_unknown_runtime_code_cannot_leak_a_canary() -> None:
    mapped = map_runtime_error(
        AiRuntimeError("sk-coscience-canary", detail={"reason": "sk-coscience-canary"}, request_attempted=True)
    )
    assert mapped.code == "INTERNAL_ERROR"
    assert mapped.detail["runtime_code"] == "INTERNAL"
    assert mapped.detail["reason"] == "runtime_error"
    assert "canary" not in repr(mapped.to_problem())


def test_malformed_detail_shapes_are_dropped() -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "TOOL_ARGUMENTS_INVALID",
            detail={
                "violations": "not-a-list",
                "has_reasoning_content": "yes",
                "retry_after_ms": True,
                "provider_status": True,
                "tool_calls": -1,
                "outcome": "sk-coscience-canary",
                "reconciliation": {"not": "a string"},
            },
        )
    )
    assert "violations" not in mapped.detail
    assert "has_reasoning_content" not in mapped.detail
    assert "retry_after_ms" not in mapped.detail
    assert "provider_status" not in mapped.detail
    assert "tool_calls" not in mapped.detail
    assert "outcome" not in mapped.detail
    assert "reconciliation" not in mapped.detail
    assert mapped.detail["reason"] == "tool_arguments_invalid"


def test_detail_is_bounded_after_recursive_redaction() -> None:
    huge = "x" * 10_000
    mapped = map_runtime_error(
        AiRuntimeError(
            "INTERNAL",
            detail={
                "violations": [
                    {"field": huge, "actual": {f"key{index}": huge for index in range(20)}}
                    for _ in range(20)
                ],
                "tool_name": huge,
            },
        )
    )
    serialized = json.dumps(mapped.detail, ensure_ascii=False, sort_keys=True).encode()
    assert len(serialized) <= 4096
    assert mapped.detail["truncated"] is True
    assert "x" * 301 not in serialized.decode()


def test_cancel_and_reconciliation_enums_reject_unknown_values() -> None:
    cancelled = map_runtime_error(AiRuntimeError("ABORTED", detail={"cancel_reason": "sk-coscience-canary"}))
    assert cancelled.code == "CANCELLED"
    assert cancelled.detail["cancel_reason"] == "user"
    unresolved = map_runtime_error(
        AiRuntimeError(
            "SIDECAR_UNAVAILABLE",
            detail={"reconciliation": "canary-state", "outcome": "canary-outcome"},
            request_attempted=True,
        )
    )
    assert "reconciliation" not in unresolved.detail
    assert "outcome" not in unresolved.detail
    assert "canary" not in repr(unresolved.to_problem())


@pytest.mark.parametrize(
    "key",
    [
        "apiKey",
        "API_KEY",
        "x-api-key",
        "Authorization",
        "X-CoScience-Token",
        "X-CoScience-AI-Token",
        "token",
        "access_token",
        "refreshToken",
        "password",
        "clientSecret",
    ],
)
def test_sensitive_key_names_redact_arbitrary_values(key: str) -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "TOOL_ARGUMENTS_INVALID",
            detail={"violations": [{"actual": {key: "plain-value-123"}}]},
        )
    )
    assert "plain-value-123" not in repr(mapped.to_problem())


def test_sensitive_key_at_the_violation_entry_level_is_redacted() -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "TOOL_ARGUMENTS_INVALID",
            detail={"violations": [{"apiKey": "plain-direct-value"}]},
        )
    )
    assert "plain-direct-value" not in repr(mapped.to_problem())


def test_sensitive_key_redaction_is_recursive_and_covers_assignments() -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "TOOL_ARGUMENTS_INVALID",
            detail={
                "violations": [
                    {
                        "actual": {
                            "outer": [
                                {"apiKey": "plain-value-a"},
                                {"nested": {"X-CoScience-Token": "plain-value-b"}},
                            ]
                        }
                    },
                    {"field": "apiKey=plain-value-c"},
                    {"field": "token: plain-value-d"},
                    {"field": "Authorization=Basic plain-value-e"},
                ]
            },
        )
    )
    text = repr(mapped.to_problem())
    for value in ("plain-value-a", "plain-value-b", "plain-value-c", "plain-value-d", "plain-value-e"):
        assert value not in text


def test_numeric_fields_are_bounded_and_final_detail_is_hard_capped() -> None:
    huge = int("9" * 4000)
    oversized = {
        "violations": [
            {"actual": {f"key{index}": "x" * 300 for index in range(16)}}
            for _ in range(8)
        ]
    }
    mapped = map_runtime_error(
        AiRuntimeError(
            "INTERNAL",
            detail=oversized,
            request_attempted=True,
            attempts=huge,
            latency_ms=huge,
            provider_status=huge,
            usage=AiUsage(input=huge, output=huge, total_tokens=huge, cost_usd=huge),
        )
    )
    serialized = json.dumps(mapped.detail, ensure_ascii=False, sort_keys=True, default=str).encode()
    assert len(serialized) <= 4096
    assert mapped.detail["truncated"] is True
    assert mapped.detail["attempts"] == 1_000_000
    assert mapped.detail["latency_ms"] == 1_000_000
    assert "provider_status" not in mapped.detail
    assert "9" * 100 not in serialized.decode()


def test_provider_status_outside_http_range_is_dropped() -> None:
    assert "provider_status" not in map_runtime_error(AiRuntimeError("INTERNAL", provider_status=99)).detail
    assert "provider_status" not in map_runtime_error(AiRuntimeError("INTERNAL", provider_status=600)).detail
    assert map_runtime_error(AiRuntimeError("INTERNAL", provider_status=503)).detail["provider_status"] == 503


def test_non_finite_numeric_fields_are_zeroed() -> None:
    mapped = map_runtime_error(
        AiRuntimeError(
            "INTERNAL",
            attempts=float("inf"),
            latency_ms=float("nan"),
            usage=AiUsage(input=float("inf"), cost_usd=float("inf")),
        )
    )
    assert mapped.detail["attempts"] == 0
    assert mapped.detail["latency_ms"] == 0
    assert mapped.detail["usage"]["input"] == 0
    assert mapped.detail["usage"]["cost_usd"] is None


def test_oversized_integer_digits_do_not_break_sanitization() -> None:
    huge = 10**5000
    mapped = map_runtime_error(
        AiRuntimeError(
            "INTERNAL",
            detail={"violations": [{"actual": {huge: "plain", "value": huge}}]},
            attempts=huge,
            provider_status=huge,
        )
    )
    serialized = json.dumps(mapped.detail, ensure_ascii=False, sort_keys=True, default=str).encode()
    assert len(serialized) <= 4096
    assert "9" * 100 not in serialized.decode()


def test_public_sanitize_entry_matches_runtime_detail_mapping() -> None:
    raw = {
        "retry_after_ms": 5000,
        "cancel_reason": "user",
        "violations": [
            {"field": "statements[0].text", "actual": "prefix sk-coscience-canary"},
            "plain service violation",
        ],
        "prompt": "SECRET-PROMPT",
        "provider_message": "SECRET-PROVIDER-BODY",
    }
    public = sanitize_error_detail(raw)
    mapped = map_runtime_error(AiRuntimeError("TOOL_ARGUMENTS_INVALID", detail=raw))
    assert public["retry_after_ms"] == mapped.detail["retry_after_ms"]
    assert public["cancel_reason"] == mapped.detail["cancel_reason"]
    assert public["violations"] == mapped.detail["violations"]
    assert "prompt" not in public
    assert "provider_message" not in public
    assert "plain service violation" not in repr(public)
    assert "SECRET-PROMPT" not in repr(public)
    assert "SECRET-PROVIDER-BODY" not in repr(public)


def test_public_sanitize_entry_shares_the_runtime_content_boundary() -> None:
    raw = {
        "violations": [
            {
                "field": "statements[0]",
                "text": "SECRET-EVIDENCE",
                "quote_raw": "SECRET-QUOTE",
                "nested": {"prompt": "SECRET-PROMPT", "provider_message": "SECRET-BODY"},
            }
        ]
    }
    public = sanitize_error_detail(raw)
    mapped = map_runtime_error(AiRuntimeError("TOOL_ARGUMENTS_INVALID", detail=raw))
    for secret in ("SECRET-EVIDENCE", "SECRET-QUOTE", "SECRET-PROMPT", "SECRET-BODY"):
        assert secret not in repr(public)
        assert secret not in repr(mapped.to_problem())


def test_public_sanitize_entry_accepts_task_keys_and_fallbacks() -> None:
    detail = {
        "stage": "paper_card",
        "group_key": "template:0",
        "finish_reason": "stop",
        "reason": "template_validation",
        "errors": ["字段 methods 引用了未提供的证据别名: E9"],
        "violations": ["plain service violation"],
        "prompt": "SECRET-PROMPT",
        "provider_message": "SECRET-PROVIDER-BODY",
        "api_key": "sk-coscience-canary",
    }
    allowed = {"stage", "group_key", "finish_reason", "attempts", "reason", "errors", "violations"}
    public = sanitize_error_detail(
        detail,
        allowed_keys=allowed,
        fallbacks={"attempts": 2},
        service_diagnostics=True,
    )
    assert public["stage"] == "paper_card"
    assert public["group_key"] == "template:0"
    assert public["finish_reason"] == "stop"
    assert public["attempts"] == 2
    assert public["reason"] == "template_validation"
    assert public["errors"] == ["字段 methods 引用了未提供的证据别名: E9"]
    assert public["violations"] == ["plain service violation"]
    assert "prompt" not in public
    assert "provider_message" not in public
    assert "api_key" not in public


def test_public_sanitize_entry_bounds_payload() -> None:
    huge = "x" * 1200
    public = sanitize_error_detail(
        {"violations": [{"field": huge, "actual": {"k": huge}} for _ in range(20)], "reason": "schema_error"},
        allowed_keys={"violations", "reason"},
        service_diagnostics=True,
    )
    serialized = json.dumps(public, ensure_ascii=False).encode()
    assert len(serialized) <= 4096
    assert public["truncated"] is True
    assert "x" * 301 not in serialized.decode()


def test_public_default_preserves_m17_runtime_semantics() -> None:
    raw = {
        "reason": "provider_controlled_reason",
        "violations": ["RAW-EVIDENCE-TEXT", {"field": "safe"}],
    }
    public = sanitize_error_detail(raw)
    mapped = map_runtime_error(AiRuntimeError("RATE_LIMITED", detail=raw))
    assert public["reason"] == "runtime_error"
    assert mapped.detail["reason"] == "runtime_error"
    assert public["violations"] == [{"field": "safe"}]
    assert mapped.detail["violations"] == [{"field": "safe"}]
    assert "RAW-EVIDENCE-TEXT" not in repr(public)
    assert "RAW-EVIDENCE-TEXT" not in repr(mapped.to_problem())


def test_task_diagnostics_opt_into_freeform_reason_and_string_violations() -> None:
    raw = {
        "reason": "provider_controlled_reason",
        "violations": ["RAW-EVIDENCE-TEXT", {"field": "safe"}],
    }
    public = sanitize_error_detail(
        raw,
        allowed_keys={"reason", "violations"},
        service_diagnostics=True,
    )
    assert public["reason"] == "provider_controlled_reason"
    assert public["violations"] == ["RAW-EVIDENCE-TEXT", {"field": "safe"}]


def test_compound_credential_keys_redact_their_whole_value() -> None:
    raw = {
        "violations": [
            {
                "nested": {
                    "provider_api_key": "plain-credential",
                    "user_token": "plain-credential-2",
                }
            }
        ]
    }
    public = sanitize_error_detail(raw)
    mapped = map_runtime_error(AiRuntimeError("TOOL_ARGUMENTS_INVALID", detail=raw))
    for text in (repr(public), repr(mapped.to_problem())):
        assert "plain-credential" not in text
    nested = public["violations"][0]["nested"]
    assert nested
    assert all(value == "[redacted]" for value in nested.values())


@pytest.mark.parametrize(
    "key",
    [
        "provider_body",
        "provider_response",
        "provider_message",
        "provider_payload",
        "provider_error_message",
        "evidence_text",
        "evidence_quote",
        "evidence_content",
        "raw_prompt",
        "raw_response",
        "raw_provider_body",
        "raw_evidence_text",
        "raw_model_response",
        "prompt_text",
        "response_body",
        "response_text",
        "quote_raw",
        "page_text",
        "page_content",
        "messages",
        "message",
        "system_prompt",
        "system_message",
        "raw_body",
        "request_body",
        "body",
        "response",
        "text",
        "quote",
        "content",
        "payload",
        "model_output_text",
    ],
)
def test_compound_content_keys_redact_their_whole_value(key: str) -> None:
    marker = "RAW-CONTENT-MARKER"
    raw = {"violations": [{"nested": {key: marker}}]}
    public = sanitize_error_detail(raw)
    assert marker not in repr(public)
    nested = public["violations"][0]["nested"]
    assert nested[key] == "[redacted]"


def test_content_key_detection_keeps_safe_fields() -> None:
    raw = {
        "stage": "paper_card",
        "group_key": "template:0",
        "status": "partial",
        "matrix_status": "complete",
        "document_id": "doc_1",
        "evidence_ids": ["ev_1"],
        "verified": False,
        "structure_ok": True,
        "documents": 2,
        "dimensions": 7,
        "has_reasoning_content": True,
        "content_hash": "0" * 64,
        "content_type": "application/pdf",
        "text_layer_ratio": 0.9,
    }
    assert sanitize_error_detail(raw, allowed_keys=set(raw)) == raw
