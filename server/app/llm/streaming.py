"""Bounded streaming primitives shared by the live model adapters.

Network chunks are not character, line or event boundaries.  This module owns
the three boundaries the adapters need:

* :class:`SSEDecoder` turns arbitrary byte chunks into complete SSE frames,
  decoding UTF-8 incrementally (a three-byte character may arrive in two
  separate TCP reads);
* :func:`post_stream` performs the bounded, cancellable HTTP request and either
  feeds SSE frames to the adapter or returns a complete JSON envelope when a
  supplier ignored ``stream=true``;
* :class:`StatementTextStream` extracts only the human-readable
  ``statements[].text`` values from a partially received JSON answer, so the
  user never sees protocol JSON while it is being generated.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ..errors import CoScienceError
from .transport import provider_error

DEFAULT_MAX_STREAM_BYTES = 8 * 1024 * 1024
_MAX_SSE_EVENT_CHARS = 1024 * 1024
_FRAME_BREAK = re.compile(r"\r?\n\r?\n")


@dataclass(frozen=True)
class SSEFrame:
    event: str | None
    data: str
    id: str | None = None


class SSEDecoder:
    """Incremental Server-Sent Events decoder for arbitrary byte chunks."""

    def __init__(self, max_event_chars: int = _MAX_SSE_EVENT_CHARS) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._buffer = ""
        self._max_event_chars = max_event_chars

    def feed(self, chunk: bytes) -> list[SSEFrame]:
        try:
            text = self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_encoding"}
            ) from exc
        self._buffer += text
        return self._drain()

    def close(self) -> list[SSEFrame]:
        try:
            self._buffer += self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_encoding"}
            ) from exc
        frames = self._drain()
        # A supplier may close immediately after the last data line without the
        # customary trailing blank line; treat the tail as one final frame.
        if self._buffer.strip():
            if len(self._buffer) > self._max_event_chars:
                self._buffer = ""
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"}
                )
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
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"}
                )
            raw = self._buffer[:frame_length]
            self._buffer = self._buffer[match.end() :]
            frame = _parse_frame(raw)
            if frame is not None:
                frames.append(frame)
        if len(self._buffer) > self._max_event_chars:
            # Never let a supplier that never sends a frame boundary grow the
            # process buffer without limit.
            self._buffer = ""
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_frame_too_large"}
            )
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


async def post_stream(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    adapter: str,
    *,
    deadline_limited: bool = False,
    max_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    on_frame: Callable[[SSEFrame], None],
) -> dict[str, Any] | None:
    """POST a streaming request, feeding complete SSE frames to ``on_frame``.

    Returns a parsed JSON object only when the supplier ignored ``stream=true``
    and answered with a normal completion envelope.  The caller then parses that
    fallback exactly like a non-streaming response, so local servers that do not
    implement streaming keep working.

    Every body path is bounded: the declared Content-Length is only an early
    rejection optimisation, and the actual read stops at ``max_bytes`` whether
    the supplier declares a length or not.  Wrong ``Content-Type`` responses
    are classified from the first bytes and, when they are SSE, fed to the
    decoder incrementally instead of buffering the whole answer.
    """
    loopback = url.startswith("http://127.0.0.1") or url.startswith("http://localhost")
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, trust_env=not loopback) as client:
                async with client.stream("POST", url, headers=headers, json=body) as response:
                    if response.status_code >= 400:
                        # Diagnostics only: a supplier error body is never
                        # allowed to grow memory without limit.
                        raw_error = await _read_bounded(
                            response, min(max(1, max_bytes), 64 * 1024), partial=True
                        )
                        raise provider_error(
                            response.status_code,
                            raw_error.decode("utf-8", "replace"),
                            adapter,
                            retry_after=response.headers.get("retry-after"),
                        )

                    declared = _declared_length(response.headers)
                    if declared is not None and declared > max_bytes:
                        raise _too_large()

                    content_type = (response.headers.get("content-type") or "").lower()
                    if "text/event-stream" in content_type:
                        decoder = SSEDecoder()
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise _too_large()
                            for frame in decoder.feed(chunk):
                                on_frame(frame)
                        for frame in decoder.close():
                            on_frame(frame)
                        return None

                    if "application/json" in content_type:
                        text = (await _read_bounded(response, max_bytes)).decode(
                            "utf-8", "replace"
                        )
                        return _parse_json_body(text)

                    # Wrong or missing Content-Type: sniff the first bytes and
                    # keep either path bounded and incremental.
                    return await _stream_wrong_content_type(response, max_bytes, on_frame)
    except (TimeoutError, httpx.TimeoutException) as exc:
        code = "DEADLINE_EXCEEDED" if deadline_limited else "MODEL_TIMEOUT"
        raise CoScienceError(code, detail={"adapter": adapter}) from exc
    except httpx.HTTPError as exc:
        raise CoScienceError("MODEL_TIMEOUT", message="无法连接模型接口。", retryable=True) from exc


def _too_large() -> CoScienceError:
    return CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "stream_too_large"})


def _declared_length(headers: Any) -> int | None:
    value = headers.get("content-length")
    if value is None:
        return None
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


async def _read_bounded(response: httpx.Response, limit: int, *, partial: bool = False) -> bytes:
    """Read at most *limit* bytes, never buffering the full declared body.

    ``partial=True`` returns the prefix already read when the limit is reached
    (used only for supplier error diagnostics); otherwise the response is
    rejected as ``stream_too_large``.
    """
    limit = max(0, limit)
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        room = limit - len(buffer)
        if room <= 0:
            if partial:
                return bytes(buffer)
            raise _too_large()
        if len(chunk) > room:
            buffer.extend(chunk[:room])
            if partial:
                return bytes(buffer)
            raise _too_large()
        buffer.extend(chunk)
    return bytes(buffer)


def _parse_json_body(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope"}) from exc
    if not isinstance(data, dict):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope"})
    return data


_SSE_FIELD_PREFIXES = (b"event:", b"data:", b"id:", b"retry:", b":")


def _classify_wrong_content_type(prefix: bytes) -> str | None:
    stripped = prefix.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not stripped:
        return None
    if stripped[:1] in (b"{", b"["):
        return "json"
    if any(field.startswith(stripped) for field in _SSE_FIELD_PREFIXES):
        # Too early to tell (for example the first TCP chunk contains "da").
        return None
    if any(stripped.startswith(field) for field in _SSE_FIELD_PREFIXES):
        return "sse"
    return "json"


async def _stream_wrong_content_type(
    response: httpx.Response,
    max_bytes: int,
    on_frame: Callable[[SSEFrame], None],
) -> dict[str, Any] | None:
    """Sniff and consume a body whose Content-Type was not set correctly."""
    decoder = SSEDecoder()
    mode: str | None = None
    prefix = b""
    json_body = bytearray()
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise _too_large()
        if mode is None:
            prefix += chunk
            mode = _classify_wrong_content_type(prefix)
            if mode is None:
                # Still whitespace or a partial SSE field name; wait for the
                # next chunk (the total byte cap bounds this wait).
                continue
            if mode == "sse":
                for frame in decoder.feed(prefix):
                    on_frame(frame)
                prefix = b""
                continue
            json_body.extend(prefix)
            prefix = b""
            continue
        if mode == "json":
            json_body.extend(chunk)
        else:
            for frame in decoder.feed(chunk):
                on_frame(frame)

    if mode is None:
        if not prefix.strip():
            raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "envelope"})
        json_body.extend(prefix)
        mode = "json"
    if mode == "sse":
        for frame in decoder.close():
            on_frame(frame)
        return None
    return _parse_json_body(json_body.decode("utf-8", "replace"))


class StatementTextStream:
    """Extract ``statements[].text`` from a JSON answer received in fragments.

    Only the final answer text reaches the caller.  Keys, evidence ids and every
    other field stay inside the parser, so a partial JSON payload can never be
    mistaken for an answer the user should read.  The scanner is a small
    non-validating JSON lexer: it tracks string state, escapes (including
    ``\\uXXXX`` and surrogate pairs) and the container path.  ``json.loads``
    still performs the authoritative validation after the stream completes.
    """

    def __init__(self, on_text: Callable[[str], None] | None = None) -> None:
        self._on_text = on_text
        self.text = ""
        self._reset_state()

    # -- public API ------------------------------------------------------
    def feed(self, fragment: str) -> None:
        for char in fragment:
            self._consume(char)

    def finish(self) -> str:
        # An unterminated string is left to the authoritative JSON parse; do not
        # invent closing characters or trailing output.
        if self._escape and self._unicode_digits:
            self._unicode_digits = None
            self._escape = False
        return self.text

    def reset(self) -> None:
        self.text = ""
        self._reset_state()

    # -- parser state ----------------------------------------------------
    def _reset_state(self) -> None:
        self._stack: list[_JSONFrame] = []
        self._started = False
        self._finished = False
        self._in_string = False
        self._escape = False
        self._unicode_digits: list[str] | None = None
        self._high_surrogate: int | None = None
        self._string_is_key = False
        self._capture_text = False
        self._key_buffer: list[str] = []
        self._capture_emitted = False
        self._text_emitted_any = False
        self._pending_separator = False

    def _consume(self, char: str) -> None:
        if self._finished:
            return
        if not self._started:
            # Ignore prose or a Markdown fence before the JSON object. Starting
            # only at the first "{" also prevents an unmatched quote in prose
            # from swallowing the real payload as a string.
            if char == "{":
                self._push_object(None)
            return
        if self._in_string:
            self._consume_string(char)
            return
        if char == '"':
            self._begin_string()
            return
        frame = self._stack[-1] if self._stack else None
        if char == "{":
            self._push_object(frame)
        elif char == "[":
            self._push_array(frame)
        elif char in "}]":
            self._close_container()
        elif char == ":":
            if frame is not None and frame.kind == "object":
                frame.state = "value"
        elif char == ",":
            if frame is not None and frame.kind == "object":
                frame.state = "key"
                frame.pending_key = None
        # Before the root object starts, prose/Markdown-fence characters are
        # ignored; only the first "{" opens the parser.

    # -- containers ------------------------------------------------------
    def _push_object(self, parent: _JSONFrame | None) -> None:
        if not self._started:
            self._started = True
            self._stack.append(_JSONFrame(kind="object", role="root"))
            return
        if parent is None:
            return
        role = "statement" if parent.kind == "array" and parent.role == "statements" else "generic"
        self._stack.append(_JSONFrame(kind="object", role=role))

    def _push_array(self, parent: _JSONFrame | None) -> None:
        if parent is None:
            return
        role = "statements" if parent.role == "root" and parent.pending_key == "statements" else "generic"
        parent.pending_key = None
        self._stack.append(_JSONFrame(kind="array", role=role))

    def _close_container(self) -> None:
        if not self._stack:
            return
        closed = self._stack.pop()
        if closed.role == "root" or closed.role == "statements":
            if closed.role == "root":
                self._finished = True
            return
        parent = self._stack[-1] if self._stack else None
        if parent is not None and parent.kind == "object":
            # A container value has ended; a comma would move the object to its
            # next key anyway, but setting the post-value state keeps malformed
            # but readable partial JSON from being interpreted as a key.
            parent.state = "key"
            parent.pending_key = None

    # -- strings ---------------------------------------------------------
    def _begin_string(self) -> None:
        self._in_string = True
        self._escape = False
        self._unicode_digits = None
        self._high_surrogate = None
        frame = self._stack[-1] if self._stack else None
        self._string_is_key = bool(frame is not None and frame.kind == "object" and frame.state == "key")
        self._capture_text = bool(
            frame is not None
            and frame.kind == "object"
            and frame.role == "statement"
            and frame.state == "value"
            and frame.pending_key == "text"
        )
        if self._string_is_key:
            self._key_buffer = []
        if self._capture_text:
            self._capture_emitted = False

    def _consume_string(self, char: str) -> None:
        if self._unicode_digits is not None:
            if char in "0123456789abcdefABCDEF" and len(self._unicode_digits) < 4:
                self._unicode_digits.append(char)
                if len(self._unicode_digits) == 4:
                    self._emit_codepoint(int("".join(self._unicode_digits), 16))
                    self._unicode_digits = None
                return
            # Malformed escape: discard it rather than corrupting output.
            self._unicode_digits = None
            self._escape = False
            self._consume_string(char)
            return
        if self._escape:
            self._escape = False
            if char == "u":
                self._unicode_digits = []
                return
            decoded = {
                '"': '"',
                "\\": "\\",
                "/": "/",
                "b": "\b",
                "f": "\f",
                "n": "\n",
                "r": "\r",
                "t": "\t",
            }.get(char)
            if decoded is not None:
                self._emit_string_char(decoded)
            return
        if char == "\\":
            self._escape = True
            return
        if char == '"':
            self._end_string()
            return
        self._emit_string_char(char)

    def _end_string(self) -> None:
        self._in_string = False
        self._escape = False
        frame = self._stack[-1] if self._stack else None
        if self._string_is_key and frame is not None and frame.kind == "object":
            frame.pending_key = "".join(self._key_buffer)
            frame.state = "value"
        self._string_is_key = False
        self._capture_text = False
        self._capture_emitted = False

    def _emit_codepoint(self, code: int) -> None:
        if 0xD800 <= code <= 0xDBFF:
            self._high_surrogate = code
            return
        if 0xDC00 <= code <= 0xDFFF:
            if self._high_surrogate is not None:
                combined = 0x10000 + ((self._high_surrogate - 0xD800) << 10) + (code - 0xDC00)
                self._high_surrogate = None
                self._emit_string_char(chr(combined))
            else:
                self._emit_string_char("\ufffd")
            return
        self._high_surrogate = None
        self._emit_string_char(chr(code))

    def _emit_string_char(self, char: str) -> None:
        if self._string_is_key:
            self._key_buffer.append(char)
            return
        if not self._capture_text:
            return
        if not self._capture_emitted:
            if char.isspace():
                return
            if self._text_emitted_any:
                self._pending_separator = True
            self._capture_emitted = True
        if self._pending_separator:
            self._pending_separator = False
            self._emit("\n")
        self._emit(char)

    def _emit(self, text: str) -> None:
        self._text_emitted_any = True
        self.text += text
        if self._on_text is not None:
            self._on_text(text)


@dataclass
class _JSONFrame:
    kind: str
    role: str
    state: str = "key"
    pending_key: str | None = None
