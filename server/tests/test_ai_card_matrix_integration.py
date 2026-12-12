"""Grouped card/matrix generation against the M17 contracts.

The runtime never receives a whole card or a full ``documents × dimensions``
matrix. These tests pin the first-call grouping, dependency values, group
checkpoints, bounded truncation recovery and final atomic publication, using
the same fake-runtime seam as ``test_ai_client``.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from typing import Any

import pytest
from sqlalchemy import func, select

from app.ai.client import AiRuntimeError, AiUsage, FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database, ensure_fts
from app.errors import CoScienceError
from app.ids import new_id
from app.llm.gateway import ModelGateway
from app.models import (
    Block,
    Document,
    Evidence,
    Matrix,
    MatrixCell,
    Page,
    PaperCard,
    ParseRun,
    Project,
    Task,
    TaskStep,
)
from app.services.matrices import DIMENSION_KEYS, generate_matrix
from app.services.paper_cards import CARD_FIELDS, SUMMARY_SLOTS, generate_paper_card
from app.services.templates import create_template

TEMPLATE_FIELDS = [{"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []}]


# ---------------------------------------------------------------------------
# fake gateways / group adapters
# ---------------------------------------------------------------------------


def _meta(**overrides: Any) -> dict[str, Any]:
    value = {
        "model_id": "fake-model",
        "prompt_hash": "fake-hash",
        "provider_mode": "mock",
        "model_call_id": f"mc-{new_id('call')}",
        "ai_request_id": f"air-{new_id('req')}",
    }
    value.update(overrides)
    return value


def card_group_arguments(raw: dict[str, Any], group: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Slice a whole-card fake response into the requested group arguments."""
    kind = group["kind"]
    keys = list(group.get("keys") or [])
    document_id = raw.get("document_id") or payload.get("document_id")
    if kind == "summary":
        data: dict[str, Any] = {"document_id": document_id, "summary_sentences": raw.get("summary_sentences")}
    elif kind == "fields":
        data = {
            "document_id": document_id,
            "fields": {key: raw.get(key) for key in keys},
        }
    else:
        entries = raw.get("template_fields")
        if isinstance(entries, list):
            entries = [
                entry
                for entry in entries
                if not isinstance(entry, dict) or entry.get("key") in set(keys)
            ]
        data = {"document_id": document_id, "template_fields": entries}
    data["_meta"] = dict(raw.get("_meta") or _meta())
    return data


def matrix_group_arguments(raw: dict[str, Any], group: dict[str, Any]) -> dict[str, Any]:
    """Slice a whole-matrix fake response into the requested group arguments."""
    kind = group["kind"]
    if kind == "cells":
        wanted = {
            (document_id, dimension)
            for document_id in group.get("document_ids", [])
            for dimension in group.get("keys", [])
        }
        raw_cells = raw.get("cells") or []
        if not all(isinstance(cell, dict) for cell in raw_cells):
            return {"cells": copy.deepcopy(raw_cells), "_meta": dict(raw.get("_meta") or _meta())}
        cells = [
            copy.deepcopy(cell)
            for cell in raw_cells
            if isinstance(cell.get("document_id"), str)
            and isinstance(cell.get("dimension_key"), str)
            and (cell.get("document_id"), cell.get("dimension_key")) in wanted
        ]
        return {"cells": cells, "_meta": dict(raw.get("_meta") or _meta())}
    wanted_dimensions = set(group.get("keys") or [])
    raw_groups = raw.get("difference_groups") or raw.get("groups") or []
    if not all(isinstance(item, dict) for item in raw_groups) or any(
        not isinstance(item.get("dimension_key"), str) for item in raw_groups if isinstance(item, dict)
    ):
        return {"groups": copy.deepcopy(raw_groups), "_meta": dict(raw.get("_meta") or _meta())}
    groups = [
        copy.deepcopy(item)
        for item in raw_groups
        if isinstance(item.get("dimension_key"), str) and item.get("dimension_key") in wanted_dimensions
    ]
    return {"groups": groups, "_meta": dict(raw.get("_meta") or _meta())}


class CardGroupGateway:
    """One response per group; ``respond`` may mutate the whole-card fake."""

    def __init__(self, respond=None) -> None:
        self.respond = respond
        self.calls: list[dict[str, Any]] = []

    def whole_card(self, payload: dict[str, Any], aliases: list[str]) -> dict[str, Any]:
        return {
            "_meta": _meta(),
            "document_id": payload.get("document_id"),
            "summary_sentences": [
                {
                    "slot": slot,
                    "text": f"{slot} 的摘要。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                    "verification_note": "",
                }
                for slot in SUMMARY_SLOTS
            ],
            **{
                field: [
                    {
                        "text": f"{field} 的内容。",
                        "evidence_ids": aliases[:1],
                        "statement_type": "direct",
                        "verification_note": "",
                    }
                ]
                for field in CARD_FIELDS
            },
            "template_fields": [
                {
                    "key": entry["key"],
                    "text": f"{entry['key']} 的提取。",
                    "evidence_ids": aliases[:1],
                    "statement_type": "direct",
                    "verification_note": "",
                }
                for entry in (payload.get("template") or {}).get("fields", [])
            ],
        }

    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
        self.calls.append(
            {
                "group": copy.deepcopy(group),
                "payload": copy.deepcopy(payload),
                "aliases": aliases,
                "kwargs": dict(kwargs),
            }
        )
        raw = self.whole_card(payload, aliases)
        if self.respond is not None:
            result = self.respond(raw, payload, group)
            if result is not None:
                return result
        return card_group_arguments(raw, group, payload)


