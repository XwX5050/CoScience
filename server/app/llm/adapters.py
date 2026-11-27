"""Model adapters for OpenAI Chat, OpenAI Responses, Anthropic and fixture Replay."""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..errors import CoScienceError
from .transport import build_headers, post_json
from .validation import normalized_reasoning_effort, validate_request_params


@dataclass
class AdapterResponse:
    content: str
    model_id: str
    tokens_in: int = 0
    tokens_out: int = 0
    provider_request_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def _model_id(data: dict[str, Any], request_model: str) -> str:
    """A null/blank served model falls back to the model that was requested."""
    value = data.get("model")
    if value is None:
        return request_model
    if not isinstance(value, str):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "model"})
    return value.strip() or request_model


def _usage(data: dict[str, Any]) -> dict[str, Any]:
    value = data.get("usage")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "usage"})
    return value


def _token_count(usage: dict[str, Any], key: str) -> int:
    value = usage.get(key, 0)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "usage"})
    return value


def _blocks(value: Any) -> list[dict[str, Any]]:
    """A response block list; every element must be an object."""
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
    return value


class OpenAICompatAdapter:
    """OpenAI Chat Completions, also used by the local Mock stub."""

    def __init__(self, settings: Settings, token: str, *, mode: str, base_url: str) -> None:
        self.settings = settings
        self.token = token
        self.mode = mode
        self.base_url = base_url

    async def complete(
        self,
        messages: list[dict[str, str]],
        model: str,
        *,
        temperature: float,
        max_tokens: int,
        timeout: float,
        fault: str | None = None,
        mock_context: dict[str, Any] | None = None,
        deadline_limited: bool = False,
    ) -> AdapterResponse:
        validate_request_params(self.settings, max_tokens)
        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = build_headers(self.settings, self.token, self.mode)
        if fault and self.mode != "live":
            headers["X-Mock-Fault"] = fault
        body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            body["reasoning_effort"] = effort
        if mock_context and self.mode != "live":
            body["coscience_mock"] = mock_context
        data = await post_json(url, headers, body, timeout, "openai_chat", deadline_limited=deadline_limited)
        choices = _blocks(data.get("choices"))
        first = choices[0] if choices else {}
        finish_reason = first.get("finish_reason")
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = message.get("content")
        # Parse usage before the content checks: a truncated response is still
        # billed, and the ledger needs these counts even though we raise.
        usage = _usage(data)
        tokens_in = _token_count(usage, "prompt_tokens")
        tokens_out = _token_count(usage, "completion_tokens")
        if not isinstance(content, str) or not content.strip():
            reasoning = message.get("reasoning_content")
            if finish_reason == "length":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": "length",
                        "has_reasoning_content": isinstance(reasoning, str) and bool(reasoning.strip()),
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
        if not isinstance(content, str) or not content.strip():
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta={
                "mock_mode": data.get("x_mock_mode"),
                "mode": self.mode,
                "endpoint": url,
                "truncated": finish_reason == "length",
                "finish_reason": finish_reason,
            },
        )


