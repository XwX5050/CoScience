"""Model adapters for OpenAI Chat, OpenAI Responses, Anthropic and fixture Replay."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..errors import CoScienceError
from .streaming import DEFAULT_MAX_STREAM_BYTES, SSEFrame, post_stream
from .transport import PROVIDER_REJECTED, build_headers, post_json, redact_provider_text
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


def _text_from_parts(value: Any) -> str | None:
    """Final answer text from a string or a content-part list.

    Some OpenAI-compatible reasoning models return ``content`` as a list that
    interleaves ``reasoning``/``thinking`` parts with ``text`` parts.  Only the
    non-empty text parts are the answer; reasoning parts are never promoted.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    pieces: list[str] = []
    for part in _blocks(value):
        if part.get("type") in ("text", "output_text"):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                pieces.append(text)
    return "".join(pieces)


def _has_reasoning_content(message: dict[str, Any], content: Any) -> bool:
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return True
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("reasoning", "thinking"):
                for key in ("text", "thinking", "reasoning"):
                    value = part.get(key)
                    if isinstance(value, str) and value.strip():
                        return True
    return False


def _stream_error(value: Any, tokens_in: int, tokens_out: int) -> CoScienceError:
    """Map an in-band supplier error event onto the shared error catalog."""
    code = ""
    message = ""
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "")
            message = str(error.get("message") or error.get("detail") or "")
        elif isinstance(error, str):
            message = error
        else:
            code = str(value.get("code") or value.get("type") or "")
            message = str(value.get("message") or "")
    detail: dict[str, Any] = {
        "reason": "stream_error",
        "tokens_in": max(0, int(tokens_in or 0)),
        "tokens_out": max(0, int(tokens_out or 0)),
    }
    if message:
        detail["provider_message"] = redact_provider_text(message)
    haystack = f"{code} {message}".lower()
    if any(token in haystack for token in ("auth", "api_key", "api key", "permission", "unauthorized")):
        return CoScienceError("MODEL_AUTH_FAILED", detail=detail)
    if any(token in haystack for token in ("rate", "quota", "overloaded", "too many")):
        return CoScienceError("MODEL_RATE_LIMITED", detail=detail)
    if "context" in haystack and ("length" in haystack or "window" in haystack):
        return CoScienceError("CONTEXT_TOO_LARGE", detail=detail)
    if any(token in haystack for token in ("invalid_request", "invalid request", "bad request")):
        return CoScienceError(PROVIDER_REJECTED, detail=detail)
    return CoScienceError("MODEL_SCHEMA_VIOLATION", detail=detail)


def _stream_meta(
    *,
    mode: str,
    endpoint: str,
    truncated: bool,
    finish_reason: str | None,
    request_id: str | None,
    fallback: bool = False,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "mode": mode,
        "endpoint": endpoint,
        "truncated": truncated,
        "finish_reason": finish_reason,
        "streamed": True,
        "provider_request_id": request_id,
    }
    if fallback:
        meta["stream_fallback"] = True
    return meta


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
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ) -> AdapterResponse:
        validate_request_params(self.settings, max_tokens)
        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = build_headers(self.settings, self.token, self.mode)
        if fault and self.mode != "live":
            headers["X-Mock-Fault"] = fault
        stream = on_delta is not None
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if stream:
            body["stream_options"] = {"include_usage": True}
        if not plain_text:
            body["response_format"] = {"type": "json_object"}
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            body["reasoning_effort"] = effort
        if mock_context and self.mode != "live":
            body["coscience_mock"] = mock_context
        if stream:
            state = _OpenAIChatStream(model, on_delta)
            fallback = await post_stream(
                url,
                headers,
                body,
                timeout,
                "openai_chat",
                deadline_limited=deadline_limited,
                max_bytes=self.settings.llm_stream_max_bytes or DEFAULT_MAX_STREAM_BYTES,
                on_frame=state.handle,
            )
            if fallback is not None:
                return self._parse_payload(fallback, model, on_delta=on_delta, stream_fallback=True)
            return state.finish(endpoint=url, mode=self.mode)
        data = await post_json(url, headers, body, timeout, "openai_chat", deadline_limited=deadline_limited)
        return self._parse_payload(data, model)

    def _parse_payload(
        self,
        data: dict[str, Any],
        request_model: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        stream_fallback: bool = False,
    ) -> AdapterResponse:
        choices = _blocks(data.get("choices"))
        first = choices[0] if choices else {}
        finish_reason = first.get("finish_reason")
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        raw_content = message.get("content")
        # Parse usage before the content checks: a truncated or malformed
        # response is still billed, and the ledger needs these counts.
        usage = _usage(data)
        tokens_in = _token_count(usage, "prompt_tokens")
        tokens_out = _token_count(usage, "completion_tokens")
        content = _text_from_parts(raw_content)
        if not isinstance(content, str) or not content.strip():
            has_reasoning = _has_reasoning_content(message, raw_content)
            if finish_reason == "length":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": "length",
                        "has_reasoning_content": has_reasoning,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "content",
                    "has_reasoning_content": has_reasoning,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                },
            )
        if on_delta is not None:
            on_delta(content)
        meta = {
            "mock_mode": data.get("x_mock_mode"),
            "mode": self.mode,
            "endpoint": self.base_url.rstrip("/") + "/chat/completions",
            "truncated": finish_reason == "length",
            "finish_reason": finish_reason,
            "streamed": on_delta is not None,
        }
        if stream_fallback:
            meta["stream_fallback"] = True
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, request_model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta=meta,
        )


