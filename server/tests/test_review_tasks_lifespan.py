"""Round-4 review regressions for task/app shutdown, reuse and verification."""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
from typing import Any

import pytest
from sqlalchemy import select

from app import main as main_module
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import (
    Artifact,
    Base,
    Document,
    Matrix,
    PaperCard,
    ParseRun,
    Project,
    Task,
    TaskStep,
)
from app.parsing import pool as parse_pool
from app.parsing.pdf import PARSER_VERSION
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.tasks import TaskRunner, task_detail
from app.services.templates import content_hash, resolve_template, template_fields
from app.services.validity import card_validity_key, current_profile_hash, matrix_validity_key, request_model_id

PROJECT_ID = "prj_review_tasks"
_DOCS = [f"doc_review_{index}" for index in range(4)]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@pytest.fixture()
def task_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="review-request-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    gateway = ModelGateway(settings, db, "test-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Review tasks", research_direction="feedback"))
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


# ---------------------------------------------------------------------------
# 1. runner/lifespan shutdown order and late pool use
# ---------------------------------------------------------------------------
async def test_stop_cancels_and_awaits_inflight_execute_tasks(task_env, monkeypatch) -> None:
    runner, _db, _settings = task_env
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_execute(task_id: str) -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            cancelled.set()
            raise

    monkeypatch.setattr(runner, "_execute", fake_execute)
    _enqueue(runner, [_DOCS[0]])
    await runner.start()
    await asyncio.wait_for(started.wait(), timeout=2)
    assert getattr(runner, "_exec_tasks", set()), "the runner must track spawned _execute coroutines"

    await asyncio.wait_for(runner.stop(), timeout=2)

    assert cancelled.is_set(), "stop must cancel in-flight _execute coroutines"
    assert not getattr(runner, "_exec_tasks", set()), "stop must await tracked children"


def test_lifespan_shutdown_cancels_bg_then_stops_runner_pool_and_db(tmp_path: pathlib.Path, monkeypatch) -> None:
    from app.main import create_app

    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
    )
    app = create_app(settings, token="review-token")
    events: list[str] = []

    original_stop = app.state.runner.stop

    async def recording_stop() -> None:
        events.append("runner.stop")
        await original_stop()

    monkeypatch.setattr(app.state.runner, "stop", recording_stop)

    def recording_shutdown() -> None:
        events.append("pool.shutdown")

    monkeypatch.setattr(main_module, "shutdown_pool", recording_shutdown, raising=False)

    original_dispose = app.state.db.dispose

    def recording_dispose() -> None:
        events.append("db.dispose")
        original_dispose()

    monkeypatch.setattr(app.state.db, "dispose", recording_dispose)

    async def scenario() -> None:
        async with app.router.lifespan_context(app):
            started = asyncio.Event()

            async def background_work() -> None:
                started.set()
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.02)
                    events.append("bg.cleaned")
                    raise

            task = asyncio.create_task(background_work())
            app.state.bg_tasks.add(task)
            task.add_done_callback(app.state.bg_tasks.discard)
            await asyncio.wait_for(started.wait(), timeout=2)

        assert events == ["bg.cleaned", "runner.stop", "pool.shutdown", "db.dispose"], events
        assert not app.state.bg_tasks

    asyncio.run(scenario())


def test_parse_after_pool_shutdown_uses_explicit_inprocess_fallback(monkeypatch) -> None:
    monkeypatch.delenv("COSCIENCE_PARSE_INPROCESS", raising=False)
    monkeypatch.setattr(parse_pool, "_POOL", None, raising=False)
    monkeypatch.setattr(parse_pool, "_POOL_CLOSED", False, raising=False)

    parsed: list[pathlib.Path] = []
    logs: list[str] = []

    def fake_parse(path: str) -> dict[str, Any]:
        parsed.append(pathlib.Path(path))
        return {"quality": "good"}

    def forbidden_pool():
        raise AssertionError("a closed parse pool must not be recreated")

    def fake_log(event: str, **fields: Any) -> None:
        logs.append(event)

    monkeypatch.setattr(parse_pool, "parse_pdf_file", fake_parse)
    monkeypatch.setattr(parse_pool, "_pool", forbidden_pool)
    monkeypatch.setattr(parse_pool, "log", fake_log)

    parse_pool.shutdown_pool()
    result = parse_pool.parse_sync(pathlib.Path("/fake/paper.pdf"))

    assert result == {"quality": "good"}
    assert parsed == [pathlib.Path("/fake/paper.pdf")]
    assert "parse.pool_closed_fallback" in logs
    assert parse_pool._POOL is None


