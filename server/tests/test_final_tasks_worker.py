"""Final review regressions: execution setup, shutdown and parse-worker deadlines.

Three audited failures are pinned here:

* ``_execute`` reads the task and resolves its template outside the finalize
  guard, so a missing template or an initial database error escapes and leaves
  the task ``running`` with queued steps, blocking its project forever;
* a cancelled execution (``stop`` or a direct ``CancelledError``) only releases
  the in-memory running slot and leaves the persisted task ``running``;
* a parse timeout only cancels the future.  A running future cannot be
  cancelled, so the worker keeps running the abandoned parse.  The worker must
  enforce its own deadline and a non-cancellable future must have its worker
  terminated.

The long-parse test uses a real child process (fork) and a real ``sleep``; it
never re-parses a dangerous file in the main process.
"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import os
import pathlib
import time
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Document, Project, Task, TaskStep
from app.parsing import pool as parse_pool
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.tasks import TaskRunner

PROJECT_ID = "prj_final_tasks_worker"
_DOCS = [f"doc_final_worker_{index}" for index in range(4)]


@pytest.fixture()
def task_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="final-worker-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    gateway = ModelGateway(settings, db, "final-worker-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Final worker tasks", research_direction="feedback"))
        session.flush()
        for index, document_id in enumerate(_DOCS):
            session.add(
                Document(
                    id=document_id,
                    project_id=PROJECT_ID,
                    paper_no=f"P{index + 1}",
                    title=f"Final worker paper {index + 1}",
                    file_sha256=f"finalworkerhash{index}",
                    stored_path=str(tmp_path / f"{document_id}.pdf"),
                    status="parsed",
                    quality="good",
                )
            )
    try:
        yield runner, db
    finally:
        with db.session() as session:
            for task in session.execute(select(Task)).scalars():
                cancellations.remove(task.id)
        db.dispose()


def _enqueue(runner: TaskRunner, document_ids: list[str], *, scope: dict[str, Any] | None = None) -> Task:
    return runner.enqueue(
        project_id=PROJECT_ID,
        kind="reprocess",
        scope={"document_ids": document_ids, **(scope or {})},
        deadline_seconds=30,
    )


def _task_row(db: Database, task_id: str) -> Task:
    with db.session() as session:
        task = session.get(Task, task_id)
        assert task is not None
        return task


def _steps(db: Database, task_id: str) -> list[TaskStep]:
    with db.session() as session:
        return list(session.execute(select(TaskStep).where(TaskStep.task_id == task_id)).scalars())


def _assert_no_open_steps(db: Database, task_id: str) -> None:
    steps = _steps(db, task_id)
    assert steps, "the task must still expose its steps"
    assert all(step.state not in ("pending", "running") for step in steps), [
        (step.stage, step.document_id, step.state) for step in steps
    ]
    assert all(step.finished_at is not None for step in steps), [
        (step.stage, step.document_id, step.finished_at) for step in steps
    ]


# ---------------------------------------------------------------------------
# 1. execution setup must stay inside the finalize guard
# ---------------------------------------------------------------------------
async def test_execute_missing_template_fails_task_and_unblocks_project(task_env) -> None:
    runner, db = task_env
    task = _enqueue(runner, [_DOCS[0]], scope={"stage": "card", "template_id": "tpl_missing_final"})
    assert runner._claim_next() == task.id

    await asyncio.wait_for(runner._execute(task.id), timeout=5)

    row = _task_row(db, task.id)
    assert row.state == "failed", row.state
    assert row.error_code == "VALIDATION_FAILED"
    assert row.error_message
    assert row.finished_at is not None
    _assert_no_open_steps(db, task.id)
    assert task.id not in runner._running, "a setup failure must release the in-memory running slot"

    followup = _enqueue(runner, [_DOCS[1]], scope={"stage": "card"})
    assert runner._claim_next() == followup.id, "a setup-failed task must not keep its project busy"


async def test_execute_initial_db_error_finalizes_failed_and_unblocks_project(task_env, monkeypatch) -> None:
    runner, db = task_env
    task = _enqueue(runner, [_DOCS[0]], scope={"stage": "card"})
    assert runner._claim_next() == task.id

    real_session = db.session
    calls = {"count": 0}

    @contextlib.contextmanager
    def flaky_session():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("database temporarily unavailable")
        with real_session() as session:
            yield session

    monkeypatch.setattr(db, "session", flaky_session)

    await asyncio.wait_for(runner._execute(task.id), timeout=5)

    row = _task_row(db, task.id)
    assert row.state == "failed", row.state
    assert row.error_code == "INTERNAL_ERROR"
    assert row.finished_at is not None
    _assert_no_open_steps(db, task.id)
    assert task.id not in runner._running

    followup = _enqueue(runner, [_DOCS[1]], scope={"stage": "card"})
    assert runner._claim_next() == followup.id, "an initial DB failure must not keep its project busy"


# ---------------------------------------------------------------------------
# 2. stop / CancelledError must persist an explicit interrupted state
# ---------------------------------------------------------------------------
async def test_stop_marks_inflight_task_interrupted_and_unblocks_project(task_env, monkeypatch) -> None:
    runner, db = task_env
    started = asyncio.Event()

    async def hanging_parse(path):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(tasks_module, "parse_in_pool", hanging_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    first = _enqueue(runner, [_DOCS[0]], scope={"stage": "parse"})
    await runner.start()
    await asyncio.wait_for(started.wait(), timeout=5)

    await asyncio.wait_for(runner.stop(), timeout=5)

    row = _task_row(db, first.id)
    assert row.state != "running", "stop must not leave the persisted task running"
    assert row.state == "interrupted"
    assert row.error_code == "TASK_INTERRUPTED"
    assert row.finished_at is not None
    _assert_no_open_steps(db, first.id)
    assert first.id not in runner._running
    assert getattr(runner, "_exec_tasks", set()) == set()

    followup = _enqueue(runner, [_DOCS[1]], scope={"stage": "parse"})
    assert runner._claim_next() == followup.id, "an interrupted task must not keep its project busy"


async def test_execute_cancelled_before_first_step_marks_claimed_task_interrupted(task_env) -> None:
    runner, db = task_env
    task = _enqueue(runner, [_DOCS[0]], scope={"stage": "parse"})
    assert runner._claim_next() == task.id

    child = runner._spawn_execute(task.id)
    child.cancel()
    with pytest.raises(asyncio.CancelledError):
        await child
    await asyncio.sleep(0)

    row = _task_row(db, task.id)
    assert row.state != "running", "a child cancelled before its first step must not leave the task running"
    assert row.state == "interrupted"
    assert row.error_code == "TASK_INTERRUPTED"
    _assert_no_open_steps(db, task.id)
    assert task.id not in runner._running


# ---------------------------------------------------------------------------
# 3. parse pool: a worker-side deadline, not just future.cancel
# ---------------------------------------------------------------------------
@pytest.fixture()
def parse_pool_env():
    saved_pool = parse_pool._POOL
    saved_closed = parse_pool._POOL_CLOSED
    saved_env = os.environ.pop("COSCIENCE_PARSE_INPROCESS", None)
    saved_timeout = getattr(parse_pool, "PARSE_TIMEOUT_SECONDS", None)
    saved_grace = getattr(parse_pool, "PARSE_TIMEOUT_GRACE_SECONDS", None)
    parse_pool._POOL = None
    parse_pool._POOL_CLOSED = False
    try:
        yield
    finally:
        current = parse_pool._POOL
        if current is not None:
            try:
                current.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001 - a test double may not accept the kwargs
                pass
        parse_pool._POOL = saved_pool
        parse_pool._POOL_CLOSED = saved_closed
        if saved_timeout is not None:
            parse_pool.PARSE_TIMEOUT_SECONDS = saved_timeout
        if saved_grace is not None:
            parse_pool.PARSE_TIMEOUT_GRACE_SECONDS = saved_grace
        if saved_env is not None:
            os.environ["COSCIENCE_PARSE_INPROCESS"] = saved_env


async def test_worker_deadline_stops_long_parse_and_pool_recovers(parse_pool_env, monkeypatch) -> None:
    def slow_parse(path: str) -> dict[str, Any]:
        time.sleep(30.0)
        return {"quality": "good"}

    def fast_parse(path: str) -> dict[str, Any]:
        return {"quality": "good", "parser_version": "final-worker-test"}

    monkeypatch.setattr(parse_pool, "parse_pdf_file", slow_parse)
    monkeypatch.setattr(parse_pool, "PARSE_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(parse_pool, "PARSE_TIMEOUT_GRACE_SECONDS", 1.0)

    def fork_executor(max_workers: int) -> ProcessPoolExecutor:
        # Fork keeps the monkeypatched slow parser visible inside the real
        # worker; the worker still runs in its own process.
        return ProcessPoolExecutor(max_workers=max_workers, mp_context=multiprocessing.get_context("fork"))

    monkeypatch.setattr(parse_pool, "ProcessPoolExecutor", fork_executor)

    started = time.monotonic()
    parse_task = asyncio.create_task(parse_pool.parse_in_pool(pathlib.Path("/fake/final-worker-slow.pdf")))
    worker_pids: set[int] = set()
    capture_deadline = time.monotonic() + 5
    while time.monotonic() < capture_deadline:
        executor = parse_pool._POOL
        processes = getattr(executor, "_processes", None) if executor is not None else None
        if processes:
            worker_pids = {process.pid for process in processes.values()}
            break
        await asyncio.sleep(0.01)

    with pytest.raises(CoScienceError) as caught:
        await parse_task
    elapsed = time.monotonic() - started

    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert isinstance(caught.value.__cause__, TimeoutError)
    assert "worker deadline" in str(caught.value.__cause__), "the timeout must come from the worker's own deadline"
    assert elapsed < 2.0, "the worker's own deadline must fire before any parent-side grace"
    assert worker_pids, "the real worker process must have been started"
    assert parse_pool._POOL is None, "a timed-out worker must be replaced"

    monkeypatch.setattr(parse_pool, "parse_pdf_file", fast_parse)
    assert await parse_pool.parse_in_pool(pathlib.Path("/fake/final-worker-fast.pdf")) == {
        "quality": "good",
        "parser_version": "final-worker-test",
    }

    gone_by = time.monotonic() + 5
    alive: set[int] = set()
    while time.monotonic() < gone_by:
        alive = worker_pids & {process.pid for process in multiprocessing.active_children()}
        if not alive:
            break
        await asyncio.sleep(0.05)
    assert not alive, f"the timed-out worker processes are still alive: {sorted(alive)}"


def test_uncancellable_timeout_future_terminates_its_worker(parse_pool_env, monkeypatch) -> None:
    killed: list[str] = []

    class _RunningFuture:
        def result(self, timeout: float | None = None) -> dict[str, Any]:
            raise TimeoutError("parse worker timed out")

        def cancel(self) -> bool:
            return False

        def done(self) -> bool:
            return False

    class _WorkerProcess:
        pid = 4242

        def kill(self) -> None:
            killed.append("kill")

        def terminate(self) -> None:
            killed.append("terminate")

    class _FakePool:
        def __init__(self) -> None:
            self._processes = {4242: _WorkerProcess()}
            self.shutdowns: list[tuple[bool, bool]] = []

        def submit(self, *args: Any, **kwargs: Any) -> _RunningFuture:
            return _RunningFuture()

        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            self.shutdowns.append((wait, cancel_futures))

    fake = _FakePool()
    monkeypatch.setattr(parse_pool, "_POOL", fake)

    with pytest.raises(TimeoutError):
        parse_pool.parse_sync(pathlib.Path("/fake/final-worker-uncancellable.pdf"))

    assert killed == ["kill"], "a future whose cancel() returns False must have its worker terminated"
    assert parse_pool._POOL is None
    assert fake.shutdowns and fake.shutdowns[-1][1] is True
