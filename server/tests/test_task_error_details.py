"""Failure diagnostics persisted on task steps (ERRORDATA26).

A failed card, matrix, parse or verification step keeps the whitelisted,
recursively redacted and bounded part of ``CoScienceError.detail`` so the UI and
logs can explain what was rejected. Raw prompts, provider bodies, evidence text
and credentials never reach ``task_steps.detail_json``. Resume drops those
diagnostics but keeps the per-group AI checkpoint and every successful step's
detail.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import pathlib
from typing import Any

import pytest
from sqlalchemy import select

from app import observability
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Base, Document, Project, Task, TaskStep
from app.parsing.pdf_router import REASON_CODES
from app.services import tasks as tasks_module
from app.services.cancellation import cancellations
from app.services.tasks import TaskRunner, task_detail

PROJECT_ID = "prj_error_details"
DOCS = ["doc_error_1", "doc_error_2"]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@pytest.fixture()
def error_env(tmp_path: pathlib.Path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/mock/v1",
        llm_model="task-error-model",
        task_deadline_seconds=120,
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    gateway = ModelGateway(settings, db, "test-token")
    runner = TaskRunner(db, settings, gateway)
    with db.session() as session:
        session.add(Project(id=PROJECT_ID, name="Error details", research_direction="feedback"))
        session.flush()
        for index, document_id in enumerate(DOCS):
            session.add(
                Document(
                    id=document_id,
                    project_id=PROJECT_ID,
                    paper_no=f"P{index + 1}",
                    title=f"Paper {index + 1}",
                    file_sha256=f"errorhash{index}",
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


def _enqueue(runner: TaskRunner, document_ids: list[str], *, kind: str = "literature_review") -> Task:
    return runner.enqueue(project_id=PROJECT_ID, kind=kind, scope={"document_ids": document_ids})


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


def _serialized(detail: dict[str, Any]) -> str:
    return json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)


_COMPOUND_DETAIL = {
    "violations": [
        {"nested": {"provider_api_key": "plain-credential", "user_token": "plain-credential-2"}}
    ]
}


def _assert_no_plain_credential(step: TaskStep) -> None:
    serialized = _serialized(step.detail_json)
    assert "plain-credential" not in serialized
    assert "[redacted]" in serialized


async def test_card_failure_persists_whitelisted_diagnostics(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="模板字段提取校验失败，已拒绝写入。",
            detail={
                "stage": "paper_card",
                "group_key": "template:0",
                "finish_reason": "stop",
                "attempts": 2,
                "reason": "template_validation",
                "violations": [
                    {"field": "methods", "reason": "unknown_evidence_alias", "alias": "E9"},
                    "template_fields 引用了模板外字段: 'outside'",
                ],
                "errors": ["字段 methods 引用了未提供的证据别名: E9"],
                "provider_message": "raw provider body",
                "prompt": "raw prompt text",
                "api_key": "sk-live-should-not-persist",
                "quote_raw": "raw evidence text",
            },
            scope={"stage": "paper_card", "document_id": DOCS[0]},
        )

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "card", DOCS[0])
    assert step.state == "failed"
    assert step.error_code == "MODEL_SCHEMA_VIOLATION"
    detail = step.detail_json
    assert detail["stage"] == "paper_card"
    assert detail["group_key"] == "template:0"
    assert detail["finish_reason"] == "stop"
    assert detail["attempts"] == 2
    assert detail["reason"] == "template_validation"
    assert detail["violations"][0] == {
        "field": "methods",
        "reason": "unknown_evidence_alias",
        "alias": "E9",
    }
    assert detail["errors"] == ["字段 methods 引用了未提供的证据别名: E9"]
    for forbidden in ("provider_message", "prompt", "api_key", "quote_raw", "failed_pages", "reason_counts"):
        assert forbidden not in detail
    serialized = _serialized(detail)
    assert "raw provider body" not in serialized
    assert "raw prompt text" not in serialized
    assert "raw evidence text" not in serialized
    assert "sk-live-should-not-persist" not in serialized

    with db.session() as session:
        view = task_detail(session, task.id)
    api_step = next(item for item in view["steps"] if item["id"] == step.id)
    assert api_step["detail"]["reason"] == "template_validation"
    assert api_step["detail"]["violations"][0]["field"] == "methods"


async def test_card_failure_redacts_secrets_and_bounds_nested_detail(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    long_text = "x" * 1200
    violations = [
        {
            "field": f"field_{index}",
            "reason": "bad_shape",
            "detail": "y" * 300,
            "actual": "z" * 300,
            "quote": "raw evidence quote",
            "Authorization": "Bearer sk-live-secret",
            "apiKey": "plain-secret",
            "nested": {"level2": {"level3": {"level4": {"level5": long_text}}}},
        }
        for index in range(20)
    ]

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            detail={
                "violations": violations,
                "errors": [long_text] * 20,
                "reason": "schema_error",
                "provider_message": long_text,
            },
        )

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "card", DOCS[0])
    detail = step.detail_json
    assert len(detail["violations"]) <= 8
    assert len(detail["errors"]) <= 8
    assert detail["truncated"] is True
    assert len(_serialized(detail).encode("utf-8")) <= 4096
    serialized = _serialized(detail)
    assert "sk-live-secret" not in serialized
    assert "plain-secret" not in serialized
    assert "raw evidence quote" not in serialized
    assert long_text not in serialized
    assert "provider_message" not in detail


async def test_card_failure_derives_group_from_failed_checkpoint(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    step = _step_row(db, task.id, "card", DOCS[0])
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {
            "ai": {
                "paper_card": {
                    "groups": {
                        "fields:0": {"state": "failed", "error_code": "MODEL_SCHEMA_VIOLATION"},
                        "summary": {"state": "succeeded"},
                    }
                }
            }
        }

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "schema_error"})

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step_after = _step_row(db, task.id, "card", DOCS[0])
    assert step_after.detail_json["group_key"] == "fields:0"
    assert step_after.detail_json["ai"]["paper_card"]["groups"]["summary"]["state"] == "succeeded"


async def test_card_failure_attributes_terminal_bisection_group(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    step = _step_row(db, task.id, "card", DOCS[0])
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {
            "ai": {
                "paper_card": {
                    "groups": {
                        "fields:0": {"state": "failed"},
                        "fields:0~1": {"state": "failed"},
                        "fields:0~1~0": {"state": "failed"},
                        "summary": {"state": "succeeded"},
                    }
                }
            }
        }

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_RATE_LIMITED", detail={"reason": "rate_limited"})

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    detail = _step_row(db, task.id, "card", DOCS[0]).detail_json
    assert detail["group_key"] == "fields:0~1~0"


async def test_matrix_failure_attributes_terminal_residual_group(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, DOCS, kind="matrix")
    step = _step_row(db, task.id, "matrix")
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {
            "ai": {
                "matrix": {
                    "groups": {
                        "cells:0": {"state": "failed"},
                        "cells:0:doc_error_1:dimension": {"state": "failed"},
                    }
                }
            }
        }

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        raise CoScienceError("MODEL_RATE_LIMITED", detail={"reason": "rate_limited"})

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)
    await asyncio.wait_for(
        runner._run_matrix(task.id, PROJECT_ID, DOCS, None, {}, None, None),
        timeout=5,
    )

    detail = _step_row(db, task.id, "matrix").detail_json
    assert detail["group_key"] == "cells:0:doc_error_1:dimension"


async def test_card_failure_leaves_ambiguous_independent_groups_unattributed(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    step = _step_row(db, task.id, "card", DOCS[0])
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {
            "ai": {"paper_card": {"groups": {"fields:0": {"state": "failed"}, "fields:1": {"state": "failed"}}}}
        }

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_RATE_LIMITED", detail={"reason": "rate_limited"})

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    assert "group_key" not in _step_row(db, task.id, "card", DOCS[0]).detail_json


async def test_matrix_failure_persists_reason_group_and_violations(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, DOCS, kind="matrix")

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        raise CoScienceError(
            "MODEL_SCHEMA_VIOLATION",
            message="矩阵分组结构不符合契约。",
            detail={
                "stage": "matrix",
                "group_key": "cells:0:0",
                "finish_reason": "length",
                "attempts": 3,
                "reason": "matrix_group_invalid",
                "errors": ["cells[0] 必须是对象。"],
                "violations": ["cells[0] 必须是对象。"],
                "provider_message": "raw provider body",
            },
            scope={"stage": "matrix"},
        )

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)
    await asyncio.wait_for(
        runner._run_matrix(task.id, PROJECT_ID, DOCS, None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "matrix")
    assert step.state == "failed"
    assert step.error_code == "MODEL_SCHEMA_VIOLATION"
    detail = step.detail_json
    assert detail["stage"] == "matrix"
    assert detail["group_key"] == "cells:0:0"
    assert detail["finish_reason"] == "length"
    assert detail["attempts"] == 3
    assert detail["reason"] == "matrix_group_invalid"
    assert detail["errors"] == ["cells[0] 必须是对象。"]
    assert detail["violations"] == ["cells[0] 必须是对象。"]
    assert "provider_message" not in detail


async def test_parse_failure_persists_reason_and_redacts_secret(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_parse(path):
        raise ValueError("broken_xref sk-live-secret")

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", DOCS[0])
    assert step.state == "failed"
    assert step.error_code == "PDF_CORRUPTED"
    assert step.detail_json["stage"] == "parse"
    assert step.detail_json["attempts"] == 1
    assert step.detail_json["reason"] == "runtime_error"
    assert "sk-live-secret" not in _serialized(step.detail_json)


async def test_parse_failure_keeps_safe_reason_slug(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_parse(path):
        raise ValueError("broken_xref")

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", DOCS[0])
    assert step.detail_json["reason"] == "broken_xref"


async def test_parse_fidelity_failure_persists_failed_pages_and_reason_counts(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_parse(path):
        return {
            "routing": {
                "fidelity": {
                    "status": "failed",
                    "failed_pages": [0, 3, 7],
                    "reason_counts": {"word_glue": 4, "text_loss": 2, "table_loss": 1},
                }
            }
        }

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", DOCS[0])
    assert step.state == "failed"
    assert step.error_code == "PARSE_FIDELITY_FAILED"
    detail = step.detail_json
    assert detail["status"] == "failed"
    assert detail["stage"] == "parse"
    assert detail["attempts"] == 1
    assert detail["failed_pages"] == [0, 3, 7]
    assert detail["reason_counts"] == {"word_glue": 4, "text_loss": 2, "table_loss": 1}

    with db.session() as session:
        view = task_detail(session, task.id)
    api_step = next(item for item in view["steps"] if item["id"] == step.id)
    assert api_step["detail"]["failed_pages"] == [0, 3, 7]
    assert api_step["detail"]["reason_counts"] == {"word_glue": 4, "text_loss": 2, "table_loss": 1}


async def test_parse_fidelity_detail_bounds_pages_reasons_and_drops_untrusted(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    reason_counts: dict[str, Any] = {code: 1 for code in sorted(REASON_CODES)}
    reason_counts.update(
        {
            "word_glue": 99,
            "text_loss": 98,
            "table_loss": True,
            "geometry_unverified": float("nan"),
            "empty_table": -1,
            "fidelity_failed": 10**9,
            "unknown_reason": 5,
            "page_text": 4,
            "sk-live-secret": 1,
        }
    )

    async def fake_parse(path):
        return {}

    def fake_persist(session, settings, document_id, parsed, run_id=None):
        raise CoScienceError(
            "PARSE_FIDELITY_FAILED",
            detail={
                "status": "failed",
                "failed_pages": [
                    0,
                    True,
                    -1,
                    1.5,
                    float("nan"),
                    float("inf"),
                    "2",
                    2,
                    3,
                    3,
                    4,
                    5,
                    6,
                    7,
                    8,
                    9,
                    10,
                    10**7,
                    11,
                    12,
                ],
                "reason_counts": reason_counts,
                "prompt": "RAW-PROMPT-MARKER",
                "provider_body": "RAW-PROVIDER-MARKER",
                "document_path": "/Users/secret/paper.pdf",
                "api_key": "sk-live-secret",
            },
            scope={"document_id": DOCS[0]},
        )

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(tasks_module.documents_service, "persist_parse", fake_persist)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    detail = _step_row(db, task.id, "parse", DOCS[0]).detail_json
    assert detail["status"] == "failed"
    assert detail["stage"] == "parse"
    assert detail["attempts"] == 1
    assert detail["failed_pages"] == [0, 2, 3, 4, 5, 6, 7, 8]
    counts = detail["reason_counts"]
    assert len(counts) <= 8
    assert set(counts) <= REASON_CODES
    assert all(type(value) is int and 0 <= value <= 1_000_000 for value in counts.values())
    assert counts["word_glue"] == 99
    assert counts["text_loss"] == 98
    for rejected in ("table_loss", "geometry_unverified", "empty_table", "fidelity_failed", "unknown_reason"):
        assert rejected not in counts
    serialized = _serialized(detail)
    for marker in ("RAW-PROMPT-MARKER", "RAW-PROVIDER-MARKER", "/Users/secret/paper.pdf", "sk-live-secret"):
        assert marker not in serialized
    assert len(serialized.encode("utf-8")) <= 4096


async def test_parse_failure_drops_malformed_fidelity_shapes(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_parse(path):
        return {}

    def fake_persist(session, settings, document_id, parsed, run_id=None):
        raise CoScienceError(
            "PARSE_FIDELITY_FAILED",
            detail={
                "status": "failed",
                "failed_pages": "0,1",
                "reason_counts": ["text_loss"],
            },
            scope={"document_id": DOCS[0]},
        )

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(tasks_module.documents_service, "persist_parse", fake_persist)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    detail = _step_row(db, task.id, "parse", DOCS[0]).detail_json
    assert detail["status"] == "failed"
    assert "failed_pages" not in detail
    assert "reason_counts" not in detail


async def test_new_parse_failure_clears_stale_fidelity_diagnostics(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    step = _step_row(db, task.id, "parse", DOCS[0])
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {
            "keep": "unrelated",
            "failed_pages": [0],
            "reason_counts": {"text_loss": 1},
        }

    async def fake_parse(path):
        raise ValueError("broken_xref")

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )

    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "parse", DOCS[0])
    assert step.error_code == "PDF_CORRUPTED"
    assert step.detail_json["reason"] == "broken_xref"
    assert step.detail_json["keep"] == "unrelated"
    assert "failed_pages" not in step.detail_json
    assert "reason_counts" not in step.detail_json


async def test_verify_failure_persists_bounded_verification_detail(error_env) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, [DOCS[0]]), timeout=5)

    step = _step_row(db, task.id, "verify")
    assert step.state == "failed"
    assert step.error_code == "VERIFICATION_FAILED"
    detail = step.detail_json
    assert detail["stage"] == "verify"
    assert detail["attempts"] == 1
    assert detail["verified"] is False
    assert detail["structure_ok"] is False
    assert detail["documents"] == 1
    assert isinstance(detail["dimensions"], int)
    assert detail["dimensions"] >= 1
    assert len(_serialized(detail).encode("utf-8")) <= 4096


def test_verification_failure_detail_keeps_dimensions() -> None:
    detail = tasks_module._verification_failure_detail(
        {"documents": 2, "dimensions": 7, "verified": False},
        attempts=1,
    )
    assert detail["dimensions"] == 7


async def test_verify_error_persists_sanitized_coscience_detail(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    def fake_build_verification(session, *, project_id, document_ids, template_id=None, required_genuine=0):
        raise CoScienceError(
            "INTERNAL_ERROR",
            message="校验过程异常。",
            detail={"reason": "verification_crash", "provider_message": "raw provider body"},
        )

    monkeypatch.setattr(tasks_module, "build_verification", fake_build_verification)
    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, [DOCS[0]]), timeout=5)

    step = _step_row(db, task.id, "verify")
    assert step.state == "failed"
    assert step.error_code == "INTERNAL_ERROR"
    assert step.detail_json["reason"] == "verification_crash"
    assert step.detail_json["stage"] == "verify"
    assert step.detail_json["attempts"] == 1
    assert "provider_message" not in step.detail_json


async def test_card_failure_redacts_compound_credential_keys(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail=_COMPOUND_DETAIL)

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    step = _step_row(db, task.id, "card", DOCS[0])
    _assert_no_plain_credential(step)
    with db.session() as session:
        view = task_detail(session, task.id)
    api_step = next(item for item in view["steps"] if item["id"] == step.id)
    assert "plain-credential" not in _serialized(api_step["detail"])


async def test_card_failure_redacts_raw_content_keys_in_sqlite_api_and_log(error_env, monkeypatch) -> None:
    runner, db, settings = error_env
    monkeypatch.setattr(observability, "_LOGGER", observability.JsonlLogger(settings.log_dir))
    task = _enqueue(runner, [DOCS[0]])
    markers = {
        "provider_body": "RAW-PROVIDER-BODY",
        "evidence_text": "RAW-EVIDENCE-TEXT",
        "raw_prompt": "RAW-PROMPT",
        "provider_response": "RAW-PROVIDER-RESPONSE",
    }

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"violations": [{"nested": markers}]})

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    expected = {key: "[redacted]" for key in markers}
    step = _step_row(db, task.id, "card", DOCS[0])
    assert step.detail_json["violations"][0]["nested"] == expected
    sqlite_text = _serialized(step.detail_json)
    for marker in markers.values():
        assert marker not in sqlite_text

    with db.session() as session:
        view = task_detail(session, task.id)
    api_step = next(item for item in view["steps"] if item["id"] == step.id)
    assert api_step["detail"]["violations"][0]["nested"] == expected
    api_text = _serialized(api_step["detail"])
    for marker in markers.values():
        assert marker not in api_text

    log_path = settings.log_dir / "sidecar.jsonl"
    assert log_path.exists()
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    card_logs = [record for record in records if record.get("event") == "task.card_failed"]
    assert card_logs
    log_text = json.dumps(card_logs[-1], ensure_ascii=False)
    for marker in markers.values():
        assert marker not in log_text
    assert "[redacted]" in log_text


async def test_matrix_failure_redacts_compound_credential_keys(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, DOCS, kind="matrix")

    async def fake_matrix(db_arg, gateway_arg, *, project_id, document_ids, **kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail=_COMPOUND_DETAIL)

    monkeypatch.setattr(tasks_module, "generate_matrix", fake_matrix)
    await asyncio.wait_for(
        runner._run_matrix(task.id, PROJECT_ID, DOCS, None, {}, None, None),
        timeout=5,
    )

    _assert_no_plain_credential(_step_row(db, task.id, "matrix"))


async def test_parse_failure_redacts_compound_credential_keys(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    async def fake_parse(path):
        raise CoScienceError("PDF_CORRUPTED", detail=_COMPOUND_DETAIL)

    monkeypatch.setattr(tasks_module, "parse_in_pool", fake_parse)
    monkeypatch.setattr(
        tasks_module,
        "document_path",
        lambda session, settings, document_id: pathlib.Path(f"/fake/{document_id}.pdf"),
    )
    await asyncio.wait_for(
        runner._run_parse(task.id, _step_view(db, task.id, "parse", DOCS[0]), None, {}, None),
        timeout=5,
    )

    _assert_no_plain_credential(_step_row(db, task.id, "parse", DOCS[0]))


async def test_verify_failure_redacts_compound_credential_keys(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])

    def fake_build_verification(session, *, project_id, document_ids, template_id=None, required_genuine=0):
        raise CoScienceError("INTERNAL_ERROR", detail=_COMPOUND_DETAIL)

    monkeypatch.setattr(tasks_module, "build_verification", fake_build_verification)
    await asyncio.wait_for(runner._run_verify(task.id, PROJECT_ID, [DOCS[0]]), timeout=5)

    _assert_no_plain_credential(_step_row(db, task.id, "verify"))


async def test_new_failure_replaces_stale_diagnostics_but_keeps_ai(error_env, monkeypatch) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    step = _step_row(db, task.id, "card", DOCS[0])
    ai = {"paper_card": {"groups": {"summary": {"state": "succeeded"}}}}
    with db.session() as session:
        row = session.get(TaskStep, step.id)
        assert row is not None
        row.detail_json = {"ai": ai, "violations": [{"field": "old"}], "reason": "old_reason"}

    async def fake_generate(db_arg, gateway_arg, *, project_id, document_id, **kwargs):
        raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"reason": "new_reason", "errors": ["new"]})

    monkeypatch.setattr(tasks_module, "generate_paper_card", fake_generate)
    await asyncio.wait_for(
        runner._run_card(task.id, _step_view(db, task.id, "card", DOCS[0]), None, {}, None, None),
        timeout=5,
    )

    detail = _step_row(db, task.id, "card", DOCS[0]).detail_json
    assert detail["reason"] == "new_reason"
    assert detail["errors"] == ["new"]
    assert "violations" not in detail
    assert detail["ai"] == ai


def test_resume_clears_failed_diagnostics_and_keeps_checkpoints(error_env) -> None:
    runner, db, _settings = error_env
    task = _enqueue(runner, [DOCS[0]])
    card_step = _step_row(db, task.id, "card", DOCS[0])
    parse_step = _step_row(db, task.id, "parse", DOCS[0])
    ai = {"paper_card": {"groups": {"summary": {"state": "succeeded"}}}}
    with db.session() as session:
        row = session.get(Task, task.id)
        assert row is not None
        row.state = "failed"
        row.finished_at = _utcnow()
        card = session.get(TaskStep, card_step.id)
        assert card is not None
        card.state = "failed"
        card.detail_json = {
            "ai": ai,
            "violations": [{"field": "methods"}],
            "reason": "schema_error",
            "artifact_version": 1,
        }
        parse = session.get(TaskStep, parse_step.id)
        assert parse is not None
        parse.state = "succeeded"
        parse.detail_json = {"reused": True, "pages": 3}

    runner.resume(task.id)

    with db.session() as session:
        card = session.get(TaskStep, card_step.id)
        parse = session.get(TaskStep, parse_step.id)
        assert card is not None and parse is not None
        assert card.state == "pending"
        assert card.detail_json == {"ai": ai}
        assert parse.state == "succeeded"
        assert parse.detail_json == {"reused": True, "pages": 3}
