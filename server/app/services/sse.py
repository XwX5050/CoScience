"""Incremental Server-Sent Events decoder.

Network chunks are not character, line or event boundaries. This decoder turns
arbitrary byte chunks into complete SSE frames and decodes UTF-8 incrementally,
so a multi-byte character split across TCP reads cannot corrupt a delta.

It is the new home of the decoder used by the old provider adapters; the AI
runtime client and W2 services import from here.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass

from ..errors import CoScienceError

MAX_SSE_EVENT_CHARS = 1024 * 1024
_FRAME_BREAK = re.compile(r"\r?\n\r?\n")


@dataclass(frozen=True)
class SSEFrame:
    event: str | None
    data: str
    id: str | None = None


class SSEDecoder:
    """Incremental Server-Sent Events decoder for arbitrary byte chunks."""

    def __init__(self, max_event_chars: int = MAX_SSE_EVENT_CHARS) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._buffer = ""
        self._max_event_chars = max_event_chars

    def feed(self, chunk: bytes) -> list[SSEFrame]:
        try:
            text = self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_encoding"}) from exc
        self._buffer += text
        return self._drain()

    def close(self) -> list[SSEFrame]:
        try:
            self._buffer += self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_encoding"}) from exc
        frames = self._drain()
        # A runtime may close immediately after the last data line without the
        # customary trailing blank line; treat the tail as one final frame.
        if self._buffer.strip():
            if len(self._buffer) > self._max_event_chars:
                self._buffer = ""
                raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"})
            frame = _parse_frame(self._buffer)
            self._buffer = ""
            if frame is not None:
                frames.append(frame)
        return frames

    def _drain(self) -> list[SSEFrame]:
        frames: list[SSEFrame] = []
        while True:
            match = _FRAME_BREAK.search(self._buffer)
            if match is None:
                break
            frame_length = match.start()
            if frame_length > self._max_event_chars:
                self._buffer = ""
                raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"})
            raw = self._buffer[:frame_length]
            self._buffer = self._buffer[match.end() :]
            frame = _parse_frame(raw)
            if frame is not None:
                frames.append(frame)
        if len(self._buffer) > self._max_event_chars:
            # A runtime that never sends a frame boundary must not grow the
            # process buffer without limit.
            self._buffer = ""
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"})
        return frames


def _parse_frame(raw: str) -> SSEFrame | None:
    event: str | None = None
    identifier: str | None = None
    data_lines: list[str] = []
    for line in re.split(r"\r?\n", raw):
        if not line or line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if not separator:
            continue
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
        elif field == "id":
            identifier = value
    if not data_lines:
        return None
    return SSEFrame(event=event, data="\n".join(data_lines), id=identifier)