class MatrixGroupGateway:
    def __init__(self, respond=None) -> None:
        self.respond = respond
        self.calls: list[dict[str, Any]] = []

    def whole_matrix(self, payload: dict[str, Any]) -> dict[str, Any]:
        cells = []
        for document in payload.get("documents", []):
            aliases = [item["alias"] for item in document.get("evidence", []) if item.get("alias")]
            for dimension in payload.get("dimensions", []):
                cells.append(
                    {
                        "document_id": document["document_id"],
                        "dimension_key": dimension["key"],
                        "text": f"{document.get('paper_no')} 在 {dimension['key']} 的观点。",
                        "stance": "reported",
                        "evidence_ids": aliases[:1],
                    }
                )
        groups = []
        documents = payload.get("documents", [])
        if len(documents) >= 2:
            for dimension in payload.get("dimensions", []):
                left, right = documents[0], documents[1]
                groups.append(
                    {
                        "dimension_key": dimension["key"],
                        "relation": "genuine_difference",
                        "comparability": "partially_comparable",
                        "rationale": "两篇论文的测量方式不同。",
                        "sides": [
                            {
                                "document_id": left["document_id"],
                                "position": "左侧观点",
                                "evidence_ids": [left["evidence"][0]["alias"]],
                            },
                            {
                                "document_id": right["document_id"],
                                "position": "右侧观点",
                                "evidence_ids": [right["evidence"][0]["alias"]],
                            },
                        ],
                    }
                )
        return {"cells": cells, "difference_groups": groups, "_meta": _meta()}

    async def complete_structured(self, contract, payload, **kwargs):
        group = payload["group"]
        self.calls.append(
            {
                "group": copy.deepcopy(group),
                "payload": copy.deepcopy(payload),
                "kwargs": dict(kwargs),
            }
        )
        raw = self.whole_matrix(payload)
        if self.respond is not None:
            result = self.respond(raw, payload, group)
            if result is not None:
                return result
        return matrix_group_arguments(raw, group)


class ScriptedStructuredClient(FakeAiRuntimeClient):
    """Return a structured result for every request using ``handler``."""

    def __init__(self, handler) -> None:
        super().__init__()
        self.handler = handler
        self.requests_seen = 0

    async def generate(
        self,
        request,
        *,
        deadline_at,
        cancel_event,
        on_text_delta=None,
        on_tool_delta=None,
        on_reset=None,
        on_start=None,
    ):
        self.requests_seen += 1
        payload = __import__("json").loads(request.messages[-1]["content"]).get("payload", {})
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        arguments = self.handler(request, payload)
        if isinstance(arguments, AiRuntimeError):
            raise arguments
        return fake_structured_result(
            arguments,
            tool_name=request.tools[0]["name"],
            model=request.model,
            usage=AiUsage(input=100, output=20, total_tokens=120),
        )


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    yield db
    db.dispose()


