"""HTTP transport and supplier error mapping for model adapters.

Adapters own request/response shapes; this module owns the shared HTTP call,
header purity rules and the translation of supplier failures into stable
``CoScienceError`` codes.  Live requests must never carry Mock-only fields or
the local handshake token.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any

import httpx

from ..config import Settings
from ..errors import CoScienceError

PROVIDER_REJECTED = "MODEL_REQUEST_REJECTED"

_MOCK_ONLY_HEADERS = frozenset({"x-coscience-token", "x-mock-fault"})
_LIVE_AUTH_HEADERS = frozenset({"authorization", "x-api-key", "anthropic-version"})

# A supplier may echo a credential as plain text, a JSON object, a quoted
# single-quoted payload, or a nested error message. Names are normalised by
# dropping separators so api_key, x-api-key, apiKey and api-key all match.
_SENSITIVE_KEY_NAMES = frozenset({"apikey", "xapikey", "authorization", "xcosciencetoken"})
_KEY_NAME = r"(?:api[_-]?key|x[_-]?api[_-]?key|authorization|x[_-]?coscience[_-]?token)"
_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s,;}{]+)"""
_QUOTED_KEY = re.compile(r"(?i)(?P<quote>[\"'])(?P<key>" + _KEY_NAME + r")(?P=quote)\s*[:=]\s*" + _VALUE)
_PLAIN_KEY = re.compile(r"(?i)\b(?P<key>" + _KEY_NAME + r")\b\s*[:=]\s*" + _VALUE)
# An unquoted Authorization value may be "Basic <token>" (two words); the
# generic value rule would only mask the scheme and leave the credential.
_AUTH_VALUE = re.compile(r"(?i)\b(?P<key>authorization)\b\s*[:=]\s*(?P<value>[^\n,;}{]+)")

_REDACTIONS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [redacted]"),
    (_AUTH_VALUE, lambda match: f'{match.group("key")}=[redacted]'),
    (_QUOTED_KEY, lambda match: f'{match.group("quote")}{match.group("key")}{match.group("quote")}: [redacted]'),
    (_PLAIN_KEY, lambda match: f'{match.group("key")}=[redacted]'),
    (re.compile(r"\bsk-[A-Za-z0-9._-]{3,}"), "[redacted]"),
)

_CONTEXT_OVERFLOW_MARKERS = (
    "context_length",
    "context length",
    "maximum context",
    "max context",
    "context window",
    "prompt is too long",
    "too many tokens",
    "input is too long",
    "reduce the length of the messages",
)


def _sensitive_key(name: Any) -> bool:
    return isinstance(name, str) and re.sub(r"[^a-z0-9]", "", name.lower()) in _SENSITIVE_KEY_NAMES