class _OpenAIChatStream:
    """Accumulate ``chat.completion.chunk`` frames emitted by one stream."""

    def __init__(self, request_model: str, on_delta: Callable[[str], None]) -> None:
        self.request_model = request_model
        self.on_delta = on_delta
        self.parts: list[str] = []
        self.model_id = request_model
        self.provider_request_id: str | None = None
        self.tokens_in = 0
        self.tokens_out = 0
        self.finish_reason: str | None = None
        self.has_reasoning = False
        self.done = False

    def handle(self, frame: SSEFrame) -> None:
        if self.done:
            return
        raw = frame.data.strip()
        if not raw:
            return
        if raw == "[DONE]":
            self.done = True
            return
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"}
            ) from exc
        if not isinstance(data, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"})
        if data.get("error") is not None:
            raise _stream_error(data, self.tokens_in, self.tokens_out)
        if isinstance(data.get("id"), str):
            self.provider_request_id = data["id"]
        if data.get("model") is not None:
            self.model_id = _model_id(data, self.request_model)
        if data.get("usage") is not None:
            usage = _usage(data)
            self.tokens_in = _token_count(usage, "prompt_tokens")
            self.tokens_out = _token_count(usage, "completion_tokens")
        choices = _blocks(data.get("choices"))
        if not choices:
            return
        first = choices[0]
        delta = first.get("delta")
        if delta is not None and not isinstance(delta, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"})
        if delta:
            if _has_reasoning_content(delta, delta.get("content")):
                self.has_reasoning = True
            piece = _text_from_parts(delta.get("content"))
            if piece:
                self.parts.append(piece)
                self.on_delta(piece)
        finish = first.get("finish_reason")
        if isinstance(finish, str) and finish:
            self.finish_reason = finish

    def finish(self, *, endpoint: str, mode: str) -> AdapterResponse:
        text = "".join(self.parts)
        if not text.strip():
            if self.finish_reason == "length":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": "length",
                        "has_reasoning_content": self.has_reasoning,
                        "tokens_in": self.tokens_in,
                        "tokens_out": self.tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "content",
                    "has_reasoning_content": self.has_reasoning,
                    "tokens_in": self.tokens_in,
                    "tokens_out": self.tokens_out,
                },
            )
        stream_ended = not self.done and self.finish_reason is None
        truncated = self.finish_reason == "length" or stream_ended
        return AdapterResponse(
            content=text,
            model_id=self.model_id,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            provider_request_id=self.provider_request_id,
            meta=_stream_meta(
                mode=mode,
                endpoint=endpoint,
                truncated=truncated,
                finish_reason=self.finish_reason or ("stream_ended" if stream_ended else None),
                request_id=self.provider_request_id,
            ),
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
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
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
        stream = on_delta is not None
        body: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": input_messages,
            "temperature": temperature,
            "max_output_tokens": max_tokens,
            "stream": stream,
        }
        if not plain_text:
            body["text"] = {"format": {"type": "json_object"}}
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            body["reasoning"] = {"effort": effort}
        headers = build_headers(self.settings, self.token, self.mode)
        if stream:
            state = _OpenAIResponsesStream(model, on_delta)
            fallback = await post_stream(
                url,
                headers,
                body,
                timeout,
                "openai_responses",
                deadline_limited=deadline_limited,
                max_bytes=self.settings.llm_stream_max_bytes or DEFAULT_MAX_STREAM_BYTES,
                on_frame=state.handle,
            )
            if fallback is not None:
                return self._parse_payload(fallback, model, on_delta=on_delta, stream_fallback=True)
            return state.finish(endpoint=url, mode=self.mode)
        data = await post_json(
            url,
            headers,
            body,
            timeout,
            "openai_responses",
            deadline_limited=deadline_limited,
        )
        return self._parse_payload(data, model)

    def _parse_payload(
        self,
        data: dict[str, Any],
        request_model: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        stream_fallback: bool = False,
    ) -> AdapterResponse:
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
        output_items = _blocks(data.get("output"))
        if not isinstance(content, str) or not content.strip():
            content = _responses_text(output_items)
        if not isinstance(content, str) or not content:
            has_reasoning = any(item.get("type") == "reasoning" for item in output_items)
            if data.get("status") == "incomplete" and finish_reason == "max_output_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": finish_reason,
                        "has_reasoning_content": has_reasoning,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "content",
                    "has_reasoning_content": has_reasoning,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                },
            )
        if on_delta is not None:
            on_delta(content)
        meta = {
            "mode": self.mode,
            "endpoint": self.base_url.rstrip("/") + "/responses",
            "truncated": data.get("status") == "incomplete" and finish_reason == "max_output_tokens",
            "finish_reason": finish_reason,
            "streamed": on_delta is not None,
        }
        if stream_fallback:
            meta["stream_fallback"] = True
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, request_model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta=meta,
        )