def _seed_documents(db: Database, count: int = 1, template_fields: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    project_id = new_id("prj")
    document_ids: list[str] = []
    with db.session() as session:
        session.add(Project(id=project_id, name="分组项目"))
        session.flush()
        template = create_template(
            session,
            project_id,
            name="分组模板",
            fields=template_fields if template_fields is not None else TEMPLATE_FIELDS,
        )
        for index in range(count):
            document_id = new_id("doc")
            document_ids.append(document_id)
            parse_run_id = new_id("run")
            page_id = new_id("pg")
            session.add(
                Document(
                    id=document_id,
                    project_id=project_id,
                    paper_no=f"P{index + 1}",
                    title=f"Paper {index + 1}",
                    file_sha256=f"{index:064d}",
                    stored_path=f"/tmp/paper-{index}.pdf",
                    page_count=1,
                    status="analyzed",
                )
            )
            session.flush()
            session.add(ParseRun(id=parse_run_id, document_id=document_id, status="complete"))
            session.flush()
            session.add(
                Page(
                    id=page_id,
                    document_id=document_id,
                    parse_run_id=parse_run_id,
                    pdf_page_index=0,
                    width=100.0,
                    height=100.0,
                    text=f"quote {index}",
                )
            )
            session.flush()
            block_id = new_id("blk")
            evidence_id = f"EV-{new_id('ev')}"
            session.add(
                Block(
                    id=block_id,
                    document_id=document_id,
                    page_id=page_id,
                    page_index=0,
                    block_no=1,
                    reading_order=1,
                    kind="text",
                    text=f"quote {index}",
                    section="results",
                    indexed=True,
                )
            )
            session.flush()
            session.add(
                Evidence(
                    id=evidence_id,
                    project_id=project_id,
                    document_id=document_id,
                    block_id=block_id,
                    page_id=page_id,
                    page_index=0,
                    quote_raw=f"quote {index}",
                    quote_norm=f"quote {index}",
                    quote_hash=f"hash-{index}-{document_id}",
                    bbox_json=[0.0, 0.0, 1.0, 1.0],
                    char_start=0,
                    char_end=7,
                    state="active",
                )
            )
        session.flush()
    return {
        "project_id": project_id,
        "document_ids": document_ids,
        "template_id": template.id,
    }


def _task_step(
    db: Database, project_id: str, stage: str, document_id: str | None = None
) -> tuple[str, str]:
    task_id = new_id("task")
    step_id = new_id("stp")
    with db.session() as session:
        session.add(
            Task(
                id=task_id,
                project_id=project_id,
                kind="reprocess",
                scope_json={"stage": "card" if stage == "card" else "matrix"},
                state="running",
                units_total=1,
            )
        )
        session.flush()
        session.add(
            TaskStep(
                id=step_id,
                task_id=task_id,
                project_id=project_id,
                document_id=document_id,
                stage=stage,
                state="running",
            )
        )
    return task_id, step_id


# ---------------------------------------------------------------------------
# card groups
# ---------------------------------------------------------------------------


async def test_first_card_call_is_summary_then_bounded_field_and_template_groups(runtime) -> None:
    seeded = _seed_documents(runtime)
    gateway = CardGroupGateway()
    result = await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
    )

    groups = [call["group"]["group_key"] for call in gateway.calls]
    assert groups[0] == "summary"
    assert groups[1:4] == ["fields:0", "fields:1", "fields:2"]
    assert groups[4] == "template:0"
    assert all(call["group"]["kind"] != "whole" for call in gateway.calls)
    assert all(len(call["group"]["keys"]) <= 3 for call in gateway.calls[1:4])
    assert [sentence["slot"] for sentence in result["card"]["summary_sentences"]] == list(SUMMARY_SLOTS)
    assert set(CARD_FIELDS).issubset(set(result["card"]))
    assert list(result["card"]["template_fields"]) == ["core_claim"]
    assert result["card"]["template"]["dependency_call_count"] == 5


async def test_dependency_group_receives_concrete_values_and_unique_key(runtime) -> None:
    fields = [
        {"key": "base", "label": "基础", "source": "body", "depends_on": []},
        {"key": "dependent", "label": "依赖", "source": "body", "depends_on": ["base"]},
    ]
    seeded = _seed_documents(runtime, template_fields=fields)
    gateway = CardGroupGateway()
    await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
    )
    template_calls = [call for call in gateway.calls if call["group"]["kind"] == "template"]
    deps_calls = [call for call in gateway.calls if call["group"]["kind"] == "deps"]
    assert [call["group"]["group_key"] for call in template_calls] == ["template:0"]
    assert [call["group"]["group_key"] for call in deps_calls] == ["deps:1:0"]
    assert deps_calls[0]["group"]["keys"] == ["dependent"]
    assert deps_calls[0]["group"]["depends_on_values"] == {
        "dependent": {"base": [{"text": "base 的提取。", "evidence_ids": ["E1"], "statement_type": "direct"}]}
    }
    assert all(value is not None for values in deps_calls[0]["group"]["depends_on_values"].values() for value in values.values())


async def test_card_groups_are_checkpointed_and_successful_groups_are_not_rebilled(runtime) -> None:
    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(
        runtime, seeded["project_id"], "card", seeded["document_ids"][0]
    )

    def fail_fields_one(raw, payload, group):
        if group["group_key"] == "fields:1":
            raise CoScienceError("MODEL_RATE_LIMITED", detail={"stage": "paper_card"})
        return None

    first = CardGroupGateway(fail_fields_one)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_RATE_LIMITED"
    assert [call["group"]["group_key"] for call in first.calls] == ["summary", "fields:0", "fields:1"]

    with runtime.session() as session:
        step = session.get(TaskStep, step_id)
        detail = step.detail_json["ai"]["paper_card"]
        assert detail["groups"]["summary"]["state"] == "succeeded"
        assert detail["groups"]["fields:0"]["state"] == "succeeded"
        assert detail["groups"]["fields:1"]["state"] == "failed"
        cards = session.scalar(select(func.count()).select_from(PaperCard).where(PaperCard.document_id == seeded["document_ids"][0]))
        assert cards == 0

    second = CardGroupGateway()
    await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert [call["group"]["group_key"] for call in second.calls] == ["fields:1", "fields:2", "template:0"]


