"""STREAM08: segmented provider answers must arrive incrementally.

Every test here uses a real loopback HTTP server that writes SSE frames in
awkward byte chunks (including a UTF-8 character split across two writes), so
the adapter must be correct at the network boundary rather than only at the
JSON-object boundary.  All three live protocols are covered, and reasoning
channels are explicitly distinguished from answer text.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from app.config import Settings
from app.errors import CoScienceError
from app.llm.adapters import AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter
from app.llm.streaming import SSEDecoder, StatementTextStream


class _Provider(BaseHTTPRequestHandler):
    """A scripted SSE supplier.

    ``server.script`` is a list of ``(event_name, data, delay)`` tuples.  Each
    frame is written in three separate socket writes and the label may contain
    a UTF-8 character split across writes, proving that network chunks are not
    character boundaries.
    """

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length)
        self.server.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "json": json.loads(raw),
            }
        )
        if self.server.json_fallback is not None:
            payload = json.dumps(self.server.json_fallback, ensure_ascii=False).encode()
            self._write_payload(200, payload, self.server.content_type or "application/json")
            return
        if self.server.status != 200:
            payload = json.dumps(self.server.error_payload, ensure_ascii=False).encode()
            self._write_payload(
                self.server.status, payload, self.server.content_type or "application/json"
            )
            return

        self.send_response(200)
        self.send_header("Content-Type", self.server.content_type or "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for event_name, data, delay in self.server.script:
                if delay:
                    threading.Event().wait(delay)
                text = ""
                if event_name:
                    text += f"event: {event_name}\n"
                text += f"data: {data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)}\n\n"
                raw_frame = text.encode("utf-8")
                # Deliberately split in the middle of a multi-byte character
                # when the frame contains Chinese text.
                cut = max(1, len(raw_frame) // 3)
                for piece in (raw_frame[:cut], raw_frame[cut:-1], raw_frame[-1:]):
                    if piece:
                        self.wfile.write(piece)
                        self.wfile.flush()
            self.server.finished_at = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            self.server.client_disconnected = True
        finally:
            self.close_connection = True

    def _write_payload(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if self.server.omit_content_length:
            self.send_header("Connection", "close")
        else:
            self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            if not self.server.slow_body:
                self.wfile.write(payload)
                self.server.finished_at = time.monotonic()
                return
            chunk_size = max(1, len(payload) // 10)
            for offset in range(0, len(payload), chunk_size):
                self.wfile.write(payload[offset : offset + chunk_size])
                self.wfile.flush()
                threading.Event().wait(self.server.body_delay)
            self.server.finished_at = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            self.server.client_disconnected = True
        finally:
            self.close_connection = True

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture()
def provider():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    server.script = []
    server.json_fallback = None
    server.requests = []
    server.status = 200
    server.error_payload = {"error": {"message": "boom"}}
    server.finished_at = None
    server.client_disconnected = False
    server.content_type = None
    server.omit_content_length = False
    server.slow_body = False
    server.body_delay = 0.1
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _settings(tmp_path, provider, protocol: str, *, max_bytes: int | None = None) -> Settings:
    base = provider.url + ("/v1" if protocol != "anthropic" else "")
    settings = Settings(
        mode="live",
        llm_protocol=protocol,
        llm_base_url=base,
        llm_api_key="secret-key",
        llm_model="test-model",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        llm_timeout_seconds=10.0,
    )
    if max_bytes is not None:
        settings = settings.model_copy(update={"llm_stream_max_bytes": max_bytes})
    return settings


def _messages() -> list[dict[str, str]]:
    return [{"role": "system", "content": "rule"}, {"role": "user", "content": "question"}]


def _chat_chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
    payload = {
        "id": "chatcmpl-stream",
        "model": "test-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# OpenAI Chat Completions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_chat_stream_emits_answer_text_not_reasoning(tmp_path, provider) -> None:
    provider.script = [
        (None, _chat_chunk({"reasoning_content": "internal thinking"}), 0),
        (None, _chat_chunk({"content": "第一段"}), 0),
        (None, _chat_chunk({"content": "，第二段"}), 0),
        (None, _chat_chunk({}, "stop", usage={"prompt_tokens": 9, "completion_tokens": 4}), 0),
        (None, "[DONE]", 0),
    ]
    adapter = OpenAICompatAdapter(_settings(tmp_path, provider, "openai-chat"), "token", mode="live", base_url=provider.url + "/v1")
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append
    )

    request = provider.requests[0]["json"]
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}
    assert deltas == ["第一段", "，第二段"]
    assert response.content == "第一段，第二段"
    assert "internal thinking" not in response.content
    assert response.tokens_in == 9 and response.tokens_out == 4
    assert response.model_id == "test-model"
    assert response.meta["streamed"] is True
    assert response.meta["truncated"] is False


@pytest.mark.asyncio
async def test_openai_chat_stream_marks_length_finish_as_truncated(tmp_path, provider) -> None:
    provider.script = [
        (None, _chat_chunk({"content": "只有前半段"}), 0),
        (None, _chat_chunk({}, "length"), 0),
        (None, "[DONE]", 0),
    ]
    adapter = OpenAICompatAdapter(_settings(tmp_path, provider, "openai-chat"), "token", mode="live", base_url=provider.url + "/v1")
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append
    )
    assert response.content == "只有前半段"
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_openai_chat_stream_falls_back_when_provider_ignores_stream(tmp_path, provider) -> None:
    provider.json_fallback = {
        "id": "chat-1",
        "model": "test-model",
        "choices": [{"message": {"content": "整段回答"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    adapter = OpenAICompatAdapter(_settings(tmp_path, provider, "openai-chat"), "token", mode="live", base_url=provider.url + "/v1")
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append
    )
    assert response.content == "整段回答"
    assert deltas == ["整段回答"]
    assert response.meta["streamed"] is True
    assert response.meta["stream_fallback"] is True


# ---------------------------------------------------------------------------
# OpenAI Responses
# ---------------------------------------------------------------------------


def _responses_event(event: str, data: dict[str, Any]) -> tuple[str, dict[str, Any], float]:
    return (event, {"type": event, **data}, 0)


@pytest.mark.asyncio
async def test_openai_responses_stream_extracts_output_text(tmp_path, provider) -> None:
    provider.script = [
        _responses_event("response.created", {"response": {"id": "resp-1", "model": "test-model", "status": "in_progress"}}),
        _responses_event("response.output_item.added", {"item": {"type": "reasoning", "id": "rs-1"}}),
        _responses_event("response.reasoning_summary_text.delta", {"delta": "let me think"}),
        _responses_event("response.output_text.delta", {"delta": "研究"}),
        _responses_event("response.output_text.delta", {"delta": "结论"}),
        _responses_event(
            "response.completed",
            {
                "response": {
                    "id": "resp-1",
                    "model": "test-model",
                    "status": "completed",
                    "usage": {"input_tokens": 12, "output_tokens": 6},
                }
            },
        ),
    ]
    adapter = OpenAIResponsesAdapter(
        _settings(tmp_path, provider, "openai-responses"), "token", mode="live", base_url=provider.url + "/v1"
    )
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append
    )
    assert provider.requests[0]["json"]["stream"] is True
    assert deltas == ["研究", "结论"]
    assert response.content == "研究结论"
    assert "let me think" not in response.content
    assert response.tokens_in == 12 and response.tokens_out == 6
    assert response.meta["truncated"] is False
    assert response.meta["streamed"] is True


@pytest.mark.asyncio
async def test_openai_responses_incomplete_is_truncated(tmp_path, provider) -> None:
    provider.script = [
        _responses_event("response.output_text.delta", {"delta": "部分"}),
        _responses_event(
            "response.incomplete",
            {
                "response": {
                    "id": "resp-2",
                    "model": "test-model",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "usage": {"input_tokens": 5, "output_tokens": 9},
                }
            },
        ),
    ]
    adapter = OpenAIResponsesAdapter(
        _settings(tmp_path, provider, "openai-responses"), "token", mode="live", base_url=provider.url + "/v1"
    )
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=[].append
    )
    assert response.content == "部分"
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "max_output_tokens"


# ---------------------------------------------------------------------------
# Anthropic Messages
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_stream_extracts_text_and_joins_blocks(tmp_path, provider) -> None:
    provider.script = [
        ("message_start", {"type": "message_start", "message": {"id": "msg-1", "model": "test-model", "usage": {"input_tokens": 7}}}, 0),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}, 0),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hidden"}}, 0),
        ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}, 0),
        ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "第一段"}}, 0),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}, 0),
        ("content_block_start", {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}}, 0),
        ("content_block_delta", {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "第二段"}}, 0),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}}, 0),
        ("message_stop", {"type": "message_stop"}, 0),
    ]
    adapter = AnthropicAdapter(_settings(tmp_path, provider, "anthropic"), "token", mode="live", base_url=provider.url)
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append
    )
    assert provider.requests[0]["json"]["stream"] is True
    assert response.content == "第一段\n第二段"
    assert "hidden" not in response.content
    assert response.tokens_in == 7 and response.tokens_out == 4
    assert response.meta["truncated"] is False


@pytest.mark.asyncio
async def test_anthropic_stream_max_tokens_is_truncated(tmp_path, provider) -> None:
    provider.script = [
        ("message_start", {"type": "message_start", "message": {"id": "msg-2", "model": "test-model", "usage": {"input_tokens": 7}}}, 0),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, 0),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "半段"}}, 0),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 2}}, 0),
        ("message_stop", {"type": "message_stop"}, 0),
    ]
    adapter = AnthropicAdapter(_settings(tmp_path, provider, "anthropic"), "token", mode="live", base_url=provider.url)
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=[].append
    )
    assert response.content == "半段"
    assert response.meta["truncated"] is True


# ---------------------------------------------------------------------------
# shared SSE decoder and incremental answer extraction
# ---------------------------------------------------------------------------


def test_sse_decoder_handles_crlf_multiline_and_split_utf8() -> None:
    decoder = SSEDecoder()
    first = 'event: response.output_text.delta\r\ndata: {"delta":"你好"}\r\n\r\n'.encode()
    second = b"data: line-one\ndata: line-two\n\n"
    split = first.index("你".encode()) + 1  # inside the three-byte character
    frames = decoder.feed(first[:split]) + decoder.feed(first[split:] + second)
    frames += decoder.close()
    assert [(frame.event, frame.data) for frame in frames] == [
        ("response.output_text.delta", '{"delta":"你好"}'),
        (None, "line-one\nline-two"),
    ]


def _statement_json() -> tuple[dict[str, Any], list[str]]:
    texts = [
        '第一句包含“引号”、反斜杠 \\ 与换行\n第二行。',
        "第二句有表情 😀 和数字 42。",
        '第三句有制表符\t结束。',
    ]
    payload = {
        "schema_version": "1.0",
        "answer_status": "answered",
        "statements": [
            {"text": texts[0], "evidence_ids": ["E2"], "statement_type": "direct"},
            {"text": texts[1], "evidence_ids": ["E1"]},
            {"text": texts[2], "evidence_ids": ["E1", "E2"]},
        ],
        "uncertainties": ["这里不是正文"],
        "notes": [{"text": "也不应当显示"}],
    }
    return payload, texts


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 64])
def test_statement_text_stream_matches_complete_json_for_any_chunking(chunk_size: int) -> None:
    payload, texts = _statement_json()
    raw = json.dumps(payload, ensure_ascii=False)
    pieces: list[str] = []
    stream = StatementTextStream(pieces.append)
    for offset in range(0, len(raw), chunk_size):
        stream.feed(raw[offset : offset + chunk_size])
    stream.finish()
    assert "".join(pieces) == "\n".join(texts)
    assert stream.text == "\n".join(texts)


def test_statement_text_stream_decodes_unicode_escapes_split_inside_escape() -> None:
    raw = '{"statements":[{"text":"\\u4f60\\u597d \\ud83d\\ude00 \\"quoted\\""}]}'
    pieces: list[str] = []
    stream = StatementTextStream(pieces.append)
    # drive one character at a time so the \u and surrogate pair handling is
    # exercised across arbitrary feed boundaries.
    for char in raw:
        stream.feed(char)
    stream.finish()
    assert stream.text == '你好 😀 "quoted"'
    assert "".join(pieces) == stream.text


def test_statement_text_stream_ignores_non_statement_text_fields() -> None:
    raw = json.dumps(
        {
            "text": "top-level is not the answer",
            "statements": [{"text": "只有这一句", "evidence_ids": ["E1"]}],
            "uncertainties": ["not the answer"],
        },
        ensure_ascii=False,
    )
    stream = StatementTextStream()
    stream.feed(raw[:20])
    stream.feed(raw[20:])
    stream.finish()
    assert stream.text == "只有这一句"


def test_statement_text_stream_starts_at_json_despite_unmatched_prose_quote() -> None:
    raw = '说明里有一个未闭合引号 " 但正文仍应从 JSON 读取：{"statements":[{"text":"正文"}]}'
    stream = StatementTextStream()
    for char in raw:
        stream.feed(char)
    stream.finish()
    assert stream.text == "正文"


def test_statement_text_stream_handles_markdown_fence() -> None:
    raw = '```json\n{"statements":[{"text":"围栏内的回答"}]}\n```'
    stream = StatementTextStream()
    stream.feed(raw)
    stream.finish()
    assert stream.text == "围栏内的回答"


@pytest.mark.asyncio
async def test_stream_error_frames_are_not_shown_as_answer_text(tmp_path, provider) -> None:
    provider.script = [
        (None, _chat_chunk({"content": "可见"}), 0),
        (None, {"error": {"code": "server_error", "message": "upstream exploded"}}, 0),
    ]
    adapter = OpenAICompatAdapter(_settings(tmp_path, provider, "openai-chat"), "token", mode="live", base_url=provider.url + "/v1")
    deltas: list[str] = []
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(_messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=5, on_delta=deltas.append)
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert deltas == ["可见"]
    assert "upstream exploded" not in caught.value.message


# ---------------------------------------------------------------------------
# P2-2: frame limits and fallback/error body reads must be truly bounded
# ---------------------------------------------------------------------------


def test_sse_decoder_rejects_a_complete_oversized_frame() -> None:
    decoder = SSEDecoder(max_event_chars=16)
    with pytest.raises(CoScienceError) as caught:
        decoder.feed(b"data: 12345678901234567890\n\n")
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "stream_frame_too_large"


def _wait_for_disconnect(provider, timeout: float = 2.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if provider.client_disconnected:
            return
        time.sleep(0.02)
    raise AssertionError("the client kept reading the oversized body to EOF")


def _oversized_fallback() -> dict[str, Any]:
    return {
        "id": "chatcmpl-big",
        "model": "test-model",
        "choices": [{"message": {"content": "x" * 5000}, "finish_reason": "stop"}],
    }


def _slow_oversized_provider(provider) -> None:
    provider.json_fallback = _oversized_fallback()
    provider.slow_body = True
    provider.body_delay = 0.1


@pytest.mark.asyncio
async def test_json_fallback_with_declared_oversized_length_is_rejected_before_reading(tmp_path, provider) -> None:
    _slow_oversized_provider(provider)
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat", max_bytes=64),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=[].append
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "stream_too_large"
    _wait_for_disconnect(provider)


@pytest.mark.asyncio
async def test_json_fallback_without_length_still_enforces_the_stream_cap(tmp_path, provider) -> None:
    _slow_oversized_provider(provider)
    provider.omit_content_length = True
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat", max_bytes=64),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=[].append
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "stream_too_large"
    _wait_for_disconnect(provider)


@pytest.mark.asyncio
async def test_http_error_body_is_read_bounded(tmp_path, provider) -> None:
    provider.status = 500
    provider.error_payload = {"error": {"message": "x" * 5000}}
    provider.slow_body = True
    provider.body_delay = 0.1
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat", max_bytes=64),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=[].append
        )
    assert caught.value.code == "MODEL_TIMEOUT"
    _wait_for_disconnect(provider)


@pytest.mark.asyncio
async def test_wrong_content_type_sse_is_parsed_incrementally(tmp_path, provider) -> None:
    provider.content_type = "text/plain"
    frames = [
        (None, _chat_chunk({"content": "第一段"}), 0),
        (None, _chat_chunk({"content": "第二段"}), 0.6),
        (None, _chat_chunk({}, "stop", usage={"prompt_tokens": 3, "completion_tokens": 2}), 0),
        (None, "[DONE]", 0),
    ]
    provider.script = frames
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat"),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    times: list[float] = []

    def collect(fragment: str) -> None:
        times.append(time.monotonic())

    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=collect
    )
    assert response.content == "第一段第二段"
    assert provider.finished_at is not None
    assert times and times[0] < provider.finished_at


@pytest.mark.asyncio
async def test_wrong_content_type_json_body_still_parses(tmp_path, provider) -> None:
    provider.content_type = "text/plain"
    provider.json_fallback = {
        "id": "chatcmpl-plain",
        "model": "test-model",
        "choices": [{"message": {"content": "整段回答"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat"),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    deltas: list[str] = []
    response = await adapter.complete(
        _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=deltas.append
    )
    assert response.content == "整段回答"
    assert deltas == ["整段回答"]


@pytest.mark.asyncio
async def test_wrong_content_type_oversized_body_is_rejected(tmp_path, provider) -> None:
    provider.content_type = "text/plain"
    _slow_oversized_provider(provider)
    adapter = OpenAICompatAdapter(
        _settings(tmp_path, provider, "openai-chat", max_bytes=64),
        "token",
        mode="live",
        base_url=provider.url + "/v1",
    )
    with pytest.raises(CoScienceError) as caught:
        await adapter.complete(
            _messages(), "test-model", temperature=0.0, max_tokens=1000, timeout=10, on_delta=[].append
        )
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "stream_too_large"
    _wait_for_disconnect(provider)
