"""CHAT20: chat, understanding, smalltalk and query rewrite on the new contracts.

The services are driven through a real ``ModelGateway`` with a scripted runtime
client, so the gateway's single provisional channel (tool arguments vs plain
JSON text), reset handling and the ``done`` authority are all exercised.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
from typing import Any

import pytest

from app.ai.client import (
    AiResult,
    AiRuntimeError,
    FakeAiRuntimeClient,
    fake_structured_result,
    fake_text_result,
)
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import Message, Turn
from app.services import chat as chat_service
from app.services import query_rewrite as rewrite_service
from app.services.cancellation import cancellations
from app.services.events import list_events
from tests.test_stream08_helpers import seed_chat_project, split_json


def _settings(tmp_path: pathlib.Path) -> Settings:
    return Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs", vector_search=False)


def _tools_health(tools: bool) -> dict[str, Any]:
    return {
        "status": "ready",
        "protocol_version": 1,
        "revision": "cfg_test",
        "model": "test-model",
        "key_configured": True,
        "capabilities": {
            "tools": tools,
            "strict_json_schema": False,
            "reasoning": True,
            "streaming": True,
            "agent": True,
        },
        "limits": {"context_window": 128000, "max_output_tokens": 8000},
    }


def _chat_arguments(text: str = "第一段：样本量为 96 名参与者。") -> dict[str, Any]:
    return {
        "answer_status": "answered",
        "statements": [
            {
                "text": text,
                "evidence_ids": ["E1"],
                "statement_type": "direct",
                "verification_note": "",
            },
            {
                "text": "第二段：研究采用对照设计。",
                "evidence_ids": ["E1"],
                "statement_type": "direct",
                "verification_note": "",
            },
        ],
        "uncertainties": [],
    }


def _understanding_arguments() -> dict[str, Any]:
    return {
        "strengths": [{"text": "你抓住了反馈这一主线。", "evidence_ids": ["E1"]}],
        "omissions": [{"text": "你遗漏了对照设计。", "evidence_ids": ["E1"]}],
        "misconceptions": [],
        "follow_up": ["可以进一步核对样本量。"],
    }


def _structured(stage: str, arguments: dict[str, Any]) -> AiResult:
    tool = {
        "query_rewrite": "submit_keywords",
        "chat": "submit_answer",
        "understanding": "submit_understanding",
    }[stage]
    return fake_structured_result(arguments, tool_name=tool)


class ScriptedRuntime(FakeAiRuntimeClient):
    """Drive the real gateway with per-request scripts and callback order."""

    def __init__(self, router: Any, *, tools: bool = True, emit_start: bool = True) -> None:
        self.health_snapshot = _tools_health(tools)
        super().__init__(mode="mock", health=self.health_snapshot)
        self.router = router
        self.emit_start = emit_start

    async def generate(
        self,
        request: Any,
        *,
        deadline_at: Any,
        cancel_event: asyncio.Event | None,
        on_text_delta: Any = None,
        on_tool_delta: Any = None,
        on_reset: Any = None,
        on_start: Any = None,
    ) -> AiResult:
        self.requests.append(request)
        if cancel_event is not None and cancel_event.is_set():
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=False)
        script = self.router(request)
        start = script.get("start")
        if start is None:
            capabilities = self.health_snapshot.get("capabilities") or {}
            tools = capabilities.get("tools", True) is not False
            effective = "json_text" if request.mode in {"structured", "agent"} and not tools else request.mode
            start = {
                "effective_mode": effective,
                "degraded": "json_text" if effective == "json_text" and request.mode != "json_text" else None,
            }
        if self.emit_start and on_start is not None:
            on_start(dict(start))
        for kind, payload in script.get("events", []):
            if kind == "text" and on_text_delta is not None:
                on_text_delta(payload)
            elif kind == "tool" and on_tool_delta is not None:
                on_tool_delta(payload)
            elif kind == "reset" and on_reset is not None:
                on_reset()
        if script.get("wait_for_cancel"):
            assert cancel_event is not None
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5)
            except TimeoutError:
                pass
            raise AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True)
        if "error" in script:
            raise script["error"]
        return script["result"]


def _default_router(chat_script: dict[str, Any], *, rewrite: dict[str, Any] | None = None) -> Any:
    def route(request: Any) -> dict[str, Any]:
        if request.stage == "query_rewrite":
            if rewrite is not None:
                return rewrite
            return {"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})}
        if request.stage == "chat":
            return chat_script
        if request.stage == "understanding":
            return {"result": _structured("understanding", _understanding_arguments())}
        if request.stage == "chat_text":
            return {"result": fake_text_result("你好！我是 CoScience。")}
        raise AssertionError(f"unexpected stage {request.stage}")

    return route



def _ok_chat_script() -> dict[str, Any]:
    arguments = _chat_arguments()
    return {
        "events": [("tool", json.dumps(arguments, ensure_ascii=False))],
        "result": _structured("chat", arguments),
    }

def _events(db: Database) -> list[dict[str, Any]]:
    with db.session() as session:
        return [
            {"type": event.type, "payload": dict(event.payload_json or {})}
            for event in list_events(session, "prj_stream08", 0, 2000)
        ]


def _delta_texts(db: Database) -> list[str]:
    return [event["payload"].get("text", "") for event in _events(db) if event["type"] == "message.delta"]


def _research_turn(db: Database, seeded: dict[str, str], question: str = "这篇论文的样本量和结论是什么？") -> dict[str, Any]:
    return chat_service.create_turn(
        db,
        conversation_id=seeded["conversation_id"],
        question=question,
        project_id=seeded["project_id"],
        scope={"evidence_ids": [seeded["evidence_id"]]},
    )


def _execute(db: Database, gateway: ModelGateway, turn_id: str) -> dict[str, Any]:
    try:
        return asyncio.run(chat_service._run_turn(db, gateway, db.settings, turn_id))
    finally:
        cancellations.remove(turn_id)


@pytest.fixture()
def runtime(tmp_path: pathlib.Path):
    settings = _settings(tmp_path)
    seeded = seed_chat_project(settings)
    db = Database(settings)
    try:
        yield db, seeded
    finally:
        db.dispose()


def _gateway(db: Database, runtime_client: FakeAiRuntimeClient) -> ModelGateway:
    return ModelGateway(db.settings, db, "token", ai_client=runtime_client)


# ---------------------------------------------------------------------------
# chat: tool path consumes only tool_call_delta
# ---------------------------------------------------------------------------


def test_chat_tool_path_streams_only_tool_arguments(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments()
    script = {
        "events": [
            ("text", "模型前言，不应出现。"),
            *[("tool", fragment) for fragment in split_json(arguments, 7)],
        ],
        "result": _structured("chat", arguments),
    }
    client = ScriptedRuntime(_default_router(script), tools=True)
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    deltas = _delta_texts(db)
    assert deltas, "the user must see provisional answer text before completion"
    assert all("模型前言" not in text for text in deltas)
    assert all('"evidence_ids"' not in text and "statements" not in text for text in deltas)
    assert any("第一段" in text for text in deltas)
    assert result["content"]["cited_evidence_ids"] == [seeded["evidence_id"]]
    chat_request = next(request for request in client.requests if request.stage == "chat")
    assert chat_request.mode == "agent"
    assert chat_request.stream is True
    assert [tool["name"] for tool in chat_request.tools] == ["submit_answer"]


def test_chat_json_text_degradation_streams_only_text_deltas(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments()
    script = {
        "events": [
            *[("text", fragment) for fragment in split_json(arguments, 7)],
            ("tool", '{"answer_status": "answered", "statements": []}'),
        ],
        "result": dataclasses.replace(
            fake_text_result(json.dumps(arguments, ensure_ascii=False)),
            degraded="json_text",
        ),
    }
    client = ScriptedRuntime(_default_router(script), tools=False)
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    deltas = _delta_texts(db)
    assert any("第一段" in text for text in deltas)
    # The ignored tool delta must never reach the provisional answer.
    assert all("answer_status" not in text for text in deltas)
    assert result["content"]["cited_evidence_ids"] == [seeded["evidence_id"]]
    chat_request = next(request for request in client.requests if request.stage == "chat")
    # The contract still asks for the agent; the runtime degrades the transport.
    assert chat_request.mode == "agent"
    assert result["content"]["provider_mode"] == "mock"


def test_start_effective_mode_overrides_a_tool_capable_health_snapshot(runtime) -> None:
    """A hot provider switch can change tool support after the health probe.

    The runtime announces ``json_text`` in ``start``; the gateway must stream
    plain text even though its cached capabilities still say tools are
    available.
    """
    db, seeded = runtime
    arguments = _chat_arguments()

    def router(request: Any) -> dict[str, Any]:
        if request.stage == "query_rewrite":
            return {"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})}
        assert request.stage == "chat"
        return {
            "start": {"effective_mode": "json_text", "degraded": "json_text"},
            "events": [
                ("text", json.dumps(arguments, ensure_ascii=False)),
                ("tool", '{"answer_status":"ignored"}'),
            ],
            "result": dataclasses.replace(
                fake_text_result(json.dumps(arguments, ensure_ascii=False)), degraded="json_text"
            ),
        }

    client = ScriptedRuntime(router, tools=True)
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    deltas = _delta_texts(db)
    assert any("第一段" in text for text in deltas)
    assert all("answer_status" not in text for text in deltas)


def test_start_effective_mode_overrides_a_tool_less_health_snapshot(runtime) -> None:
    """The reverse window: health says no tools, start says agent."""
    db, seeded = runtime
    arguments = _chat_arguments()

    def router(request: Any) -> dict[str, Any]:
        if request.stage == "query_rewrite":
            return {"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})}
        assert request.stage == "chat"
        return {
            "start": {"effective_mode": "agent", "degraded": None},
            "events": [
                ("text", "模型前言，不应出现。"),
                ("tool", json.dumps(arguments, ensure_ascii=False)),
            ],
            "result": _structured("chat", arguments),
        }

    client = ScriptedRuntime(router, tools=False)
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    deltas = _delta_texts(db)
    assert any("第一段" in text for text in deltas)
    assert all("模型前言" not in text for text in deltas)


def test_effective_mode_precheck_is_the_fallback_when_start_is_absent(runtime) -> None:
    db, seeded = runtime

    def tool_router(request: Any) -> dict[str, Any]:
        if request.stage == "query_rewrite":
            return {"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})}
        assert request.stage == "chat"
        arguments = _chat_arguments()
        return {
            "events": [("tool", json.dumps(arguments, ensure_ascii=False))],
            "result": _structured("chat", arguments),
        }

    def text_router(request: Any) -> dict[str, Any]:
        if request.stage == "query_rewrite":
            return {"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})}
        assert request.stage == "chat"
        arguments = _chat_arguments()
        return {
            "events": [("text", json.dumps(arguments, ensure_ascii=False))],
            "result": dataclasses.replace(
                fake_text_result(json.dumps(arguments, ensure_ascii=False)), degraded="json_text"
            ),
        }

    for router, tools in ((tool_router, True), (text_router, False)):
        client = ScriptedRuntime(router, tools=tools, emit_start=False)
        turn = _research_turn(db, seeded)
        result = _execute(db, _gateway(db, client), turn["turn_id"])
        assert result["status"] == "complete", result
        assert any("第一段" in text for text in _delta_texts(db))


def test_reset_clears_the_previous_preview(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments()
    raw = json.dumps(arguments, ensure_ascii=False)
    script = {
        "events": [
            ("tool", '{"statements":[{"text":"旧正文"}]}'),
            ("reset", None),
            ("tool", raw),
        ],
        "result": _structured("chat", arguments),
    }
    client = ScriptedRuntime(_default_router(script))
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    deltas = _delta_texts(db)
    assert any(text.startswith("旧") for text in deltas)
    # The reset persists one explicit blank snapshot before the new answer.
    assert "" in deltas
    assert deltas[-1].startswith("第一段")
    assert "旧正文" not in deltas[-1]
    assert result["content"]["text"].count("第一段") == 1


def test_done_result_replaces_the_provisional_text(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments()
    script = {
        "events": [("tool", json.dumps(arguments, ensure_ascii=False))],
        "result": _structured("chat", arguments),
    }
    client = ScriptedRuntime(_default_router(script))
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    with db.session() as session:
        message = session.get(Message, turn["message_id"])
    assert message is not None
    content = message.content_json
    assert content["answer_status"] == "answered"
    assert content.get("provisional") is not True
    assert any(block.get("type") == "citation" for block in content["blocks"])
    assert content["text"] == result["content"]["text"]
    assert _delta_texts(db)[-1].startswith("第一段")


def test_cancelled_chat_keeps_the_generated_prefix(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments()
    script = {
        "events": [("tool", json.dumps(arguments, ensure_ascii=False))],
        "wait_for_cancel": True,
    }
    client = ScriptedRuntime(_default_router(script))
    turn = _research_turn(db, seeded)

    async def run_with_cancel() -> dict[str, Any]:
        async def cancel_later() -> None:
            await asyncio.sleep(0.05)
            chat_service.cancel_turn(db, turn["turn_id"])

        canceller = asyncio.create_task(cancel_later())
        try:
            return await chat_service._run_turn(db, _gateway(db, client), db.settings, turn["turn_id"])
        finally:
            await canceller
            cancellations.remove(turn["turn_id"])

    result = asyncio.run(run_with_cancel())

    assert result["status"] == "cancelled", result
    with db.session() as session:
        message = session.get(Message, turn["message_id"])
        turn_row = session.get(Turn, turn["turn_id"])
    assert message is not None and turn_row is not None
    assert message.status == "cancelled"
    assert "第一段" in message.content_json["text"]
    assert message.content_json["cited_evidence_ids"] == []
    assert not any(event["type"] == "message.completed" for event in _events(db))


def test_failed_chat_keeps_prefix_and_maps_runtime_errors(runtime) -> None:
    db, seeded = runtime
    script = {
        "events": [("tool", '{"statements":[{"text":"已经生成的前缀"}]}')],
        "error": AiRuntimeError("LENGTH", detail={}, request_attempted=True),
    }
    client = ScriptedRuntime(_default_router(script))
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "failed", result
    assert result["error"]["code"] == "MODEL_OUTPUT_TRUNCATED"
    with db.session() as session:
        message = session.get(Message, turn["message_id"])
    assert message is not None
    assert "已经生成的前缀" in message.content_json["text"]
    assert any(block.get("type") == "error" for block in message.content_json["blocks"])


# ---------------------------------------------------------------------------
# number / citation validation still runs after the contract
# ---------------------------------------------------------------------------


def test_chat_numbers_are_marked_pending_after_contract_validation(runtime) -> None:
    db, seeded = runtime
    arguments = _chat_arguments(text="样本量为 42 名参与者。")
    script = {
        "events": [("tool", json.dumps(arguments, ensure_ascii=False))],
        "result": _structured("chat", arguments),
    }
    client = ScriptedRuntime(_default_router(script))
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    citations = [block for block in result["content"]["blocks"] if block["type"] == "citation"]
    assert citations and any(block["citation_state"] == "unverified" for block in citations)
    assert any(block["verification"]["checks"] for block in citations)
    assert all("待核验" not in block["text"] for block in citations)


# ---------------------------------------------------------------------------
# understanding: non-streaming agent
# ---------------------------------------------------------------------------


def test_understanding_runs_the_agent_without_streaming(runtime) -> None:
    db, seeded = runtime
    turn = chat_service.create_turn(
        db,
        conversation_id=seeded["conversation_id"],
        question="我认为这篇论文只研究了即时反馈。",
        kind="understanding",
        project_id=seeded["project_id"],
        scope={"evidence_ids": [seeded["evidence_id"]]},
    )
    client = ScriptedRuntime(_default_router({}))

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["kind"] == "understanding"
    assert result["content"]["omissions"]
    understanding_request = next(request for request in client.requests if request.stage == "understanding")
    assert understanding_request.mode == "agent"
    assert understanding_request.stream is False
    assert [tool["name"] for tool in understanding_request.tools] == ["submit_understanding"]
    assert not [event for event in _events(db) if event["type"] == "message.delta"]


# ---------------------------------------------------------------------------
# smalltalk: text contract only
# ---------------------------------------------------------------------------


def test_smalltalk_uses_the_text_contract_only(runtime) -> None:
    db, seeded = runtime
    seen: list[tuple[str, str]] = []

    def router(request: Any) -> dict[str, Any]:
        seen.append((request.stage, request.mode))
        assert request.stage == "chat_text"
        return {
            "events": [("text", "你好！"), ("text", "我是 CoScience。")],
            "result": fake_text_result("你好！我是 CoScience。"),
        }

    client = ScriptedRuntime(router)
    turn = chat_service.create_turn(
        db,
        conversation_id=seeded["conversation_id"],
        question="你好",
        project_id=seeded["project_id"],
    )

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["reply_mode"] == "smalltalk"
    assert result["content"]["text"] == "你好！我是 CoScience。"
    # The text channel is bound by ``start.effective_mode="text"`` as well.
    deltas = _delta_texts(db)
    assert deltas and deltas[0].startswith("你好")
    assert seen == [("chat_text", "text")]
    request = client.requests[0]
    assert request.tools == []
    assert request.json_schema is None
    assert "用户刚刚说：你好" in request.messages[0]["content"]


# ---------------------------------------------------------------------------
# query rewrite: structured submit_keywords with local fallback
# ---------------------------------------------------------------------------


def test_query_rewrite_calls_submit_keywords_with_two_to_six_keywords(runtime) -> None:
    db, seeded = runtime
    client = ScriptedRuntime(
        _default_router(
            _ok_chat_script(),
            rewrite={"result": _structured("query_rewrite", {"keywords": ["反馈", "学习"]})},
        )
    )
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    request = client.requests[0]
    assert request.stage == "query_rewrite"
    assert request.mode == "structured"
    assert request.stream is False
    assert [tool["name"] for tool in request.tools] == ["submit_keywords"]
    keyword_schema = request.tools[0]["parameters"]["properties"]["keywords"]
    assert (keyword_schema["minItems"], keyword_schema["maxItems"]) == (2, 6)
    assert result["content"]["query_expansion"]["source"] in {"model+local", "local_fallback"}


def test_query_rewrite_rejects_out_of_range_keywords_and_falls_back(runtime) -> None:
    db, seeded = runtime
    client = ScriptedRuntime(
        _default_router(
            _ok_chat_script(),
            rewrite={"result": fake_structured_result({"keywords": ["a", "b", "c", "d", "e", "f", "g"]}, tool_name="submit_keywords")},
        )
    )
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    assert result["content"]["query_expansion"]["source"] == "local_fallback"
    assert result["content"]["query_expansion"]["keywords"]


def test_query_rewrite_failure_keeps_local_keywords(runtime) -> None:
    db, seeded = runtime
    client = ScriptedRuntime(
        _default_router(
            _ok_chat_script(),
            rewrite={"error": AiRuntimeError("RATE_LIMITED", detail={}, request_attempted=True)},
        )
    )
    turn = _research_turn(db, seeded)

    result = _execute(db, _gateway(db, client), turn["turn_id"])

    assert result["status"] == "complete", result
    expansion = result["content"]["query_expansion"]
    assert expansion["source"] == "local_fallback"
    assert expansion["keywords"]
    assert any(request.stage == "chat" for request in client.requests)


def test_cancelled_rewrite_cancels_the_turn_without_a_chat_call(tmp_path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.migrate()
    client = ScriptedRuntime(
        lambda request: {"error": AiRuntimeError("ABORTED", detail={"cancel_reason": "user"}, request_attempted=True)}
    )
    gateway = ModelGateway(settings, db, "token", ai_client=client)
    try:
        with pytest.raises(CoScienceError) as caught:
            asyncio.run(
                rewrite_service.rewrite_question(
                    gateway,
                    question="反馈如何影响学习？",
                    project_id="prj",
                    research_direction="",
                    documents=[],
                )
            )
    finally:
        db.dispose()
    assert caught.value.code == "CANCELLED"
    assert [request.stage for request in client.requests] == ["query_rewrite"]
