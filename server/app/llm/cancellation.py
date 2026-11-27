"""Run a model request while honouring cancellation, including outer task cancellation.

The request runs in its own task so a cancel event can stop it without leaving
an orphan coroutine behind.  Cancelling the caller must also cancel and *await*
the request task before the cancellation propagates.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable
from typing import Any, TypeVar

from ..errors import CoScienceError

T = TypeVar("T")


async def _cancel_and_wait(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(BaseException):
        await task


def _acquired(task: asyncio.Task[bool]) -> bool:
    return task.done() and not task.cancelled() and task.exception() is None and bool(task.result())


async def acquire_with_cancel(semaphore: asyncio.Semaphore, cancel_event: asyncio.Event | None) -> None:
    """Acquire a concurrency slot, aborting while queued when cancelled.

    ``async with semaphore`` cannot observe a cancel event, so a call queued
    behind a full pool would wait for a slot even after the user pressed stop.
    Acquisition and cancellation race; a slot won in the same tick is returned
    to the caller (which re-checks the event and releases it through its own
    cleanup), while a queued waiter is cancelled without leaking a permit.
    """
    if cancel_event is None:
        await semaphore.acquire()
        return
    acquire_task: asyncio.Task[bool] = asyncio.ensure_future(semaphore.acquire())
    wait_task: asyncio.Task[bool] = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait({acquire_task, wait_task}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        await _cancel_and_wait(acquire_task)
        await _cancel_and_wait(wait_task)
        if _acquired(acquire_task):
            semaphore.release()
        raise
    if _acquired(acquire_task):
        await _cancel_and_wait(wait_task)
        return
    await _cancel_and_wait(acquire_task)
    await _cancel_and_wait(wait_task)
    if _acquired(acquire_task):
        semaphore.release()
    raise CoScienceError("CANCELLED", message="已停止本次模型调用。")


async def run_with_cancel(request: Awaitable[T], *, cancel_event: asyncio.Event | None) -> T:
    """Await ``request``; a set ``cancel_event`` cancels it and raises CANCELLED."""
    request_task: asyncio.Task[T] = asyncio.ensure_future(request)
    wait_task: asyncio.Task[bool] | None = None
    try:
        if cancel_event is None:
            return await request_task
        wait_task = asyncio.create_task(cancel_event.wait())
        done, _pending = await asyncio.wait({request_task, wait_task}, return_when=asyncio.FIRST_COMPLETED)
        if request_task in done:
            # The supplier answered; keep the (possibly billed) response even if
            # cancellation arrived at the same time.  The caller records tokens
            # before raising CANCELLED.
            return await request_task
        if cancel_event.is_set():
            await _cancel_and_wait(request_task)
            raise CoScienceError("CANCELLED", message="已停止本次模型调用。")
        return await request_task
    except asyncio.CancelledError:
        await _cancel_and_wait(request_task)
        raise
    finally:
        if wait_task is not None and not wait_task.done():
            wait_task.cancel()
            with contextlib.suppress(BaseException):
                await wait_task