class OpenAIResponsesAdapter:
    """OpenAI Responses API, without relying on the Chat adapter's implementation."""

    def __init__(self, settings: Settings, token: str, *, mode: str, base_url: str) -> None:
        self.settings = settings
        self.token = token
        self.mode = mode
        self.base_url = base_url

    async def complete(
        self,
        messages: list[dict[str, str]],
        model: str,
        *,
        temperature: float,
        max_tokens: int,
        timeout: float,
        fault: str | None = None,
        mock_context: dict[str, Any] | None = None,
        deadline_limited: bool = False,
    ) -> AdapterResponse:
        validate_request_params(self.settings, max_tokens)
        url = self.base_url.rstrip("/") + "/responses"
        instructions = "\n".join(message["content"] for message in messages if message["role"] == "system")
        input_messages = []
        for message in messages:
            if message["role"] == "system":
                continue
            content_type = "output_text" if message["role"] == "assistant" else "input_text"
            input_messages.append({"role": message["role"], "content": [{"type": content_type, "text": message["content"]}]})
        body = {
            "model": model,
            "instructions": instructions,
            "input": input_messages,
            "temperature": temperature,
            "max_output_tokens": max_tokens,
            "text": {"format": {"type": "json_object"}},
            "stream": False,
        }
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            body["reasoning"] = {"effort": effort}
        data = await post_json(
            url,
            build_headers(self.settings, self.token, self.mode),
            body,
            timeout,
            "openai_responses",
            deadline_limited=deadline_limited,
        )
        usage = _usage(data)
        tokens_in = _token_count(usage, "input_tokens")
        tokens_out = _token_count(usage, "output_tokens")
        incomplete_details = data.get("incomplete_details")
        if not isinstance(incomplete_details, dict):
            incomplete_details = {}
        finish_reason = incomplete_details.get("reason") or data.get("status")
        content = data.get("output_text")
        if content is not None and not isinstance(content, str):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
        if not isinstance(content, str) or not content.strip():
            content = None
            for item in _blocks(data.get("output")):
                if item.get("type") != "message":
                    continue
                for part in _blocks(item.get("content")):
                    if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        content = part["text"]
                        break
                if content:
                    break
        if not isinstance(content, str) or not content:
            if data.get("status") == "incomplete" and finish_reason == "max_output_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": finish_reason,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta={
                "mode": self.mode,
                "endpoint": url,
                "truncated": data.get("status") == "incomplete" and finish_reason == "max_output_tokens",
                "finish_reason": finish_reason,
            },
        )


class AnthropicAdapter:
    """Anthropic Messages API with optional extended thinking."""

    def __init__(self, settings: Settings, token: str, *, mode: str, base_url: str) -> None:
        self.settings = settings
        self.token = token
        self.mode = mode
        self.base_url = base_url

    async def complete(
        self,
        messages: list[dict[str, str]],
        model: str,
        *,
        temperature: float,
        max_tokens: int,
        timeout: float,
        fault: str | None = None,
        mock_context: dict[str, Any] | None = None,
        deadline_limited: bool = False,
    ) -> AdapterResponse:
        validate_request_params(self.settings, max_tokens)
        url = self.base_url.rstrip("/") + "/v1/messages"
        system = "\n".join(message["content"] for message in messages if message["role"] == "system")
        body = {
            "model": model,
            "system": system,
            "messages": [message for message in messages if message["role"] != "system"],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            budgets = {"low": 2000, "high": 8000, "max": 16000}
            budget = min(budgets[effort], max(1, max_tokens - 1))
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            body["temperature"] = 1.0
        data = await post_json(
            url,
            build_headers(self.settings, self.token, self.mode, anthropic=True),
            body,
            timeout,
            "anthropic",
            deadline_limited=deadline_limited,
        )
        usage = _usage(data)
        tokens_in = _token_count(usage, "input_tokens")
        tokens_out = _token_count(usage, "output_tokens")
        stop_reason = data.get("stop_reason")
        texts = [part.get("text") for part in _blocks(data.get("content")) if part.get("type") == "text"]
        content = next((text for text in texts if isinstance(text, str)), None)
        if content is None:
            if stop_reason == "max_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": stop_reason,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta={
                "mode": self.mode,
                "endpoint": url,
                "truncated": stop_reason == "max_tokens",
                "finish_reason": stop_reason,
            },
        )


class ReplayAdapter:
    """Deterministic fixtures for CI. Fixture name is `<stage>.json`."""

    def __init__(self, fixture_dir: pathlib.Path) -> None:
        self.fixture_dir = fixture_dir

    async def complete(
        self,
        messages: list[dict[str, str]],
        model: str,
        *,
        temperature: float,
        max_tokens: int,
        timeout: float,
        fault: str | None = None,
        mock_context: dict[str, Any] | None = None,
        deadline_limited: bool = False,
    ) -> AdapterResponse:
        stage = (mock_context or {}).get("stage", "paper_card")
        path = self.fixture_dir / f"{stage}.json"
        if not path.exists():
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", message=f"缺少回放 fixture: {path.name}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return AdapterResponse(content=content, model_id=f"replay-{stage}", meta={"replay": True})
