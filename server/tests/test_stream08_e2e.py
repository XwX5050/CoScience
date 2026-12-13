"""STREAM08: end-to-end proof over real loopback HTTP and SSE.

A real uvicorn sidecar talks to a real scripted AI runtime.  The runtime holds
its final SSE frame until the test has read a partial answer from the
sidecar's own messages API and seen ``message.delta`` events arrive, so the
ordering is observed rather than inferred.  The runtime speaks protocol v1
(``/health``, ``/v1/generate``, ``/v1/requests/{id}``, cancel); no provider
protocol is involved.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import Database
from app.models import Message, MessageEvidenceLink
from tests.test_stream08_helpers import Sidecar, live_settings, seed_chat_project, split_json

PROTOCOL_VERSION = 1


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _answer_arguments() -> dict[str, Any]:
    return {
        "answer_status": "answered",
        "statements": [
            {
                "text": "第一段：样本量为 96 名参与者。",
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
            {
                "text": "第三段：结论支持反馈机制。",
                "evidence_ids": ["E1"],
                "statement_type": "direct",
                "verification_note": "",
            },
        ],
        "uncertainties": [],
    }


@dataclass
class RuntimeScript:
    """One scripted runtime answer for one request stage."""

    effective_mode: str = "agent"
    tool_chunks: list[str] = field(default_factory=list)
    text_chunks: list[str] = field(default_factory=list)
    arguments: dict[str, Any] | None = None
    text: str | None = None
    delay: float = 0.0
    hold_last: float = 0.0


class _RuntimeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------
    def _json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def log_message(self, *_args: Any) -> None:
        pass

    # -- routes ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(
                200,
                {
                    "status": "ready",
                    "version": "test",
                    "protocol_version": PROTOCOL_VERSION,
                    "revision": "cfg_test",
                    "provider_profile_id": "provider-fake",
                    "model": "fake-model",
                    "key_configured": True,
                    "capabilities": {
                        "tools": True,
                        "strict_json_schema": False,
                        "reasoning": True,
                        "streaming": True,
                        "agent": True,
                    },
                    "limits": {"context_window": 128000, "max_output_tokens": 8000},
                },
            )
            return
        prefix = "/v1/requests/"
        if self.path.startswith(prefix):
            request_id = self.path[len(prefix) :]
            state = self.server.states.get(request_id, {"state": "unknown"})
            self._json(200, {"protocol_version": PROTOCOL_VERSION, "request_id": request_id, **state})
            return
        self._json(404, {"error": {"code": "REQUEST_NOT_FOUND"}})

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/v1/generate":
            self._generate(self._body())
            return
        cancel_prefix = "/v1/requests/"
        if self.path.startswith(cancel_prefix) and self.path.endswith("/cancel"):
            request_id = self.path[len(cancel_prefix) : -len("/cancel")]
            event = self.server.cancels.get(request_id)
            state = self.server.states.get(request_id, {})
            if event is not None and state.get("state") == "running":
                event.set()
                self._json(
                    200,
                    {
                        "ok": True,
                        "request_id": request_id,
                        "state": "cancelling",
                        "accepted": True,
                    },
                )
                return
            self._json(
                200,
                {
                    "ok": True,
                    "request_id": request_id,
                    "state": state.get("state", "unknown"),
                    "accepted": False,
                },
            )
            return
        self._json(404, {"error": {"code": "REQUEST_NOT_FOUND"}})

    # -- generation ------------------------------------------------------
    def _generate(self, body: dict[str, Any]) -> None:
        request_id = str(body.get("request_id") or "")
        stage = str(body.get("stage") or "")
        self.server.requests.append(body)
        script = self.server.responder(stage, body)
        if not body.get("stream") or script is None:
            result = script or RuntimeScript(effective_mode="structured")
            self._json(200, self._envelope(request_id, body, result))
            return
        self._stream(request_id, body, script)

    def _envelope(self, request_id: str, body: dict[str, Any], script: RuntimeScript) -> dict[str, Any]:
        tool_name = ((body.get("tools") or [{}])[0] or {}).get("name") or "submit_keywords"
        result = {
            "kind": "structured",
            "arguments": script.arguments or {"keywords": ["样本", "反馈"]},
            "text": None,
            "degraded": None,
            "json_valid": None,
            "stop_reason": "toolUse",
            "tool_name": tool_name,
            "tool_calls": 1,
            "agent_steps": 0,
        }
        return {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "ok": True,
            "result": result,
            "usage": {"input": 10, "output": 4, "total_tokens": 14},
            "model": "fake-model",
            "provider": "provider-fake",
            "provider_request_id": f"req_{request_id}",
            "provider_status": 200,
            "request_attempted": True,
            "attempts": 1,
            "agent_steps": 0,
            "latency_ms": 5,
            "config_revision": "cfg_test",
            "finish_reason": "toolUse",
        }

    def _done(self, request_id: str, body: dict[str, Any], script: RuntimeScript) -> dict[str, Any]:
        tool_name = ((body.get("tools") or [{}])[0] or {}).get("name")
        if script.effective_mode == "text":
            result = {
                "kind": "text",
                "arguments": None,
                "text": script.text or "",
                "degraded": None,
                "json_valid": None,
                "stop_reason": "stop",
                "tool_name": None,
                "tool_calls": 0,
                "agent_steps": 0,
            }
            finish = "stop"
        else:
            result = {
                "kind": "structured",
                "arguments": script.arguments,
                "text": None,
                "degraded": None,
                "json_valid": None,
                "stop_reason": "toolUse",
                "tool_name": tool_name,
                "tool_calls": 1,
                "agent_steps": 1,
            }
            finish = "toolUse"
        return {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "ok": True,
            "result": result,
            "usage": {"input": 100, "output": 40, "total_tokens": 140},
            "model": "fake-model",
            "provider": "provider-fake",
            "provider_request_id": f"req_{request_id}",
            "provider_status": 200,
            "request_attempted": True,
            "attempts": 1,
            "agent_steps": 1,
            "latency_ms": 20,
            "config_revision": "cfg_test",
            "finish_reason": finish,
        }

    def _write_frame(self, event: str, data: dict[str, Any]) -> None:
        frame = _sse(event, data)
        cut = max(1, len(frame) // 3)
        for piece in (frame[:cut], frame[cut:-1], frame[-1:]):
            if piece:
                self.wfile.write(piece)
                self.wfile.flush()

    def _stream(self, request_id: str, body: dict[str, Any], script: RuntimeScript) -> None:
        cancel = threading.Event()
        self.server.cancels[request_id] = cancel
        self.server.states[request_id] = {"state": "running"}
        stage = str(body.get("stage") or "")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self._write_frame(
                "start",
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request_id,
                    "stage": stage,
                    "mode": body.get("mode"),
                    "effective_mode": script.effective_mode,
                    "degraded": "json_text" if script.effective_mode == "json_text" else None,
                    "model": "fake-model",
                    "provider": "provider-fake",
                    "config_revision": "cfg_test",
                    "ts": int(time.time() * 1000),
                },
            )
            chunks = script.text_chunks if script.effective_mode == "text" else script.tool_chunks
            event = "text_delta" if script.effective_mode == "text" else "tool_call_delta"
            for index, chunk in enumerate(chunks):
                if index and script.delay:
                    deadline = time.monotonic() + script.delay
                    while time.monotonic() < deadline:
                        if cancel.wait(0.02):
                            break
                if cancel.is_set():
                    break
                if index == len(chunks) - 1 and script.hold_last:
                    self.server.waiting_for_last.set()
                    deadline = time.monotonic() + script.hold_last
                    while time.monotonic() < deadline:
                        if cancel.wait(0.02):
                            break
                if cancel.is_set():
                    break
                data: dict[str, Any] = {"request_id": request_id, "delta": chunk, "content_index": 0}
                if event == "tool_call_delta":
                    data["tool_name"] = ((body.get("tools") or [{}])[0] or {}).get("name")
                self._write_frame(event, data)
            if cancel.is_set():
                error = {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request_id,
                    "ok": False,
                    "error": {
                        "code": "ABORTED",
                        "message": "已取消",
                        "retryable": False,
                        "detail": {"cancel_reason": "user"},
                        "request_attempted": True,
                        "provider_status": None,
                        "attempts": 1,
                        "latency_ms": 5,
                    },
                }
                self.server.states[request_id] = {
                    "state": "cancelled",
                    "error": error["error"],
                    "usage": {"input": 20, "output": 5, "total_tokens": 25},
                }
                self._write_frame("error", error)
                return
            done = self._done(request_id, body, script)
            self.server.states[request_id] = {
                "state": "completed",
                "result": done["result"],
                "usage": done["usage"],
                "model": done["model"],
                "provider": done["provider"],
                "request_attempted": True,
                "attempts": 1,
                "agent_steps": 1,
                "provider_status": 200,
                "provider_request_id": done["provider_request_id"],
                "finish_reason": done["finish_reason"],
            }
            self._write_frame("done", done)
            self.server.finished_at = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            self.server.client_disconnected = True
        finally:
            self.close_connection = True


class FakeAiRuntime:
    """A real loopback AI runtime with a per-test script."""

    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RuntimeHandler)
        self.server.daemon_threads = True
        self.server.requests = []
        self.server.responder = self._default_responder
        self.server.finished_at = None
        self.server.client_disconnected = False
        self.server.waiting_for_last = threading.Event()
        self.server.states = {}
        self.server.cancels = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @staticmethod
    def _default_responder(_stage: str, _body: dict[str, Any]) -> RuntimeScript:
        return RuntimeScript(effective_mode="structured")

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.server.requests

    @property
    def finished_at(self) -> float | None:
        return self.server.finished_at

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _EventCollector:
    def __init__(self, base: str, token: str, project_id: str) -> None:
        self.events: list[tuple[float, dict[str, Any]]] = []
        self.connected = threading.Event()
        self.completed = threading.Event()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(base, token, project_id), daemon=True)
        self.thread.start()

    def _run(self, base: str, token: str, project_id: str) -> None:
        try:
            with httpx.Client(base_url=base, headers={"X-CoScience-Token": token}, timeout=httpx.Timeout(30.0), trust_env=False) as client:
                with client.stream(
                    "GET",
                    f"/api/v1/events?project_id={project_id}&cursor=0",
                ) as response:
                    self.connected.set()
                    for line in response.iter_lines():
                        if self.stopped.is_set():
                            return
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        self.events.append((time.monotonic(), event))
                        if event.get("type") == "message.completed":
                            self.completed.set()
                            return
        except (httpx.HTTPError, RuntimeError):
            return

    def stop(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)


def _scripted(
    *,
    tool_chunks: list[str] | None = None,
    text_chunks: list[str] | None = None,
    delay: float = 0.0,
    hold_last: float = 0.0,
):
    """Return a responder that scripts rewrite and answer stages."""

    def respond(stage: str, body: dict[str, Any]) -> RuntimeScript:
        if stage == "query_rewrite":
            return RuntimeScript(effective_mode="structured", arguments={"keywords": ["样本", "反馈"]})
        if stage == "chat":
            arguments = _answer_arguments()
            chunks = tool_chunks if tool_chunks is not None else split_json(arguments, 9)
            return RuntimeScript(
                effective_mode="agent",
                tool_chunks=chunks,
                arguments=arguments,
                delay=delay,
                hold_last=hold_last,
            )
        if stage == "chat_text":
            return RuntimeScript(
                effective_mode="text",
                text_chunks=text_chunks or [],
                text="".join(text_chunks or []),
                delay=delay,
                hold_last=hold_last,
            )
        raise AssertionError(f"unexpected stage {stage}")

    return respond


@pytest.fixture()
def stack(tmp_path):
    runtime = FakeAiRuntime()
    settings = live_settings(
        tmp_path,
        runtime.url + "/v1",
        timeout=30.0,
        ai_runtime_base_url=runtime.url,
        ai_runtime_token="runtime-token",
        ai_runtime_config_revision="cfg_test",
    )
    seeded = seed_chat_project(settings)
    sidecar = Sidecar(settings)
    try:
        yield runtime, sidecar, settings, seeded
    finally:
        sidecar.close()
        runtime.close()


def _ask(
    sidecar: Sidecar,
    seeded: dict[str, str],
    question: str,
    *,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {"question": question, "project_id": seeded["project_id"]}
    if scope is not None:
        payload["scope"] = scope
    with sidecar.client() as client:
        response = client.post(
            f"/api/v1/conversations/{seeded['conversation_id']}/turns",
            json=payload,
        )
        assert response.status_code == 202, response.text
        return response.json()


def _assistant(client: httpx.Client, conversation_id: str, run_id: str) -> dict[str, Any] | None:
    response = client.get(f"/api/v1/conversations/{conversation_id}/messages?limit=100")
    assert response.status_code == 200, response.text
    for item in response.json()["items"]:
        if item["run_id"] == run_id and item["role"] == "assistant":
            return item
    return None


def _wait_streaming_text(client: httpx.Client, conversation_id: str, run_id: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] | None = None
    while time.time() < deadline:
        last = _assistant(client, conversation_id, run_id)
        if last is not None and last["status"] == "streaming" and (last["content"].get("text") or "").strip():
            return last
        time.sleep(0.08)
    raise AssertionError(f"no streaming text appeared: {last}")


def _wait_complete(client: httpx.Client, conversation_id: str, run_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] | None = None
    while time.time() < deadline:
        last = _assistant(client, conversation_id, run_id)
        if last is not None and last["status"] != "streaming":
            return last
        time.sleep(0.1)
    raise AssertionError(f"turn did not finish: {last}")


def _db_message_and_links(settings, message_id: str) -> tuple[Message, list[MessageEvidenceLink]]:
    database = Database(settings)
    try:
        with database.session() as session:
            message = session.get(Message, message_id)
            links = list(
                session.execute(
                    select(MessageEvidenceLink).where(MessageEvidenceLink.message_id == message_id)
                ).scalars()
            )
            assert message is not None
            return message, links
    finally:
        database.dispose()


def test_research_answer_is_readable_before_the_last_provider_segment(stack) -> None:
    runtime, sidecar, settings, seeded = stack
    runtime.server.responder = _scripted(delay=0.03, hold_last=1.2)
    collector = _EventCollector(sidecar.base, sidecar.token, seeded["project_id"])
    try:
        asked = _ask(sidecar, seeded, "这篇论文的样本量和结论是什么？", scope={"evidence_ids": [seeded["evidence_id"]]})
        assert runtime.server.waiting_for_last.wait(20), "runtime never reached the last segment"

        with sidecar.client() as client:
            partial = _wait_streaming_text(client, seeded["conversation_id"], asked["run_id"])
        assert partial["status"] == "streaming"
        partial_text = partial["content"]["text"]
        assert "第一段" in partial_text
        assert "statements" not in partial_text and '"evidence_ids"' not in partial_text
        assert partial["content"].get("cited_evidence_ids") == []
        assert partial["content"].get("provisional") is True
        assert all(block.get("type") != "citation" for block in partial["content"].get("blocks", []))

        with sidecar.client() as client:
            completed = _wait_complete(client, seeded["conversation_id"], asked["run_id"])
        assert completed["status"] == "complete"
        final_content = completed["content"]
        assert final_content["cited_evidence_ids"] == [seeded["evidence_id"]]
        citation_blocks = [block for block in final_content["blocks"] if block.get("type") == "citation"]
        assert citation_blocks and citation_blocks[0]["evidence_ids"] == [seeded["evidence_id"]]
        assert citation_blocks[0]["citation_state"] == "verified"
        assert citation_blocks[0]["verification"] == {
            "model_note": None,
            "checks": [],
            "needs_review": False,
        }
        assert final_content["verification_notes"] == []
        assert final_content["verification_summary"] == {
            "needs_review_count": 0,
            "model_notes": [],
            "deterministic_checks": [],
        }
        assert completed["used_document_ids"] == [seeded["document_id"]]

        message, links = _db_message_and_links(settings, completed["id"])
        assert message.status == "complete"
        assert len(links) == 1 and links[0].evidence_id == seeded["evidence_id"]

        assert collector.completed.wait(10)
        deltas = [(received, event) for received, event in collector.events if event.get("type") == "message.delta"]
        completions = [(received, event) for received, event in collector.events if event.get("type") == "message.completed"]
        assert deltas and completions
        assert runtime.finished_at is not None
        assert deltas[0][0] < runtime.finished_at
        assert max(received for received, _event in deltas) < min(received for received, _event in completions)
        for _received, event in deltas:
            text = event["payload"].get("text", "")
            assert "statements" not in text and '"evidence_ids"' not in text
            assert text and (final_content["text"].startswith(text) or text in final_content["text"])
        chat_requests = [request for request in runtime.requests if request.get("stage") == "chat"]
        assert chat_requests
        assert all(request["stream"] is True for request in chat_requests)
        assert all(request["mode"] == "agent" for request in chat_requests)
    finally:
        collector.stop()


def test_cancel_mid_stream_keeps_the_prefix_and_creates_no_evidence_links(stack) -> None:
    runtime, sidecar, settings, seeded = stack
    arguments = _answer_arguments()
    runtime.server.responder = _scripted(tool_chunks=split_json(arguments, 12), delay=0.2)
    collector = _EventCollector(sidecar.base, sidecar.token, seeded["project_id"])
    try:
        asked = _ask(sidecar, seeded, "这篇论文的样本量和结论是什么？", scope={"evidence_ids": [seeded["evidence_id"]]})
        with sidecar.client() as client:
            partial = _wait_streaming_text(client, seeded["conversation_id"], asked["run_id"])
            prefix = partial["content"]["text"]
            cancel = client.post(f"/api/v1/turns/{asked['turn_id']}/cancel")
            assert cancel.status_code == 200, cancel.text
            assert cancel.json()["status"] == "cancelled"

            completed = _wait_complete(client, seeded["conversation_id"], asked["run_id"])
        assert completed["status"] == "cancelled"
        content = completed["content"]
        assert prefix == content["text"] or content["text"].startswith(prefix)
        assert content.get("citation_state") == "unverified"
        assert content.get("cited_evidence_ids") == []
        assert any(
            block.get("type") == "run_status" and "引用" in (block.get("label") or "")
            for block in content.get("blocks", [])
        )
        message, links = _db_message_and_links(settings, completed["id"])
        assert message.status == "cancelled"
        assert links == []

        # Give any late writer a chance; cancellation must not produce a
        # completion event or append more text afterwards.
        time.sleep(0.8)
        with sidecar.client() as client:
            after = _assistant(client, seeded["conversation_id"], asked["run_id"])
        assert after is not None and after["status"] == "cancelled"
        assert after["content"]["text"] == content["text"]
        assert not any(event.get("type") == "message.completed" for _received, event in collector.events)
    finally:
        collector.stop()


def test_smalltalk_answer_streams_as_natural_text(stack) -> None:
    runtime, sidecar, settings, seeded = stack
    runtime.server.responder = _scripted(
        text_chunks=["你好！", "我是 CoScience，", "可以帮你阅读本地文献。"],
        delay=0.08,
        hold_last=1.0,
    )
    collector = _EventCollector(sidecar.base, sidecar.token, seeded["project_id"])
    try:
        asked = _ask(sidecar, seeded, "你好")
        assert runtime.server.waiting_for_last.wait(15)
        with sidecar.client() as client:
            partial = _wait_streaming_text(client, seeded["conversation_id"], asked["run_id"])
            assert "你好！" in partial["content"]["text"]
            completed = _wait_complete(client, seeded["conversation_id"], asked["run_id"])
        assert completed["status"] == "complete"
        content = completed["content"]
        assert content["text"] == "你好！我是 CoScience，可以帮你阅读本地文献。"
        assert content["reply_mode"] == "smalltalk"
        assert content["cited_evidence_ids"] == []
        assert all(block.get("type") != "citation" for block in content["blocks"])
        assert collector.completed.wait(10)
        deltas = [event for _received, event in collector.events if event.get("type") == "message.delta"]
        assert deltas
        assert deltas[0]["payload"]["text"].startswith("你好")
        assert all("{" not in event["payload"]["text"] for event in deltas)
        text_requests = [request for request in runtime.requests if request.get("stage") == "chat_text"]
        assert text_requests and text_requests[0]["mode"] == "text"
        assert text_requests[0]["tools"] == []
    finally:
        collector.stop()