# ---------------------------------------------------------------------------
# 2. card / matrix validity shortcuts
# ---------------------------------------------------------------------------
def _expected_card_key(db: Database, settings: Settings, document_id: str) -> str:
    with db.session() as session:
        document = session.get(Document, document_id)
        assert document is not None
        template = resolve_template(session, PROJECT_ID, None)
        return card_validity_key(
            file_hash=document.file_sha256,
            parser_version=PARSER_VERSION,
            model_id=request_model_id(settings),
            profile_hash=current_profile_hash(session, PROJECT_ID),
            template_hash=content_hash(template_fields(template)),
        )


def _seed_card(db: Database, document_id: str, *, validity_key: str, version: int = 1) -> str:
    card_id = f"card_{document_id}_{version}"
    with db.session() as session:
        session.add(
            PaperCard(
                id=card_id,
                project_id=PROJECT_ID,
                document_id=document_id,
                artifact_version=version,
                fields_json={},
                prompt_hash="card-prompt",
                model_id="old-model",
                validity_key=validity_key,
                is_current=True,
            )
        )
    return card_id


async def test_succeeded_card_shortcut_rechecks_current_card_validity(task_env, monkeypatch) -> None:
    runner, db, settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    with db.session() as session:
        document = session.get(Document, _DOCS[0])
        assert document is not None
        file_hash = document.file_sha256
    with db.session() as session:
        profile_hash = current_profile_hash(session, PROJECT_ID)
    old_key = card_validity_key(
        file_hash=file_hash,
        parser_version=PARSER_VERSION,
        model_id="retired-model",
        profile_hash=profile_hash,
        template_hash=_template_hash(db),
    )
    expected = _expected_card_key(db, settings, _DOCS[0])
    assert expected != old_key
    _seed_card(db, _DOCS[0], validity_key=old_key)
    _set_step(
        db,
        _step_row(db, task.id, "card", _DOCS[0]).id,
        state="succeeded",
        validity_key=old_key,
        finished_at=_utcnow(),
        attempt=1,
    )
    calls: list[str] = []

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        calls.append(document_id)
        with db_arg.session() as session:
            old = session.execute(
                select(PaperCard).where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
            ).scalars().first()
            if old is not None:
                old.is_current = False
            session.add(
                PaperCard(
                    id=f"card_new_{document_id}",
                    project_id=project_id,
                    document_id=document_id,
                    artifact_version=2,
                    fields_json={},
                    prompt_hash="new-card-prompt",
                    model_id=settings.llm_model,
                    validity_key=expected,
                    is_current=True,
                )
            )
        return {"document_id": document_id, "artifact_version": 2, "model_call_id": "mc_new"}

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)

    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    assert calls == [_DOCS[0]], "a changed request model/schema must regenerate instead of short-circuiting"
    step = _step_row(db, task.id, "card", _DOCS[0])
    assert step.state == "succeeded"
    assert step.validity_key == expected
    assert step.attempt == 2


def _template_hash(db: Database) -> str:
    with db.session() as session:
        template = resolve_template(session, PROJECT_ID, None)
        return content_hash(template_fields(template))


def _expected_matrix_key(db: Database, settings: Settings, document_ids: list[str]) -> str:
    with db.session() as session:
        template = resolve_template(session, PROJECT_ID, None)
        versions: dict[str, int] = {}
        for document_id in document_ids:
            card = session.execute(
                select(PaperCard)
                .where(PaperCard.document_id == document_id, PaperCard.is_current.is_(True))
                .order_by(PaperCard.artifact_version.desc())
            ).scalars().first()
            assert card is not None
            versions[document_id] = card.artifact_version
        return matrix_validity_key(
            parser_version=PARSER_VERSION,
            model_id=request_model_id(settings),
            profile_hash=current_profile_hash(session, PROJECT_ID),
            template_hash=content_hash(template_fields(template)),
            document_ids=document_ids,
            card_versions=versions,
        )


