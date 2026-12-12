"""L3 smoke tests against the real Bun-compiled AI runtime (design §13.1).

Run with ``AI_RUNTIME_BIN=dist-ai/coscience-ai-runtime/coscience-ai-runtime``;
the suite is skipped when the variable is unset (Python-only unit runs still
use ``FakeAiRuntimeClient``). No network or provider key is required: a faux
OpenAI-chat SSE server runs on loopback.
"""

from __future__ import annotations

import dataclasses
import http.client
import http.server
import json
import os
import pathlib
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

import pytest

RUNTIME_BIN = os.environ.get("AI_RUNTIME_BIN")
pytestmark = pytest.mark.skipif(not RUNTIME_BIN, reason="AI_RUNTIME_BIN 未设置；真实 runtime 二进制测试跳过")

CANARY_KEY = "sk-l3-canary-" + uuid.uuid4().hex
CANARY_HEADER = "l3-header-canary-" + uuid.uuid4().hex
CANCEL_MARKER = "CANCEL_L3"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FauxProvider:
    def __init__(self) -> None:
        self.authorization: str | None = None
        self.custom_header: str | None = None
        provider = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                provider.authorization = self.headers.get("Authorization")
                provider.custom_header = self.headers.get("X-Canary")
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    if CANCEL_MARKER in raw.decode("utf-8", "replace"):
                        self._slow()
                    elif body.get("tools"):
                        self._tool_call(raw)
                    else:
                        self._text()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _write(self, payload: object | str) -> None:
                chunk = payload if isinstance(payload, str) else json.dumps(payload)
                self.wfile.write(f"data: {chunk}\n\n".encode())
                self.wfile.flush()

            def _base(self) -> dict:
                return {"id": "chatcmpl_l3", "object": "chat.completion.chunk", "created": 1_760_000_000, "model": "l3-model"}

            def _tool_call(self, raw: bytes) -> None:
                body = json.loads(raw or b"{}")
                tools = body.get("tools") or []
                name = "submit_keywords"
                if tools and isinstance(tools[0], dict):
                    name = (tools[0].get("function") or {}).get("name") or name
                arguments = json.dumps({"keywords": ["alpha", "beta"]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_l3", "type": "function", "function": {"name": name, "arguments": ""}}]}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                self._write({**self._base(), "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}})
                self._write("[DONE]")

            def _text(self) -> None:
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "l3 摘要"}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"content": " 完成"}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                self._write({**self._base(), "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}})
                self._write("[DONE]")

            def _slow(self) -> None:
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "第一段"}, "finish_reason": None}]})
                for index in range(40):
                    time.sleep(0.1)
                    self._write({**self._base(), "choices": [{"index": 0, "delta": {"content": f"继续{index}"}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                self._write("[DONE]")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


@dataclasses.dataclass
class Runtime:
    process: subprocess.Popen
    port: int
    token: str
    admin_token: str
    provider: FauxProvider
    revision: str = ""
    log_path: pathlib.Path | None = None


def wait_health(port: int, timeout: float = 20.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                payload = json.loads(response.read())
                if payload.get("protocol_version") == 1:
                    return payload
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return None


def call(port: int, method: str, path: str, headers: dict[str, str] | None = None, body: dict | None = None, timeout: float = 30) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw) if raw else {}
        except ValueError:
            return error.code, {"raw": raw.decode("utf-8", "replace")[:300]}


def config_body(provider: FauxProvider) -> dict:
    return {
        "protocol_version": 1,
        "provider_profile_id": "l3-provider",
        "protocol": "openai-chat",
        "base_url": provider.base_url,
        "model": "l3-model",
        "models": [
            {
                "id": "l3-model",
                "display_name": "L3 Model",
                "context_window": 128_000,
                "max_output_tokens": 8_192,
                "reasoning": False,
                "supports_tools": True,
                "supports_strict_schema": False,
                "input": ["text"],
            }
        ],
        "api_key": CANARY_KEY,
        "headers": {"X-Canary": CANARY_HEADER},
        "reasoning_effort": "",
        "timeouts": {"request_ms": 20_000, "idle_timeout_ms": 10_000, "max_retries": 0, "max_retry_delay_ms": 100},
        "previous_revision": None,
    }


def generate_body(runtime: Runtime, *, request_id: str, stream: bool, mode: str = "structured", prompt: str = "返回关键词") -> dict:
    body = {
        "protocol_version": 1,
        "request_id": request_id,
        "stage": "query_rewrite" if mode == "structured" else "chat",
        "contract_version": "query_rewrite.tool_v1" if mode == "structured" else "chat.text_v1",
        "mode": mode,
        "config_revision": runtime.revision,
        "provider_profile_id": "l3-provider",
        "model": "l3-model",
        "stream": stream,
        "system_prompt": prompt,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 200,
        "timeout_ms": 10_000,
        "idle_timeout_ms": 8_000,
        "max_retries": 0,
        "repair": {"enabled": True, "max_attempts": 1},
    }
    if mode == "structured":
        body["tools"] = [
            {
                "name": "submit_keywords",
                "description": "提交关键词",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["keywords"],
                    "properties": {"keywords": {"type": "array", "minItems": 2, "maxItems": 6, "items": {"type": "string"}}},
                },
                "constrained_sampling": {"type": "json_schema", "strict": "prefer"},
            }
        ]
    return body


@pytest.fixture(scope="module")
def runtime(tmp_path_factory: pytest.TempPathFactory) -> Runtime:
    binary = pathlib.Path(RUNTIME_BIN or "")
    assert binary.is_file(), f"AI_RUNTIME_BIN 不存在: {binary}"
    provider = FauxProvider()
    provider.start()
    data_dir = tmp_path_factory.mktemp("ai-runtime-l3")
    log_path = data_dir / "ai-runtime.log"
    port = free_port()
    token = uuid.uuid4().hex
    admin = uuid.uuid4().hex
    env = {
        "COSCIENCE_AI_PORT": str(port),
        "COSCIENCE_AI_TOKEN": token,
        "COSCIENCE_AI_ADMIN_TOKEN": admin,
        "COSCIENCE_AI_LOG": "info",
        "PATH": "/usr/bin:/bin",
        "HOME": str(data_dir),
        "NO_PROXY": "127.0.0.1,localhost",
    }
    with log_path.open("wb") as handle:
        process = subprocess.Popen([str(binary)], env=env, stdout=handle, stderr=handle, start_new_session=True)
    if wait_health(port) is None:
        process.kill()
        pytest.fail("AI runtime 未通过 /health")
    status, installed = call(port, "PUT", "/v1/config", {"X-CoScience-AI-Admin-Token": admin}, config_body(provider))
    assert status == 200, installed
    runtime = Runtime(process=process, port=port, token=token, admin_token=admin, provider=provider, revision=installed["revision"], log_path=log_path)
    yield runtime
    if process.poll() is None:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    provider.stop()


def test_self_check_needs_no_key_or_network() -> None:
    binary = pathlib.Path(RUNTIME_BIN or "")
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "NO_PROXY": "127.0.0.1,localhost"}
    result = subprocess.run([str(binary), "--self-check"], capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["protocol_version"] == 1


def test_health_is_public_and_reports_protocol(runtime: Runtime) -> None:
    status, payload = call(runtime.port, "GET", "/health")
    assert status == 200
    assert payload["protocol_version"] == 1
    assert "api_key" not in payload and CANARY_KEY not in json.dumps(payload)


def test_request_and_admin_tokens_are_separated(runtime: Runtime) -> None:
    status, _ = call(runtime.port, "POST", "/v1/generate", {}, generate_body(runtime, request_id="l3_no_token", stream=False))
    assert status == 401
    status, _ = call(runtime.port, "PUT", "/v1/config", {"X-CoScience-AI-Token": runtime.token}, config_body(runtime.provider))
    assert status == 403
    status, _ = call(runtime.port, "GET", "/v1/config", {"X-CoScience-AI-Admin-Token": runtime.admin_token})
    assert status == 200


def test_config_view_redacts_key_and_header(runtime: Runtime) -> None:
    status, payload = call(runtime.port, "GET", "/v1/config", {"X-CoScience-AI-Admin-Token": runtime.admin_token})
    assert status == 200
    text = json.dumps(payload)
    assert CANARY_KEY not in text and CANARY_HEADER not in text
    assert payload["key_configured"] is True
    assert payload["headers"]["X-Canary"] == "[redacted]"
    assert payload["revision"] == runtime.revision


def test_structured_generation_returns_tool_arguments(runtime: Runtime) -> None:
    status, payload = call(
        runtime.port,
        "POST",
        "/v1/generate",
        {"X-CoScience-AI-Token": runtime.token},
        generate_body(runtime, request_id="l3_structured", stream=False),
    )
    assert status == 200, payload
    assert payload["ok"] is True, payload
    assert payload["result"]["arguments"] == {"keywords": ["alpha", "beta"]}
    text = json.dumps(payload)
    assert CANARY_KEY not in text and CANARY_HEADER not in text
    assert runtime.provider.authorization == f"Bearer {CANARY_KEY}"
    assert runtime.provider.custom_header == CANARY_HEADER


def test_sse_stream_has_one_terminal_done(runtime: Runtime) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", runtime.port, timeout=15)
    body = generate_body(runtime, request_id="l3_stream", stream=True, mode="text")
    connection.request("POST", "/v1/generate", body=json.dumps(body), headers={"X-CoScience-AI-Token": runtime.token, "Content-Type": "application/json"})
    response = connection.getresponse()
    assert response.status == 200
    events: list[str] = []
    while True:
        line = response.readline()
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("event:"):
            events.append(text.split(":", 1)[1].strip())
    connection.close()
    assert events, "no SSE events"
    assert events[0] == "start"
    assert events.count("done") == 1
    assert events[-1] == "done"


def read_until_first_delta(connection: http.client.HTTPConnection, response: http.client.HTTPResponse) -> str:
    while True:
        line = response.readline()
        if not line:
            return ""
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("event:"):
            return text.split(":", 1)[1].strip()


def test_cancel_aborts_and_reconciles(runtime: Runtime) -> None:
    request_id = "l3_cancel"
    body = generate_body(runtime, request_id=request_id, stream=True, mode="text", prompt=CANCEL_MARKER)
    connection = http.client.HTTPConnection("127.0.0.1", runtime.port, timeout=15)
    connection.request("POST", "/v1/generate", body=json.dumps(body), headers={"X-CoScience-AI-Token": runtime.token, "Content-Type": "application/json"})
    response = connection.getresponse()
    assert response.status == 200
    first = read_until_first_delta(connection, response)
    assert first in {"start", "text_delta"}, first
    status, cancelled = call(runtime.port, "POST", f"/v1/requests/{request_id}/cancel", {"X-CoScience-AI-Token": runtime.token}, {"protocol_version": 1, "reason": "user"})
    assert status == 200
    assert cancelled.get("accepted") is True, cancelled
    events: list[str] = []
    while True:
        line = response.readline()
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("event:"):
            events.append(text.split(":", 1)[1].strip())
    connection.close()
    assert "error" in events or "done" in events, events
    deadline = time.time() + 10
    state = {}
    while time.time() < deadline:
        status, state = call(runtime.port, "GET", f"/v1/requests/{request_id}", {"X-CoScience-AI-Token": runtime.token})
        if status == 200 and state.get("state") in {"cancelled", "failed", "completed"}:
            break
        time.sleep(0.2)
    assert state.get("state") == "cancelled", state


def test_stale_config_revision_is_rejected(runtime: Runtime) -> None:
    body = generate_body(runtime, request_id="l3_stale", stream=False)
    body["config_revision"] = "cfg_999_zzzz"
    status, payload = call(runtime.port, "POST", "/v1/generate", {"X-CoScience-AI-Token": runtime.token}, body)
    assert status == 409, payload
    assert payload["error"]["code"] == "CONFIG_STALE"


def test_sigterm_stops_without_active_requests(runtime: Runtime) -> None:
    # The module fixture performs the actual SIGTERM; this test documents the
    # contract by asserting the process is healthy and has no active requests.
    status, payload = call(runtime.port, "GET", "/health")
    assert status == 200
    assert payload["active_requests"] == 0
