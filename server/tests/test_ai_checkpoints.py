"""Bounded read-merge-write group checkpoints."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.ai.checkpoints import CheckpointStore
from app.ai.grouping import plan_card_groups
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.models import Base, Project, Task, TaskStep


def make_store(tmp_path, *, task_state: str = "running") -> tuple[CheckpointStore, Database]:
    settings = Settings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
        session.add(Task(id="t1", project_id="p1", kind="paper_card", state=task_state))
        session.add(
            TaskStep(
                id="s1",
                task_id="t1",
                project_id="p1",
                stage="paper_card",
                state="running",
                detail_json={
                    "artifact_version": "card_v1",
                    "keep_me": True,
                    "ai": {
                        "matrix": {"groups": {"cells:0:0": {"state": "succeeded", "hash": "m1"}}},
                    },
                },
            )
        )
    return CheckpointStore(db, "s1"), db


def read_detail(db: Database) -> dict:
    with db.session() as session:
        step = session.get(TaskStep, "s1")
        assert step is not None
        return dict(step.detail_json or {})


def test_success_group_is_reusable_only_with_the_same_hash(tmp_path) -> None:
    store, db = make_store(tmp_path)
    record = store.record_success(
        "paper_card",
        "summary",
        group_hash="h1",
        result={"document_id": "doc_1", "summary_sentences": []},
        contract_version="paper_card.tool_v1",
        model_id="m1",
        request_id="air_1",
        model_call_id="mc_1",
        template_hash="t1",
        document_id="doc_1",
        stage_meta={"contract_version": "paper_card.tool_v1", "model_id": "m1", "document_id": "doc_1"},
    )
    assert record["state"] == "succeeded"
    assert record["request_id"] == "air_1"
    assert store.reusable("paper_card", "summary", expected_hash="h1") == {
        "document_id": "doc_1",
        "summary_sentences": [],
    }
    # A new store instance sees the persisted checkpoint (restart simulation).
    assert CheckpointStore(db, "s1").reusable("paper_card", "summary", expected_hash="h1") is not None
    # A hash mismatch discards the stale group instead of reusing it.
    assert store.reusable("paper_card", "summary", expected_hash="h2") is None
    assert store.group("paper_card", "summary") is None
    assert "keep_me" in read_detail(db)


def test_read_merge_write_preserves_other_stages_and_top_level_keys(tmp_path) -> None:
    store, db = make_store(tmp_path)
    store.record_success(
        "paper_card",
        "fields:0",
        group_hash="h1",
        result={"document_id": "doc_1", "fields": {}},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    store.record_success(
        "paper_card",
        "fields:1",
        group_hash="h2",
        result={"document_id": "doc_1", "fields": {}},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    detail = read_detail(db)
    assert detail["artifact_version"] == "card_v1"
    assert detail["keep_me"] is True
    assert detail["ai"]["matrix"]["groups"]["cells:0:0"]["hash"] == "m1"
    assert set(detail["ai"]["paper_card"]["groups"]) == {"fields:0", "fields:1"}
    assert detail["ai"]["paper_card"]["contract_version"] == "paper_card.tool_v1"

    store.finalize("paper_card", artifact_version="card_v2", model_call_id="mc_final")
    detail = read_detail(db)
    assert detail["artifact_version"] == "card_v2"
    assert detail["model_call_id"] == "mc_final"
    assert detail["ai"]["paper_card"]["groups"]


def test_failed_group_keeps_previous_successes(tmp_path) -> None:
    store, db = make_store(tmp_path)
    store.record_success(
        "paper_card",
        "fields:0",
        group_hash="h1",
        result={"document_id": "doc_1", "fields": {}},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    store.record_failure(
        "paper_card",
        "template:0",
        group_hash="h2",
        error_code="MODEL_OUTPUT_TRUNCATED",
        contract_version="paper_card.tool_v1",
        model_id="m1",
        request_id="air_2",
    )
    groups = store.stage_detail("paper_card")["groups"]
    assert groups["fields:0"]["state"] == "succeeded"
    assert groups["template:0"] == {
        "state": "failed",
        "hash": "h2",
        "error_code": "MODEL_OUTPUT_TRUNCATED",
        "contract_version": "paper_card.tool_v1",
        "model_id": "m1",
        "request_id": "air_2",
    }
    assert store.reusable("paper_card", "template:0", expected_hash="h2") is None


def test_failed_group_can_be_retried_and_successfully_reused(tmp_path) -> None:
    store, _ = make_store(tmp_path)
    store.record_failure(
        "paper_card",
        "summary",
        group_hash="h1",
        error_code="MODEL_OUTPUT_TRUNCATED",
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    assert store.reusable("paper_card", "summary", expected_hash="h1") is None
    store.record_success(
        "paper_card",
        "summary",
        group_hash="h1",
        result={"document_id": "doc_1"},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    assert store.reusable("paper_card", "summary", expected_hash="h1") == {"document_id": "doc_1"}


def test_matrix_result_keys_are_preserved(tmp_path) -> None:
    store, _ = make_store(tmp_path)
    store.record_success(
        "matrix",
        "cells:0:0",
        group_hash="h1",
        result=[{"document_id": "doc_1", "dimension_key": "dim_1"}],
        result_key="cells",
        contract_version="matrix.tool_v1",
        model_id="m1",
    )
    record = store.group("matrix", "cells:0:0")
    assert record is not None
    assert record["cells"] == [{"document_id": "doc_1", "dimension_key": "dim_1"}]
    assert record["result_key"] == "cells"
    assert store.reusable("matrix", "cells:0:0", expected_hash="h1") == record["cells"]


def test_oversized_group_is_rejected_without_writing(tmp_path) -> None:
    store, db = make_store(tmp_path)
    with pytest.raises(CoScienceError) as caught:
        store.record_success(
            "paper_card",
            "summary",
            group_hash="h1",
            result={"text": "x" * (65 * 1024)},
            contract_version="paper_card.tool_v1",
            model_id="m1",
        )
    assert caught.value.code == "INTERNAL_ERROR"
    assert caught.value.detail["reason"] == "ai_group_detail_too_large"
    failed = store.group("paper_card", "summary")
    assert failed is not None
    assert failed["state"] == "failed"
    assert failed["hash"] == "h1"
    assert failed["error_code"] == "INTERNAL"
    assert "result" not in failed
    assert read_detail(db)["artifact_version"] == "card_v1"


def test_memory_only_store_never_claims_recoverability(tmp_path) -> None:
    store = CheckpointStore()
    assert store.persistent is False
    store.record_success(
        "paper_card",
        "summary",
        group_hash="h1",
        result={"document_id": "doc_1"},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    assert store.reusable("paper_card", "summary", expected_hash="h1") == {"document_id": "doc_1"}
    assert store.load()["ai"]["paper_card"]["groups"]["summary"]["hash"] == "h1"


def test_terminal_task_is_not_resurrected(tmp_path) -> None:
    store, db = make_store(tmp_path, task_state="complete")
    written = store.record_success(
        "paper_card",
        "summary",
        group_hash="h1",
        result={"document_id": "doc_1"},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    assert written["state"] == "succeeded"
    assert store.last_write_skipped is True
    assert "summary" not in store.stage_detail("paper_card").get("groups", {})
    assert read_detail(db)["artifact_version"] == "card_v1"


def test_missing_task_step_raises_not_found(tmp_path) -> None:
    _, db = make_store(tmp_path)
    store = CheckpointStore(db, "missing")
    with pytest.raises(CoScienceError) as caught:
        store.record_failure(
            "paper_card",
            "summary",
            group_hash="h1",
            error_code="INTERNAL",
            contract_version="paper_card.tool_v1",
            model_id="m1",
        )
    assert caught.value.code == "NOT_FOUND"


def test_stage_meta_merge_does_not_clobber_groups(tmp_path) -> None:
    store, db = make_store(tmp_path)
    store.merge_stage_meta("paper_card", {"template_hash": "t1", "document_id": "doc_1"})
    store.merge_stage_meta("paper_card", {"template_hash": "t2"})
    store.record_success(
        "paper_card",
        "summary",
        group_hash="h1",
        result={"document_id": "doc_1"},
        contract_version="paper_card.tool_v1",
        model_id="m1",
    )
    stage = store.stage_detail("paper_card")
    assert stage["template_hash"] == "t2"
    assert stage["document_id"] == "doc_1"
    assert "summary" in stage["groups"]
    with db.session() as session:
        steps = list(session.execute(select(TaskStep)).scalars())
    assert len(steps) == 1


def test_multi_level_dependency_checkpoints_keep_every_depth(tmp_path) -> None:
    store, db = make_store(tmp_path)
    fields = [
        {"key": "a", "source": "body", "depends_on": []},
        {"key": "b", "source": "body", "depends_on": ["a"]},
        {"key": "c", "source": "body", "depends_on": ["b"]},
    ]
    completed: dict[str, dict[str, str]] = {}
    recorded: list[str] = []
    for _ in range(6):
        plans = plan_card_groups(
            document_id="doc_1",
            template_fields=fields,
            completed_values=completed,
        )
        deps = [plan for plan in plans if plan.group_kind == "deps"]
        if deps:
            plan = deps[0]
            store.record_success(
                "paper_card",
                plan.group_key,
                group_hash=f"hash-{plan.group_key}",
                result={"document_id": "doc_1", "fields": {key: [] for key in plan.group_keys}},
                contract_version="paper_card.tool_v1",
                model_id="m1",
            )
            recorded.append(plan.group_key)
            for key in plan.group_keys:
                completed[key] = {"text": key}
            continue
        templates = [plan for plan in plans if plan.group_kind == "template"]
        if not templates:
            break
        for plan in templates:
            for key in plan.group_keys:
                completed[key] = {"text": key}
    assert recorded == ["deps:1:0", "deps:2:0"]
    resumed = CheckpointStore(db, "s1")
    assert resumed.group("paper_card", "deps:1:0") is not None
    assert resumed.group("paper_card", "deps:2:0") is not None
    assert resumed.reusable("paper_card", "deps:1:0", expected_hash="hash-deps:1:0") is not None
    assert resumed.reusable("paper_card", "deps:2:0", expected_hash="hash-deps:2:0") is not None
