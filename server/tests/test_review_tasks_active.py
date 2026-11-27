"""Review regressions for task active-document and legacy-checkpoint boundaries.

These tests pin four edge cases that the task runner must handle without
depending on API-layer rejection:

* a legacy ``<file hash>:<quality>`` parse checkpoint is upgraded in place for
  any quality suffix (including ``low``/``no_text_layer``) while the latest
  successful ParseRun still comes from the current parser;
* parse/card never run for a document that was deleted after enqueue or before
  resume, and an empty active set is never reported as a complete task;
* the reprocess kind applies the same active-document filter;
* a pool shutdown racing ``submit`` degrades to the documented in-process path,
  and a pre-start cancelled ``_execute`` releases its running slot.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
from concurrent.futures import Future
from typing import Any

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import (
    Base,
    Document,
    ParseRun,
    Project,
    Task,
    TaskStep,
)
from app.parsing import pool as parse_pool
from app.parsing.pdf import PARSER_VERSION
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.tasks import TaskRunner

PROJECT_ID = "prj_review_active"
_DOCS = [f"doc_active_{index}" for index in range(3)]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@pytest.fixture()
def task_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="active-review-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    gateway = ModelGateway(settings, db, "test-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Active review", research_direction="feedback"))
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


def _patch_parse(monkeypatch, calls: list[pathlib.Path]) -> None:
    async def fake_parse_in_pool(path):
        calls.append(pathlib.Path(path))
        return {"quality": "good", "parser_version": PARSER_VERSION}

    def fake_persist(session, settings_arg, document_id, parsed_arg, run_id=None):
        document = session.get(Document, document_id)
        assert document is not None
        document.status = "parsed"
        document.quality = "good"
        return {"status": "parsed", "document_id": document_id}

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse_in_pool, raising=False)
    monkeypatch.setattr(tasks_module.documents_service, "persist_parse", fake_persist)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings_arg, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
        raising=False,
    )


def _forbid_card(monkeypatch) -> list[str]:
    calls: list[str] = []

    async def forbidden(db_arg, gateway_arg, *, document_id, **kwargs):
        calls.append(document_id)
        raise AssertionError("a deleted document must never reach card generation")

    monkeypatch.setattr(tasks_module, "generate_paper_card", forbidden)
    return calls


# ---------------------------------------------------------------------------
# 1. legacy parse checkpoint keys
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("quality", ["low", "no_text_layer"])
async def test_legacy_parse_key_with_any_quality_upgrades_in_place(task_env, monkeypatch, quality: str) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0])
    _set_step(
        db,
        _step_row(db, task.id, "parse", _DOCS[0]).id,
        state="succeeded",
        validity_key=f"hash0:{quality}",
        finished_at=_utcnow(),
        attempt=1,
    )
    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert parse_calls == [], f"a legacy <hash>:{quality} key from the current parser must not reparse"
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "succeeded"
    assert step.validity_key == f"hash0:{PARSER_VERSION}"
    assert step.attempt == 1, "an in-place key upgrade must not count as a new attempt"


async def test_legacy_parse_key_reparses_after_a_real_parser_version_change(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0], parser_version="0.0")
    _set_step(
        db,
        _step_row(db, task.id, "parse", _DOCS[0]).id,
        state="succeeded",
        validity_key="hash0:low",
        finished_at=_utcnow(),
        attempt=1,
    )
    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert parse_calls == [pathlib.Path(f"/fake/{_DOCS[0]}.pdf")], "a real parser change must rerun parsing"
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "succeeded"
    assert step.validity_key == f"hash0:{PARSER_VERSION}"
    assert step.attempt == 2


# ---------------------------------------------------------------------------
# 2. deleted documents: parse/card must not execute
# ---------------------------------------------------------------------------
async def test_deleted_document_parse_step_is_cancelled_without_parsing(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _delete_document(db, _DOCS[0])
    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert parse_calls == [], "a deleted document must not be parsed"
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "cancelled"
    assert step.error_code == "DOCUMENT_DELETED"


async def test_deleted_document_card_step_is_cancelled_without_model_call(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _delete_document(db, _DOCS[0])
    card_calls = _forbid_card(monkeypatch)

    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    assert card_calls == [], "a deleted document must not reach card generation"
    step = _step_row(db, task.id, "card", _DOCS[0])
    assert step.state == "cancelled"
    assert step.error_code == "DOCUMENT_DELETED"


async def test_verify_with_an_empty_active_set_never_succeeds(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _delete_document(db, _DOCS[0])
    _delete_document(db, _DOCS[1])

    await asyncio.wait_for(
        runner._run_verify(task.id, PROJECT_ID, _DOCS[:2], None),
        timeout=5,
    )

    step = _step_row(db, task.id, "verify")
    assert step.state == "failed", "verification of zero live papers is not a success"
    assert step.error_code == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# 3. resume / execute after deletion
# ---------------------------------------------------------------------------
async def test_resume_after_deletion_runs_no_parse_or_card_and_never_completes(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _set_task(
        db,
        task.id,
        state="partial",
        error_code="MODEL_TIMEOUT",
        error_message="模型超时",
        finished_at=_utcnow(),
    )
    _delete_document(db, _DOCS[0])
    _delete_document(db, _DOCS[1])
    runner.resume(task.id)

    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)
    card_calls = _forbid_card(monkeypatch)

    await asyncio.wait_for(runner._execute(task.id), timeout=10)

    assert parse_calls == [], "resume must not parse deleted documents"
    assert card_calls == [], "resume must not generate cards for deleted documents"
    for document_id in _DOCS[:2]:
        parse_step = _step_row(db, task.id, "parse", document_id)
        card_step = _step_row(db, task.id, "card", document_id)
        assert parse_step.state == "cancelled"
        assert card_step.state == "cancelled"
        assert parse_step.error_code == "DOCUMENT_DELETED"
        assert card_step.error_code == "DOCUMENT_DELETED"
    row = _task_row(db, task.id)
    assert row.state != "complete", "an empty active set must not be reported as complete"
    assert row.state in {"partial", "failed"}
    assert row.error_code is not None


async def test_execute_never_completes_when_every_document_was_deleted(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _delete_document(db, _DOCS[0])
    _delete_document(db, _DOCS[1])
    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)
    card_calls = _forbid_card(monkeypatch)

    await asyncio.wait_for(runner._execute(task.id), timeout=10)

    assert parse_calls == []
    assert card_calls == []
    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert steps
    assert all(step.state == "cancelled" for step in steps if step.document_id is not None)
    assert _task_row(db, task.id).state != "complete"


# ---------------------------------------------------------------------------
# 4. reprocess kind applies the same active-document filter
# ---------------------------------------------------------------------------
def test_reprocess_enqueue_excludes_deleted_documents(task_env) -> None:
    runner, db, _settings = task_env
    _delete_document(db, _DOCS[0])

    task = _enqueue(runner, [_DOCS[0], _DOCS[1]], kind="reprocess", scope={"stage": "card"})

    assert task.scope_json["document_ids"] == [_DOCS[1]]
    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert {step.document_id for step in steps} == {_DOCS[1]}


def test_reprocess_enqueue_rejects_an_all_deleted_scope(task_env) -> None:
    runner, db, _settings = task_env
    _delete_document(db, _DOCS[0])

    with pytest.raises(CoScienceError) as caught:
        _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"})

    assert caught.value.code == "VALIDATION_FAILED"
    with db.session() as session:
        count = int(session.execute(select(func.count()).select_from(Task)).scalar_one())
    assert count == 0, "an empty reprocess task would finalize as a fake completion"


def test_reprocess_execute_cancels_steps_for_documents_deleted_after_enqueue(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "card"})
    _delete_document(db, _DOCS[0])
    card_calls = _forbid_card(monkeypatch)

    asyncio.run(asyncio.wait_for(runner._execute(task.id), timeout=10))

    assert card_calls == []
    step = _step_row(db, task.id, "card", _DOCS[0])
    assert step.state == "cancelled"
    assert step.error_code == "DOCUMENT_DELETED"
    assert _task_row(db, task.id).state != "complete"


# ---------------------------------------------------------------------------
# 5. parse pool shutdown / submit race
# ---------------------------------------------------------------------------
def test_pool_submit_runtimeerror_during_shutdown_falls_back_inprocess(monkeypatch) -> None:
    monkeypatch.delenv("COSCIENCE_PARSE_INPROCESS", raising=False)
    monkeypatch.setattr(parse_pool, "_POOL_CLOSED", False, raising=False)

    class ClosingPool:
        def submit(self, *args: Any, **kwargs: Any) -> Future:
            raise RuntimeError("cannot schedule new futures after shutdown")

        def shutdown(self, *args: Any, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(parse_pool, "_POOL", ClosingPool(), raising=False)
    parsed: list[pathlib.Path] = []
    logs: list[str] = []

    def fake_parse(path: str) -> dict[str, Any]:
        parsed.append(pathlib.Path(path))
        return {"quality": "good"}

    monkeypatch.setattr(parse_pool, "parse_pdf_file", fake_parse)
    monkeypatch.setattr(parse_pool, "log", lambda event, **fields: logs.append(event))

    result = parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert result == {"quality": "good"}
    assert parsed == [pathlib.Path("/fake/paper.pdf")]
    assert "parse.pool_closed_fallback" in logs


def test_pool_lookup_runtimeerror_during_shutdown_falls_back_inprocess(monkeypatch) -> None:
    monkeypatch.delenv("COSCIENCE_PARSE_INPROCESS", raising=False)
    monkeypatch.setattr(parse_pool, "_POOL_CLOSED", False, raising=False)

    def closed_pool() -> None:
        raise RuntimeError("parse pool is closed")

    monkeypatch.setattr(parse_pool, "_pool", closed_pool)
    parsed: list[pathlib.Path] = []
    logs: list[str] = []

    def fake_parse(path: str) -> dict[str, Any]:
        parsed.append(pathlib.Path(path))
        return {"quality": "good"}

    monkeypatch.setattr(parse_pool, "parse_pdf_file", fake_parse)
    monkeypatch.setattr(parse_pool, "log", lambda event, **fields: logs.append(event))

    result = parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert result == {"quality": "good"}
    assert parsed == [pathlib.Path("/fake/paper.pdf")]
    assert "parse.pool_closed_fallback" in logs


def test_pool_worker_runtimeerror_is_not_silently_reparsed_inprocess(monkeypatch) -> None:
    monkeypatch.delenv("COSCIENCE_PARSE_INPROCESS", raising=False)
    monkeypatch.setattr(parse_pool, "_POOL_CLOSED", False, raising=False)

    class FailingPool:
        def submit(self, *args: Any, **kwargs: Any) -> Future:
            future: Future = Future()
            future.set_exception(RuntimeError("parser worker crashed"))
            return future

        def shutdown(self, *args: Any, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(parse_pool, "_POOL", FailingPool(), raising=False)
    parsed: list[pathlib.Path] = []
    monkeypatch.setattr(
        parse_pool,
        "parse_pdf_file",
        lambda path: parsed.append(pathlib.Path(path)) or {"quality": "good"},
    )

    with pytest.raises(RuntimeError, match="parser worker crashed"):
        parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert parsed == [], "a worker failure is not a pool-shutdown race and must not run twice"


# ---------------------------------------------------------------------------
# 6. a pre-start cancelled _execute releases its running slot
# ---------------------------------------------------------------------------
async def test_execute_cancelled_before_first_step_releases_running_slot(task_env) -> None:
    runner, _db, _settings = task_env
    _enqueue(runner, [_DOCS[0]])
    task_id = runner._claim_next()
    assert task_id is not None
    assert task_id in runner._running

    spawn = getattr(runner, "_spawn_execute", None)
    assert spawn is not None, "_execute must be spawned through a tracked helper that releases the slot"
    child = spawn(task_id)
    child.cancel()
    with pytest.raises(asyncio.CancelledError):
        await child

    assert task_id not in runner._running, "a coroutine cancelled before its first step must release the running slot"
    assert cancellations.get(task_id) is None
