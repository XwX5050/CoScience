from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.adapters import AdapterResponse, AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter
from app.models import ModelCall


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        mode="live",
        llm_api_key="test-key",
        llm_base_url="https://provider.example/v1",
        llm_model="deepseek-v4.1-flash",
        llm_reasoning_effort="max",
    )


@pytest.fixture()
def ledger_runtime(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings)
    db.migrate()
    yield settings, db
    db.dispose()


def _response(*, content, reasoning: str, finish_reason: str) -> dict:
    return {
        "id": "chatcmpl-reasoning",
        "model": "deepseek-v4.1-flash",
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content, "reasoning_content": reasoning},
            }
        ],
        "usage": {"prompt_tokens": 5000, "completion_tokens": 4000},
    }


def _responses_response(*, text: str, status: str, reason: str | None = None) -> dict:
    payload = {
        "id": "resp-truncation",
        "model": "deepseek-v4.1-flash",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 5000, "output_tokens": 4000},
        "status": status,
    }
    if reason is not None:
        payload["incomplete_details"] = {"reason": reason}
    return payload


def _anthropic_response(*, text: str, stop_reason: str) -> dict:
    return {
        "id": "msg-truncation",
        "model": "deepseek-v4.1-flash",
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 5000, "output_tokens": 4000},
        "stop_reason": stop_reason,
    }


@pytest.mark.asyncio
async def test_reasoning_only_length_response_is_truncation_not_json(monkeypatch, tmp_path) -> None:
    calls = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        calls.append((url, body))
        return _response(content=None, reasoning="I am still reasoning, not a final JSON response", finish_reason="length")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["reason"] == "output_truncated"
    assert caught.value.detail["finish_reason"] == "length"
    assert caught.value.detail["has_reasoning_content"] is True
    assert caught.value.detail["tokens_in"] == 5000
    assert caught.value.detail["tokens_out"] == 4000
    assert len(calls) == 1, "truncated reasoning must not trigger another JSON-repair request"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "", "   "])
async def test_reasoning_is_never_used_as_the_final_answer(monkeypatch, tmp_path, content) -> None:
    async def fake_post(*args, **kwargs):
        return _response(content=content, reasoning="internal chain of thought", finish_reason="stop")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "content"


@pytest.mark.asyncio
async def test_final_content_is_preferred_over_reasoning(monkeypatch, tmp_path) -> None:
    expected = {"summary_sentences": []}

    async def fake_post(*args, **kwargs):
        return _response(
            content=json.dumps(expected),
            reasoning="internal chain of thought that is not valid JSON",
            finish_reason="stop",
        )

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert json.loads(response.content) == expected
    assert response.tokens_out == 4000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "expected_effort"),
    [
        ("paper_card", "low"),
        ("matrix", "low"),
        ("chat", "max"),
        ("understanding", "max"),
        ("materials", "max"),
        ("report", "max"),
        ("query_rewrite", "max"),
        ("verify", "max"),
    ],
)
async def test_gateway_lowers_reasoning_only_for_structured_analysis(monkeypatch, tmp_path, stage, expected_effort) -> None:
    from app.llm.gateway import ModelGateway

    bodies = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        bodies.append(body)
        return {
            "id": "chatcmpl-stage-effort",
            "model": "deepseek-v4.1-flash",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1},
        }

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    gateway = ModelGateway(settings, object(), "token")

    await gateway._request(
        [],
        mode="live",
        base_url=settings.llm_base_url,
        stage=stage,
        fault=None,
        timeout=1,
    )

    assert bodies[0]["reasoning_effort"] == expected_effort


@pytest.mark.asyncio
async def test_non_analysis_stage_keeps_an_empty_user_effort(monkeypatch, tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    bodies = []

    async def fake_post(url, headers, body, timeout, adapter, **kwargs):
        bodies.append(body)
        return {
            "id": "chatcmpl-empty-effort",
            "model": "deepseek-v4.1-flash",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
            "usage": {},
        }

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path).model_copy(update={"llm_reasoning_effort": ""})
    gateway = ModelGateway(settings, object(), "token")

    await gateway._request([], mode="live", base_url=settings.llm_base_url, stage="chat", fault=None, timeout=1)
    await gateway._request([], mode="live", base_url=settings.llm_base_url, stage="paper_card", fault=None, timeout=1)

    assert "reasoning_effort" not in bodies[0]
    assert bodies[1]["reasoning_effort"] == "low"