def _add_matrix(db: Database, matrix_id: str, *, status: str = "complete", validity_key: str = "") -> None:
    with db.session() as session:
        session.add(
            Matrix(
                id=matrix_id,
                project_id=PROJECT_ID,
                status=status,
                artifact_version=1,
                provider_mode="mock",
                model_id="review-request-model",
                prompt_hash="matrix-prompt",
                validity_key=validity_key,
                is_current=True,
            )
        )


def _seed_cards(db: Database, document_ids: list[str]) -> None:
    for document_id in document_ids:
        _seed_card(db, document_id, validity_key=f"card-key-{document_id}")


def test_matrix_reuse_requires_complete_status(task_env) -> None:
    runner, db, settings = task_env
    _seed_cards(db, _DOCS[:2])
    _add_matrix(db, "mx_partial", status="partial")
    expected = _expected_matrix_key(db, settings, _DOCS[:2])
    _set_matrix_key(db, "mx_partial", expected)

    assert runner._matrix_reusable(PROJECT_ID, _DOCS[:2])[0] is False, "a partial matrix is not reusable"

    _set_matrix_status(db, "mx_partial", "complete")
    assert runner._matrix_reusable(PROJECT_ID, _DOCS[:2])[0] is True


def _set_matrix_key(db: Database, matrix_id: str, key: str) -> None:
    with db.session() as session:
        matrix = session.get(Matrix, matrix_id)
        assert matrix is not None
        matrix.validity_key = key


def _set_matrix_status(db: Database, matrix_id: str, status: str) -> None:
    with db.session() as session:
        matrix = session.get(Matrix, matrix_id)
        assert matrix is not None
        matrix.status = status


async def test_partial_matrix_is_rebuilt_instead_of_reused(task_env, monkeypatch) -> None:
    runner, db, settings = task_env
    task = _enqueue(runner, _DOCS[:2], kind="matrix")
    _seed_cards(db, _DOCS[:2])
    _add_matrix(db, "mx_partial", status="partial")
    _set_matrix_key(db, "mx_partial", _expected_matrix_key(db, settings, _DOCS[:2]))
    calls: list[list[str]] = []

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        calls.append(list(document_ids))
        return {
            "matrix_id": "mx_rebuilt",
            "status": "complete",
            "difference_groups": 0,
            "genuine_difference_groups": 0,
        }

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)

    await asyncio.wait_for(
        runner._run_matrix(task.id, PROJECT_ID, _DOCS[:2], None, {}, None, None),
        timeout=5,
    )

    assert calls == [_DOCS[:2]], "a partial matrix with a matching key must be rebuilt"
    step = _step_row(db, task.id, "matrix")
    assert step.state == "succeeded"
    assert step.detail_json.get("reused") is not True


# ---------------------------------------------------------------------------
# 3. active (non-deleted) document accounting
# ---------------------------------------------------------------------------
def test_matrix_enqueue_ignores_explicitly_deleted_documents(task_env) -> None:
    runner, db, _settings = task_env
    _delete_document(db, _DOCS[0])
    _delete_document(db, _DOCS[1])

    with pytest.raises(CoScienceError) as caught:
        _enqueue(runner, _DOCS[:3], kind="matrix")

    assert caught.value.code == "VALIDATION_FAILED"


def test_literature_review_enqueue_skips_deleted_documents(task_env) -> None:
    runner, db, _settings = task_env
    _delete_document(db, _DOCS[0])

    task = _enqueue(runner, _DOCS[:3])

    assert task.scope_json["document_ids"] == [_DOCS[1], _DOCS[2]]
    with db.session() as session:
        steps = list(session.execute(select(TaskStep).where(TaskStep.task_id == task.id)).scalars())
    assert {step.document_id for step in steps if step.document_id is not None} == {_DOCS[1], _DOCS[2]}