def _redact_json(value: Any) -> Any:
    """Recursively mask values stored under a credential-like JSON key."""
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if _sensitive_key(key) and item is not None else _redact_json(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    return value


def redact_provider_text(text: str, limit: int = 300) -> str:
    """Collapse, truncate and mask credentials in supplier-provided text."""
    raw = str(text or "")
    stripped = raw.strip()
    cleaned = raw
    if stripped[:1] in {"{", "["}:
        try:
            cleaned = json.dumps(_redact_json(json.loads(stripped)), ensure_ascii=False)
        except ValueError:
            cleaned = raw
    # Escaped quotes inside an error string are a common JSON-in-JSON shape;
    # unescape them so the quoted-key rule sees ``"api_key": "..."``.
    cleaned = cleaned.replace('\\"', '"').replace("\\'", "'")
    cleaned = " ".join(cleaned.split())
    for pattern, replacement in _REDACTIONS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return cleaned


def _message_from_payload(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    error = value.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "code"):
            candidate = error.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    if isinstance(error, str) and error.strip():
        return error.strip()
    for key in ("message", "detail", "error_description"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def extract_provider_message(body_text: str) -> str:
    """Best-effort human message from a supplier error body (JSON or text)."""
    text = body_text.strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    return _message_from_payload(payload) or text


def provider_error(
    status: int,
    body_text: str,
    adapter: str,
    *,
    retry_after: str | None = None,
) -> CoScienceError:
    """Map a supplier HTTP failure onto the shared error catalog."""
    summary = redact_provider_text(extract_provider_message(body_text))
    detail: dict[str, Any] = {"status": status, "adapter": adapter}
    if summary:
        detail["provider_message"] = summary
    # Providers disagree on where the marker lives: OpenAI uses an error code
    # (context_length_exceeded) while the human message may only say "reduce
    # the length"; Anthropic writes it into the message. Inspect both.
    haystack = f"{summary}\n{body_text[:4000]}".lower()
    context_overflow = status == 413 or (
        status == 400 and any(marker in haystack for marker in _CONTEXT_OVERFLOW_MARKERS)
    )

    if context_overflow:
        return CoScienceError("CONTEXT_TOO_LARGE", detail=detail)
    if status in (401, 403):
        return CoScienceError("MODEL_AUTH_FAILED", detail=detail)
    if status == 429:
        rate_detail: dict[str, Any] = {"retry_after": retry_after}
        if summary:
            rate_detail["provider_message"] = summary
        return CoScienceError("MODEL_RATE_LIMITED", detail=rate_detail)
    if status == 408:
        return CoScienceError("MODEL_TIMEOUT", detail=detail)
    if status >= 500:
        return CoScienceError("MODEL_TIMEOUT", message="模型服务暂时不可用。", retryable=True, detail=detail)
    if 400 <= status < 500:
        suffix = f"：{summary}" if summary else "。"
        return CoScienceError(
            PROVIDER_REJECTED,
            message=f"模型接口拒绝了本次请求（HTTP {status}）{suffix}",
            detail=detail,
        )
    return CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope", "status": status})


def build_headers(settings: Settings, token: str, mode: str, *, anthropic: bool = False) -> dict[str, str]:
    """Build request headers, keeping Mock-only material out of live calls."""
    headers = dict(settings.llm_headers)
    if mode == "live":
        # Drop every case variant of Mock-only and auth headers before this
        # module writes its own; otherwise stale configured credentials would
        # travel alongside the real one and the supplier would see two keys.
        blocked = _MOCK_ONLY_HEADERS | _LIVE_AUTH_HEADERS
        headers = {key: value for key, value in headers.items() if key.lower() not in blocked}
        if not settings.llm_api_key:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式缺少模型密钥。")
        if anthropic:
            headers["x-api-key"] = settings.llm_api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    else:
        headers["X-CoScience-Token"] = token
    headers["Content-Type"] = "application/json"
    return headers


async def post_json(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    adapter: str,
    *,
    deadline_limited: bool = False,
) -> dict[str, Any]:
    try:
        loopback = url.startswith("http://127.0.0.1") or url.startswith("http://localhost")
        # httpx timeouts are per operation: a server that drips one byte just
        # under the read timeout can keep the whole request alive forever.
        # The wall clock is the budget the caller actually promised.
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, trust_env=not loopback) as client:
                response = await client.post(url, headers=headers, json=body)
                await response.aread()
    except (TimeoutError, httpx.TimeoutException) as exc:
        # A timeout only means "deadline" when the HTTP budget was the remain-
        # ing task budget; a plain supplier timeout keeps its own code.
        code = "DEADLINE_EXCEEDED" if deadline_limited else "MODEL_TIMEOUT"
        raise CoScienceError(code, detail={"adapter": adapter}) from exc
    except httpx.HTTPError as exc:
        raise CoScienceError("MODEL_TIMEOUT", message="无法连接模型接口。", retryable=True) from exc

    body_text = response.text
    if response.status_code >= 400:
        raise provider_error(
            response.status_code,
            body_text,
            adapter,
            retry_after=response.headers.get("retry-after"),
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope"}) from exc
    if not isinstance(data, dict):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope"})
    return data
