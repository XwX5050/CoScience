"""In-process cancellation registry for turns and tasks.

Cancellation must interrupt in-flight model HTTP requests, not just flip a DB
flag. Each run registers an asyncio.Event; the gateway races the HTTP call
against it and raises CANCELLED, and writers re-check the persisted state before
storing results.
"""

from __future__ import annotations

import asyncio


class CancelRegistry:
    def __init__(self) -> None:
        self._events: dict[str, asyncio.Event] = {}

    def create(self, key: str) -> asyncio.Event:
        event = asyncio.Event()
        self._events[key] = event
        return event

    def get(self, key: str) -> asyncio.Event | None:
        return self._events.get(key)

    def cancel(self, key: str) -> bool:
        event = self._events.get(key)
        if event is None:
            return False
        event.set()
        return True

    def remove(self, key: str) -> None:
        self._events.pop(key, None)


cancellations = CancelRegistry()
