"""Bounded CPU pool for PDF parsing.

Design doc §6.5 asks for a restricted process pool. The pool is created lazily
under a lock, a worker crash resets it instead of silently re-parsing in the
main process, and set COSCIENCE_PARSE_INPROCESS=1 for constrained test
environments.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import signal
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

from ..errors import CoScienceError
from ..observability import log
from .pdf import parse_pdf_file

_POOL: ProcessPoolExecutor | None = None
_POOL_CLOSED = False
_POOL_LOCK = threading.Lock()
MAX_WORKERS = int(os.environ.get("COSCIENCE_PARSE_WORKERS", "4"))
# The worker enforces this deadline itself so an abandoned parse cannot keep a
# worker busy after the future was cancelled. The parent waits a little longer
# and then kills the worker as a last resort for code that ignores signals.
PARSE_TIMEOUT_SECONDS = float(os.environ.get("COSCIENCE_PARSE_TIMEOUT_SECONDS", "600"))
PARSE_TIMEOUT_GRACE_SECONDS = float(os.environ.get("COSCIENCE_PARSE_TIMEOUT_GRACE_SECONDS", "5"))


def _pool() -> ProcessPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL_CLOSED:
            raise RuntimeError("parse pool is closed")
        if _POOL is None:
            _POOL = ProcessPoolExecutor(max_workers=MAX_WORKERS)
        return _POOL


def _discard_pool() -> None:
    """Detach the executor so the next parse starts from a clean worker set."""
    global _POOL
    with _POOL_LOCK:
        executor = _POOL
        _POOL = None
    if executor is not None:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except Exception as exc:  # noqa: BLE001 - shutdown must not mask the parse error
            log("parse.pool_shutdown_error", level="warning", error=str(exc)[:160])


def _terminate_executor_workers(executor: Any) -> None:
    """Kill workers of a discarded executor whose future could not be cancelled.

    A running ``Future`` ignores ``cancel()``; shutting the executor down with
    ``wait=False`` would leave that worker parsing an abandoned file. The
    executor is being discarded, so killing all of its workers is safe.
    """
    processes = getattr(executor, "_processes", None)
    if not processes:
        return
    try:
        # The executor manager thread may remove a broken worker concurrently.
        workers = list(processes.values())
    except Exception:  # noqa: BLE001 - the executor is being discarded anyway
        return
    for process in workers:
        try:
            process.kill()
        except Exception:  # noqa: BLE001 - terminate() is the portable fallback
            try:
                process.terminate()
            except Exception as exc:  # noqa: BLE001 - best effort during a timeout
                log("parse.pool_terminate_error", level="warning", error=str(exc)[:160])


def _parse_with_deadline(path: str, timeout: float) -> dict[str, Any]:
    """Parse inside a worker with a real deadline, not only a parent timeout.

    ``signal.setitimer`` runs in the worker's main thread; when it fires, the
    worker abandons the parse and is immediately available for the next job.
    Platforms without ``SIGALRM`` fall back to the parent's hard timeout.
    """
    if (
        timeout <= 0
        or not hasattr(signal, "SIGALRM")
        or not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        return parse_pdf_file(path)

    def _raise_deadline(signum: int, frame: Any) -> None:
        raise TimeoutError(f"PDF parse exceeded the {timeout:.3f}s worker deadline")

    previous_handler = signal.signal(signal.SIGALRM, _raise_deadline)
    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        return parse_pdf_file(path)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, previous_handler)


def start_pool() -> None:
    """Reopen a pool closed by a previous sidecar lifetime."""
    global _POOL_CLOSED
    with _POOL_LOCK:
        _POOL_CLOSED = False


def parse_sync(path: pathlib.Path) -> dict[str, Any]:
    if _POOL_CLOSED:
        # A parse that arrives while the app is shutting down must not spawn a
        # new executor (which would keep the process alive). Degrade to the
        # documented in-process path explicitly instead of silently hanging.
        log("parse.pool_closed_fallback", level="warning", path=str(path))
        return parse_pdf_file(str(path))
    if os.environ.get("COSCIENCE_PARSE_INPROCESS") == "1":
        return parse_pdf_file(str(path))
    try:
        executor = _pool()
    except RuntimeError as exc:
        # ``shutdown_pool`` may flip the flag between the check above and the
        # lookup; the documented fallback still owns that window.
        log("parse.pool_closed_fallback", level="warning", path=str(path), error=str(exc)[:160])
        return parse_pdf_file(str(path))
    try:
        future = executor.submit(_parse_with_deadline, str(path), PARSE_TIMEOUT_SECONDS)
    except BrokenProcessPool as exc:
        # A broken executor also raises at submit time. It is a pool failure,
        # not a shutdown race: reset it instead of parsing in the main process.
        log("parse.pool_broken", level="error", path=str(path), error=str(exc)[:160])
        _discard_pool()
        raise
    except RuntimeError as exc:
        # Same shutdown race, observed inside the executor: submitting after
        # ``shutdown(cancel_futures=True)`` raises instead of returning a
        # future. Only submit-time RuntimeErrors are a pool-lifecycle signal;
        # a worker's own RuntimeError still propagates from ``result()``.
        log("parse.pool_closed_fallback", level="warning", path=str(path), error=str(exc)[:160])
        return parse_pdf_file(str(path))
    try:
        return future.result(timeout=PARSE_TIMEOUT_SECONDS + PARSE_TIMEOUT_GRACE_SECONDS)
    except BrokenProcessPool as exc:
        # The worker died. Re-running the file in the main process would turn a
        # resource failure into duplicated CPU work; reset and let the caller
        # decide (a retry gets a fresh pool).
        log("parse.pool_broken", level="error", path=str(path), error=str(exc)[:160])
        _discard_pool()
        raise
    except TimeoutError:
        # The worker normally raises its own deadline first. Reaching this
        # parent-side timeout means the worker ignored signals (for example a
        # long native call), so a future that cannot be cancelled must not be
        # left running: kill its worker, then replace the executor.
        log("parse.pool_timeout", level="warning", path=str(path))
        cancelled = False
        try:
            cancelled = bool(future.cancel())
        except Exception:  # noqa: BLE001 - a running future cannot be cancelled
            pass
        done = getattr(future, "done", None)
        finished = cancelled or (callable(done) and done())
        if not finished:
            _terminate_executor_workers(executor)
        _discard_pool()
        raise


async def parse_in_pool(path: pathlib.Path) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(parse_sync, path)
    except TimeoutError as exc:
        # ``parse_sync`` keeps its historical callable/signature; the async
        # wrapper turns a blocked worker into a task-level deadline failure.
        raise CoScienceError("DEADLINE_EXCEEDED", message="PDF 解析超时，可稍后重试。") from exc


def shutdown_pool() -> None:
    global _POOL_CLOSED
    with _POOL_LOCK:
        _POOL_CLOSED = True
    _discard_pool()
