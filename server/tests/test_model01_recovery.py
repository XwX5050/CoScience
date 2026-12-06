"""MODEL01: reasoning-channel extraction, output budget and bounded recovery.

These tests pin four defects:

1. A provider may return the final text as content parts interleaved with
   reasoning parts, or after an empty text placeholder.  The adapters must find
   the non-empty answer text regardless of ordering and must never use
   reasoning as the answer.
2. Anthropic extended thinking consumed almost the whole ``max_tokens`` budget
   (``min(thinking_budget, max_tokens - 1)``), leaving one token for the answer.
3. A reasoning-only ``finish_reason=length`` response failed permanently even
   though one retry with a lower effort / larger budget can succeed.
4. Recovery must be bounded: exactly one retry, and a second truncation or any
   cancellation/timeout must remain terminal.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.config import Settings
from app.errors import CoScienceError
from app.llm.adapters import AdapterResponse, AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter
from app.llm.gateway import ModelGateway


def _settings(tmp_path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "log_dir": tmp_path / "logs",
        "mode": "live",
        "llm_api_key": "test-key",
        "llm_base_url": "https://provider.example/v1",
        "llm_model": "deepseek-v4.1-flash",
        "llm_reasoning_effort": "max",
    }
    values.update(overrides)
    return Settings(**values)


def _chat_envelope(*, content: Any, reasoning: str | None = None, finish_reason: str = "stop") -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-m01",
        "model": "deepseek-v4.1-flash",
        "choices": [{"finish_reason": finish_reason, "message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def _responses_envelope(*, output: list[dict[str, Any]], status: str = "completed", reason: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "resp-m01",
        "model": "deepseek-v4.1-flash",
        "output": output,
        "usage": {"input_tokens": 100, "output_tokens": 20},
        "status": status,
    }
    if reason is not None:
        payload["incomplete_details"] = {"reason": reason}
    return payload


def _anthropic_envelope(*, content: list[dict[str, Any]], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg-m01",
        "model": "deepseek-v4.1-flash",
        "content": content,
        "usage": {"input_tokens": 100, "output_tokens": 20},
        "stop_reason": stop_reason,
    }


# ---------------------------------------------------------------------------
# final-text channel: content parts before/after reasoning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        [
            {"type": "reasoning", "text": "internal chain of thought"},
            {"type": "text", "text": "你好！"},
        ],
        [
            {"type": "text", "text": "你好！"},
            {"type": "reasoning", "text": "internal chain of thought"},
        ],
    ],
)
async def test_openai_chat_reads_text_parts_on_either_side_of_reasoning(monkeypatch, tmp_path, content) -> None:
    async def fake_post(*args, **kwargs):
        return _chat_envelope(content=content, reasoning="internal chain of thought")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = OpenAICompatAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    response = await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    assert response.content == "你好！"


@pytest.mark.asyncio
async def test_openai_chat_never_uses_reasoning_parts_as_the_answer(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _chat_envelope(content=[{"type": "reasoning", "text": "internal only"}], reasoning="internal only")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = OpenAICompatAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "你好"}],
            "deepseek-v4.1-flash",
            temperature=0.0,
            max_tokens=4000,
            timeout=1,
            plain_text=True,
        )

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "content"
    assert caught.value.detail["has_reasoning_content"] is True
    assert (caught.value.detail["tokens_in"], caught.value.detail["tokens_out"]) == (100, 20)


@pytest.mark.asyncio
async def test_openai_responses_skips_empty_placeholder_and_reads_later_text(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_envelope(
            output=[
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal"}]},
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": ""},
                        {"type": "output_text", "text": "你好！"},
                    ],
                },
            ]
        )

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = OpenAIResponsesAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    response = await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    assert response.content == "你好！"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        [
            {"type": "message", "content": [{"type": "output_text", "text": "你好！"}]},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal"}]},
        ],
        [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "你好！"}]},
        ],
    ],
)
async def test_openai_responses_reads_text_on_either_side_of_reasoning(monkeypatch, tmp_path, output) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_envelope(output=output)

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = OpenAIResponsesAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    response = await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    assert response.content == "你好！"


@pytest.mark.asyncio
async def test_openai_responses_reasoning_only_stop_is_marked_as_reasoning_only(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_envelope(
            output=[{"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal"}]}]
        )

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = OpenAIResponsesAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            [{"role": "user", "content": "你好"}],
            "deepseek-v4.1-flash",
            temperature=0.0,
            max_tokens=4000,
            timeout=1,
            plain_text=True,
        )

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["has_reasoning_content"] is True
    assert (caught.value.detail["tokens_in"], caught.value.detail["tokens_out"]) == (100, 20)


@pytest.mark.asyncio
async def test_anthropic_skips_empty_text_placeholder_and_reads_later_text(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _anthropic_envelope(
            content=[
                {"type": "text", "text": ""},
                {"type": "thinking", "thinking": "internal"},
                {"type": "text", "text": "你好！"},
            ]
        )

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = AnthropicAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    response = await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    assert response.content == "你好！"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        [{"type": "thinking", "thinking": "internal"}, {"type": "text", "text": "你好！"}],
        [{"type": "text", "text": "你好！"}, {"type": "thinking", "thinking": "internal"}],
    ],
)
async def test_anthropic_reads_text_on_either_side_of_thinking(monkeypatch, tmp_path, content) -> None:
    async def fake_post(*args, **kwargs):
        return _anthropic_envelope(content=content)

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = AnthropicAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    response = await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    assert response.content == "你好！"


# ---------------------------------------------------------------------------
# output budget: thinking must leave room for the final answer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_thinking_budget_leaves_room_for_the_answer(monkeypatch, tmp_path) -> None:
    bodies: list[dict[str, Any]] = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        bodies.append(body)
        return _anthropic_envelope(content=[{"type": "text", "text": "回答正文"}])

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = AnthropicAdapter(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    body = bodies[0]
    assert body["thinking"]["type"] == "enabled"
    budget = body["thinking"]["budget_tokens"]
    assert body["max_tokens"] == 4000
    assert budget >= 1024
    assert body["max_tokens"] - budget >= 2000, "thinking must not consume the whole answer budget"


@pytest.mark.asyncio
async def test_anthropic_high_effort_at_a_large_budget_keeps_the_existing_contract(monkeypatch, tmp_path) -> None:
    bodies: list[dict[str, Any]] = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        bodies.append(body)
        return _anthropic_envelope(content=[{"type": "text", "text": "回答正文"}])

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path, llm_reasoning_effort="high")
    adapter = AnthropicAdapter(settings, "token", mode="live", base_url="https://provider.example/v1")

    await adapter.complete(
        [{"role": "user", "content": "问题"}],
        settings.llm_model,
        temperature=0.0,
        max_tokens=10000,
        timeout=1,
        plain_text=True,
    )

    assert bodies[0]["thinking"]["budget_tokens"] == 8000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_cls", "protocol", "envelope"),
    [
        (OpenAICompatAdapter, "openai-chat", lambda: _chat_envelope(content="你好！")),
        (
            OpenAIResponsesAdapter,
            "openai-responses",
            lambda: _responses_envelope(
                output=[{"type": "message", "content": [{"type": "output_text", "text": "你好！"}]}]
            ),
        ),
        (AnthropicAdapter, "anthropic", lambda: _anthropic_envelope(content=[{"type": "text", "text": "你好！"}])),
    ],
)
async def test_plain_text_mode_does_not_request_a_json_response_format(
    monkeypatch, tmp_path, adapter_cls, protocol, envelope
) -> None:
    bodies: list[dict[str, Any]] = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        bodies.append(body)
        return envelope()

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    adapter = adapter_cls(_settings(tmp_path), "token", mode="live", base_url="https://provider.example/v1")

    await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
        plain_text=True,
    )

    body = bodies[0]
    assert "response_format" not in body
    assert body.get("text") != {"format": {"type": "json_object"}}
    # The default (JSON) path must stay unchanged.
    bodies.clear()
    await adapter.complete(
        [{"role": "user", "content": "你好"}],
        "deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=4000,
        timeout=1,
    )
    if adapter_cls is OpenAICompatAdapter:
        assert bodies[0]["response_format"] == {"type": "json_object"}
    elif adapter_cls is OpenAIResponsesAdapter:
        assert bodies[0]["text"] == {"format": {"type": "json_object"}}


# ---------------------------------------------------------------------------
# gateway complete_text: one bounded recovery, then explicit terminal
# ---------------------------------------------------------------------------


def _gateway(tmp_path, monkeypatch, **overrides: Any) -> ModelGateway:
    gateway = ModelGateway(_settings(tmp_path, **overrides), object(), "token")
    monkeypatch.setattr(gateway, "_write_call", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway, "_finish_call", lambda *args, **kwargs: None)
    return gateway


def _text_response(text: str, *, truncated: bool = False, tokens_in: int = 0, tokens_out: int = 0) -> AdapterResponse:
    return AdapterResponse(
        content=text,
        model_id="deepseek-v4.1-flash",
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        meta={"truncated": truncated, "finish_reason": "length" if truncated else "stop"},
    )


@pytest.mark.asyncio
async def test_text_truncation_recovers_once_with_lower_effort_and_larger_budget(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise CoScienceError(
                "MODEL_OUTPUT_TRUNCATED",
                detail={"has_reasoning_content": True, "tokens_in": 100, "tokens_out": 4000},
            )
        return _text_response("你好！我是 CoScience。", tokens_in=50, tokens_out=20)

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert data["text"] == "你好！我是 CoScience。"
    assert data["truncated"] is False
    assert len(calls) == 2
    first, second = calls[0]["settings"], calls[1]["settings"]
    assert first.llm_reasoning_effort == "max"
    assert second.llm_reasoning_effort == "high"
    assert second.llm_max_output_tokens > first.llm_max_output_tokens
    assert data["_meta"]["tokens_in"] == 150
    assert data["_meta"]["tokens_out"] == 4020


@pytest.mark.asyncio
async def test_text_second_truncation_is_terminal_and_bounded(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"has_reasoning_content": True})

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["attempts"] == 2
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_text_nonempty_truncation_is_retried_once(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _text_response("半句回答", truncated=True)
        return _text_response("完整回答")

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert data["text"] == "完整回答"
    assert data["truncated"] is False
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_text_second_nonempty_truncation_returns_explicit_partial(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        return _text_response("仍然不完整", truncated=True)

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert data["text"] == "仍然不完整"
    assert data["truncated"] is True
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    ["CANCELLED", "MODEL_TIMEOUT", "DEADLINE_EXCEEDED"],
)
async def test_text_failures_other_than_missing_output_are_not_retried(monkeypatch, tmp_path, code) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError(code, detail={"reason": "content", "has_reasoning_content": True})

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert caught.value.code == code
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_text_non_reasoning_schema_violation_is_not_retried(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "content"})

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_text_reasoning_only_stop_recovers_once(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={"reason": "content", "has_reasoning_content": True},
            )
        return _text_response("你好！我是 CoScience。")

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert data["text"] == "你好！我是 CoScience。"
    assert data["attempts"] == 2
    assert len(calls) == 2
    assert calls[1]["settings"].llm_reasoning_effort == "high"


@pytest.mark.asyncio
async def test_text_second_reasoning_only_stop_is_terminal(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            detail={"reason": "content", "has_reasoning_content": True},
        )

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["attempts"] == 2
    assert "思考过程" in caught.value.message
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_text_unwraps_a_mock_json_text_envelope(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch, mode="mock")

    async def fake_call(messages, **kwargs):
        return _text_response(json.dumps({"text": "你好！"}, ensure_ascii=False))

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")
    assert data["text"] == "你好！"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        '{"text": "供应商原文"}',
        '"供应商原文"',
    ],
)
async def test_live_text_is_returned_verbatim_without_envelope_unwrapping(monkeypatch, tmp_path, raw: str) -> None:
    gateway = _gateway(tmp_path, monkeypatch)

    async def fake_call(messages, **kwargs):
        return _text_response(raw)

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj")
    assert data["text"] == raw


# ---------------------------------------------------------------------------
# JSON research path: reasoning-only truncation also gets one bounded retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_json_reasoning_truncation_retries_once_with_lower_effort(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise CoScienceError(
                "MODEL_OUTPUT_TRUNCATED",
                detail={"has_reasoning_content": True, "tokens_in": 100, "tokens_out": 4000},
            )
        return AdapterResponse(
            content=json.dumps({"statements": [], "answer_status": "answered"}),
            model_id="deepseek-v4.1-flash",
            tokens_in=50,
            tokens_out=20,
        )

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_json(stage="chat", payload={"question": "P1"}, alias_map={}, project_id="prj")

    assert data["statements"] == []
    assert len(calls) == 2
    assert calls[0]["settings"].llm_reasoning_effort == "max"
    assert calls[1]["settings"].llm_reasoning_effort == "high"


@pytest.mark.asyncio
async def test_json_reasoning_only_stop_recovers_once(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={"reason": "content", "has_reasoning_content": True},
            )
        return AdapterResponse(
            content=json.dumps({"statements": [], "answer_status": "answered"}),
            model_id="deepseek-v4.1-flash",
        )

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    data = await gateway.complete_json(stage="chat", payload={"question": "P1"}, alias_map={}, project_id="prj")

    assert data["statements"] == []
    assert len(calls) == 2
    assert calls[1]["settings"].llm_reasoning_effort == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["CANCELLED", "MODEL_TIMEOUT", "DEADLINE_EXCEEDED"])
async def test_json_failures_other_than_truncation_are_not_retried(monkeypatch, tmp_path, code) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError(code)

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="chat", payload={"question": "P1"}, alias_map={}, project_id="prj")

    assert caught.value.code == code
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_json_second_truncation_is_terminal(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    calls: list[dict[str, Any]] = []

    async def fake_call(messages, **kwargs):
        calls.append(kwargs)
        raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"has_reasoning_content": True})

    monkeypatch.setattr(gateway, "_call_with_cancel", fake_call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="chat", payload={"question": "P1"}, alias_map={}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["attempts"] == 2
    assert len(calls) == 2
