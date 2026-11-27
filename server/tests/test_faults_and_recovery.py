"""Fault injection, partial results, recovery and SSE replay (design doc §14.2)."""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import httpx
import pytest

from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "research_direction": "反馈机制", "research_question": "反馈层级如何影响学习", "purpose": "测试"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _prepare(client: httpx.Client, corpus: list[pathlib.Path], name: str, count: int = 6) -> tuple[dict[str, Any], list[str]]:
    project = _project(client, name)
    imported = import_corpus(client, project["id"], corpus[:count])
    return project, [f["document_id"] for f in imported["files"]]


def _card_state(task: dict[str, Any], document_id: str) -> dict[str, Any]:
    for step in task["steps"]:
        if step["stage"] == "card" and step["document_id"] == document_id:
            return step
    raise AssertionError("card step missing")


def test_rate_limit_only_affects_one_document(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "限流故障项目", count=3)
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": docs, "faults": {docs[1]: "429"}},
    )
    assert response.status_code == 202
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "partial", task
    failed = _card_state(task, docs[1])
    succeeded = _card_state(task, docs[0])
    assert failed["state"] == "failed"
    assert failed["error_code"] == "MODEL_RATE_LIMITED"
    assert succeeded["state"] == "succeeded"
    detail = client.get(f"/api/v1/projects/{project['id']}").json()
    assert detail["matrix"] is not None
    assert detail["matrix"]["status"] == "partial"  # never claim a complete matrix with a missing paper


@pytest.mark.parametrize("fault,code", [("invalid_json", "MODEL_SCHEMA_VIOLATION"), ("six_sentences", "MODEL_SCHEMA_VIOLATION"), ("bad_alias", "MODEL_SCHEMA_VIOLATION"), ("timeout", "MODEL_TIMEOUT")])
def test_invalid_model_output_is_rejected(client: httpx.Client, corpus: list[pathlib.Path], fault: str, code: str) -> None:
    project, docs = _prepare(client, corpus, f"非法输出-{fault}", count=2)
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": docs, "faults": {docs[0]: fault}},
    )
    task = wait_task(client, response.json()["task_id"])
    step = _card_state(task, docs[0])
    assert step["state"] == "failed", step
    assert step["error_code"] == code, step
    assert task["state"] == "partial"
    # Nothing was persisted as a current card for the failed paper.
    detail = client.get(f"/api/v1/documents/{docs[0]}").json()
    assert detail["card"] is None
    assert detail["summary"] == []


def test_corrupted_pdf_does_not_block_other_papers(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "损坏文件项目", count=2)
    files = [("files", ("broken.pdf", b"%PDF-1.7\nthis is not really a pdf", "application/pdf"))]
    broken = client.post(f"/api/v1/projects/{project['id']}/imports", files=files).json()
    assert broken["files"][0]["status"] == "failed"
    assert broken["files"][0]["error"]["code"] == "PDF_CORRUPTED"

    response = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": docs})
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "complete"
    assert all(step["state"] == "succeeded" for step in task["steps"])


def test_one_sided_difference_is_downgraded(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "单边差异降级", count=3)
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": docs, "faults": {"matrix": "one_sided_difference"}},
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] in ("complete", "partial")
    detail = client.get(f"/api/v1/projects/{project['id']}").json()
    matrix = client.get(f"/api/v1/matrices/{detail['matrix']['id']}").json()
    if matrix["difference_groups"]:
        first = matrix["difference_groups"][0]
        if len(first["sides"]) < 2:
            assert first["relation"] == "insufficient_evidence"


def test_resume_does_not_repeat_successful_steps(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "断点恢复项目", count=3)
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": docs, "faults": {docs[2]: "invalid_json"}},
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "partial"
    failed_step = _card_state(task, docs[2])
    assert failed_step["state"] == "failed"

    calls_before = client.get(f"/api/v1/tasks/{task['id']}").json()["steps"]
    succeeded_before = [s for s in calls_before if s["stage"] == "card" and s["state"] == "succeeded"]

    resume = client.post(f"/api/v1/tasks/{task['id']}/resume", json={"clear_faults": True})
    assert resume.status_code == 200, resume.text
    task_after = wait_task(client, task["id"])
    assert task_after["state"] == "complete", task_after
    assert _card_state(task_after, docs[2])["state"] == "succeeded"
    # the previously succeeded cards kept their original finish timestamps
    for before in succeeded_before:
        after = _card_state(task_after, before["document_id"])
        assert after["finished_at"] == before["finished_at"]


def test_crash_recovery_marks_running_as_interrupted(client: httpx.Client, live_server, corpus: list[pathlib.Path]) -> None:
    from app.ids import new_id
    from app.models import ModelCall, Task, TaskStep

    project, docs = _prepare(client, corpus, "崩溃恢复项目", count=2)
    response = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": docs})
    task = wait_task(client, response.json()["task_id"])

    db = live_server["app"].state.db
    with db.session() as session:
        stale = Task(
            id=new_id("task"),
            project_id=project["id"],
            kind="literature_review",
            scope_json={"document_ids": docs},
            state="running",
            units_total=1,
        )
        session.add(stale)
        session.add(
            TaskStep(
                id=new_id("stp"),
                task_id=stale.id,
                project_id=project["id"],
                document_id=docs[0],
                stage="card",
                state="running",
            )
        )
        session.add(
            ModelCall(
                id=new_id("mc"),
                project_id=project["id"],
                stage="paper_card",
                provider="local-mock",
                provider_mode="mock",
                model_id="coscience-mock-1",
                state="intent",
            )
        )

    result = live_server["app"].state.runner.recover()
    assert result["interrupted_tasks"] >= 1
    assert result["unknown_model_calls"] >= 1
    with db.session() as session:
        recovered = session.get(Task, stale.id)
        assert recovered.state == "interrupted"
        assert recovered.error_code == "SIDECAR_RESTARTED"
        calls = session.query(ModelCall).filter(ModelCall.state == "unknown").all()
        assert calls and calls[0].error_code == "PROCESS_CRASHED"
    assert task["state"] == "complete"


def test_sse_replay_is_monotonic(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "SSE 重放项目", count=1)
    response = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": docs})
    task_id = response.json()["task_id"]
    seen: list[int] = []
    types: list[str] = []
    deadline = time.time() + 30
    with client.stream("GET", f"/api/v1/events?project_id={project['id']}&cursor=0") as stream:
        for line in stream.iter_lines():
            if line.startswith("id: "):
                seen.append(int(line[4:]))
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                types.append(payload["type"])
                if payload["type"] == "task.finished":
                    break
            if time.time() > deadline:
                break
    assert seen == sorted(seen)
    assert len(seen) == len(set(seen))
    assert "task.started" in types

    # Replay from the last cursor yields nothing already delivered.
    wait_task(client, task_id)
    with client.stream("GET", f"/api/v1/events?project_id={project['id']}&cursor={seen[-1]}") as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                assert payload["id"] > seen[-1]
            elif line.startswith(":"):
                break


def test_deadline_budget_is_enforced(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project, docs = _prepare(client, corpus, "时间预算项目", count=1)
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": docs, "deadline_seconds": -1},
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "failed"
    assert task["error_code"] == "DEADLINE_EXCEEDED"
    assert any(step["error_code"] == "DEADLINE_EXCEEDED" for step in task["steps"])
