"""Pre-flight validation of generation request parameters.

Invalid reasoning effort or token budgets must fail before any runtime request
is sent, so a configuration mistake never becomes a billed call.
"""

from __future__ import annotations

from ..config import Settings
from ..errors import CoScienceError

REASONING_EFFORTS = frozenset({"", "low", "high", "max"})


def normalized_reasoning_effort(settings: Settings) -> str:
    return str(settings.llm_reasoning_effort or "").strip().lower()


def validate_request_params(settings: Settings, max_tokens: int) -> None:
    effort = normalized_reasoning_effort(settings)
    if effort not in REASONING_EFFORTS:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message=f"不支持的思考强度：{settings.llm_reasoning_effort!r}。",
            scope={"field": "llm_reasoning_effort"},
        )
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="max_tokens 必须为正整数。",
            scope={"field": "max_tokens"},
        )
