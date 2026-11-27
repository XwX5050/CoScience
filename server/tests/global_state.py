"""Snapshot and restore process-wide state that outlives a single test.

The parse pool and the observability logger are module globals by design, so a
test that stops the app or builds a second app would otherwise leave the whole
pytest process with a closed pool or a logger pointing at another test's
temporary directory.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any


def _reopen_pool(pool: Any) -> None:
    """Prefer the production ``start_pool`` hook, fall back to lazy reopening."""
    starter = getattr(pool, "start_pool", None)
    if callable(starter):
        starter()
        if not pool._POOL_CLOSED:
            return
    pool._POOL = None
    pool._POOL_CLOSED = False


@contextlib.contextmanager
def preserve_process_globals() -> Iterator[None]:
    from app import observability
    from app.parsing import pool

    logger_before = observability._LOGGER
    closed_before = pool._POOL_CLOSED
    try:
        yield
    finally:
        observability._LOGGER = logger_before
        if pool._POOL_CLOSED != closed_before:
            if closed_before:
                pool._POOL = None
                pool._POOL_CLOSED = True
            else:
                _reopen_pool(pool)