async def test_successful_bisected_field_children_are_reused_on_resume(runtime) -> None:
    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(runtime, seeded["project_id"], "card")
    first_key = CARD_FIELDS[0]

    def fail_after_first_child(raw, payload, group):
        group_key = group["group_key"]
        if group["kind"] == "fields" and len(group["keys"]) > 1:
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "paper_card"})
        if group_key.startswith("fields:0~1") and group["kind"] == "fields":
            raise CoScienceError("MODEL_RATE_LIMITED", detail={"stage": "paper_card"})
        return None

    first = CardGroupGateway(fail_after_first_child)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_RATE_LIMITED"
    assert any(call["group"]["keys"] == [first_key] for call in first.calls)

    second = CardGroupGateway()
    await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert not any(first_key in call["group"]["keys"] for call in second.calls)


async def test_truncated_card_group_bisects_before_single_field_failure(runtime) -> None:
    seeded = _seed_documents(runtime)
    attempts: dict[str, int] = {}

    def truncate_multi(raw, payload, group):
        key = group["group_key"]
        if group["kind"] == "fields" and len(group["keys"]) > 1:
            attempts[key] = attempts.get(key, 0) + 1
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "paper_card"})
        return None

    gateway = CardGroupGateway(truncate_multi)
    result = await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
    )
    field_groups = [call for call in gateway.calls if call["group"]["kind"] == "fields"]
    assert len(field_groups) == 15
    single_keys = [
        call["group"]["keys"][0]
        for call in field_groups
        if len(call["group"]["keys"]) == 1
    ]
    assert sorted(single_keys) == sorted(CARD_FIELDS)
    assert set(CARD_FIELDS).issubset(result["card"])


async def test_single_field_truncation_fails_without_publishing(runtime) -> None:
    seeded = _seed_documents(runtime)
    gateway = CardGroupGateway(
        lambda raw, payload, group: (_ for _ in ()).throw(
            CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "paper_card"})
        )
    )
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
        )
    assert excinfo.value.code == "MODEL_OUTPUT_TRUNCATED"
    with runtime.session() as session:
        cards = session.scalar(
            select(func.count()).select_from(PaperCard).where(PaperCard.document_id == seeded["document_ids"][0])
        )
        assert cards == 0


@pytest.mark.parametrize("runtime_code", ["TOOL_NOT_CALLED", "TOOL_ARGUMENTS_INVALID"])
async def test_missing_tool_and_invalid_arguments_retry_once_then_fail(runtime, runtime_code: str) -> None:
    seeded = _seed_documents(runtime)
    calls = {"count": 0}

    def fail_tool(request, payload):
        calls["count"] += 1
        raise AiRuntimeError(runtime_code, detail={}, request_attempted=True)

    client = ScriptedStructuredClient(fail_tool)
    settings = Settings(mode="mock", data_dir=runtime.settings.data_dir, log_dir=runtime.settings.log_dir)
    gateway = ModelGateway(settings, runtime, "token", ai_client=client)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert calls["count"] == 2
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0


@pytest.mark.parametrize("runtime_code", ["EMPTY_RESPONSE", "STRICT_SCHEMA_UNSUPPORTED"])
async def test_reasoning_only_and_strict_fallback_never_publish(runtime, runtime_code: str) -> None:
    seeded = _seed_documents(runtime)
    calls = {"count": 0}

    def fail(request, payload):
        calls["count"] += 1
        raise AiRuntimeError(runtime_code, detail={"has_reasoning_content": True}, request_attempted=True)

    client = ScriptedStructuredClient(fail)
    settings = Settings(mode="mock", data_dir=runtime.settings.data_dir, log_dir=runtime.settings.log_dir)
    gateway = ModelGateway(settings, runtime, "token", ai_client=client)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
        )
    expected = "MODEL_SCHEMA_VIOLATION" if runtime_code == "EMPTY_RESPONSE" else "MODEL_REQUEST_REJECTED"
    assert excinfo.value.code == expected
    assert calls["count"] == 2 if runtime_code == "EMPTY_RESPONSE" else calls["count"] == 1
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0


async def test_pre_cancelled_card_sends_no_group_and_publishes_nothing(runtime) -> None:
    seeded = _seed_documents(runtime)
    cancel_event = asyncio.Event()
    cancel_event.set()
    gateway = CardGroupGateway()
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            cancel_event=cancel_event,
        )
    assert excinfo.value.code == "CANCELLED"
    assert gateway.calls == []
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0


async def test_no_matrix_incomplete_generation_path_remains() -> None:
    import inspect

    from app.services import matrices as matrices_module
    from app.services import tasks as tasks_module

    assert "MATRIX_INCOMPLETE" not in inspect.getsource(matrices_module)
    assert "MATRIX_INCOMPLETE" not in inspect.getsource(tasks_module)


async def test_card_cancellation_and_deadline_never_publish(runtime) -> None:
    seeded = _seed_documents(runtime)
    deadline = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            deadline_at=deadline,
        )
    assert excinfo.value.code == "DEADLINE_EXCEEDED"
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(PaperCard)) == 0


