"""MODEL01: HTTP and SSE proof for natural-text chat and bounded recovery.

A real supplier is not available in CI.  These tests therefore use two real
HTTP boundaries instead of mocks:

* the sidecar's own Mock stub (a real loopback HTTP server) for the end-to-end
  greeting -> persisted message -> SSE flow;
* a tiny local supplier server for the protocol-level recovery test, so the
  actual adapter request bodies and response envelopes are exercised.
"""

from __future__ import annotations

import json
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.models import ModelCall


def _messages(client: httpx.Client, conversation_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/conversations/{conversation_id}/messages?limit=100")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _wait_message(client: httpx.Client, conversation_id: str, run_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    message: dict[str, Any] | None = None
    while time.time() < deadline:
        for item in _messages(client, conversation_id):
            if item["run_id"] == run_id and item["role"] == "assistant":
                message = item
                break
        if message is not None and message["status"] != "streaming":
            return message
        time.sleep(0.15)
    raise AssertionError(f"turn {run_id} did not finish: {message}")


def _ask_greeting(client: httpx.Client, project_id: str | None, question: str) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if project_id:
        payload["project_id"] = project_id
    conversation = client.post(
        "/api/v1/conversations",
        json={"global": True, **({"project_id": project_id} if project_id else {})},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    turn = client.post(f"/api/v1/conversations/{conversation_id}/turns", json=payload)
    assert turn.status_code == 202, turn.text
    body = turn.json()
    return {"conversation_id": conversation_id, **body}


# ---------------------------------------------------------------------------
# sidecar end-to-end: greeting with no documents is a real natural-text answer
# ---------------------------------------------------------------------------


def test_sidecar_greeting_without_documents_returns_natural_text_and_sse(client: httpx.Client, project: dict[str, Any]) -> None:
    asked = _ask_greeting(client, project["id"], "你好")
    message = _wait_message(client, asked["conversation_id"], asked["run_id"])

    assert message["status"] == "complete", message
    content = message["content"]
    assert content["reply_mode"] == "smalltalk"
    assert content["text"].startswith("你好")
    assert "当前还没有可检索的文献" not in content["text"]
    assert content["cited_evidence_ids"] == []
    assert content["used_document_ids"] == []
    assert content["blocks"] == [{"type": "text", "text": content["text"]}]

    # The same completion is replayed over SSE, with no citation chips.
    seen = False
    with client.stream(
        "GET",
        f"/api/v1/events?project_id={project['id']}&cursor=0",
        timeout=httpx.Timeout(10.0),
    ) as stream:
        assert stream.status_code == 200, stream.text
        for line in stream.iter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event.get("type") != "message.completed":
                continue
            payload = event.get("payload") or {}
            if payload.get("message_id") != message["id"]:
                continue
            event_content = payload.get("content") or {}
            assert event_content.get("reply_mode") == "smalltalk"
            assert event_content.get("cited_evidence_ids") == []
            seen = True
            break
    assert seen, "the greeting completion must be replayed over SSE"


# ---------------------------------------------------------------------------
# protocol-level real HTTP supplier: reasoning-only truncation -> one recovery
# ---------------------------------------------------------------------------


class _SupplierHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(
            {
                "path": self.path,
                "json": json.loads(body),
            }
        )
        queue = self.server.responses
        status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture()
def supplier():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SupplierHandler)
    server.requests = []
    server.responses = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _live_settings(tmp_path: pathlib.Path, supplier) -> Settings:
    return Settings(
        mode="live",
        llm_protocol="openai-chat",
        llm_base_url=supplier.url + "/v1",
        llm_api_key="secret-key",
        llm_model="test-model",
        llm_reasoning_effort="max",
        llm_max_output_tokens=4000,
        llm_timeout_seconds=5,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )


def _reasoning_only_length(*, tokens_in: int = 100, tokens_out: int = 4000) -> dict[str, Any]:
    return {
        "id": "chatcmpl-reasoning-only",
        "model": "test-model",
        "choices": [
            {
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "still thinking",
                },
            }
        ],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


def _text_envelope(text: str, *, tokens_in: int = 50, tokens_out: int = 20) -> dict[str, Any]:
    return {
        "id": "chatcmpl-text",
        "model": "test-model",
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out},
    }


@pytest.mark.asyncio
async def test_real_http_reasoning_only_truncation_recovers_on_a_second_request(tmp_path, supplier) -> None:
    supplier.responses = [
        (200, _reasoning_only_length()),
        (200, _text_envelope("你好！我是 CoScience。")),
    ]
    settings = _live_settings(tmp_path, supplier)
    db = Database(settings)
    db.migrate()
    try:
        gateway = ModelGateway(settings, db, "token")
        data = await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj-m01")

        assert data["text"] == "你好！我是 CoScience。"
        assert data["attempts"] == 2
        assert data["_meta"]["tokens_in"] == 150
        assert data["_meta"]["tokens_out"] == 4020
        assert len(supplier.requests) == 2

        first, second = supplier.requests
        assert first["path"] == "/v1/chat/completions"
        assert "response_format" not in first["json"]
        assert first["json"]["reasoning_effort"] == "max"
        assert first["json"]["max_tokens"] == 4000
        assert "response_format" not in second["json"]
        assert second["json"]["reasoning_effort"] == "high"
        assert second["json"]["max_tokens"] == 8000

        with db.session() as session:
            rows = list(session.execute(select(ModelCall).where(ModelCall.project_id == "prj-m01")).scalars())
        assert len(rows) == 1
        assert rows[0].state == "succeeded"
        assert (rows[0].tokens_in, rows[0].tokens_out) == (150, 4020)
        assert rows[0].stage == "chat_text"
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_real_http_second_truncation_is_terminal_and_ledgered(tmp_path, supplier) -> None:
    supplier.responses = [(200, _reasoning_only_length())]
    settings = _live_settings(tmp_path, supplier)
    db = Database(settings)
    db.migrate()
    try:
        gateway = ModelGateway(settings, db, "token")
        with pytest.raises(CoScienceError) as caught:
            await gateway.complete_text(stage="chat_text", payload={"question": "你好"}, project_id="prj-m01-fail")

        assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
        assert caught.value.detail["attempts"] == 2
        assert caught.value.retryable is True
        assert len(supplier.requests) == 2
        with db.session() as session:
            rows = list(session.execute(select(ModelCall).where(ModelCall.project_id == "prj-m01-fail")).scalars())
        assert len(rows) == 1
        assert rows[0].state == "failed"
        assert rows[0].error_code == "MODEL_OUTPUT_TRUNCATED"
        assert (rows[0].tokens_in, rows[0].tokens_out) == (200, 8000)
    finally:
        db.dispose()
