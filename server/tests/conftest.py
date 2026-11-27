"""Shared pytest fixtures: a real uvicorn sidecar over HTTP (Mock mode) + corpus."""

from __future__ import annotations

import os
import pathlib
import socket
import sys
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

# The sidecar is loopback-only; never route it through a system HTTP proxy,
# otherwise direct httpx.get calls in tests get intercepted (502).
os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1,localhost"]))
os.environ["no_proxy"] = os.environ["NO_PROXY"]

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.security import read_handshake  # noqa: E402
from tests.fixtures_pdf import build_corpus  # noqa: E402
from tests.global_state import preserve_process_globals  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(autouse=True)
def _preserve_process_globals() -> Any:
    """Keep the parse pool and JSONL logger from leaking across tests."""
    with preserve_process_globals():
        yield


@pytest.fixture(scope="session")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> list[pathlib.Path]:
    return build_corpus(tmp_path_factory.mktemp("papers"))


@pytest.fixture(scope="session")
def live_server(tmp_path_factory: pytest.TempPathFactory):
    port = _free_port()
    data_dir = tmp_path_factory.mktemp("coscience-data")
    settings = Settings(
        port=port,
        data_dir=data_dir,
        mode="mock",
        llm_base_url=f"http://127.0.0.1:{port}/mock/v1",
        llm_timeout_seconds=1.2,
        task_deadline_seconds=180,
        log_dir=data_dir / "logs",
    )
    app = create_app(settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    # Loopback must not go through a system HTTP proxy, otherwise the readiness
    # probe and every API call get intercepted and the sidecar looks dead.
    with httpx.Client(base_url=base, trust_env=False, timeout=1) as probe:
        while time.time() < deadline:
            try:
                if probe.get("/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise RuntimeError("sidecar did not start")

    handshake = read_handshake(settings.handshake_path)
    assert handshake is not None, "handshake file missing"
    yield {"base": base, "token": handshake.token, "settings": settings, "app": app}
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="session")
def client(live_server: dict[str, Any]) -> httpx.Client:
    with httpx.Client(
        base_url=live_server["base"],
        headers={"X-CoScience-Token": live_server["token"]},
        timeout=60.0,
        trust_env=False,
    ) as http:
        yield http


@pytest.fixture()
def project(client: httpx.Client) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": "反馈与学习效果研究",
            "research_direction": "教育技术中的反馈机制",
            "research_question": "不同反馈层级如何影响学习效果？",
            "purpose": "课程论文文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def import_corpus(client: httpx.Client, project_id: str, paths: list[pathlib.Path]) -> dict[str, Any]:
    files = [("files", (path.name, path.read_bytes(), "application/pdf")) for path in paths]
    response = client.post(f"/api/v1/projects/{project_id}/imports", files=files)
    assert response.status_code == 200, response.text
    return response.json()


def wait_task(client: httpx.Client, task_id: str, timeout: float = 180.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        response = client.get(f"/api/v1/tasks/{task_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] in {"complete", "partial", "failed", "cancelled"}:
            return last
        time.sleep(0.2)
    raise AssertionError(f"task {task_id} did not finish: {last.get('state')}")
