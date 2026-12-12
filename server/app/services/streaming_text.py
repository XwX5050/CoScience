"""Extract human-readable statement text from a partially received JSON answer.

The chat ``agent`` contract streams the terminating tool call arguments as raw
JSON fragments. The WebView must never see field names or partial JSON, so this
scanner emits only ``statements[].text`` as it is produced. The authoritative
``done`` payload is still validated by ``json.loads`` + the stage contract.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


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
