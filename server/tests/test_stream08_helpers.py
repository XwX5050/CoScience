"""Shared fixtures for STREAM08 tests (real loopback HTTP/SSE providers)."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import uvicorn

from app.config import Settings
from app.db import Database, ensure_fts
from app.main import create_app
from app.models import Block, Conversation, Document, Evidence, Page, ParseRun, Project
from app.security import read_handshake


@dataclass
class ProviderReply:
    json_body: dict[str, Any] | None = None
    frames: list[tuple[str | None, dict[str, Any] | str]] = field(default_factory=list)
    status: int = 200
    delay_before_first: float = 0.0
    delay_between_frames: float = 0.0
    delay_before_last: float = 0.0


class _StreamProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"_raw": raw.decode("utf-8", "replace")}
        record = {
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "json": body,
            "started": time.monotonic(),
        }
        self.server.requests.append(record)
        reply: ProviderReply = self.server.responder(record)
        if reply.status != 200:
            payload = json.dumps(reply.json_body or {"error": {"message": "provider error"}}).encode()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if reply.json_body is not None:
            payload = json.dumps(reply.json_body, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.server.json_responded.set()
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.server.stream_started.set()
        if reply.delay_before_first:
            time.sleep(reply.delay_before_first)
        try:
            for index, (event_name, data) in enumerate(reply.frames):
                if index == len(reply.frames) - 1 and reply.delay_before_last:
                    self.server.waiting_for_last.set()
                    time.sleep(reply.delay_before_last)
                elif index and reply.delay_between_frames:
                    time.sleep(reply.delay_between_frames)
                text = ""
                if event_name:
                    text += f"event: {event_name}\n"
                text += "data: " + (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)) + "\n\n"
                raw_frame = text.encode("utf-8")
                cut = max(1, len(raw_frame) // 3)
                for piece in (raw_frame[:cut], raw_frame[cut:-1], raw_frame[-1:]):
                    if piece:
                        self.wfile.write(piece)
                        self.wfile.flush()
            self.server.finished_at = time.monotonic()
            self.server.stream_finished.set()
        except (BrokenPipeError, ConnectionResetError):
            self.server.client_disconnected = True
        finally:
            self.close_connection = True

    def log_message(self, *_args: Any) -> None:
        pass


class FakeStreamProvider:
    """A real HTTP supplier with a per-test response script."""

    def __init__(self, responder: Callable[[dict[str, Any]], ProviderReply]) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamProviderHandler)
        self.server.daemon_threads = True
        self.server.responder = responder
        self.server.requests = []
        self.server.finished_at = None
        self.server.client_disconnected = False
        self.server.json_responded = threading.Event()
        self.server.stream_started = threading.Event()
        self.server.stream_finished = threading.Event()
        self.server.waiting_for_last = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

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


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def live_settings(
    tmp_path: pathlib.Path, provider_url: str, *, timeout: float = 20.0, **overrides: Any
) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "llm_base_url": provider_url,
        "llm_api_key": "test-key",
        "llm_model": "fake-model",
        "llm_protocol": "openai-chat",
        "llm_timeout_seconds": timeout,
        "llm_stream_enabled": True,
        "data_dir": tmp_path,
        "log_dir": tmp_path / "logs",
        "mock_stub_enabled": False,
        "task_deadline_seconds": 120,
    }
    values.update(overrides)
    return Settings(**values)


class Sidecar:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.port = free_port()
        self.settings.port = self.port
        self.app = create_app(self.settings)
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 30
        with httpx.Client(base_url=base, trust_env=False, timeout=1) as probe:
            while time.time() < deadline:
                try:
                    if probe.get("/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("sidecar did not start")
        handshake = read_handshake(self.settings.handshake_path)
        assert handshake is not None
        self.base = base
        self.token = handshake.token

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base,
            headers={"X-CoScience-Token": self.token},
            timeout=30.0,
            trust_env=False,
        )

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def seed_chat_project(settings: Settings) -> dict[str, str]:
    """Seed one project/document/evidence and a conversation before startup.

    The answer pipeline still runs its normal retrieval path; passing the
    evidence id in the turn scope guarantees this exact row is available even
    though the test corpus is empty.
    """
    database = Database(settings)
    database.migrate()
    ensure_fts(database.engine)
    project_id = "prj_stream08"
    document_id = "doc_stream08"
    evidence_id = "EV-STREAM08"
    conversation_id = "cnv_stream08"
    try:
        with database.session() as session:
            session.add(Project(id=project_id, name="STREAM08", research_direction="分段回答"))
            session.flush()
            document = Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="STREAM08 paper",
                file_sha256="0" * 64,
                stored_path="/tmp/stream08.pdf",
            )
            session.add(document)
            session.flush()
            parse_run = ParseRun(id="pr_stream08", document_id=document_id, status="succeeded")
            session.add(parse_run)
            session.flush()
            page = Page(id="pg_stream08", document_id=document_id, parse_run_id=parse_run.id, pdf_page_index=0)
            session.add(page)
            session.flush()
            block = Block(
                id="blk_stream08",
                document_id=document_id,
                page_id=page.id,
                page_index=0,
                block_no=1,
                text="本研究共有 96 名参与者，采用对照设计。",
            )
            session.add(block)
            session.flush()
            session.add(
                Evidence(
                    id=evidence_id,
                    project_id=project_id,
                    document_id=document_id,
                    block_id=block.id,
                    page_id=page.id,
                    page_index=0,
                    quote_raw="本研究共有 96 名参与者，采用对照设计。",
                    quote_norm="本研究共有 96 名参与者，采用对照设计。",
                    quote_hash="0" * 64,
                    state="active",
                )
            )
            session.add(
                Conversation(
                    id=conversation_id,
                    project_id=project_id,
                    title="STREAM08 会话",
                    scope_json={"project_id": project_id},
                )
            )
    finally:
        database.dispose()
    return {
        "project_id": project_id,
        "document_id": document_id,
        "evidence_id": evidence_id,
        "conversation_id": conversation_id,
    }


def stream_json_answer(
    *,
    chunks: list[str],
    finish_reason: str = "stop",
    usage: dict[str, Any] | None = None,
) -> list[tuple[str | None, dict[str, Any] | str]]:
    """Build OpenAI Chat SSE frames that carry ``chunks`` of a JSON answer."""
    frames: list[tuple[str | None, dict[str, Any] | str]] = []
    for chunk in chunks:
        frames.append(
            (
                None,
                {
                    "id": "chatcmpl-stream08",
                    "object": "chat.completion.chunk",
                    "model": "fake-model",
                    "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}],
                },
            )
        )
    frames.append(
        (
            None,
            {
                "id": "chatcmpl-stream08",
                "object": "chat.completion.chunk",
                "model": "fake-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": usage or {"prompt_tokens": 100, "completion_tokens": 40},
            },
        )
    )
    frames.append((None, "[DONE]"))
    return frames


def answer_payload() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "answer_status": "answered",
        "statements": [
            {"text": "第一段：样本量为 96 名参与者。", "evidence_ids": ["E1"], "statement_type": "direct"},
            {"text": "第二段：研究采用对照设计。", "evidence_ids": ["E1"]},
            {"text": "第三段：结论支持反馈机制。", "evidence_ids": ["E1"]},
        ],
        "uncertainties": [],
    }


def split_json(payload: dict[str, Any], size: int = 12) -> list[str]:
    raw = json.dumps(payload, ensure_ascii=False)
    return [raw[offset : offset + size] for offset in range(0, len(raw), size)]


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