async def test_task_step_success_merges_detail_without_losing_ai_checkpoints(runtime) -> None:
    from app.services.tasks import TaskRunner

    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(runtime, seeded["project_id"], "card")
    gateway = CardGroupGateway()
    await generate_paper_card(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    with runtime.session() as session:
        detail = session.get(TaskStep, step_id).detail_json
        assert detail["ai"]["paper_card"]["groups"]["summary"]["state"] == "succeeded"

    runner = TaskRunner(runtime, runtime.settings, gateway)
    assert runner._set_step(
        step_id,
        state="succeeded",
        detail_updates={"artifact_version": 1, "model_call_id": "mc-final"},
    )
    with runtime.session() as session:
        step = session.get(TaskStep, step_id)
        assert step.detail_json["artifact_version"] == 1
        assert step.detail_json["ai"]["paper_card"]["groups"]["summary"]["state"] == "succeeded"


# ---------------------------------------------------------------------------
# matrix groups
# ---------------------------------------------------------------------------


async def test_matrix_groups_cover_six_by_eight_without_one_full_request(runtime) -> None:
    seeded = _seed_documents(runtime, count=6)
    dimensions = [{"key": key, "label": key, "source": "body"} for key in DIMENSION_KEYS]
    with runtime.session() as session:
        template = create_template(session, seeded["project_id"], name="八维模板", fields=dimensions)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=template.id,
        )
    gateway = MatrixGroupGateway()
    result = await generate_matrix(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=template.id,
    )
    cell_calls = [call for call in gateway.calls if call["group"]["kind"] == "cells"]
    assert len(cell_calls) > 1
    assert all(
        len(call["group"]["document_ids"]) * len(call["group"]["keys"]) <= 12 for call in cell_calls
    )
    assert all(
        len(call["group"]["document_ids"]) * len(call["group"]["keys"]) < 48 for call in cell_calls
    )
    assert result["status"] == "complete"
    assert result["cells"] == 48
    diff_calls = [call for call in gateway.calls if call["group"]["kind"] == "diffs"]
    assert diff_calls
    assert {key for call in diff_calls for key in call["group"]["keys"]} == set(DIMENSION_KEYS)
    with runtime.session() as session:
        matrix = session.get(Matrix, result["matrix_id"])
        assert matrix.status == "complete"


async def test_matrix_truncated_cells_split_dimension_then_document(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    dimensions = [{"key": key, "label": key, "source": "body"} for key in DIMENSION_KEYS[:2]]
    with runtime.session() as session:
        template = create_template(session, seeded["project_id"], name="二维模板", fields=dimensions)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=template.id,
        )
    truncations = {"count": 0}

    def truncate_multi(raw, payload, group):
        if group["kind"] == "cells" and (
            len(group["document_ids"]) > 1 or len(group["keys"]) > 1
        ):
            truncations["count"] += 1
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"stage": "matrix"})
        return None

    gateway = MatrixGroupGateway(truncate_multi)
    result = await generate_matrix(
        runtime,
        gateway,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=template.id,
    )
    assert truncations["count"] > 0
    assert result["status"] == "complete"
    assert result["cells"] == 4


