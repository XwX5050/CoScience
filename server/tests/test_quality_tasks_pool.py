"""Correctness probes for tasks, events and the parse pool.

Each test pins one audited failure of the pre-fix implementation:

* a document deleted while its parse waits for, or runs in, the pool must
  never be persisted;
* claims exclude in-memory running ids, serialize writes per project and a
  failed claim never leaves a phantom running entry;
* concurrent event writers get unique per-project sequences;
* a broken pool resets instead of silently re-parsing in the main process,
  encrypted PDFs are not retried in-process, and a timeout cancels and resets
  the worker;
* enqueue records the request trace so task events carry it, and notification
  failures never rewrite an already committed business result;
* finalization leaves no pending/running step behind, and a finalize failure
  still lands on a terminal failed state;
* card/parse steps reference a real PaperCard/Artifact row;
* a parse failure synchronizes Document status/quality through the persistence
  helper;
* recovery marks reports left running by a restart as failed.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import pathlib
import threading
import time
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import (
    Artifact,
    Document,
    Event,
    PaperCard,
    ParseRun,
    Project,
    Report,
    Task,
    TaskStep,
)
from app.observability import TRACE_ID
from app.parsing import pool as parse_pool
from app.parsing.pdf import PARSER_VERSION
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.events import emit
from app.services.tasks import TaskRunner

PROJECT_ID = "prj_quality_tasks"
OTHER_PROJECT_ID = "prj_quality_other"
_DOCS = [f"doc_quality_{index}" for index in range(3)]
_OTHER_DOC = "doc_quality_other"


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@pytest.fixture()
def task_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="quality-task-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    gateway = ModelGateway(settings, db, "quality-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Quality tasks", research_direction="feedback"))
        session.add(Project(id=OTHER_PROJECT_ID, name="Other quality tasks"))
        session.flush()
        for index, document_id in enumerate(_DOCS):
            session.add(
                Document(
                    id=document_id,
                    project_id=PROJECT_ID,
                    paper_no=f"P{index + 1}",
                    title=f"Quality paper {index + 1}",
                    file_sha256=f"qualityhash{index}",
                    stored_path=str(tmp_path / f"{document_id}.pdf"),
                    status="parsed",
                    quality="good",
                )
            )
        session.add(
            Document(
                id=_OTHER_DOC,
                project_id=OTHER_PROJECT_ID,
                paper_no="P1",
                title="Other quality paper",
                file_sha256="otherqualityhash",
                stored_path=str(tmp_path / f"{_OTHER_DOC}.pdf"),
                status="parsed",
                quality="good",
            )
        )
    try:
        yield runner, db, settings
    finally:
        with db.session() as session:
            for task in session.execute(select(Task)).scalars():
                cancellations.remove(task.id)
        db.dispose()


def _enqueue(
    runner: TaskRunner,
    document_ids: list[str],
    *,
    kind: str = "literature_review",
    scope: dict[str, Any] | None = None,
    deadline_seconds: int | None = None,
    project_id: str = PROJECT_ID,
) -> Task:
    return runner.enqueue(
        project_id=project_id,
        kind=kind,
        scope={"document_ids": document_ids, **(scope or {})},
        deadline_seconds=deadline_seconds,
    )


def _task_row(db: Database, task_id: str) -> Task:
    with db.session() as session:
        task = session.get(Task, task_id)
        assert task is not None
        return task


def _step_row(db: Database, task_id: str, stage: str, document_id: str | None = None) -> TaskStep:
    with db.session() as session:
        stmt = select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.stage == stage)
        if document_id is None:
            stmt = stmt.where(TaskStep.document_id.is_(None))
        else:
            stmt = stmt.where(TaskStep.document_id == document_id)
        return session.execute(stmt).scalars().one()


def _step_view(db: Database, task_id: str, stage: str, document_id: str | None = None) -> dict[str, Any]:
    row = _step_row(db, task_id, stage, document_id)
    return {
        "id": row.id,
        "stage": row.stage,
        "document_id": row.document_id,
        "state": row.state,
        "validity_key": row.validity_key,
        "attempt": row.attempt,
        "artifact_id": row.artifact_id,
    }


def _set_task(db: Database, task_id: str, **fields: Any) -> None:
    with db.session() as session:
        task = session.get(Task, task_id)
        assert task is not None
        for key, value in fields.items():
            setattr(task, key, value)


def _set_step(db: Database, step_id: str, **fields: Any) -> None:
    with db.session() as session:
        step = session.get(TaskStep, step_id)
        assert step is not None
        for key, value in fields.items():
            setattr(step, key, value)


def _delete_document(db: Database, document_id: str) -> None:
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        document.deleted_at = _utcnow()
        document.status = "deleted"


def _patch_parse_path(monkeypatch) -> None:
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
        raising=False,
    )


def _patch_parse_result(monkeypatch, parsed: dict[str, Any] | None = None) -> list[pathlib.Path]:
    calls: list[pathlib.Path] = []
    result = {"quality": "good", "parser_version": PARSER_VERSION, "pages": [], "text_layer_ratio": 1.0, **(parsed or {})}

    async def fake_parse_in_pool(path):
        calls.append(pathlib.Path(path))
        return dict(result)

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse_in_pool, raising=False)
    _patch_parse_path(monkeypatch)
    return calls


def _patch_persist(monkeypatch, result: dict[str, Any] | None = None) -> list[str]:
    calls: list[str] = []
    payload = {"artifact_id": "art_quality_fake", "quality": "good", **(result or {})}

    def fake_persist(session, settings, document_id, parsed, run_id=None):
        calls.append(document_id)
        document = session.get(Document, document_id)
        assert document is not None
        document.status = "parsed"
        document.quality = "good"
        return dict(payload)

    monkeypatch.setattr(tasks_module.documents_service, "persist_parse", fake_persist)
    return calls


class _FakeFuture:
    def __init__(self, *, result: dict[str, Any] | None = None, error: BaseException | None = None) -> None:
        self._result = result
        self._error = error
        self.cancelled = False

    def result(self, timeout: float | None = None) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return dict(self._result or {})

    def cancel(self) -> bool:
        self.cancelled = True
        return True


class _FakePool:
    def __init__(self, future_factory) -> None:
        self._future_factory = future_factory
        self.submissions = 0
        self.shutdowns: list[tuple[bool, bool]] = []

    def submit(self, fn, *args, **kwargs) -> Future:
        self.submissions += 1
        return self._future_factory()

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        self.shutdowns.append((wait, cancel_futures))


@pytest.fixture()
def pool_env():
    saved_pool = parse_pool._POOL
    saved_closed = parse_pool._POOL_CLOSED
    saved_env = os.environ.pop("COSCIENCE_PARSE_INPROCESS", None)
    parse_pool._POOL = None
    parse_pool._POOL_CLOSED = False
    try:
        yield
    finally:
        current = parse_pool._POOL
        if current is not None and current is not saved_pool:
            try:
                current.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001 - a fake pool may not accept the kwargs
                pass
        parse_pool._POOL = saved_pool
        parse_pool._POOL_CLOSED = saved_closed
        if saved_env is not None:
            os.environ["COSCIENCE_PARSE_INPROCESS"] = saved_env


# ---------------------------------------------------------------------------
# 1. parse pool lifecycle
# ---------------------------------------------------------------------------
def test_pool_creation_is_serialized_under_concurrency(pool_env, monkeypatch) -> None:
    constructed: list[int] = []
    guard = threading.Lock()

    def constructor(max_workers: int) -> _FakePool:
        with guard:
            constructed.append(max_workers)
        time.sleep(0.05)
        return _FakePool(lambda: _FakeFuture(result={"quality": "good"}))

    monkeypatch.setattr(parse_pool, "ProcessPoolExecutor", constructor)
    in_process: list[pathlib.Path] = []
    monkeypatch.setattr(
        parse_pool,
        "parse_pdf_file",
        lambda path: in_process.append(pathlib.Path(path)) or {"quality": "main"},
    )
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors, errors
    assert len(constructed) == 1, "the first pool creation must happen exactly once"
    assert in_process == [], "a working pool must never re-parse in the main process"


def test_broken_process_pool_resets_without_main_process_reparse(pool_env, monkeypatch) -> None:
    fake = _FakePool(lambda: _FakeFuture(error=BrokenProcessPool("worker died")))
    monkeypatch.setattr(parse_pool, "_POOL", fake)
    in_process: list[pathlib.Path] = []
    monkeypatch.setattr(
        parse_pool,
        "parse_pdf_file",
        lambda path: in_process.append(pathlib.Path(path)) or {"quality": "main"},
    )

    with pytest.raises(BrokenProcessPool):
        parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert in_process == [], "a broken pool must never silently re-parse in the main process"
    assert parse_pool._POOL is None, "a broken pool must be reset so the next parse creates a fresh one"
    assert fake.shutdowns and fake.shutdowns[-1][1] is True


def test_broken_process_pool_at_submit_resets_without_main_process_reparse(pool_env, monkeypatch) -> None:
    shutdowns: list[tuple[bool, bool]] = []

    class SubmitBrokenPool:
        def submit(self, fn, *args, **kwargs):
            raise BrokenProcessPool("worker died before scheduling")

        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            shutdowns.append((wait, cancel_futures))

    monkeypatch.setattr(parse_pool, "_POOL", SubmitBrokenPool())
    in_process: list[pathlib.Path] = []
    monkeypatch.setattr(
        parse_pool,
        "parse_pdf_file",
        lambda path: in_process.append(pathlib.Path(path)) or {"quality": "main"},
    )

    with pytest.raises(BrokenProcessPool):
        parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert in_process == [], "a broken pool at submit time is not a shutdown race"
    assert parse_pool._POOL is None
    assert shutdowns and shutdowns[-1][1] is True


def test_permission_error_is_not_replayed_in_main_process(pool_env, monkeypatch) -> None:
    fake = _FakePool(lambda: _FakeFuture(error=PermissionError("encrypted")))
    monkeypatch.setattr(parse_pool, "_POOL", fake)
    in_process: list[pathlib.Path] = []
    monkeypatch.setattr(
        parse_pool,
        "parse_pdf_file",
        lambda path: in_process.append(pathlib.Path(path)) or {"quality": "main"},
    )

    with pytest.raises(PermissionError):
        parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert in_process == [], "an encrypted PDF is a worker result, not a pool failure"
    assert parse_pool._POOL is fake, "a task-level error must not reset a healthy pool"


def test_parse_timeout_cancels_future_and_resets_pool(pool_env, monkeypatch) -> None:
    future = _FakeFuture(error=TimeoutError("parse worker timed out"))
    fake = _FakePool(lambda: future)
    monkeypatch.setattr(parse_pool, "_POOL", fake)

    with pytest.raises(TimeoutError):
        parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert future.cancelled, "a timed out parse must try to cancel its future"
    assert parse_pool._POOL is None, "a timed out worker must be replaced instead of blocking the pool forever"
    assert fake.shutdowns and fake.shutdowns[-1][1] is True


def test_start_pool_reopens_after_shutdown(pool_env, monkeypatch) -> None:
    fake = _FakePool(lambda: _FakeFuture(result={"quality": "good"}))
    monkeypatch.setattr(parse_pool, "_POOL", fake)

    parse_pool.shutdown_pool()
    assert parse_pool._POOL_CLOSED is True
    assert fake.shutdowns

    parse_pool.start_pool()
    assert parse_pool._POOL_CLOSED is False, "a new app lifetime must be able to reopen the parse pool"


# ---------------------------------------------------------------------------
# 2. event sequence uniqueness
# ---------------------------------------------------------------------------
def test_event_sequence_is_unique_under_concurrent_writers(task_env) -> None:
    _runner, db, _settings = task_env
    writers = 8
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            with db.session() as session:
                session.execute(select(Event.id).limit(1)).all()
                barrier.wait(timeout=10)
                emit(session, PROJECT_ID, "quality.concurrency", {"index": index})
                time.sleep(0.02)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors, errors
    with db.session() as session:
        sequences = list(
            session.execute(
                select(Event.seq).where(Event.project_id == PROJECT_ID, Event.type == "quality.concurrency")
            ).scalars()
        )
    assert len(sequences) == writers
    assert len(set(sequences)) == writers, f"duplicate event sequences: {sorted(sequences)}"


# ---------------------------------------------------------------------------
# 3. claim selection and failure isolation
# ---------------------------------------------------------------------------
def _reprocess(runner: TaskRunner, document_id: str, stage: str, *, priority: int, project_id: str = PROJECT_ID) -> Task:
    task = _enqueue(
        runner,
        [document_id],
        kind="reprocess",
        scope={"stage": stage},
        project_id=project_id,
    )
    _set_task(runner.db, task.id, priority=priority)
    return task


def test_claim_next_skips_in_memory_running_ids(task_env) -> None:
    runner, _db, _settings = task_env
    first = _reprocess(runner, _DOCS[0], "parse", priority=10)
    second = _reprocess(runner, _OTHER_DOC, "parse", priority=1, project_id=OTHER_PROJECT_ID)
    runner._running.add(first.id)

    claimed = runner._claim_next()

    assert claimed == second.id, "an id already claimed in memory must not hide the next runnable task"
    assert first.id in runner._running


def test_claim_next_serializes_writes_in_the_same_project(task_env) -> None:
    runner, db, _settings = task_env
    first = _reprocess(runner, _DOCS[0], "parse", priority=10)
    second = _reprocess(runner, _DOCS[0], "card", priority=5)

    assert runner._claim_next() == first.id
    assert _task_row(db, first.id).state == "running"
    assert runner._claim_next() is None, "a second write task in the same project must wait"

    _set_task(db, first.id, state="complete", finished_at=_utcnow())
    assert runner._claim_next() == second.id


def test_claim_failure_does_not_pollute_running_set(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _reprocess(runner, _DOCS[0], "parse", priority=1)

    def failing_emit(*args, **kwargs):
        raise RuntimeError("event sink down")

    with monkeypatch.context() as patch:
        patch.setattr(tasks_module, "emit", failing_emit)
        with pytest.raises(RuntimeError):
            runner._claim_next()

    assert task.id not in runner._running, "a failed claim must not leave a phantom running entry"
    assert _task_row(db, task.id).state == "pending"
    assert runner._claim_next() == task.id


# ---------------------------------------------------------------------------
# 4. document deleted during parse
# ---------------------------------------------------------------------------
async def test_parse_deleted_during_parse_is_not_persisted(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    persisted: list[str] = []
    monkeypatch.setattr(
        tasks_module.documents_service,
        "persist_parse",
        lambda *args, **kwargs: persisted.append("called") or {"artifact_id": "art_deleted"},
    )
    _patch_parse_path(monkeypatch)

    async def parse_then_delete(path):
        _delete_document(db, _DOCS[0])
        return {"quality": "good", "parser_version": PARSER_VERSION, "pages": []}

    monkeypatch.setattr(tasks_module, "parse_in_pool", parse_then_delete, raising=False)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert persisted == [], "a document deleted while parsing must not be persisted"
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "cancelled"
    assert step.error_code == "DOCUMENT_DELETED"
    with db.session() as session:
        document = session.get(Document, _DOCS[0])
        assert document is not None and document.status == "deleted"
        runs = list(session.execute(select(ParseRun).where(ParseRun.document_id == _DOCS[0])).scalars())
    assert runs == []


async def test_parse_deleted_while_waiting_for_semaphore_is_not_started(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    parse_calls: list[pathlib.Path] = []
    _patch_parse_result(monkeypatch, parsed={"quality": "good"})
    monkeypatch.setattr(
        tasks_module,
        "parse_in_pool",
        lambda path: parse_calls.append(pathlib.Path(path)) or {"quality": "good"},
        raising=False,
    )
    persisted: list[str] = []
    monkeypatch.setattr(
        tasks_module.documents_service,
        "persist_parse",
        lambda *args, **kwargs: persisted.append("called") or {"artifact_id": "art_late"},
    )
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    runner._parse_semaphore = semaphore
    running = asyncio.create_task(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None)
    )
    await asyncio.sleep(0.05)
    _delete_document(db, _DOCS[0])
    semaphore.release()
    await asyncio.wait_for(running, timeout=5)

    assert parse_calls == [], "a document deleted while waiting for the semaphore must not be parsed"
    assert persisted == []
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "cancelled"
    assert step.error_code == "DOCUMENT_DELETED"


# ---------------------------------------------------------------------------
# 5. trace propagation
# ---------------------------------------------------------------------------
async def test_enqueue_trace_is_applied_to_task_events_and_restored(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    token = TRACE_ID.set("tr_quality_enqueue")
    try:
        task = _enqueue(runner, [_DOCS[0]])
    finally:
        TRACE_ID.reset(token)

    assert _task_row(db, task.id).scope_json.get("_trace_id") == "tr_quality_enqueue"

    async def noop(*args, **kwargs):
        return None

    for name in ("_run_parse", "_run_card", "_run_matrix", "_run_verify"):
        monkeypatch.setattr(runner, name, noop)
    assert TRACE_ID.get() is None

    await asyncio.wait_for(runner._execute(task.id), timeout=5)

    with db.session() as session:
        events = list(
            session.execute(
                select(Event).where(Event.project_id == PROJECT_ID, Event.type == "task.finished")
            ).scalars()
        )
    assert events, "finalization must still emit its terminal event"
    assert events[-1].trace_id == "tr_quality_enqueue"
    assert TRACE_ID.get() is None, "the task trace must not leak into the caller context"


def test_task_started_event_carries_the_enqueue_trace(task_env) -> None:
    runner, db, _settings = task_env
    token = TRACE_ID.set("tr_quality_started")
    try:
        task = _enqueue(runner, [_DOCS[0]])
    finally:
        TRACE_ID.reset(token)
    assert TRACE_ID.get() is None

    assert runner._claim_next() == task.id

    with db.session() as session:
        event = session.execute(
            select(Event).where(Event.project_id == PROJECT_ID, Event.type == "task.started")
        ).scalars().one()
    assert event.trace_id == "tr_quality_started"
    assert TRACE_ID.get() is None, "the claim trace must not leak into the scheduler context"


# ---------------------------------------------------------------------------
# 6. real artifact references
# ---------------------------------------------------------------------------
async def test_parse_step_records_a_real_parse_artifact(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _patch_parse_result(monkeypatch, parsed={"quality": "good"})
    _patch_parse_path(monkeypatch)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "succeeded", step.error_message
    assert step.artifact_id
    with db.session() as session:
        artifact = session.get(Artifact, step.artifact_id)
    assert artifact is not None, "a parse step must point at its real Artifact row"
    assert artifact.kind == "parse"
    assert artifact.key == _DOCS[0]


async def test_card_step_records_a_real_paper_card(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        with db_arg.session() as session:
            session.add(
                PaperCard(
                    id="card_quality_real",
                    project_id=project_id,
                    document_id=document_id,
                    artifact_version=1,
                    fields_json={},
                    prompt_hash="quality-card-prompt",
                    validity_key="quality-card-key",
                    is_current=True,
                )
            )
        return {"document_id": document_id, "artifact_version": 1, "model_call_id": "mc_quality"}

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)

    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "card", _DOCS[0])
    assert step.state == "succeeded", step.error_message
    assert step.artifact_id == "card_quality_real"
    with db.session() as session:
        card = session.get(PaperCard, step.artifact_id)
    assert card is not None, "a card step must point at the real PaperCard row"


# ---------------------------------------------------------------------------
# 7. finalize and notification failures
# ---------------------------------------------------------------------------
def _succeed_all_steps(db: Database, task_id: str) -> None:
    with db.session() as session:
        for step in session.execute(select(TaskStep).where(TaskStep.task_id == task_id)).scalars():
            step.state = "succeeded"
            step.finished_at = _utcnow()


def test_enqueue_and_cancel_survive_event_notification_failure(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env

    def failing_emit(*args, **kwargs):
        raise RuntimeError("event sink down")

    monkeypatch.setattr(tasks_module, "emit", failing_emit)

    task = _enqueue(runner, [_DOCS[0]])
    assert _task_row(db, task.id).state == "pending"
    assert runner.cancel(task.id)["state"] == "cancelled"
    assert _task_row(db, task.id).state == "cancelled"


def test_finalize_leaves_no_pending_step_behind(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _set_task(db, task.id, state="running")

    runner._finalize(task.id, error=CoScienceError("MODEL_TIMEOUT"))

    row = _task_row(db, task.id)
    assert row.state == "failed"
    assert row.finished_at is not None
    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert steps
    assert all(step.state not in ("pending", "running") for step in steps), [
        (step.stage, step.state) for step in steps
    ]
    assert all(step.finished_at is not None for step in steps)


def test_finalize_cancels_pending_steps_of_a_cancelled_task(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _set_task(db, task.id, state="cancelled", finished_at=_utcnow())

    runner._finalize(task.id)

    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert steps
    assert all(step.state == "cancelled" for step in steps), [(step.stage, step.state) for step in steps]


def test_finalize_survives_event_notification_failure(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _succeed_all_steps(db, task.id)
    _set_task(db, task.id, state="running")

    def failing_emit(*args, **kwargs):
        raise RuntimeError("event sink down")

    monkeypatch.setattr(tasks_module, "emit", failing_emit)
    runner._finalize(task.id)

    row = _task_row(db, task.id)
    assert row.state == "complete"
    assert row.finished_at is not None


def test_progress_notification_failure_does_not_fail_a_succeeded_step(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    step = _step_row(db, task.id, "parse", _DOCS[0])
    _set_step(db, step.id, state="succeeded", finished_at=_utcnow())
    _set_task(db, task.id, state="running")

    def failing_emit(*args, **kwargs):
        raise RuntimeError("progress sink down")

    monkeypatch.setattr(tasks_module, "emit", failing_emit)
    runner._bump(task.id)

    assert _task_row(db, task.id).units_completed == 1
    assert _step_row(db, task.id, "parse", _DOCS[0]).state == "succeeded"


async def test_parse_notification_failure_keeps_the_step_succeeded(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _patch_parse_result(monkeypatch, parsed={"quality": "good"})
    _patch_persist(monkeypatch, result={"artifact_id": "art_notify"})

    def failing_emit(*args, **kwargs):
        raise RuntimeError("notification sink down")

    monkeypatch.setattr(tasks_module, "emit", failing_emit)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "succeeded", "a notification failure must not rewrite a committed parse result"


async def test_card_notification_failure_keeps_the_step_succeeded(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        with db_arg.session() as session:
            session.add(
                PaperCard(
                    id="card_quality_notify",
                    project_id=project_id,
                    document_id=document_id,
                    artifact_version=1,
                    fields_json={},
                    prompt_hash="quality-card-prompt",
                    validity_key="quality-card-key",
                    is_current=True,
                )
            )
        return {"document_id": document_id, "artifact_version": 1, "model_call_id": "mc_quality"}

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)

    def failing_emit(*args, **kwargs):
        raise RuntimeError("notification sink down")

    monkeypatch.setattr(tasks_module, "emit", failing_emit)

    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "card", _DOCS[0])
    assert step.state == "succeeded", "a notification failure must not rewrite a committed card result"


def test_finalize_failure_lands_on_a_terminal_state(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _set_task(db, task.id, state="running")

    def exploding_finalize(*args, **kwargs):
        raise RuntimeError("finalize internals failed")

    monkeypatch.setattr(runner, "_finalize_state", exploding_finalize, raising=False)
    runner._finalize(task.id)

    row = _task_row(db, task.id)
    assert row.state == "failed", "a failed finalize must not leave a phantom in-progress task"
    assert row.error_code == "INTERNAL_ERROR"
    assert row.finished_at is not None
    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert all(step.state not in ("pending", "running") for step in steps), [
        (step.stage, step.state) for step in steps
    ]


# ---------------------------------------------------------------------------
# 8. parse failure synchronizes the document
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "error, code, quality",
    [
        (PermissionError("encrypted"), "PDF_ENCRYPTED", "encrypted"),
        (ValueError("not a pdf"), "PDF_CORRUPTED", "corrupted"),
    ],
)
async def test_parse_failure_marks_the_document_failed(
    task_env, monkeypatch, error: BaseException, code: str, quality: str
) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _patch_parse_path(monkeypatch)

    async def failing_parse(path):
        raise error

    monkeypatch.setattr(tasks_module, "parse_in_pool", failing_parse, raising=False)
    calls: list[tuple[str, str | None]] = []

    def fake_mark_parse_failed(session, document_id, error_code=None):
        calls.append((document_id, error_code))
        document = session.get(Document, document_id)
        assert document is not None
        document.status = "failed"
        document.quality = quality

    monkeypatch.setattr(
        tasks_module.documents_persist,
        "mark_parse_failed",
        fake_mark_parse_failed,
        raising=False,
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "failed"
    assert step.error_code == code
    assert calls == [(_DOCS[0], code)], "a parse failure must be reported to the persistence helper"
    with db.session() as session:
        document = session.get(Document, _DOCS[0])
        assert document is not None
        assert document.status == "failed"
        assert document.quality == quality


async def test_encrypted_parse_uses_the_real_persistence_helper(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[1]])
    _patch_parse_path(monkeypatch)

    async def failing_parse(path):
        raise PermissionError("encrypted")

    monkeypatch.setattr(tasks_module, "parse_in_pool", failing_parse, raising=False)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[1]), None, {}, None),
        timeout=5,
    )

    with db.session() as session:
        document = session.get(Document, _DOCS[1])
    assert document is not None
    assert document.status == "failed", "the real persistence helper must receive the failure"
    assert document.quality == "encrypted"


# ---------------------------------------------------------------------------
# 9. recovery of interrupted reports
# ---------------------------------------------------------------------------
def test_recover_marks_a_running_report_failed(task_env) -> None:
    runner, db, _settings = task_env
    with db.session() as session:
        session.add(
            Report(
                id="rpt_quality_running",
                project_id=PROJECT_ID,
                document_id=_DOCS[0],
                focus="",
                status="running",
                requested_by="user",
            )
        )

    result = runner.recover()

    with db.session() as session:
        report = session.get(Report, "rpt_quality_running")
    assert report is not None
    assert report.status == "failed", "a report left running by a restart is not ready"
    assert (report.error_json or {}).get("error") == "SIDECAR_RESTARTED"
    assert result["interrupted_reports"] == 1
