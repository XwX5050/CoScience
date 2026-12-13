"""STREAM08: shared SSE decoding and incremental answer extraction.

Provider protocol/SSE wire assertions live with the runtime contract tests
(``apps/ai-runtime`` and ``test_ai_client``); these tests pin the two Python
boundary helpers the sidecar still owns: the incremental SSE decoder used by the
AI runtime client, and the statement-text scanner the WebView preview consumes.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.errors import CoScienceError
from app.services.sse import SSEDecoder
from app.services.streaming_text import StatementTextStream

# ---------------------------------------------------------------------------
# shared SSE decoder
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


def test_sse_decoder_rejects_a_complete_oversized_frame() -> None:
    decoder = SSEDecoder(max_event_chars=16)
    with pytest.raises(CoScienceError) as caught:
        decoder.feed(b"data: 12345678901234567890\n\n")
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "stream_frame_too_large"


# ---------------------------------------------------------------------------
# incremental answer extraction
# ---------------------------------------------------------------------------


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
