"""MODEL01: HTTP and SSE proof for natural-text chat.

The greeting runs through a real uvicorn sidecar and its Mock AI runtime, so the
persisted message and the replayed SSE event are observed over HTTP. Provider
protocol and recovery behaviour live in the runtime contract tests.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx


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
