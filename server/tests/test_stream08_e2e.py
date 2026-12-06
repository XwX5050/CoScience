"""STREAM08: end-to-end proof over real loopback HTTP and SSE.

A real uvicorn sidecar talks to a real scripted HTTP supplier.  The supplier
holds its final SSE frame until the test has read a partial answer from the
sidecar's own messages API and seen ``message.delta`` events arrive, so the
ordering is observed rather than inferred.
"""

from __future__ import annotations

import json
import pathlib
import threading
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import Database
from app.models import Message, MessageEvidenceLink
from tests.test_stream08_helpers import (
    FakeStreamProvider,
    ProviderReply,
    Sidecar,
    answer_payload,
    live_settings,
    seed_chat_project,
    split_json,
    stream_json_answer,
)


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


def _provider_responder(research_chunks: list[str], *, delay: float, hold_last: float, text_chunks: list[str]):
    def respond(record: dict[str, Any]) -> ProviderReply:
        body = record["json"]
        task = None
        for message in body.get("messages") or []:
            content = message.get("content")
            if not isinstance(content, str):
                continue
            try:
                parsed = json.loads(content)
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("task"), str):
                task = parsed["task"]
                break
        if task == "query_rewrite":
            return ProviderReply(
                json_body={
                    "id": "chatcmpl-rewrite",
                    "model": "fake-model",
                    "choices": [{"message": {"content": '{"keywords": []}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                }
            )
        if task == "chat":
            return ProviderReply(
                frames=stream_json_answer(chunks=research_chunks),
                delay_between_frames=delay,
                delay_before_last=hold_last,
            )
        return ProviderReply(
            frames=stream_json_answer(chunks=text_chunks),
            delay_between_frames=delay,
            delay_before_last=hold_last,
        )

    return respond


@pytest.fixture()
def stack(tmp_path: pathlib.Path):
    provider = FakeStreamProvider(lambda record: ProviderReply())
    settings = live_settings(tmp_path, provider.url + "/v1", timeout=30.0)
    seeded = seed_chat_project(settings)
    sidecar = Sidecar(settings)
    try:
        yield provider, sidecar, settings, seeded
    finally:
        sidecar.close()
        provider.close()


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
    provider, sidecar, settings, seeded = stack
    chunks = split_json(answer_payload(), 9)
    provider.server.responder = _provider_responder(chunks, delay=0.03, hold_last=1.2, text_chunks=[])
    collector = _EventCollector(sidecar.base, sidecar.token, seeded["project_id"])
    try:
        asked = _ask(sidecar, seeded, "这篇论文的样本量和结论是什么？", scope={"evidence_ids": [seeded["evidence_id"]]})
        # The supplier has sent every segment except the last and is holding it.
        assert provider.server.waiting_for_last.wait(20), "provider never reached the last segment"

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
        assert completed["used_document_ids"] == [seeded["document_id"]]

        message, links = _db_message_and_links(settings, completed["id"])
        assert message.status == "complete"
        assert len(links) == 1 and links[0].evidence_id == seeded["evidence_id"]

        assert collector.completed.wait(10)
        deltas = [(received, event) for received, event in collector.events if event.get("type") == "message.delta"]
        completions = [(received, event) for received, event in collector.events if event.get("type") == "message.completed"]
        assert deltas and completions
        assert deltas[0][0] < provider.finished_at
        assert max(received for received, _event in deltas) < min(received for received, _event in completions)
        for _received, event in deltas:
            text = event["payload"].get("text", "")
            assert "statements" not in text and '"evidence_ids"' not in text
            assert text and (final_content["text"].startswith(text) or text in final_content["text"])
        chat_requests = []
        for request in provider.requests:
            for message in request["json"].get("messages") or []:
                content = message.get("content")
                if not isinstance(content, str):
                    continue
                try:
                    parsed = json.loads(content)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and parsed.get("task") == "chat":
                    chat_requests.append(request)
                    break
        assert chat_requests and all(request["json"]["stream"] is True for request in chat_requests)
    finally:
        collector.stop()


def test_cancel_mid_stream_keeps_the_prefix_and_creates_no_evidence_links(stack) -> None:
    provider, sidecar, settings, seeded = stack
    chunks = split_json(answer_payload(), 12)
    provider.server.responder = _provider_responder(chunks, delay=0.2, hold_last=0.0, text_chunks=[])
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
    provider, sidecar, settings, seeded = stack
    provider.server.responder = _provider_responder(
        [], delay=0.08, hold_last=1.0, text_chunks=["你好！", "我是 CoScience，", "可以帮你阅读本地文献。"]
    )
    collector = _EventCollector(sidecar.base, sidecar.token, seeded["project_id"])
    try:
        asked = _ask(sidecar, seeded, "你好")
        assert provider.server.waiting_for_last.wait(15)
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
    finally:
        collector.stop()
