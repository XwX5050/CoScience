"""Ordering guard for process-wide parse-pool and observability state.

``app.parsing.pool`` keeps the executor in module globals and
``app.observability`` keeps one JSONL logger, so tests that exercise the real
lifespan or create another app would otherwise change behaviour for every
later test in the same pytest process.  The guard lives in
``tests/global_state.py`` and is applied through the autouse fixture in
``conftest.py``; these tests pin its contract.
"""

from __future__ import annotations

import asyncio
import pathlib

from app import observability
from app.config import Settings
from app.main import create_app
from app.parsing import pool
from tests.global_state import preserve_process_globals


def test_guard_restores_logger_and_reopens_pool_after_real_lifespan_shutdown(tmp_path: pathlib.Path) -> None:
    logger_before = observability._LOGGER
    closed_before = pool._POOL_CLOSED
    assert closed_before is False, "the guard must leave every test with an open pool"

    with preserve_process_globals():
        settings = Settings(
            mode="mock",
            data_dir=tmp_path / "data",
            log_dir=tmp_path / "logs",
            llm_base_url="http://127.0.0.1:9/mock/v1",
        )
        app = create_app(settings, token="isolation-token")

        async def run_lifespan() -> None:
            async with app.router.lifespan_context(app):
                pass

        asyncio.run(run_lifespan())
        assert pool._POOL_CLOSED is True, "the real lifespan shutdown must close the pool"
        assert observability._LOGGER is not logger_before

    assert pool._POOL_CLOSED is closed_before, "a closed pool must not leak to the next test"
    assert observability._LOGGER is logger_before, "the app logger must not leak to the next test"
