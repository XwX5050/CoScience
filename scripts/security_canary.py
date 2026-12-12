#!/usr/bin/env python3
"""Key/header canary scan for the dual-sidecar architecture (design §4.5).

One unique provider key and one unique header value are pushed through the real
Bun runtime (admin loopback), a faux provider verifies they actually reached the
upstream HTTP call, Python is started with exactly the environment the desktop
shell builds (no provider secrets), and then every durable surface is scanned:

* the runtime's public ``GET /v1/config`` response and stderr log;
* the Python data directory (SQLite + WAL, logs, runtime files);
* ``settings.json`` pointed at through ``COSCIENCE_SETTINGS_PATH``;
* ``artifacts/**`` and the Python child process environment.

The only allowed in-memory copies are the faux provider request and the test
process itself; no file may contain either canary.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import ai_runtime_binary, read_ai_runtime_build  # noqa: E402

ARTIFACTS = ROOT / "artifacts"
REPORT = ARTIFACTS / "security-canary.json"
RUNTIME_BINARY = ai_runtime_binary(ROOT)
DIST_SIDECAR = ROOT / "dist-sidecar/coscience-sidecar/coscience-sidecar"
VENV_PYTHON = ROOT / "server/.venv/bin/python"
# §4.5 asks for a full product-path canary (Tauri startup/keychain, hot switch,
# every Python stage, crash recovery, events and exports). This script only
# drives the runtime protocol, Python startup/environment and durable files;
# the business legs are deferred to SECURITY28 and must stay visibly unverified.
UNVERIFIED_LEGS = [
    ("tauri-startup-keychain", "Tauri 启动、钥匙串读取与设置页保存"),
    ("hot-provider-switch", "provider 热切换与新 config revision 应用"),
    ("python-chat", "Python chat/understanding 真实业务生成"),
    ("python-card", "paper_card 分组生成"),
    ("python-matrix", "matrix 单元格生成"),
    ("python-materials", "materials 生成"),
    ("python-report", "report 生成"),
    ("runtime-crash-recovery", "runtime/Python 崩溃恢复与任务对账"),
    ("events", "event 表真实事件写入"),
    ("export", "项目导出文件生成"),
]
EXECUTED_LEGS = [
    "runtime-self-check",
    "runtime-health-admin-config",
    "runtime-structured-generation",
    "runtime-agent-generation",
    "runtime-cancellation-reconciliation",
    "python-startup-readiness",
    "python-environment-scan",
    "durable-sqlite-wal-logs-artifacts-scan",
]
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{12,}"),
    re.compile(r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._\-]{12,}"),
]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_json(method: str, port: int, path: str, headers: dict[str, str], body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    for name, value in headers.items():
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
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"raw": raw.decode("utf-8", "replace")[:400]}


def http_raw(method: str, port: int, path: str, headers: dict[str, str], body: dict | None = None, timeout: float = 60) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    for name, value in headers.items():
        request.add_header(name, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


class FauxProvider:
    """Minimal OpenAI-chat SSE provider that records what the runtime sent."""

    def __init__(self, cancel_marker: str) -> None:
        self.cancel_marker = cancel_marker
        self.authorization: str | None = None
        self.custom_header: str | None = None
        self.seen_headers: list[tuple[str | None, str | None]] = []
        self.requests = 0
        provider = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                provider.requests += 1
                provider.authorization = self.headers.get("Authorization")
                provider.custom_header = self.headers.get("X-Canary")
                provider.seen_headers.append((provider.authorization, provider.custom_header))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    if provider.cancel_marker in raw.decode("utf-8", "replace"):
                        self._slow_stream()
                    elif body.get("tools"):
                        self._tool_call_stream(body)
                    else:
                        self._text_stream()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _write(self, payload: object | str) -> None:
                chunk = payload if isinstance(payload, str) else json.dumps(payload)
                self.wfile.write(f"data: {chunk}\n\n".encode())
                self.wfile.flush()

            def _base(self) -> dict:
                return {"id": "chatcmpl_canary", "object": "chat.completion.chunk", "created": 1_760_000_000, "model": "canary-model"}

            def _tool_call_stream(self, body: dict) -> None:
                tools = body.get("tools") or []
                name = "submit_keywords"
                if tools and isinstance(tools[0], dict):
                    name = (tools[0].get("function") or {}).get("name") or name
                arguments = json.dumps({"keywords": ["canary", "audit"]}, ensure_ascii=False)
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_canary_1", "type": "function", "function": {"name": name, "arguments": ""}}]}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                self._write({**self._base(), "choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}})
                self._write("[DONE]")

            def _text_stream(self) -> None:
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "canary 摘要"}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"content": " 完成"}, "finish_reason": None}]})
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                self._write({**self._base(), "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}})
                self._write("[DONE]")

            def _slow_stream(self) -> None:
                self._write({**self._base(), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "第一段"}, "finish_reason": None}]})
                for index in range(40):
                    time.sleep(0.1)
                    self._write({**self._base(), "choices": [{"index": 0, "delta": {"content": f"持续输出{index}"}, "finish_reason": None}]})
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


def wait_for(predicate, timeout: float, interval: float = 0.2) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def wait_health(port: int, timeout: float = 20.0) -> dict | None:
    def probe() -> dict | None:
        try:
            status, payload = http_json("GET", port, "/health", {})
        except Exception:  # noqa: BLE001
            return None
        return payload if status == 200 and payload.get("protocol_version") == 1 else None

    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = probe()
        if payload is not None:
            return payload
        time.sleep(0.2)
    return None


def wait_ready(port: int, token: str, timeout: float = 60.0) -> bool:
    def ready() -> bool:
        try:
            status, payload = http_json("GET", port, "/ready", {"X-CoScience-Token": token})
        except Exception:  # noqa: BLE001
            return False
        return status == 200 and payload.get("status") == "ready"

    return wait_for(ready, timeout)


def process_environment(pid: int) -> str:
    if sys.platform == "linux":
        path = pathlib.Path(f"/proc/{pid}/environ")
        try:
            return path.read_bytes().replace(b"\0", b"\n").decode("utf-8", "replace")
        except OSError:
            return ""
    try:
        result = subprocess.run(["ps", "eww", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return result.stdout
    except Exception:  # noqa: BLE001
        return ""


def scan_file(path: pathlib.Path, needles: list[bytes]) -> list[dict]:
    """Streams a file so large binaries are scanned too, without loading them whole."""
    hits: list[dict] = []
    overlap = max((len(needle) for needle in needles), default=1) - 1
    try:
        with path.open("rb") as handle:
            tail = b""
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    break
                window = tail + chunk
                for needle in needles:
                    if needle in window:
                        hits.append({"path": str(path), "needle": needle.decode("utf-8", "replace")[:24] + "…"})
                tail = window[-overlap:] if overlap else b""
    except OSError as error:
        hits.append({"path": str(path), "error": str(error)[:200]})
    return hits


def scan_tree(root: pathlib.Path, needles: list[bytes]) -> list[dict]:
    if not root.exists():
        return []
    reports = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            reports.extend(scan_file(path, needles))
    return reports


def scan_sqlite(path: pathlib.Path, needles: list[bytes]) -> list[dict]:
    hits: list[dict] = []
    if not path.exists():
        return hits
    try:
        connection = sqlite3.connect(path)
        tables = [row[0] for row in connection.execute("select name from sqlite_master where type='table'")]
        for table in tables:
            columns = [row[1] for row in connection.execute(f'pragma table_info("{table}")')]
            for column in columns:
                try:
                    rows = connection.execute(f'select "{column}" from "{table}"').fetchall()
                except sqlite3.Error:
                    continue
                for (value,) in rows:
                    if value is None:
                        continue
                    text = value if isinstance(value, (str, bytes)) else str(value)
                    blob = text.encode("utf-8", "replace") if isinstance(text, str) else text
                    for needle in needles:
                        if needle in blob:
                            hits.append({"path": str(path), "table": table, "column": column})
        connection.close()
    except sqlite3.Error as error:
        hits.append({"path": str(path), "error": str(error)[:200]})
    return hits


def start_runtime(data_dir: pathlib.Path, port: int, token: str, admin_token: str) -> tuple[subprocess.Popen, pathlib.Path]:
    log = data_dir / "ai-runtime.log"
    handle = log.open("wb")
    process = subprocess.Popen(
        [str(RUNTIME_BINARY)],
        env={
            "COSCIENCE_AI_PORT": str(port),
            "COSCIENCE_AI_TOKEN": token,
            "COSCIENCE_AI_ADMIN_TOKEN": admin_token,
            "COSCIENCE_AI_LOG": "info",
            "PATH": "/usr/bin:/bin",
            "HOME": str(data_dir),
            "NO_PROXY": "127.0.0.1,localhost",
        },
        stdout=handle,
        stderr=handle,
        start_new_session=True,
    )
    return process, log


def stop_process(process: subprocess.Popen | None, grace: float) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def python_command() -> tuple[list[str], str] | None:
    if DIST_SIDECAR.is_file():
        return [str(DIST_SIDECAR)], "frozen-sidecar"
    if VENV_PYTHON.is_file():
        return [str(VENV_PYTHON), str(ROOT / "scripts/serve.py")], "venv-serve.py"
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()

    canary_key = f"sk-coscience-canary-{uuid.uuid4().hex}"
    canary_header = f"hdr-coscience-canary-{uuid.uuid4().hex}"
    needles = [canary_key.encode(), canary_header.encode()]
    checks: list[dict] = []
    problems: list[str] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail[:400]})
        if not ok:
            problems.append(f"{name}: {detail}"[:400])

    if not RUNTIME_BINARY.is_file():
        print("缺少 AI内核产物：请先运行 python3 scripts/build_ai_runtime.py", file=sys.stderr)
        return 1
    build = read_ai_runtime_build(ROOT) or {}
    record("runtime_binary", True, f"{RUNTIME_BINARY.name} sha256={build.get('sha256')}")
    self_check = subprocess.run(
        [str(RUNTIME_BINARY), "--self-check"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(pathlib.Path(tempfile.gettempdir())), "NO_PROXY": "127.0.0.1,localhost"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    self_check_payload: dict = {}
    try:
        self_check_payload = json.loads(self_check.stdout.strip().splitlines()[-1]) if self_check.stdout.strip() else {}
    except ValueError:
        self_check_payload = {}
    record(
        "runtime_self_check",
        self_check.returncode == 0 and self_check_payload.get("protocol_version") == 1,
        self_check.stdout.strip()[:200] if self_check.returncode == 0 else self_check.stderr.strip()[:200],
    )

    data_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-canary-"))
    settings_path = data_dir / "settings.json"
    settings_path.write_text(json.dumps({"providers": [], "active_provider_id": "canary"}), encoding="utf-8")
    provider = FauxProvider(cancel_marker="CANCEL_CANARY")
    runtime_process = None
    python_process = None
    runtime_log = None
    try:
        provider.start()
        ai_port = free_port()
        ai_token = uuid.uuid4().hex + uuid.uuid4().hex
        admin_token = uuid.uuid4().hex + uuid.uuid4().hex
        runtime_process, runtime_log = start_runtime(data_dir, ai_port, ai_token, admin_token)
        health = wait_health(ai_port)
        record("runtime_health", health is not None, json.dumps(health or {}, ensure_ascii=False))
        if health is None:
            raise RuntimeError("AI runtime 未通过 /health")

        config = {
            "protocol_version": 1,
            "provider_profile_id": "canary-provider",
            "protocol": "openai-chat",
            "base_url": provider.base_url,
            "model": "canary-model",
            "models": [
                {
                    "id": "canary-model",
                    "display_name": "Canary Model",
                    "context_window": 128000,
                    "max_output_tokens": 8192,
                    "reasoning": False,
                    "supports_tools": True,
                    "supports_strict_schema": False,
                    "input": ["text"],
                }
            ],
            "api_key": canary_key,
            "headers": {"X-Canary": canary_header},
            "reasoning_effort": "",
            "timeouts": {"request_ms": 30000, "idle_timeout_ms": 15000, "max_retries": 0, "max_retry_delay_ms": 100},
            "previous_revision": None,
        }
        status, installed = http_json("PUT", ai_port, "/v1/config", {"X-CoScience-AI-Admin-Token": admin_token}, config)
        revision = installed.get("revision", "")
        record("admin_config_injected", status == 200 and bool(revision), f"status={status} revision={revision}")
        record("config_reports_key", bool(installed.get("key_configured")), json.dumps(installed, ensure_ascii=False))

        status, public = http_json("GET", ai_port, "/v1/config", {"X-CoScience-AI-Admin-Token": admin_token})
        public_text = json.dumps(public, ensure_ascii=False)
        record("public_config_hides_secrets", status == 200 and canary_key not in public_text and canary_header not in public_text, public_text[:300])
        record("public_config_redacts_header", public.get("headers", {}).get("X-Canary") == "[redacted]", json.dumps(public.get("headers")))

        generate = {
            "protocol_version": 1,
            "request_id": "air_canary_structured",
            "stage": "query_rewrite",
            "contract_version": "query_rewrite.tool_v1",
            "mode": "structured",
            "config_revision": revision,
            "provider_profile_id": "canary-provider",
            "model": "canary-model",
            "stream": False,
            "system_prompt": "只调用 submit_keywords。",
            "messages": [{"role": "user", "content": "canary structured"}],
            "tools": [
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
            ],
            "max_tokens": 200,
            "timeout_ms": 15000,
            "idle_timeout_ms": 10000,
            "max_retries": 0,
            "repair": {"enabled": True, "max_attempts": 1},
        }
        status, result = http_json("POST", ai_port, "/v1/generate", {"X-CoScience-AI-Token": ai_token}, generate)
        result_text = json.dumps(result, ensure_ascii=False)
        record(
            "generation_ok",
            status == 200 and result.get("ok") is True and result.get("result", {}).get("arguments", {}).get("keywords") == ["canary", "audit"],
            result_text[:400],
        )
        record("generation_response_hides_secrets", canary_key not in result_text and canary_header not in result_text)
        record(
            "key_reached_provider",
            provider.authorization == f"Bearer {canary_key}",
            "faux provider saw Authorization: Bearer <canary key>" if provider.authorization == f"Bearer {canary_key}" else "faux provider did not receive the canary key",
        )
        agent_request = dict(generate)
        agent_request.update(
            {
                "request_id": "air_canary_agent",
                "stage": "chat",
                "contract_version": "chat.agent_v1",
                "mode": "agent",
                "stream": False,
                "system_prompt": "必须调用 submit_keywords 提交关键词。",
                "agent": {"finish_tool": "submit_keywords", "max_steps": 2},
            }
        )
        status, agent_result = http_json(
            "POST", ai_port, "/v1/generate", {"X-CoScience-AI-Token": ai_token}, agent_request
        )
        agent_text = json.dumps(agent_result, ensure_ascii=False)
        record(
            "agent_generation_ok",
            status == 200
            and agent_result.get("ok") is True
            and agent_result.get("result", {}).get("arguments", {}).get("keywords") == ["canary", "audit"],
            agent_text[:400],
        )
        record("agent_response_hides_secrets", canary_key not in agent_text and canary_header not in agent_text)
        cancel = dict(generate)
        cancel.update(
            {
                "request_id": "air_canary_cancel",
                "mode": "text",
                "stream": True,
                "system_prompt": "CANCEL_CANARY",
                "messages": [{"role": "user", "content": "CANCEL_CANARY"}],
            }
        )
        cancel["tools"] = []
        connection = http.client.HTTPConnection("127.0.0.1", ai_port, timeout=15)
        connection.request(
            "POST",
            "/v1/generate",
            body=json.dumps(cancel),
            headers={"X-CoScience-AI-Token": ai_token, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        first_event = ""
        while response.status == 200:
            line = response.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("event:"):
                first_event = text.split(":", 1)[1].strip()
                if first_event == "text_delta":
                    break
        record("stream_started", response.status == 200 and first_event in {"start", "text_delta"}, f"status={response.status} first={first_event}")
        status, cancelled = http_json(
            "POST",
            ai_port,
            "/v1/requests/air_canary_cancel/cancel",
            {"X-CoScience-AI-Token": ai_token},
            {"protocol_version": 1, "reason": "user"},
        )
        record("cancel_accepted", status == 200 and cancelled.get("accepted") is True, json.dumps(cancelled))
        while True:
            line = response.readline()
            if not line:
                break
        connection.close()
        state_payload: dict = {}
        def terminal() -> bool:
            nonlocal state_payload
            try:
                _, state_payload = http_json("GET", ai_port, "/v1/requests/air_canary_cancel", {"X-CoScience-AI-Token": ai_token})
            except Exception:  # noqa: BLE001
                return False
            return state_payload.get("state") in {"cancelled", "completed", "failed"}
        record("cancel_reconciled", wait_for(terminal, 10), json.dumps(state_payload)[:300])
        record("cancel_has_no_secrets", canary_key not in json.dumps(state_payload) and canary_header not in json.dumps(state_payload))

        every_call_has_header = bool(provider.seen_headers) and all(
            custom == canary_header for _, custom in provider.seen_headers
        )
        record(
            "header_reached_provider",
            every_call_has_header,
            f"{len(provider.seen_headers)} upstream calls each carried the unique X-Canary header"
            if every_call_has_header
            else "at least one upstream call was missing the unique X-Canary header",
        )

        command = python_command()
        if command is None:
            record("python_environment_scan", True, "unverified: 缺少 dist-sidecar 与 server/.venv")
        else:
            argv, mode = command
            py_port = free_port()
            py_token = uuid.uuid4().hex
            py_data = data_dir / "python-data"
            py_data.mkdir(parents=True, exist_ok=True)
            py_env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(data_dir),
                "NO_PROXY": "127.0.0.1,localhost",
                "COSCIENCE_TOKEN": py_token,
                "COSCIENCE_DATA_DIR": str(py_data),
                "COSCIENCE_LOG_DIR": str(py_data / "logs"),
                "COSCIENCE_PORT": str(py_port),
                "COSCIENCE_MODE": "mock",
                "COSCIENCE_ALLOW_MOCK": "1",
                "COSCIENCE_SETTINGS_PATH": str(settings_path),
                "COSCIENCE_AI_BASE_URL": f"http://127.0.0.1:{ai_port}",
                "COSCIENCE_AI_TOKEN": ai_token,
                "COSCIENCE_AI_CONFIG_REVISION": revision,
                "COSCIENCE_LLM_PROVIDER": "canary-provider",
                "COSCIENCE_LLM_PROTOCOL": "openai-chat",
                "COSCIENCE_LLM_MODEL": "canary-model",
                "COSCIENCE_LLM_BASE_URL": provider.base_url,
                "COSCIENCE_LLM_REASONING_EFFORT": "",
            }
            argv = [*argv, "--port", str(py_port), "--data-dir", str(py_data)]
            python_process = subprocess.Popen(argv, env=py_env, cwd=str(ROOT), start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ready = wait_ready(py_port, py_token)
            record("python_ready", ready, f"mode={mode}")
            environment = process_environment(python_process.pid)
            record(
                "python_environment_no_secrets",
                canary_key not in environment and canary_header not in environment,
                "ps eww 环境变量扫描",
            )

        stop_process(python_process, 5)
        python_process = None
        stop_process(runtime_process, 3)
        runtime_process = None

        # Durable-surface scan after shutdown: SQLite/WAL are flushed.
        surfaces = [data_dir]
        if ARTIFACTS.exists():
            surfaces.append(ARTIFACTS)
        hits: list[dict] = []
        for surface in surfaces:
            hits.extend(scan_tree(surface, needles))
        db_path = data_dir / "python-data" / "coscience.sqlite3"
        hits.extend(scan_sqlite(db_path, needles))
        record("durable_surfaces_clean", not hits, json.dumps(hits[:5], ensure_ascii=False))
        if runtime_log is not None and runtime_log.exists():
            record("runtime_log_clean", not scan_file(runtime_log, needles), str(runtime_log))
    except Exception as error:  # noqa: BLE001
        problems.append(f"扫描流程异常: {error}"[:500])
        record("scan_completed", False, str(error))
    finally:
        stop_process(python_process, 5)
        stop_process(runtime_process, 3)
        provider.stop()
        if not args.keep_data:
            shutil.rmtree(data_dir, ignore_errors=True)

    # Executed checks may pass, but the §4.5 business path is not driven here.
    status = "failed" if problems else "partial"
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": status,
        "canary": {
            "key_sha256": hashlib.sha256(canary_key.encode()).hexdigest()[:12],
            "header_sha256": hashlib.sha256(canary_header.encode()).hexdigest()[:12],
        },
        "runtime": {"sha256": build.get("sha256"), "version": build.get("runtime_version"), "protocol_version": build.get("protocol_version")},
        "checks": checks,
        "problems": problems,
        "allowed_locations": [
            "Tauri 测试钥匙串（内存）",
            "runtime 内存中的 provider auth resolver",
            "faux provider 的进程内请求头",
        ],
        "python_leg": "verified" if any(check["check"] == "python_environment_no_secrets" and check["ok"] for check in checks) else "unverified",
        "unverified": [] if problems else [check["check"] for check in checks if "unverified" in check.get("detail", "")],
        "scope": "partial",
        "full_path_verified": False,
        "executed_legs": EXECUTED_LEGS,
        "unverified_legs": [
            {"leg": leg, "reason": "SECURITY28 在 M20–M22/M24 合入后执行完整真实业务 canary；本脚本不驱动该路径"}
            for leg, _ in UNVERIFIED_LEGS
        ],
    }
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if canary_key in payload or canary_header in payload:
        problems.append("扫描报告自身包含 canary，拒绝写盘")
        report["status"] = "failed"
        payload = json.dumps({**report, "checks": [], "problems": problems}, ensure_ascii=False, indent=2)
    REPORT.write_text(payload, encoding="utf-8")
    print(
        json.dumps(
            {
                "status": status,
                "scope": "partial",
                "full_path_verified": False,
                "unverified_legs": len(UNVERIFIED_LEGS),
                "checks": len(checks),
                "problems": len(problems),
                "report": str(REPORT.relative_to(ROOT)),
            },
            ensure_ascii=False,
        )
    )
    if problems:
        for problem in problems[:10]:
            print(" -", problem, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