def _responses_text(output_items: list[dict[str, Any]]) -> str | None:
    pieces: list[str] = []
    for item in output_items:
        if item.get("type") != "message":
            continue
        for part in _blocks(item.get("content")):
            if part.get("type") == "output_text":
                text = part.get("text")
                if not isinstance(text, str):
                    raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})
                if text.strip():
                    pieces.append(text)
    return "".join(pieces) if pieces else None


class _OpenAIResponsesStream:
    """Accumulate semantic ``response.*`` events from the Responses API."""

    def __init__(self, request_model: str, on_delta: Callable[[str], None]) -> None:
        self.request_model = request_model
        self.on_delta = on_delta
        self.parts: list[str] = []
        self.model_id = request_model
        self.provider_request_id: str | None = None
        self.tokens_in = 0
        self.tokens_out = 0
        self.status: str | None = None
        self.incomplete_reason: str | None = None
        self.has_reasoning = False
        self.terminal = False

    def handle(self, frame: SSEFrame) -> None:
        raw = frame.data.strip()
        if not raw or raw == "[DONE]":
            return
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"}
            ) from exc
        if not isinstance(data, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"})
        event = frame.event or data.get("type")
        if event == "error" or data.get("type") == "error":
            raise _stream_error(data, self.tokens_in, self.tokens_out)
        if event in ("response.created", "response.in_progress", "response.completed", "response.incomplete"):
            response = data.get("response")
            if isinstance(response, dict):
                self._capture(response)
        if event in ("response.output_text.delta", "response.refusal.delta"):
            delta = data.get("delta")
            if isinstance(delta, str) and delta:
                self._append(delta)
        elif event in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            self.has_reasoning = True
        elif event == "response.output_item.added":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "reasoning":
                self.has_reasoning = True
        elif event == "response.completed":
            self.terminal = True
            if not self.parts:
                response = data.get("response")
                text = None
                if isinstance(response, dict):
                    output_text = response.get("output_text")
                    if isinstance(output_text, str) and output_text.strip():
                        text = output_text
                    else:
                        text = _responses_text(response.get("output") or [])
                if text:
                    self._append(text)
        elif event == "response.incomplete":
            self.terminal = True
            if self.status is None:
                self.status = "incomplete"
        elif event == "response.failed":
            response = data.get("response") if isinstance(data.get("response"), dict) else {}
            raise _stream_error(response or data, self.tokens_in, self.tokens_out)

    def _capture(self, response: dict[str, Any]) -> None:
        if isinstance(response.get("id"), str):
            self.provider_request_id = response["id"]
        if response.get("model") is not None:
            self.model_id = _model_id(response, self.request_model)
        if isinstance(response.get("status"), str):
            self.status = response["status"]
        details = response.get("incomplete_details")
        if isinstance(details, dict) and isinstance(details.get("reason"), str):
            self.incomplete_reason = details["reason"]
        usage = response.get("usage")
        if isinstance(usage, dict):
            self.tokens_in = _token_count(usage, "input_tokens")
            self.tokens_out = _token_count(usage, "output_tokens")

    def _append(self, text: str) -> None:
        self.parts.append(text)
        self.on_delta(text)

    def finish(self, *, endpoint: str, mode: str) -> AdapterResponse:
        text = "".join(self.parts)
        if not text.strip():
            if self.status == "incomplete" and self.incomplete_reason == "max_output_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": self.incomplete_reason,
                        "has_reasoning_content": self.has_reasoning,
                        "tokens_in": self.tokens_in,
                        "tokens_out": self.tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "stream_incomplete" if not self.terminal else "content",
                    "has_reasoning_content": self.has_reasoning,
                    "tokens_in": self.tokens_in,
                    "tokens_out": self.tokens_out,
                },
            )
        stream_ended = not self.terminal
        truncated = self.status == "incomplete" or stream_ended
        return AdapterResponse(
            content=text,
            model_id=self.model_id,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            provider_request_id=self.provider_request_id,
            meta=_stream_meta(
                mode=mode,
                endpoint=endpoint,
                truncated=truncated,
                finish_reason=self.incomplete_reason
                or self.status
                or ("stream_ended" if stream_ended else None),
                request_id=self.provider_request_id,
            ),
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
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ) -> AdapterResponse:
        validate_request_params(self.settings, max_tokens)
        url = self.base_url.rstrip("/") + "/v1/messages"
        system = "\n".join(message["content"] for message in messages if message["role"] == "system")
        stream = on_delta is not None
        body: dict[str, Any] = {
            "model": model,
            "system": system,
            "messages": [message for message in messages if message["role"] != "system"],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        effort = normalized_reasoning_effort(self.settings)
        if effort:
            # Anthropic counts thinking inside max_tokens, so a thinking budget
            # of max_tokens - 1 leaves no room for the final answer.  Keep a
            # real answer reserve (at least 1024, up to 2000) and skip thinking
            # when the configured budget is too small to honour both.
            desired = {"low": 2000, "high": 8000, "max": 16000}[effort]
            answer_reserve = min(2000, max(1024, max_tokens // 2))
            budget = min(desired, max_tokens - answer_reserve)
            if budget >= 1024:
                body["thinking"] = {"type": "enabled", "budget_tokens": budget}
                body["temperature"] = 1.0
        headers = build_headers(self.settings, self.token, self.mode, anthropic=True)
        if stream:
            state = _AnthropicStream(model, on_delta)
            fallback = await post_stream(
                url,
                headers,
                body,
                timeout,
                "anthropic",
                deadline_limited=deadline_limited,
                max_bytes=self.settings.llm_stream_max_bytes or DEFAULT_MAX_STREAM_BYTES,
                on_frame=state.handle,
            )
            if fallback is not None:
                return self._parse_payload(fallback, model, on_delta=on_delta, stream_fallback=True)
            return state.finish(endpoint=url, mode=self.mode)
        data = await post_json(
            url,
            headers,
            body,
            timeout,
            "anthropic",
            deadline_limited=deadline_limited,
        )
        return self._parse_payload(data, model)

    def _parse_payload(
        self,
        data: dict[str, Any],
        request_model: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        stream_fallback: bool = False,
    ) -> AdapterResponse:
        usage = _usage(data)
        tokens_in = _token_count(usage, "input_tokens")
        tokens_out = _token_count(usage, "output_tokens")
        stop_reason = data.get("stop_reason")
        blocks = _blocks(data.get("content"))
        texts = [
            part["text"]
            for part in blocks
            if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip()
        ]
        content = "\n".join(texts) if texts else None
        has_reasoning = any(part.get("type") in ("thinking", "redacted_thinking") for part in blocks)
        if content is None:
            if stop_reason == "max_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": stop_reason,
                        "has_reasoning_content": has_reasoning,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "content",
                    "has_reasoning_content": has_reasoning,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                },
            )
        if on_delta is not None:
            on_delta(content)
        meta = {
            "mode": self.mode,
            "endpoint": self.base_url.rstrip("/") + "/v1/messages",
            "truncated": stop_reason == "max_tokens",
            "finish_reason": stop_reason,
            "streamed": on_delta is not None,
        }
        if stream_fallback:
            meta["stream_fallback"] = True
        return AdapterResponse(
            content=content,
            model_id=_model_id(data, request_model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=data.get("id"),
            meta=meta,
        )


class _AnthropicStream:
    """Accumulate Anthropic ``content_block_delta`` text events."""

    def __init__(self, request_model: str, on_delta: Callable[[str], None]) -> None:
        self.request_model = request_model
        self.on_delta = on_delta
        self.parts: list[str] = []
        self.model_id = request_model
        self.provider_request_id: str | None = None
        self.tokens_in = 0
        self.tokens_out = 0
        self.stop_reason: str | None = None
        self.has_reasoning = False
        self.terminal = False
        self._pending_separator = False
        self._text_seen = False

    def handle(self, frame: SSEFrame) -> None:
        raw = frame.data.strip()
        if not raw:
            return
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"}
            ) from exc
        if not isinstance(data, dict):
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame"})
        event = frame.event or data.get("type")
        if event == "error":
            raise _stream_error(data, self.tokens_in, self.tokens_out)
        if event == "message_start":
            message = data.get("message")
            if isinstance(message, dict):
                self._capture_message(message)
                self._consume_initial_content(message.get("content"))
        elif event == "content_block_start":
            block = data.get("content_block")
            if isinstance(block, dict):
                block_type = block.get("type")
                if block_type in ("thinking", "redacted_thinking"):
                    self.has_reasoning = True
                elif block_type == "text":
                    self._pending_separator = self._text_seen
                    text = block.get("text")
                    if isinstance(text, str) and text:
                        self._append_text(text)
        elif event == "content_block_delta":
            delta = data.get("delta")
            if isinstance(delta, dict):
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    text = delta.get("text")
                    if isinstance(text, str) and text:
                        self._append_text(text)
                elif delta_type in ("thinking_delta", "signature_delta"):
                    if delta_type == "thinking_delta":
                        self.has_reasoning = True
                elif isinstance(delta.get("thinking"), str) and delta["thinking"].strip():
                    self.has_reasoning = True
        elif event == "message_delta":
            delta = data.get("delta")
            if isinstance(delta, dict):
                stop_reason = delta.get("stop_reason")
                if isinstance(stop_reason, str) and stop_reason:
                    self.stop_reason = stop_reason
            usage = data.get("usage")
            if isinstance(usage, dict):
                self.tokens_out = _token_count(usage, "output_tokens")
        elif event == "message_stop":
            self.terminal = True

    def _capture_message(self, message: dict[str, Any]) -> None:
        if isinstance(message.get("id"), str):
            self.provider_request_id = message["id"]
        if message.get("model") is not None:
            self.model_id = _model_id(message, self.request_model)
        usage = message.get("usage")
        if isinstance(usage, dict):
            self.tokens_in = _token_count(usage, "input_tokens")
            self.tokens_out = _token_count(usage, "output_tokens")

    def _consume_initial_content(self, content: Any) -> None:
        for block in _blocks(content):
            block_type = block.get("type")
            if block_type in ("thinking", "redacted_thinking"):
                self.has_reasoning = True
            elif block_type == "text" and isinstance(block.get("text"), str) and block["text"]:
                self._append_text(block["text"])

    def _append_text(self, text: str) -> None:
        if self._pending_separator:
            self._pending_separator = False
            self._append("\n")
        self._text_seen = True
        self._append(text)

    def _append(self, text: str) -> None:
        self.parts.append(text)
        self.on_delta(text)

    def finish(self, *, endpoint: str, mode: str) -> AdapterResponse:
        text = "".join(self.parts)
        if not text.strip():
            if self.stop_reason == "max_tokens":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={
                        "reason": "output_truncated",
                        "finish_reason": self.stop_reason,
                        "has_reasoning_content": self.has_reasoning,
                        "tokens_in": self.tokens_in,
                        "tokens_out": self.tokens_out,
                    },
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={
                    "reason": "stream_incomplete" if not self.terminal else "content",
                    "has_reasoning_content": self.has_reasoning,
                    "tokens_in": self.tokens_in,
                    "tokens_out": self.tokens_out,
                },
            )
        stream_ended = not self.terminal
        truncated = self.stop_reason == "max_tokens" or stream_ended
        return AdapterResponse(
            content=text,
            model_id=self.model_id,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            provider_request_id=self.provider_request_id,
            meta=_stream_meta(
                mode=mode,
                endpoint=endpoint,
                truncated=truncated,
                finish_reason=self.stop_reason or ("stream_ended" if stream_ended else None),
                request_id=self.provider_request_id,
            ),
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
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ) -> AdapterResponse:
        stage = (mock_context or {}).get("stage", "paper_card")
        path = self.fixture_dir / f"{stage}.json"
        if not path.exists():
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", message=f"缺少回放 fixture: {path.name}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        if on_delta is not None:
            on_delta(content)
        return AdapterResponse(content=content, model_id=f"replay-{stage}", meta={"replay": True, "streamed": on_delta is not None})
