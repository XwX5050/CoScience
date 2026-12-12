"""Per-request cancellation and deadline scope for direct generation calls.

Materials and report generation run inside one HTTP request. A client that
disconnects before the response is written must stop the generation instead of
letting provider billing continue in the background, and every request gets a
bounded total deadline. The scope is intentionally framework-agnostic so the
route layer only supplies a non-blocking ``is_disconnected`` probe.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

_DISCONNECT_POLL_SECONDS = 0.1


@dataclass(frozen=True)
class GenerationScope:
    cancel_event: asyncio.Event
    deadline_at: dt.datetime


async def _watch_disconnect(
    cancel_event: asyncio.Event,
    is_disconnected: Callable[[], Awaitable[bool]],
) -> None:
    while not cancel_event.is_set():
        if await is_disconnected():
            cancel_event.set()
            return
        await asyncio.sleep(_DISCONNECT_POLL_SECONDS)


@asynccontextmanager
async def generation_scope(
    *,
    deadline_seconds: float,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[GenerationScope]:
    cancel_event = asyncio.Event()
    deadline_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=max(0.1, float(deadline_seconds)))
    watcher: asyncio.Task[None] | None = None
    if is_disconnected is not None:
        watcher = asyncio.create_task(
            _watch_disconnect(cancel_event, is_disconnected),
            name="generation-disconnect-watch",
        )
    try:
        yield GenerationScope(cancel_event=cancel_event, deadline_at=deadline_at)
    finally:
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
