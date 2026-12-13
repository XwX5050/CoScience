"""Persistent task/runner regressions for the backend refactor (task scope 6).

Each test exercises one documented failure of the pre-refactor runner: sibling
coroutine lifetime, resume freshness, verification identity, progress accounting
and enqueue identity. The production entry points stay ``TaskRunner`` and the
existing service functions.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
from typing import Any

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import (
    Artifact,
    Base,
    Block,
    Document,
    Event,
    Evidence,
    Matrix,
    Page,
    ParseRun,
    Project,
    Task,
    TaskStep,
)
from app.parsing.pdf import PARSER_VERSION, quote_hash
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.tasks import TaskRunner

PROJECT_ID = "prj_task_scope"
_DOCS = [f"doc_scope_{index}" for index in range(4)]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _as_utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


@pytest.fixture()
def task_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="task-test-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    gateway = ModelGateway(settings, db, "test-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Task scope", research_direction="feedback"))
        session.flush()
        for index, document_id in enumerate(_DOCS):
            session.add(
                Document(
                    id=document_id,
                    project_id=PROJECT_ID,
                    paper_no=f"P{index + 1}",
                    title=f"Paper {index + 1}",
                    file_sha256=f"hash{index}",
                    stored_path=str(tmp_path / f"{document_id}.pdf"),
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
) -> Task:
    return runner.enqueue(
        project_id=PROJECT_ID,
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
        step = session.execute(stmt).scalars().one()
        return step


def _step_view(db: Database, task_id: str, stage: str, document_id: str | None = None) -> dict[str, Any]:
    with db.session() as session:
        stmt = select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.stage == stage)
        if document_id is None:
            stmt = stmt.where(TaskStep.document_id.is_(None))
        else:
            stmt = stmt.where(TaskStep.document_id == document_id)
        step = session.execute(stmt).scalars().one()
        return {
            "id": step.id,
            "stage": step.stage,
            "document_id": step.document_id,
            "state": step.state,
            "validity_key": step.validity_key,
            "attempt": step.attempt,
            "artifact_id": step.artifact_id,
        }


def _event_types(db: Database) -> list[str]:
    with db.session() as session:
        return [
            row
            for row in session.execute(select(Event.type).where(Event.project_id == PROJECT_ID).order_by(Event.id)).scalars()
        ]


def _count(db: Database, model: Any) -> int:
    with db.session() as session:
        return int(session.execute(select(func.count()).select_from(model)).scalar_one())


# --------------------------------------------------------------------------
# 1. child lifetime and terminal writes
# --------------------------------------------------------------------------
async def test_unexpected_card_error_cancels_siblings_before_finalize(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled: list[str] = []
    finished: list[str] = []

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        if document_id == _DOCS[0]:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(document_id)
                raise
            finished.append(document_id)
            return {"document_id": document_id, "artifact_version": 1}
        await started.wait()
        raise RuntimeError("unexpected card crash")

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    children: list[asyncio.Task] = []
    try:
        await asyncio.wait_for(runner._execute(task.id), timeout=2)
        children = [child for child in asyncio.all_tasks() if child is not asyncio.current_task()]
        if not cancelled:
            # Older behaviour: the runner finalizes while the sibling still runs.
            release.set()
            await asyncio.sleep(0.2)
            children = [child for child in asyncio.all_tasks() if child is not asyncio.current_task()]
        assert cancelled == [_DOCS[0]], "sibling card must be cancelled and awaited"
        assert finished == []
        card_step = _step_row(db, task.id, "card", _DOCS[0])
        assert card_step.state != "succeeded", "no step write after finalize"
        assert card_step.finished_at is None or card_step.error_code == "INTERNAL_ERROR"
        serialized = _event_types(db)
        assert "document.analyzed" not in serialized
        assert serialized[-1] == "task.finished", serialized
        row = _task_row(db, task.id)
        assert row.state == "failed"
        assert row.error_code == "INTERNAL_ERROR"
        assert row.units_completed == 0
    finally:
        release.set()
        for child in children:
            child.cancel()
        if children:
            await asyncio.gather(*children, return_exceptions=True)


def test_terminal_task_rejects_late_step_progress_and_finalize(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    parse_step = _step_row(db, task.id, "parse", _DOCS[0])
    with db.session() as session:
        row = session.get(Task, task.id)
        assert row is not None
        step = session.get(TaskStep, parse_step.id)
        assert step is not None
        row.state = "complete"
        row.units_completed = row.units_total
        step.state = "succeeded"
        step.finished_at = _utcnow()
    events_before = _count(db, Event)
    finished_at = _task_row(db, task.id).finished_at

    assert runner._set_step(parse_step.id, state="running", attempt=9, error_code="LATE") is False
    runner._bump(task.id)
    runner._finalize(task.id)

    step_after = _step_row(db, task.id, "parse", _DOCS[0])
    assert step_after.state == "succeeded"
    assert step_after.attempt == 0
    row_after = _task_row(db, task.id)
    assert row_after.units_completed == row_after.units_total
    assert row_after.finished_at == finished_at
    assert _count(db, Event) == events_before


# --------------------------------------------------------------------------
# 2. parse reuse, semaphore re-checks and pool timeout
# --------------------------------------------------------------------------
def _add_parse_run(db: Database, document_id: str, parser_version: str = PARSER_VERSION) -> None:
    with db.session() as session:
        session.add(
            ParseRun(
                id=f"pr_{document_id}_{parser_version}",
                document_id=document_id,
                parser_version=parser_version,
                status="succeeded",
                quality="good",
                text_layer_ratio=1.0,
                started_at=_utcnow(),
                finished_at=_utcnow(),
            )
        )


def _patch_parse(monkeypatch, calls: list[pathlib.Path], parsed: dict[str, Any] | None = None) -> None:
    result = parsed or {"quality": "good", "parser_version": PARSER_VERSION}

    async def fake_parse_in_pool(path):
        calls.append(pathlib.Path(path))
        return dict(result)

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse_in_pool)

    def fake_persist(session, settings_arg, document_id, parsed_arg, run_id=None):
        document = session.get(Document, document_id)
        assert document is not None
        document.status = "parsed"
        document.quality = "good"
        return {"status": "parsed", "document_id": document_id}

    monkeypatch.setattr(tasks_module.documents_service, "persist_parse", fake_persist)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings_arg, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
        raising=False,
    )


async def test_succeeded_parse_is_rechecked_against_current_file_hash(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0])
    with db.session() as session:
        step = session.execute(
            select(TaskStep).where(TaskStep.task_id == task.id, TaskStep.stage == "parse")
        ).scalars().one()
        step.state = "succeeded"
        step.validity_key = f"old-hash:{PARSER_VERSION}"
        step.attempt = 1
        step.finished_at = _utcnow()
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert calls, "a succeeded step with a stale file hash must be re-parsed"
    step_after = _step_row(db, task.id, "parse", _DOCS[0])
    assert step_after.state == "succeeded"
    assert step_after.validity_key == f"hash0:{PARSER_VERSION}"
    assert step_after.attempt == 2


async def test_succeeded_parse_is_rechecked_against_parser_version(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0], parser_version="0.0")
    with db.session() as session:
        step = session.execute(
            select(TaskStep).where(TaskStep.task_id == task.id, TaskStep.stage == "parse")
        ).scalars().one()
        step.state = "succeeded"
        step.validity_key = f"hash0:{PARSER_VERSION}"
        step.attempt = 1
        step.finished_at = _utcnow()
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert calls, "a parse produced by an older parser must be re-run"
    step_after = _step_row(db, task.id, "parse", _DOCS[0])
    assert step_after.state == "succeeded"
    assert step_after.validity_key == f"hash0:{PARSER_VERSION}"
    assert step_after.attempt == 2


async def test_current_succeeded_parse_is_not_reparsed(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0])
    with db.session() as session:
        step = session.execute(
            select(TaskStep).where(TaskStep.task_id == task.id, TaskStep.stage == "parse")
        ).scalars().one()
        step.state = "succeeded"
        step.validity_key = f"hash0:{PARSER_VERSION}"
        step.attempt = 1
        step.finished_at = _utcnow()
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert calls == []
    step_after = _step_row(db, task.id, "parse", _DOCS[0])
    assert step_after.state == "succeeded"
    assert step_after.attempt == 1


async def test_immediately_previous_parser_run_is_not_reused_on_next_analyze(task_env, monkeypatch) -> None:
    """A checkpoint written by adapter-4 must be re-parsed after the version bump."""
    runner, db, _settings = task_env
    document_id = _DOCS[0]
    previous_version = "4.2.3-adapter-4"
    task = _enqueue(runner, [document_id])
    _add_parse_run(db, document_id, parser_version=previous_version)
    old_quote = "Participants were randomly assigned to each of the four conditions:"
    old_evidence_id = "EV-OLD-ADAPTER-4"
    with db.session() as session:
        session.add(
            Page(
                id="pg_old_adapter_4",
                document_id=document_id,
                parse_run_id=f"pr_{document_id}_{previous_version}",
                pdf_page_index=4,
                width=612.0,
                height=792.0,
                text=old_quote,
                text_source="mineru_native",
            )
        )
        session.flush()
        session.add(
            Block(
                id="blk_old_adapter_4",
                document_id=document_id,
                page_id="pg_old_adapter_4",
                page_index=4,
                block_no=0,
                reading_order=0,
                kind="text",
                block_type="body",
                bbox_json=[0.3, 0.3, 0.9, 0.4],
                char_start=0,
                char_end=len(old_quote),
                text=old_quote,
                section="methods",
                indexed=True,
            )
        )
        session.flush()
        session.add(
            Evidence(
                id=old_evidence_id,
                project_id=PROJECT_ID,
                document_id=document_id,
                block_id="blk_old_adapter_4",
                page_id="pg_old_adapter_4",
                page_index=4,
                quote_raw=old_quote,
                quote_norm=old_quote,
                quote_hash=quote_hash(old_quote),
                bbox_json=[0.3, 0.3, 0.9, 0.4],
                char_start=0,
                char_end=len(old_quote),
                parser_version=previous_version,
                state="active",
                confidence="high",
            )
        )
        step = session.execute(
            select(TaskStep).where(TaskStep.task_id == task.id, TaskStep.stage == "parse")
        ).scalars().one()
        step.state = "succeeded"
        step.validity_key = f"hash0:{previous_version}"
        step.attempt = 1
        step.finished_at = _utcnow()
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)

    assert runner._parse_reusable(task.id, document_id) is None

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", document_id), None, {}, None),
        timeout=5,
    )

    assert calls == [pathlib.Path(f"/fake/{document_id}.pdf")]
    step_after = _step_row(db, task.id, "parse", document_id)
    assert step_after.state == "succeeded"
    assert step_after.attempt == 2
    assert step_after.validity_key == f"hash0:{PARSER_VERSION}"
    with db.session() as session:
        old_evidence = session.get(Evidence, old_evidence_id)
        assert old_evidence is not None
        assert old_evidence.parser_version == previous_version


async def test_parse_rechecks_cancellation_after_acquiring_semaphore(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    runner._parse_semaphore = semaphore
    step = _step_view(db, task.id, "parse", _DOCS[0])
    running = asyncio.create_task(runner._run_parse(task.id, step, None, {}, None))
    await asyncio.sleep(0.05)
    runner.cancel(task.id)
    semaphore.release()
    await asyncio.wait_for(running, timeout=5)

    assert calls == [], "cancelled parsing must not start after the semaphore wait"
    assert _step_row(db, task.id, "parse", _DOCS[0]).state == "cancelled"


async def test_parse_rechecks_deadline_after_acquiring_semaphore(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]], deadline_seconds=60)
    calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, calls)
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    runner._parse_semaphore = semaphore
    step = _step_view(db, task.id, "parse", _DOCS[0])
    running = asyncio.create_task(runner._run_parse(task.id, step, None, {}, None))
    await asyncio.sleep(0.05)
    with db.session() as session:
        row = session.get(Task, task.id)
        assert row is not None
        row.deadline_at = _utcnow() - dt.timedelta(seconds=1)
    semaphore.release()
    await asyncio.wait_for(running, timeout=5)

    assert calls == [], "an expired parse must not start after the semaphore wait"
    step_after = _step_row(db, task.id, "parse", _DOCS[0])
    assert step_after.state == "failed"
    assert step_after.error_code == "DEADLINE_EXCEEDED"


async def test_parse_pool_timeout_maps_to_deadline_error(monkeypatch) -> None:
    from app.parsing import pool

    def timeout_parse(path):
        raise TimeoutError("parse worker timed out")

    monkeypatch.setattr(pool, "parse_sync", timeout_parse)
    with pytest.raises(CoScienceError) as caught:
        await pool.parse_in_pool(pathlib.Path("/fake/paper.pdf"))
    assert caught.value.code == "DEADLINE_EXCEEDED"
    assert callable(pool.parse_sync)


# --------------------------------------------------------------------------
# 3. resume: saved round budget, terminal metadata, progress/attempt
# --------------------------------------------------------------------------
def _set_task(db: Database, task_id: str, **fields: Any) -> None:
    with db.session() as session:
        task = session.get(Task, task_id)
        assert task is not None
        for key, value in fields.items():
            setattr(task, key, value)


def _set_step_fields(db: Database, step_id: str, **fields: Any) -> None:
    with db.session() as session:
        step = session.get(TaskStep, step_id)
        assert step is not None
        for key, value in fields.items():
            setattr(step, key, value)


def _age_task_for_resume(db: Database, task: Task, document_id: str) -> None:
    past = _utcnow() - dt.timedelta(hours=1)
    parse_step = _step_row(db, task.id, "parse", document_id)
    card_step = _step_row(db, task.id, "card", document_id)
    _set_task(
        db,
        task.id,
        state="failed",
        error_code="MODEL_TIMEOUT",
        error_message="模型超时",
        finished_at=past,
        deadline_at=past,
        units_completed=task.units_total,
    )
    _set_step_fields(
        db,
        parse_step.id,
        state="failed",
        started_at=past,
        finished_at=past,
        artifact_id="art_old",
        attempt=2,
        error_code="PDF_CORRUPTED",
        error_message="旧错误",
        detail_json={"reused": True},
    )
    _set_step_fields(db, card_step.id, state="succeeded", started_at=past, finished_at=past, validity_key="card_key")


@pytest.mark.parametrize("stored_budget, expected_budget", [(7, 7), (None, 120)])
def test_resume_refreshes_deadline_from_saved_round_budget(task_env, stored_budget, expected_budget) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]], deadline_seconds=7)
    _age_task_for_resume(db, task, _DOCS[0])
    if stored_budget is None:
        with db.session() as session:
            row = session.get(Task, task.id)
            assert row is not None
            scope = dict(row.scope_json or {})
            scope.pop("deadline_seconds", None)
            row.scope_json = scope
    else:
        assert _task_row(db, task.id).scope_json.get("deadline_seconds") == stored_budget
    before = _utcnow()
    runner.resume(task.id)
    after = _utcnow()

    row = _task_row(db, task.id)
    assert row.state == "pending"
    assert row.finished_at is None
    assert row.error_code is None
    assert row.error_message is None
    assert row.deadline_at is not None
    deadline = _as_utc(row.deadline_at)
    assert before + dt.timedelta(seconds=expected_budget - 1) <= deadline <= after + dt.timedelta(seconds=expected_budget + 1)


def test_resume_clears_reset_step_metadata_and_recounts_units(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]], deadline_seconds=7)
    _age_task_for_resume(db, task, _DOCS[0])

    runner.resume(task.id)

    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "pending"
    assert step.started_at is None
    assert step.finished_at is None
    assert step.artifact_id is None
    assert step.detail_json == {}
    assert step.error_code is None
    assert step.error_message is None
    assert step.attempt == 2, "attempt history must survive a resume"
    row = _task_row(db, task.id)
    assert row.units_completed == 1, "units must recount successful steps"
    assert row.units_completed <= row.units_total


# --------------------------------------------------------------------------
# 4. enqueue identity and matrix preconditions
# --------------------------------------------------------------------------
def test_enqueue_identity_includes_stage_faults_and_deadline(task_env) -> None:
    runner, db, _settings = task_env
    base = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"}, deadline_seconds=10)
    identical = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"}, deadline_seconds=10)
    assert identical.id == base.id
    assert _task_row(db, base.id).scope_json["deadline_seconds"] == 10

    other_stage = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "card"}, deadline_seconds=10)
    assert other_stage.id != base.id, "parse and card reprocess tasks are not duplicates"

    with_faults = _enqueue(
        runner,
        [_DOCS[0]],
        kind="reprocess",
        scope={"stage": "parse", "faults": {_DOCS[0]: "429"}},
        deadline_seconds=10,
    )
    assert with_faults.id != base.id, "different fault injection is a different task"

    other_deadline = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"}, deadline_seconds=20)
    assert other_deadline.id != base.id, "different round budget is a different task"


def test_matrix_enqueue_requires_at_least_two_documents(task_env) -> None:
    runner, _db, _settings = task_env
    with pytest.raises(CoScienceError) as caught:
        _enqueue(runner, [_DOCS[0]], kind="matrix")
    assert caught.value.code == "VALIDATION_FAILED"


# --------------------------------------------------------------------------
# 5. verification identity, cancellation, progress and attempts
# --------------------------------------------------------------------------
def _add_matrix(db: Database, matrix_id: str) -> None:
    with db.session() as session:
        session.add(
            Matrix(
                id=matrix_id,
                project_id=PROJECT_ID,
                status="complete",
                artifact_version=1,
                provider_mode="mock",
                model_id="task-test-model",
                prompt_hash="matrix-prompt",
                validity_key="matrix-key",
                is_current=True,
            )
        )


def _add_verify_artifact(
    db: Database,
    *,
    artifact_id: str,
    key: str,
    matrix_id: str | None,
    is_current: bool = True,
) -> None:
    with db.session() as session:
        session.add(
            Artifact(
                id=artifact_id,
                project_id=PROJECT_ID,
                kind="verify",
                key=key,
                content_hash="0" * 64,
                validated_at=_utcnow(),
                is_current=is_current,
                metadata_json={"matrix_id": matrix_id, "verified": True},
            )
        )


def _mark_verify_succeeded(db: Database, task_id: str, artifact_id: str) -> None:
    _set_task(db, task_id, state="running")
    step = _step_row(db, task_id, "verify")
    _set_step_fields(db, step.id, state="succeeded", artifact_id=artifact_id, finished_at=_utcnow())


async def test_verify_shortcut_requires_artifact_from_this_task(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    _add_verify_artifact(db, artifact_id="art_other_task", key="another-task", matrix_id="mx_current")
    _mark_verify_succeeded(db, task.id, "art_other_task")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    assert _count(db, Artifact) == 2, "an artifact from another task is not a shortcut"
    step = _step_row(db, task.id, "verify")
    assert step.artifact_id != "art_other_task"


async def test_verify_shortcut_requires_current_matrix_binding(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    _add_verify_artifact(db, artifact_id="art_stale_matrix", key=task.id, matrix_id="mx_stale")
    _mark_verify_succeeded(db, task.id, "art_stale_matrix")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    assert _count(db, Artifact) == 2, "verification must be re-run when the matrix changed"
    step = _step_row(db, task.id, "verify")
    assert step.artifact_id != "art_stale_matrix"


async def test_verify_shortcut_reuses_matching_artifact(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    _add_verify_artifact(db, artifact_id="art_current", key=task.id, matrix_id="mx_current")
    _mark_verify_succeeded(db, task.id, "art_current")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    assert _count(db, Artifact) == 1
    step = _step_row(db, task.id, "verify")
    assert step.state == "succeeded"
    assert step.artifact_id == "art_current"


async def test_verify_does_not_write_artifact_when_task_is_cancelled(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    runner.cancel(task.id)

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    assert _count(db, Artifact) == 0
    assert _step_row(db, task.id, "verify").state == "cancelled"


def _verification_helper(db: Database, document_ids: list[str]):
    from app.services.task_verify import build_verification

    with db.session() as session:
        return build_verification(
            session,
            project_id=PROJECT_ID,
            document_ids=document_ids,
            template_id=None,
            required_genuine=0,
        )


def test_verification_helper_reports_missing_summary_slots(task_env) -> None:
    runner, _db, _settings = task_env
    _enqueue(runner, [_DOCS[0]])
    detail = _verification_helper(_db, [_DOCS[0]])

    assert detail["verified"] is False
    assert detail["documents"] == 1
    assert detail["summaries"][0]["claims"] == 0


SUMMARY_SLOT_KEYS = ("problem", "method", "data", "result", "conclusion_limit")


def _seed_verified_summary(db: Database, document_id: str) -> None:
    from app.models import Claim, PaperCard

    with db.session() as session:
        card = PaperCard(
            id=f"card_{document_id}",
            project_id=PROJECT_ID,
            document_id=document_id,
            artifact_version=1,
            fields_json={},
            prompt_hash="card-prompt",
            validity_key="card-key",
            is_current=True,
        )
        session.add(card)
        for ordinal, slot in enumerate(SUMMARY_SLOT_KEYS):
            session.add(
                Claim(
                    id=f"claim_{document_id}_{slot}",
                    project_id=PROJECT_ID,
                    document_id=document_id,
                    kind="summary",
                    ordinal=ordinal,
                    slot=slot,
                    text="未报告",
                    statement_type="not_reported",
                    status="not_reported",
                    artifact_id=card.id,
                )
            )


async def test_verify_success_bumps_progress_without_exceeding_total(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _seed_verified_summary(db, _DOCS[0])
    _set_task(db, task.id, state="running", units_completed=2)
    _set_step_fields(db, _step_row(db, task.id, "parse", _DOCS[0]).id, state="succeeded")
    _set_step_fields(db, _step_row(db, task.id, "card", _DOCS[0]).id, state="succeeded")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, [_DOCS[0]]), timeout=5)

    step = _step_row(db, task.id, "verify")
    assert step.state == "succeeded", step.error_message
    assert step.attempt == 1
    row = _task_row(db, task.id)
    assert row.units_completed == row.units_total
    assert row.units_completed <= row.units_total

    _set_task(db, task.id, units_completed=row.units_total)
    runner._bump(task.id)
    assert _task_row(db, task.id).units_completed == row.units_total


async def test_card_attempt_increments_on_resume(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    calls: list[str] = []

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        calls.append(document_id)
        if len(calls) == 1:
            raise CoScienceError("MODEL_TIMEOUT")
        return {"document_id": document_id, "artifact_version": 1}

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )
    first = _step_row(db, task.id, "card", _DOCS[0])
    assert first.state == "failed"
    assert first.attempt == 1

    _set_task(db, task.id, state="partial", finished_at=_utcnow())
    runner.resume(task.id)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )
    second = _step_row(db, task.id, "card", _DOCS[0])
    assert second.state == "succeeded", second.error_message
    assert second.attempt == 2


async def test_matrix_attempt_increments_on_resume(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2], kind="matrix")

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        raise CoScienceError("MODEL_TIMEOUT")

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)
    await asyncio.wait_for(runner._run_matrix(task.id, PROJECT_ID, _DOCS[:2], None, {}, None, None), timeout=5)
    first = _step_row(db, task.id, "matrix")
    assert first.state == "failed"
    assert first.attempt == 1

    _set_task(db, task.id, state="partial", finished_at=_utcnow())
    runner.resume(task.id)
    await asyncio.wait_for(runner._run_matrix(task.id, PROJECT_ID, _DOCS[:2], None, {}, None, None), timeout=5)
    second = _step_row(db, task.id, "matrix")
    assert second.state == "failed"
    assert second.attempt == 2


def test_task_runner_public_surface_is_preserved() -> None:
    import inspect

    for name in ("start", "stop", "recover", "enqueue", "resume", "cancel"):
        assert hasattr(TaskRunner, name), name
    enqueue = inspect.signature(TaskRunner.enqueue).parameters
    assert enqueue["deadline_seconds"].default is None
    resume = inspect.signature(TaskRunner.resume).parameters
    assert resume["clear_faults"].default is False


def test_reprocess_uses_thirty_minute_default_budget(task_env, monkeypatch) -> None:
    monkeypatch.delenv("COSCIENCE_TASK_DEADLINE_SECONDS", raising=False)
    _, db, settings = task_env
    default_settings = Settings(
        mode="mock",
        data_dir=settings.data_dir,
        log_dir=settings.log_dir,
        llm_base_url=settings.llm_base_url,
        llm_model=settings.llm_model,
    )
    runner = TaskRunner(db, default_settings, ModelGateway(default_settings, db, "test-token"))
    before = _utcnow()
    task = runner.enqueue(
        project_id=PROJECT_ID,
        kind="reprocess",
        scope={"document_ids": [_DOCS[0]], "stage": "parse"},
    )
    after = _utcnow()
    assert task.scope_json["deadline_seconds"] == 1800
    assert before + dt.timedelta(seconds=1800) <= _as_utc(task.deadline_at) <= after + dt.timedelta(seconds=1800)


def test_reprocess_explicit_budget_still_wins(task_env) -> None:
    runner, _, _ = task_env
    before = _utcnow()
    task = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"}, deadline_seconds=7)
    after = _utcnow()
    assert task.scope_json["deadline_seconds"] == 7
    assert before + dt.timedelta(seconds=7) <= _as_utc(task.deadline_at) <= after + dt.timedelta(seconds=7)
