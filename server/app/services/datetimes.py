"""Timezone-safe timestamp serialization for API payloads.

SQLite's ``DateTime`` columns drop ``tzinfo`` on read-back, so a bare
``isoformat()`` can emit a local-looking wall clock without an offset. API
payloads must always carry an explicit UTC designator.
"""

from __future__ import annotations

import datetime as dt


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Attach UTC to naive datetimes and convert aware ones to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


def isoformat_utc(value: dt.datetime | None) -> str | None:
    """ISO-8601 with a ``Z`` suffix; ``None`` stays ``None``."""
    aware = as_utc(value)
    if aware is None:
        return None
    return aware.isoformat().replace("+00:00", "Z")


def now_iso_utc() -> str:
    return isoformat_utc(dt.datetime.now(dt.UTC)) or ""
