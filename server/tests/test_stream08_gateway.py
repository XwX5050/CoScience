"""STREAM08: gateway-level live streaming, truncation and cancellation."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from sqlalchemy import select

from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.llm.streaming import StatementTextStream
from app.models import ModelCall
from tests.test_stream08_helpers import (
    FakeStreamProvider,
    ProviderReply,
    answer_payload,
    live_settings,
    split_json,
    stream_json_answer,
)


@pytest.fixture()
def provider():
    state: dict[str, Any] = {"reply": ProviderReply()}
    server = FakeStreamProvider(lambda record: state["reply"])
    server.state = state  # type: ignore[attr-defined]
    try:
        yield server
    finally:
        server.close()


@pytest.fixture()
def runtime(tmp_path, provider):
    settings = live_settings(tmp_path, provider.url + "/v1")
    database = Database(settings)
    database.migrate()
    gateway = ModelGateway(settings, database, "token")
    try:
        yield gateway, database
    finally:
        database.dispose()


def _calls(database: Database) -> list[ModelCall]:
    with database.session() as session:
        return list(session.execute(select(ModelCall)).scalars().all())


@pytest.mark.asyncio
async def test_complete_text_streams_before_the_last_segment(runtime, provider) -> None:
    gateway, database = runtime
    provider.state["reply"] = ProviderReply(
        frames=stream_json_answer(chunks=["你好", "！我是", " CoScience。"]),
        delay_between_frames=0.15,
    )
    deltas: list[str] = []
    times: list[float] = []

    def collect(fragment: str) -> None:
        deltas.append(fragment)
        times.append(time.monotonic())

    data = await gateway.complete_text(
        stage="chat_text",
        payload={"question": "你好"},
        project_id="prj_stream",
        on_text_delta=collect,
    )

    assert data["text"] == "你好！我是 CoScience。"
    assert deltas == ["你好", "！我是", " CoScience。"]
    assert provider.finished_at is not None
    assert times[0] < provider.finished_at
    request = provider.requests[0]["json"]
    assert request["stream"] is True
    assert request["messages"][-1]["content"] == "你好"
    assert data["_meta"]["provider_mode"] == "live"
    rows = _calls(database)
    assert len(rows) == 1 and rows[0].state == "succeeded"


@pytest.mark.asyncio
async def test_complete_json_streams_raw_fragments_then_parses(runtime, provider) -> None:
    gateway, database = runtime
    payload = answer_payload()
    fragments = split_json(payload, 11)
    provider.state["reply"] = ProviderReply(frames=stream_json_answer(chunks=fragments))
    raw: list[str] = []
    data = await gateway.complete_json(
        stage="chat",
        payload={"question": "主要结论是什么？", "evidence": [{"alias": "E1", "text": "本研究共有 96 名参与者。"}]},
        alias_map={"E1": "EV-STREAM08"},
        project_id="prj_stream",
        on_text_delta=raw.append,
    )
    assert json.loads("".join(raw)) == payload
    assert data["statements"] == payload["statements"]
    assert provider.requests[0]["json"]["stream"] is True
    assert len(_calls(database)) == 1


@pytest.mark.asyncio
async def test_truncation_after_partial_stream_is_terminal_without_retry(runtime, provider) -> None:
    gateway, _database = runtime
    payload = answer_payload()
    provider.state["reply"] = ProviderReply(
        frames=stream_json_answer(chunks=split_json(payload, 20)[:3], finish_reason="length")
    )
    raw: list[str] = []
    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="chat",
            payload={"question": "q"},
            alias_map={"E1": "EV-STREAM08"},
            project_id="prj_stream",
            on_text_delta=raw.append,
        )
    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert raw, "the partial answer must have been visible before the terminal error"
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_reasoning_only_truncation_retries_once_without_visible_text(runtime, provider) -> None:
    gateway, _database = runtime
    replies = [
        ProviderReply(
            frames=[
                (
                    None,
                    {
                        "id": "chatcmpl-reasoning",
                        "model": "fake-model",
                        "choices": [{"index": 0, "delta": {"reasoning_content": "still thinking"}, "finish_reason": "length"}],
                        "usage": {"prompt_tokens": 30, "completion_tokens": 4000},
                    },
                ),
                (None, "[DONE]"),
            ]
        ),
        ProviderReply(frames=stream_json_answer(chunks=split_json(answer_payload(), 40))),
    ]

    def respond(_record):
        return replies.pop(0) if len(replies) > 1 else replies[0]

    provider.server.responder = respond
    raw: list[str] = []
    data = await gateway.complete_json(
        stage="chat",
        payload={"question": "q"},
        alias_map={"E1": "EV-STREAM08"},
        project_id="prj_stream",
        on_text_delta=raw.append,
    )
    assert data["statements"]
    assert len(provider.requests) == 2


@pytest.mark.asyncio
async def test_cancel_mid_stream_stops_the_request_and_keeps_partial_tokens(runtime, provider) -> None:
    gateway, database = runtime
    provider.state["reply"] = ProviderReply(
        frames=stream_json_answer(chunks=["第一段", "第二段", "第三段", "第四段", "第五段"]),
        delay_between_frames=0.25,
    )
    cancel_event = asyncio.Event()
    deltas: list[str] = []

    def collect(fragment: str) -> None:
        deltas.append(fragment)
        cancel_event.set()

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_text(
            stage="chat_text",
            payload={"question": "你好"},
            project_id="prj_stream",
            cancel_event=cancel_event,
            on_text_delta=collect,
        )
    assert caught.value.code == "CANCELLED"
    assert deltas == ["第一段"]
    rows = _calls(database)
    assert len(rows) == 1
    assert rows[0].state == "cancelled"
    assert rows[0].tokens_in + rows[0].tokens_out >= 0


@pytest.mark.asyncio
async def test_stream_disabled_keeps_the_non_streaming_request(runtime, provider) -> None:
    gateway, _database = runtime
    gateway.settings = gateway.settings.model_copy(update={"llm_stream_enabled": False})
    provider.state["reply"] = ProviderReply(
        json_body={
            "id": "chat-1",
            "model": "fake-model",
            "choices": [{"message": {"content": "整段回答"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
    )
    deltas: list[str] = []
    data = await gateway.complete_text(
        stage="chat_text",
        payload={"question": "你好"},
        project_id="prj_stream",
        on_text_delta=deltas.append,
    )
    assert data["text"] == "整段回答"
    assert deltas == ["整段回答"]
    assert provider.requests[0]["json"]["stream"] is False


@pytest.mark.asyncio
async def test_json_reset_is_called_before_a_repair_request(runtime, provider) -> None:
    gateway, _database = runtime
    replies = [
        ProviderReply(frames=stream_json_answer(chunks=["not-json", " at all"])),
        ProviderReply(frames=stream_json_answer(chunks=split_json(answer_payload(), 40))),
    ]

    def respond(_record):
        return replies.pop(0) if len(replies) > 1 else replies[0]

    provider.server.responder = respond
    resets: list[bool] = []
    data = await gateway.complete_json(
        stage="chat",
        payload={"question": "q"},
        alias_map={"E1": "EV-STREAM08"},
        project_id="prj_stream",
        on_text_delta=lambda _text: None,
        on_text_reset=lambda: resets.append(True),
    )
    assert data["statements"]
    assert resets == [True]
    assert len(provider.requests) == 2


# ---------------------------------------------------------------------------
# P2-1: retry guard tracks *visible* text, not raw (possibly blank) fragments
# ---------------------------------------------------------------------------


def _chat_delta(delta: dict[str, Any], finish: str | None = None, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "chatcmpl-retry",
        "model": "fake-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


@pytest.mark.asyncio
async def test_blank_stream_then_reasoning_truncation_still_recovers_for_text(runtime, provider) -> None:
    gateway, _database = runtime
    replies = [
        ProviderReply(
            frames=[
                (None, _chat_delta({"reasoning_content": "hidden thinking", "content": " "})),
                (None, _chat_delta({}, "length", {"prompt_tokens": 5, "completion_tokens": 4000})),
                (None, "[DONE]"),
            ]
        ),
        ProviderReply(frames=stream_json_answer(chunks=["完整回答"])),
    ]

    def respond(_record):
        return replies.pop(0) if len(replies) > 1 else replies[0]

    provider.server.responder = respond
    accumulated: list[str] = []
    resets: list[bool] = []

    def on_delta(fragment: str) -> bool:
        accumulated.append(fragment)
        return bool("".join(accumulated).strip())

    data = await gateway.complete_text(
        stage="chat_text",
        payload={"question": "你好"},
        project_id="prj_stream",
        on_text_delta=on_delta,
        on_text_reset=lambda: resets.append(True),
    )

    assert data["text"] == "完整回答"
    assert data["attempts"] == 2
    assert len(provider.requests) == 2
    assert resets == [True]
    assert accumulated[0] == " "


@pytest.mark.asyncio
async def test_blank_stream_then_reasoning_truncation_still_recovers_for_json(runtime, provider) -> None:
    gateway, _database = runtime
    replies = [
        ProviderReply(
            frames=[
                (None, _chat_delta({"reasoning_content": "hidden thinking", "content": "   "})),
                (None, _chat_delta({}, "length", {"prompt_tokens": 5, "completion_tokens": 4000})),
                (None, "[DONE]"),
            ]
        ),
        ProviderReply(frames=stream_json_answer(chunks=split_json(answer_payload(), 40))),
    ]

    def respond(_record):
        return replies.pop(0) if len(replies) > 1 else replies[0]

    provider.server.responder = respond
    stream = StatementTextStream()
    resets: list[bool] = []

    def on_delta(fragment: str) -> bool:
        stream.feed(fragment)
        return bool(stream.text.strip())

    def reset() -> None:
        stream.reset()
        resets.append(True)

    data = await gateway.complete_json(
        stage="chat",
        payload={"question": "q"},
        alias_map={"E1": "EV-STREAM08"},
        project_id="prj_stream",
        on_text_delta=on_delta,
        on_text_reset=reset,
    )

    assert data["statements"]
    assert data["_meta"]["attempts"] == 2
    assert len(provider.requests) == 2
    assert resets == [True]


@pytest.mark.asyncio
async def test_visible_statement_text_then_truncation_does_not_retry(runtime, provider) -> None:
    gateway, _database = runtime
    provider.state["reply"] = ProviderReply(
        frames=[
            (None, _chat_delta({"content": '{"statements":[{"text":"第一段"}'})),
            (None, _chat_delta({}, "length")),
            (None, "[DONE]"),
        ]
    )
    stream = StatementTextStream()
    resets: list[bool] = []

    def reset() -> None:
        stream.reset()
        resets.append(True)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(
            stage="chat",
            payload={"question": "q"},
            alias_map={"E1": "EV-STREAM08"},
            project_id="prj_stream",
            on_text_delta=lambda fragment: (stream.feed(fragment), bool(stream.text.strip()))[1],
            on_text_reset=reset,
        )
    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert stream.text == "第一段"
    assert len(provider.requests) == 1
    assert resets == []
