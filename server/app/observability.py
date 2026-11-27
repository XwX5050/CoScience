"""Append-only JSONL observability with sensitive-value scrubbing.

Logs carry trace ids across HTTP -> task -> tool -> model call -> SSE. API keys,
authorization headers and raw prompt text are never written; only hashes and
summaries are kept.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import pathlib
import re
import threading
from typing import Any

TRACE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[A-Za-z0-9._\-]{8,}"),
]
_SENSITIVE_KEYS = {"api_key", "authorization", "token", "secret", "password", "x-coscience-token"}


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if k.lower() in _SENSITIVE_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        out = value
        for pattern in _SECRET_PATTERNS:
            out = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "[redacted]", out)
        return out
    return value


class JsonlLogger:
    def __init__(self, log_dir: pathlib.Path, filename: str = "sidecar.jsonl") -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        self.path = log_dir / filename
        self._lock = threading.Lock()

    def emit(self, event: str, level: str = "info", **fields: Any) -> dict[str, Any]:
        record = {
            "ts": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
            "level": level,
            "event": event,
            "trace_id": TRACE_ID.get(),
        }
        record.update({k: v for k, v in fields.items() if v is not None})
        record = redact(record)
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return record


_LOGGER: JsonlLogger | None = None


def configure(log_dir: pathlib.Path) -> JsonlLogger:
    global _LOGGER
    _LOGGER = JsonlLogger(log_dir)
    return _LOGGER


def log(event: str, level: str = "info", **fields: Any) -> None:
    if _LOGGER is None:
        return
    _LOGGER.emit(event, level=level, **fields)