async def test_matrix_missing_or_duplicate_cells_never_publish(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    dimensions = [{"key": key, "label": key, "source": "body"} for key in DIMENSION_KEYS[:2]]
    with runtime.session() as session:
        template = create_template(session, seeded["project_id"], name="二维模板", fields=dimensions)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=template.id,
        )

    def drop_cell(raw, payload, group):
        if group["kind"] == "cells":
            data = matrix_group_arguments(raw, group)
            data["cells"] = data["cells"][:-1]
            return data
        return None

    gateway = MatrixGroupGateway(drop_cell)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_matrix(
            runtime,
            gateway,
            project_id=seeded["project_id"],
            document_ids=seeded["document_ids"],
            template_id=template.id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    with runtime.session() as session:
        assert session.scalar(select(func.count()).select_from(Matrix)) == 0


async def test_matrix_checkpoint_reuses_successful_cell_groups(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    dimensions = [{"key": key, "label": key, "source": "body"} for key in DIMENSION_KEYS[:2]]
    with runtime.session() as session:
        template = create_template(session, seeded["project_id"], name="二维模板", fields=dimensions)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=template.id,
        )
    task_id, step_id = _task_step(runtime, seeded["project_id"], "matrix")
    failed = {"done": False}

    def fail_one(raw, payload, group):
        if group["kind"] == "diffs" and not failed["done"]:
            failed["done"] = True
            raise CoScienceError("MODEL_RATE_LIMITED", detail={"stage": "matrix"})
        return None

    first = MatrixGroupGateway(fail_one)
    with pytest.raises(CoScienceError) as excinfo:
        await generate_matrix(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_ids=seeded["document_ids"],
            template_id=template.id,
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_RATE_LIMITED"
    successful_cell_groups = [
        call["group"]["group_key"] for call in first.calls if call["group"]["kind"] == "cells"
    ]
    assert successful_cell_groups

    second = MatrixGroupGateway()
    await generate_matrix(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=template.id,
        task_step_id=step_id,
    )
    assert not [call for call in second.calls if call["group"]["kind"] == "cells"]
    assert [call for call in second.calls if call["group"]["kind"] == "diffs"]
    with runtime.session() as session:
        detail = session.get(TaskStep, step_id).detail_json["ai"]["matrix"]["groups"]
        assert any(record["state"] == "succeeded" for record in detail.values())


class TaggedCardGroupGateway(CardGroupGateway):
    def __init__(self, tag: str) -> None:
        super().__init__()
        self.tag = tag

    def whole_card(self, payload: dict[str, Any], aliases: list[str]) -> dict[str, Any]:
        raw = super().whole_card(payload, aliases)
        for entry in raw["template_fields"]:
            entry["text"] = f"{entry['key']} {self.tag}"
        return raw


class TaggedMatrixGroupGateway(MatrixGroupGateway):
    def __init__(self, tag: str) -> None:
        super().__init__()
        self.tag = tag

    def whole_matrix(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw = super().whole_matrix(payload)
        for cell in raw["cells"]:
            cell["text"] = f"{self.tag}-{cell['text']}"
        for group in raw["difference_groups"]:
            group["rationale"] = f"{self.tag}-{group['rationale']}"
        return raw


# ---------------------------------------------------------------------------
# review regressions
# ---------------------------------------------------------------------------


async def test_runner_resume_keeps_ai_checkpoints_and_reuses_successful_groups(runtime) -> None:
    from app.services.tasks import TaskRunner

    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(
        runtime, seeded["project_id"], "card", seeded["document_ids"][0]
    )

    def fail_fields_one(raw, payload, group):
        if group["group_key"] == "fields:1":
            raise CoScienceError("MODEL_RATE_LIMITED", detail={"stage": "paper_card"})
        return None

    first = CardGroupGateway(fail_fields_one)
    with pytest.raises(CoScienceError):
        await generate_paper_card(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    with runtime.session() as session:
        task = session.get(Task, task_id)
        step = session.get(TaskStep, step_id)
        assert task is not None and step is not None
        task.state = "failed"
        step.state = "failed"

    runner = TaskRunner(runtime, runtime.settings, first)
    runner.resume(task_id)
    with runtime.session() as session:
        step = session.get(TaskStep, step_id)
        assert step.state == "pending"
        assert step.detail_json["ai"]["paper_card"]["groups"]["summary"]["state"] == "succeeded"

    second = CardGroupGateway()
    runner = TaskRunner(runtime, runtime.settings, second)
    step_view = next(item for item in runner._steps(task_id) if item["stage"] == "card")
    await runner._run_card(task_id, step_view, None, {}, None, seeded["template_id"])
    assert not any(
        call["group"]["group_key"] in {"summary", "fields:0"} for call in second.calls
    )
    with runtime.session() as session:
        step = session.get(TaskStep, step_id)
        task = session.get(Task, task_id)
        assert step.state == "succeeded", (task.state, step.error_code, step.error_message)
        assert step.detail_json["ai"]["paper_card"]["groups"]["summary"]["state"] == "succeeded"


async def test_template_checkpoint_entries_are_published_after_dependency_failure(runtime) -> None:
    fields = [
        {"key": "base", "label": "基础", "source": "body", "depends_on": []},
        {"key": "dependent", "label": "依赖", "source": "body", "depends_on": ["base"]},
    ]
    seeded = _seed_documents(runtime, template_fields=fields)
    task_id, step_id = _task_step(runtime, seeded["project_id"], "card")

    def fail_dependency(raw, payload, group):
        if group["kind"] == "deps":
            raise CoScienceError("MODEL_RATE_LIMITED", detail={"stage": "paper_card"})
        return None

    with pytest.raises(CoScienceError):
        await generate_paper_card(
            runtime,
            CardGroupGateway(fail_dependency),
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )

    second = CardGroupGateway()
    result = await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert [call["group"]["group_key"] for call in second.calls] == ["deps:1:0"]
    base = result["card"]["template_fields"]["base"][0]
    assert base["text"] == "base 的提取。"
    assert base["statement_type"] == "direct"
    assert base["evidence_ids"]
    assert result["card"]["template_fields"]["dependent"][0]["text"] == "dependent 的提取。"


async def test_partial_matrix_carry_requests_only_missing_cells_and_diffs_effective_values(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            TaggedCardGroupGateway("OLD"),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=seeded["template_id"],
        )
    first_gateway = TaggedMatrixGroupGateway("OLD")
    first = await generate_matrix(
        runtime,
        first_gateway,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=seeded["template_id"],
    )
    assert first["status"] == "complete"

    # Advance only document 1's card; document 2 keeps its carried cell.
    with runtime.session() as session:
        current = session.execute(
            select(PaperCard)
            .where(
                PaperCard.document_id == seeded["document_ids"][0],
                PaperCard.is_current.is_(True),
            )
            .order_by(PaperCard.artifact_version.desc())
        ).scalars().first()
        assert current is not None
        fields_json = copy.deepcopy(current.fields_json)
        fields_json["template_fields"]["core_claim"][0]["text"] = "core_claim NEW"
        session.execute(
            PaperCard.__table__.update()
            .where(PaperCard.document_id == seeded["document_ids"][0])
            .values(is_current=False)
        )
        session.add(
            PaperCard(
                id=new_id("card"),
                project_id=seeded["project_id"],
                document_id=seeded["document_ids"][0],
                artifact_version=current.artifact_version + 1,
                fields_json=fields_json,
                research_profile_hash=current.research_profile_hash,
                model_id=current.model_id,
                prompt_hash=current.prompt_hash,
                provider_mode=current.provider_mode,
                validity_key=current.validity_key,
                run_id=None,
                is_current=True,
            )
        )
    second_gateway = TaggedMatrixGroupGateway("NEW")
    second = await generate_matrix(
        runtime,
        second_gateway,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=seeded["template_id"],
    )
    assert second["status"] == "complete"
    assert second["carried_cells"] == 1

    cell_calls = [call for call in second_gateway.calls if call["group"]["kind"] == "cells"]
    requested_documents = {
        document_id for call in cell_calls for document_id in call["group"]["document_ids"]
    }
    assert requested_documents == {seeded["document_ids"][0]}

    diff_calls = [call for call in second_gateway.calls if call["group"]["kind"] == "diffs"]
    assert diff_calls
    diff_cells = {
        cell["document_id"]: cell["text"]
        for call in diff_calls
        for cell in call["payload"].get("cells", [])
    }
    assert diff_cells[seeded["document_ids"][0]].startswith("NEW-")
    assert diff_cells[seeded["document_ids"][1]].startswith("OLD-")

    with runtime.session() as session:
        stored = {
            cell.document_id: cell.text
            for cell in session.execute(select(MatrixCell).where(MatrixCell.matrix_id == second["matrix_id"])).scalars()
        }
    assert stored[seeded["document_ids"][0]].startswith("NEW-")
    assert stored[seeded["document_ids"][1]].startswith("OLD-")


async def test_cross_paper_cell_alias_is_rejected_before_checkpoint_and_retry_calls_model(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=seeded["template_id"],
        )
    task_id, step_id = _task_step(runtime, seeded["project_id"], "matrix")

    def poison(raw, payload, group):
        if group["kind"] != "cells":
            return None
        data = matrix_group_arguments(raw, group)
        if len(payload["documents"]) >= 2 and data["cells"]:
            target = data["cells"][0]
            other = next(
                document for document in payload["documents"] if document["document_id"] != target["document_id"]
            )
            target["evidence_ids"] = [other["evidence"][0]["alias"]]
        return data

    with pytest.raises(CoScienceError) as excinfo:
        await generate_matrix(
            runtime,
            MatrixGroupGateway(poison),
            project_id=seeded["project_id"],
            document_ids=seeded["document_ids"],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    with runtime.session() as session:
        groups = session.get(TaskStep, step_id).detail_json["ai"]["matrix"]["groups"]
        assert all(record.get("state") != "succeeded" for record in groups.values())

    second = MatrixGroupGateway()
    result = await generate_matrix(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert result["status"] == "complete"
    assert [call for call in second.calls if call["group"]["kind"] == "cells"]


async def test_final_evidence_failure_invalidates_matrix_checkpoints_and_retry_calls_model(runtime) -> None:
    seeded = _seed_documents(runtime, count=2)
    for document_id in seeded["document_ids"]:
        await generate_paper_card(
            runtime,
            CardGroupGateway(),
            project_id=seeded["project_id"],
            document_id=document_id,
            template_id=seeded["template_id"],
        )
    task_id, step_id = _task_step(runtime, seeded["project_id"], "matrix")

    def stale_after_cells(raw, payload, group):
        if group["kind"] == "cells":
            with runtime.session() as session:
                evidence = session.execute(
                    select(Evidence).where(
                        Evidence.document_id == payload["documents"][0]["document_id"],
                        Evidence.state == "active",
                    )
                ).scalars().first()
                assert evidence is not None
                evidence.state = "superseded"
        return None

    with pytest.raises(CoScienceError) as excinfo:
        await generate_matrix(
            runtime,
            MatrixGroupGateway(stale_after_cells),
            project_id=seeded["project_id"],
            document_ids=seeded["document_ids"],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    with runtime.session() as session:
        groups = session.get(TaskStep, step_id).detail_json["ai"]["matrix"]["groups"]
        assert groups and all(record.get("state") != "succeeded" for record in groups.values())
        for evidence in session.execute(
            select(Evidence).where(Evidence.document_id == seeded["document_ids"][0])
        ).scalars():
            evidence.state = "active"

    second = MatrixGroupGateway()
    result = await generate_matrix(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_ids=seeded["document_ids"],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert result["status"] == "complete"
    assert [call for call in second.calls if call["group"]["kind"] == "cells"]


def _real_card_arguments(
    payload: dict[str, Any],
    *,
    bad_group: str | None = None,
    bad_alias: str = "E999",
) -> dict[str, Any]:
    aliases = [item["alias"] for item in payload.get("evidence", []) if item.get("alias")]
    raw = CardGroupGateway().whole_card(payload, aliases)
    data = card_group_arguments(raw, payload["group"], payload)
    data.pop("_meta", None)
    group = payload["group"]
    if bad_group == "summary" and group["kind"] == "summary":
        data["summary_sentences"][0]["evidence_ids"] = [bad_alias]
    if bad_group == "fields" and group["kind"] == "fields" and "main_results" in group["keys"]:
        data["fields"]["main_results"][0]["evidence_ids"] = [bad_alias]
    return data


async def test_real_gateway_rejects_unknown_field_alias_before_checkpoint_and_retry_reuses_groups(runtime) -> None:
    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(
        runtime, seeded["project_id"], "card", seeded["document_ids"][0]
    )
    settings = Settings(mode="mock", data_dir=runtime.settings.data_dir, log_dir=runtime.settings.log_dir)
    first_calls: list[str] = []

    def bad_handler(request, payload):
        first_calls.append(payload["group"]["group_key"])
        return _real_card_arguments(payload, bad_group="fields")

    first = ModelGateway(settings, runtime, "token", ai_client=ScriptedStructuredClient(bad_handler))
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert first_calls.count("fields:1") == 2
    with runtime.session() as session:
        groups = session.get(TaskStep, step_id).detail_json["ai"]["paper_card"]["groups"]
        assert groups["summary"]["state"] == "succeeded"
        assert groups["fields:0"]["state"] == "succeeded"
        assert groups["fields:1"]["state"] == "failed"

    second_calls: list[str] = []

    def good_handler(request, payload):
        second_calls.append(payload["group"]["group_key"])
        return _real_card_arguments(payload)

    second = ModelGateway(settings, runtime, "token", ai_client=ScriptedStructuredClient(good_handler))
    result = await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert result["card"]["document_id"] == seeded["document_ids"][0]
    assert "summary" not in second_calls
    assert "fields:0" not in second_calls
    assert second_calls[0] == "fields:1"


async def test_real_gateway_rejects_unknown_summary_alias_before_checkpoint(runtime) -> None:
    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(
        runtime, seeded["project_id"], "card", seeded["document_ids"][0]
    )
    settings = Settings(mode="mock", data_dir=runtime.settings.data_dir, log_dir=runtime.settings.log_dir)
    first_calls: list[str] = []

    def bad_handler(request, payload):
        first_calls.append(payload["group"]["group_key"])
        return _real_card_arguments(payload, bad_group="summary")

    first = ModelGateway(settings, runtime, "token", ai_client=ScriptedStructuredClient(bad_handler))
    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            first,
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    assert first_calls == ["summary", "summary"]
    with runtime.session() as session:
        groups = session.get(TaskStep, step_id).detail_json["ai"]["paper_card"]["groups"]
        assert groups["summary"]["state"] == "failed"

    second_calls: list[str] = []

    def good_handler(request, payload):
        second_calls.append(payload["group"]["group_key"])
        return _real_card_arguments(payload)

    second = ModelGateway(settings, runtime, "token", ai_client=ScriptedStructuredClient(good_handler))
    await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert second_calls[0] == "summary"


async def test_final_card_evidence_failure_invalidates_checkpoints_and_retry_calls_model(runtime) -> None:
    seeded = _seed_documents(runtime)
    task_id, step_id = _task_step(
        runtime, seeded["project_id"], "card", seeded["document_ids"][0]
    )
    stale = {"done": False}

    def stale_after_summary(raw, payload, group):
        if group["kind"] == "summary" and not stale["done"]:
            stale["done"] = True
            with runtime.session() as session:
                for evidence in session.execute(
                    select(Evidence).where(Evidence.document_id == seeded["document_ids"][0])
                ).scalars():
                    evidence.state = "superseded"
        return None

    with pytest.raises(CoScienceError) as excinfo:
        await generate_paper_card(
            runtime,
            CardGroupGateway(stale_after_summary),
            project_id=seeded["project_id"],
            document_id=seeded["document_ids"][0],
            template_id=seeded["template_id"],
            task_step_id=step_id,
        )
    assert excinfo.value.code == "MODEL_SCHEMA_VIOLATION"
    with runtime.session() as session:
        groups = session.get(TaskStep, step_id).detail_json["ai"]["paper_card"]["groups"]
        assert groups and all(record.get("state") != "succeeded" for record in groups.values())
        for evidence in session.execute(
            select(Evidence).where(Evidence.document_id == seeded["document_ids"][0])
        ).scalars():
            evidence.state = "active"

    second = CardGroupGateway()
    result = await generate_paper_card(
        runtime,
        second,
        project_id=seeded["project_id"],
        document_id=seeded["document_ids"][0],
        template_id=seeded["template_id"],
        task_step_id=step_id,
    )
    assert result["card"]["document_id"] == seeded["document_ids"][0]
    assert [call["group"]["group_key"] for call in second.calls][0] == "summary"
