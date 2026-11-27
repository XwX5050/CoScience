"""Append-only event log powering SSE replay."""

from __future__ import annotations

import threading
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Event
from ..observability import TRACE_ID
from .datetimes import isoformat_utc

# Sequence allocation is a process-wide read-modify-write. Holding the lock
# across the max read, the in-memory high-water bump and the insert makes two
# concurrent writers unable to pick the same seq even when neither transaction
# has committed yet. The high-water entry also covers the commit window: a
# writer that selected before its neighbour committed still moves past it.
_SEQ_LOCK = threading.Lock()
_SEQ_HIGH_WATER: dict[tuple[Any, str | None], int] = {}


def _database_key(session: Session) -> Any:
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    url = getattr(engine, "url", None)
    return str(url) if url is not None else id(engine)


def emit(session: Session, project_id: str | None, type: str, payload: dict[str, Any] | None = None) -> Event:
    key = (_database_key(session), project_id)
    with _SEQ_LOCK:
        current = int(session.execute(select(func.max(Event.seq)).where(Event.project_id == project_id)).scalar() or 0)
        seq = max(current, _SEQ_HIGH_WATER.get(key, 0)) + 1
        _SEQ_HIGH_WATER[key] = seq
        event = Event(
            project_id=project_id,
            seq=seq,
            type=type,
            payload_json=payload or {},
            trace_id=TRACE_ID.get(),
        )
        session.add(event)
        session.flush()
    return event


def list_events(session: Session, project_id: str | None, cursor: int = 0, limit: int = 200) -> list[Event]:
    stmt = select(Event).where(Event.seq > cursor)
    if project_id is None:
        stmt = stmt.where(Event.project_id.is_(None))
    else:
        stmt = stmt.where(Event.project_id == project_id)
    return list(session.execute(stmt.order_by(Event.seq).limit(limit)).scalars())


def event_to_sse(event: Event) -> dict[str, Any]:
    return {
        "id": event.seq,
        "type": event.type,
        "payload": event.payload_json,
        "trace_id": event.trace_id,
        "created_at": isoformat_utc(event.created_at),
    }