def test_matrix_enqueue_scope_and_steps_exclude_deleted_documents(task_env) -> None:
    runner, db, _settings = task_env
    _delete_document(db, _DOCS[0])

    task = _enqueue(runner, _DOCS[:3], kind="matrix")

    assert task.scope_json["document_ids"] == [_DOCS[1], _DOCS[2]]
    with db.session() as session:
        document_ids = session.execute(
            select(TaskStep.document_id).where(TaskStep.task_id == task.id, TaskStep.document_id.is_not(None))
        ).scalars().all()
    assert document_ids == []


async def test_matrix_execution_refuses_fewer_than_two_active_documents(task_env, monkeypatch) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2], kind="matrix")
    _delete_document(db, _DOCS[1])
    calls: list[list[str]] = []

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        calls.append(list(document_ids))
        return {
            "matrix_id": "mx_should_not_exist",
            "status": "complete",
            "difference_groups": 0,
            "genuine_difference_groups": 0,
        }

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)

    await asyncio.wait_for(
        runner._run_matrix(task.id, PROJECT_ID, _DOCS[:2], None, {}, None, None),
        timeout=5,
    )

    assert calls == [], "a deleted document must not count towards the two-paper matrix requirement"
    step = _step_row(db, task.id, "matrix")
    assert step.state == "failed"
    assert step.error_code == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# 4. legacy parse key, verify identity and enqueue identity
# ---------------------------------------------------------------------------
def _add_parse_run(db: Database, document_id: str) -> None:
    with db.session() as session:
        session.add(
            ParseRun(
                id=f"pr_{document_id}",
                document_id=document_id,
                parser_version=PARSER_VERSION,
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


async def test_legacy_good_parse_key_upgrades_in_place_then_reparses_on_version_change(
    task_env, monkeypatch
) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _add_parse_run(db, _DOCS[0])
    legacy_key = "hash0:good"
    _set_step(
        db,
        _step_row(db, task.id, "parse", _DOCS[0]).id,
        state="succeeded",
        validity_key=legacy_key,
        finished_at=_utcnow(),
        attempt=1,
    )
    expected_card = _expected_card_key(db, _settings, _DOCS[0])
    _seed_card(db, _DOCS[0], validity_key=expected_card)
    _set_step(
        db,
        _step_row(db, task.id, "card", _DOCS[0]).id,
        state="succeeded",
        validity_key=expected_card,
        finished_at=_utcnow(),
    )
    parse_calls: list[pathlib.Path] = []
    _patch_parse(monkeypatch, parse_calls)

    async def forbidden_generate(db_arg, gateway_arg, **kwargs):
        raise AssertionError("a reusable card must not be rebuilt after a legacy parse key upgrade")

    monkeypatch.setattr(tasks_module, "generate_paper_card", forbidden_generate)

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )

    assert parse_calls == [], "a legacy filehash:good key with a current parser run must not reparse"
    step = _step_row(db, task.id, "parse", _DOCS[0])
    assert step.state == "succeeded"
    assert step.validity_key == f"hash0:{PARSER_VERSION}"
    assert step.attempt == 1

    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", _DOCS[0]), None, {}, None, None),
        timeout=5,
    )
    assert _step_row(db, task.id, "card", _DOCS[0]).state == "succeeded"

    with db.session() as session:
        run = session.execute(select(ParseRun).where(ParseRun.document_id == _DOCS[0])).scalars().first()
        assert run is not None
        run.parser_version = "0.0"
    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", _DOCS[0]), None, {}, None),
        timeout=5,
    )
    assert parse_calls, "a real parser version change must still rerun parsing"


def _add_verify_artifact(
    db: Database,
    *,
    artifact_id: str,
    key: str,
    matrix_id: str | None,
    is_current: bool = True,
    created_at: dt.datetime | None = None,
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
                created_at=created_at or _utcnow(),
            )
        )