# ---------------------------------------------------------------------------
# truncated output metadata for every protocol (non-empty text included)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nonempty_chat_length_is_exposed_as_truncation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _response(content='{"summary_sentences": [', reasoning="", finish_reason="length")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.content == '{"summary_sentences": ['
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_completed_chat_response_is_not_truncated(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _response(content='{"ok": true}', reasoning="", finish_reason="stop")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.meta["truncated"] is False
    assert response.meta["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_nonempty_responses_max_output_tokens_is_exposed_as_truncation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_response(text='{"summary_sentences": [', status="incomplete", reason="max_output_tokens")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAIResponsesAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.content == '{"summary_sentences": ['
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "max_output_tokens"


@pytest.mark.asyncio
async def test_completed_responses_is_not_truncated(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_response(text='{"ok": true}', status="completed")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAIResponsesAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.meta["truncated"] is False
    assert response.meta["finish_reason"] == "completed"


@pytest.mark.asyncio
async def test_nonempty_anthropic_max_tokens_is_exposed_as_truncation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _anthropic_response(text='{"summary_sentences": [', stop_reason="max_tokens")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = AnthropicAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.content == '{"summary_sentences": ['
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "max_tokens"


@pytest.mark.asyncio
async def test_completed_anthropic_response_is_not_truncated(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _anthropic_response(text='{"ok": true}', stop_reason="end_turn")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = AnthropicAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert response.meta["truncated"] is False
    assert response.meta["finish_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_empty_responses_max_output_tokens_is_truncation_not_json(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_response(text="", status="incomplete", reason="max_output_tokens")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAIResponsesAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["finish_reason"] == "max_output_tokens"
    assert caught.value.detail["tokens_in"] == 5000
    assert caught.value.detail["tokens_out"] == 4000


@pytest.mark.asyncio
async def test_empty_responses_completed_is_still_a_schema_violation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _responses_response(text="", status="completed")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAIResponsesAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "content"


@pytest.mark.asyncio
async def test_thinking_only_anthropic_max_tokens_is_truncation_not_json(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return {
            "id": "msg-thinking-only",
            "model": "deepseek-v4.1-flash",
            "content": [{"type": "thinking", "thinking": "still reasoning"}],
            "usage": {"input_tokens": 5000, "output_tokens": 4000},
            "stop_reason": "max_tokens",
        }

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = AnthropicAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["finish_reason"] == "max_tokens"
    assert caught.value.detail["tokens_in"] == 5000
    assert caught.value.detail["tokens_out"] == 4000


@pytest.mark.asyncio
async def test_thinking_only_anthropic_end_turn_is_still_a_schema_violation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return {
            "id": "msg-thinking-only",
            "model": "deepseek-v4.1-flash",
            "content": [{"type": "thinking", "thinking": "internal thought"}],
            "usage": {"input_tokens": 5000, "output_tokens": 4000},
            "stop_reason": "end_turn",
        }

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = AnthropicAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)

    with pytest.raises(CoScienceError) as caught:
        await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)

    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "content"


# ---------------------------------------------------------------------------
# gateway stops truncated output before the JSON repair path
# ---------------------------------------------------------------------------


def _gateway(tmp_path, monkeypatch):
    from app.llm.gateway import ModelGateway

    gateway = ModelGateway(_settings(tmp_path), object(), "token")
    monkeypatch.setattr(gateway, "_write_call", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway, "_finish_call", lambda *args, **kwargs: None)
    return gateway


def _adapter_response(content: str, meta: dict) -> AdapterResponse:
    return AdapterResponse(
        content=content,
        model_id="deepseek-v4.1-flash",
        tokens_in=100,
        tokens_out=4000,
        meta=meta,
    )


@pytest.mark.asyncio
async def test_gateway_does_not_repeat_full_prompt_for_truncated_json(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    call = AsyncMock(
        return_value=_adapter_response(
            '{"summary_sentences": [', {"truncated": True, "finish_reason": "length"}
        )
    )
    monkeypatch.setattr(gateway, "_call_with_cancel", call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["stage"] == "paper_card"
    assert caught.value.detail["finish_reason"] == "length"
    assert call.await_count == 1


@pytest.mark.asyncio
async def test_gateway_stops_a_truncated_json_repair(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    call = AsyncMock(
        side_effect=[
            _adapter_response("not-json", {}),
            _adapter_response('{"summary_sentences": [', {"truncated": True, "finish_reason": "max_tokens"}),
        ]
    )
    monkeypatch.setattr(gateway, "_call_with_cancel", call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["finish_reason"] == "max_tokens"
    assert call.await_count == 2


@pytest.mark.asyncio
async def test_gateway_keeps_one_repair_for_ordinary_invalid_json(monkeypatch, tmp_path) -> None:
    gateway = _gateway(tmp_path, monkeypatch)
    call = AsyncMock(
        side_effect=[
            _adapter_response("not-json", {}),
            _adapter_response("{}", {}),
        ]
    )
    monkeypatch.setattr(gateway, "_call_with_cancel", call)

    data = await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj")

    assert call.await_count == 2
    assert {key: value for key, value in data.items() if key != "_meta"} == {}


# ---------------------------------------------------------------------------
# token usage from an adapter-level truncation reaches the model-call ledger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_truncation_tokens_are_written_to_the_ledger(monkeypatch, ledger_runtime) -> None:
    from app.llm.gateway import ModelGateway

    settings, db = ledger_runtime

    async def fake_post(*args, **kwargs):
        return _response(content="", reasoning="only reasoning, no final JSON", finish_reason="length")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    gateway = ModelGateway(settings, db, "token")

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj-ledger")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["tokens_in"] == 5000
    assert caught.value.detail["tokens_out"] == 4000
    assert caught.value.detail["attempts"] == 2
    with db.session() as session:
        rows = list(
            session.execute(select(ModelCall).where(ModelCall.project_id == "prj-ledger")).scalars()
        )
    assert len(rows) == 1
    assert (rows[0].state, rows[0].error_code) == ("failed", "MODEL_OUTPUT_TRUNCATED")
    # One bounded recovery was billed too: both attempts are in the ledger.
    assert (rows[0].tokens_in, rows[0].tokens_out) == (10000, 8000)


@pytest.mark.asyncio
async def test_nonempty_truncation_tokens_are_not_double_counted(monkeypatch, ledger_runtime) -> None:
    from app.llm.gateway import ModelGateway

    settings, db = ledger_runtime

    async def fake_post(*args, **kwargs):
        return _response(content='{"summary_sentences": [', reasoning="", finish_reason="length")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    gateway = ModelGateway(settings, db, "token")

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj-ledger")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert "tokens_in" not in caught.value.detail
    with db.session() as session:
        rows = list(
            session.execute(select(ModelCall).where(ModelCall.project_id == "prj-ledger")).scalars()
        )
    assert len(rows) == 1
    assert (rows[0].tokens_in, rows[0].tokens_out) == (5000, 4000)