def _mark_verify_succeeded(db: Database, task_id: str, artifact_id: str) -> None:
    _set_task(db, task_id, state="running")
    _set_step(
        db,
        _step_row(db, task_id, "verify").id,
        state="succeeded",
        artifact_id=artifact_id,
        finished_at=_utcnow(),
    )


async def test_verify_shortcut_uses_own_current_artifact_not_project_latest(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    base = _utcnow() - dt.timedelta(minutes=5)
    _add_verify_artifact(
        db,
        artifact_id="art_own",
        key=task.id,
        matrix_id="mx_current",
        created_at=base,
    )
    _add_verify_artifact(
        db,
        artifact_id="art_newer_other_task",
        key="another-task",
        matrix_id="mx_current",
        created_at=base + dt.timedelta(minutes=1),
    )
    _mark_verify_succeeded(db, task.id, "art_own")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    with db.session() as session:
        artifacts = list(session.execute(select(Artifact)).scalars())
    assert len(artifacts) == 2, "verification must reuse this task's current artifact even when another task's is newer"
    step = _step_row(db, task.id, "verify")
    assert step.state == "succeeded"
    assert step.artifact_id == "art_own"


async def test_verify_shortcut_demotes_other_current_artifacts_with_same_task_key(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    _add_verify_artifact(db, artifact_id="art_step", key=task.id, matrix_id="mx_current")
    _add_verify_artifact(db, artifact_id="art_legacy_current", key=task.id, matrix_id="mx_current")
    _mark_verify_succeeded(db, task.id, "art_step")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    with db.session() as session:
        step_artifact = session.get(Artifact, "art_step")
        legacy = session.get(Artifact, "art_legacy_current")
        artifacts = list(session.execute(select(Artifact)).scalars())
    assert len(artifacts) == 2, "the matching artifact must still short-circuit verification"
    assert step_artifact is not None and step_artifact.is_current is True
    assert legacy is not None and legacy.is_current is False, "other current artifacts with this task key must be demoted"


async def test_verify_demotes_old_current_artifact_with_same_task_key(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, _DOCS[:2])
    _add_matrix(db, "mx_current")
    _add_verify_artifact(db, artifact_id="art_old", key=task.id, matrix_id="mx_stale")
    _add_verify_artifact(db, artifact_id="art_other", key="another-task", matrix_id="mx_current")
    _mark_verify_succeeded(db, task.id, "art_old")

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, _DOCS[:2]), timeout=5)

    with db.session() as session:
        old = session.get(Artifact, "art_old")
        other = session.get(Artifact, "art_other")
        current_same_key = list(
            session.execute(
                select(Artifact).where(
                    Artifact.project_id == PROJECT_ID,
                    Artifact.kind == "verify",
                    Artifact.key == task.id,
                    Artifact.is_current.is_(True),
                )
            ).scalars()
        )
    assert old is not None and old.is_current is False, "the previous current artifact with this task key must be demoted"
    assert other is not None and other.is_current is True, "other tasks' verification artifacts stay untouched"
    assert len(current_same_key) == 1
    assert current_same_key[0].id != "art_old"


def test_enqueue_dedupes_legacy_scope_without_deadline(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"}, deadline_seconds=10)
    with db.session() as session:
        row = session.get(Task, task.id)
        assert row is not None
        scope = dict(row.scope_json or {})
        scope.pop("deadline_seconds", None)
        row.scope_json = scope

    identical = _enqueue(runner, [_DOCS[0]], kind="reprocess", scope={"stage": "parse"})

    assert identical.id == task.id, "a legacy task without deadline_seconds dedupes against the settings default"


def test_task_detail_serializes_timestamps_as_utc(task_env) -> None:
    runner, db, _settings = task_env
    task = _enqueue(runner, [_DOCS[0]])
    _set_step(db, _step_row(db, task.id, "parse", _DOCS[0]).id, started_at=_utcnow())

    with db.session() as session:
        detail = task_detail(session, task.id)

    assert detail["deadline_at"].endswith("Z")
    assert detail["created_at"].endswith("Z")
    parse_step = next(step for step in detail["steps"] if step["stage"] == "parse")
    assert parse_step["started_at"].endswith("Z")
