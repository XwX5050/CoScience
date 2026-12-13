"""Provider switch: only non-secret metadata crosses the Python boundary.

The desktop injects the provider key and custom headers into the local AI
runtime; Python stores the public half (provider id, protocol, model, reasoning
effort, config revision) and reports the runtime's own health snapshot.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from app.ai.client import FakeAiRuntimeClient, fake_structured_result
from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.gateway import ModelGateway
from app.main import create_app
from app.models import Base, ModelCall, Project, Setting
from app.services.settings_store import KEY, META_KEY


def _http(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-CoScience-Token": "review-token"},
    )


def _provider_payload() -> dict:
    return {
        "provider_id": "opencode-go",
        "mode": "live",
        "protocol": "openai-responses",
        "base_url": "https://opencode.ai/inference/go/openai/v1",
        "model": "deepseek-v4.1-flash",
        "reasoning_effort": "max",
        "config_revision": "cfg_7_a1b2",
    }


def _runtime_settings(tmp_path, **overrides: Any) -> Settings:
    values = {
        "mode": "live",
        "data_dir": tmp_path / "data",
        "log_dir": tmp_path / "logs",
        "ai_runtime_base_url": "http://127.0.0.1:43210",
        "ai_runtime_token": "review-runtime-token",
        "llm_model": "deepseek-v4.1-flash",
    }
    values.update(overrides)
    return Settings(**values)


async def test_provider_hot_apply_updates_runtime_without_persisting_secrets(tmp_path) -> None:
    settings = _runtime_settings(tmp_path)
    app = create_app(settings, token="review-token")
    payload = _provider_payload()

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)

    assert response.status_code == 200, response.text
    assert "review-runtime-token" not in response.text
    assert app.state.gateway.settings is settings
    assert settings.llm_provider == "opencode-go"
    assert settings.llm_protocol == "openai-responses"
    assert settings.llm_reasoning_effort == "max"
    assert settings.llm_model == "deepseek-v4.1-flash"
    assert settings.ai_runtime_config_revision == "cfg_7_a1b2"
    with app.state.db.session() as session:
        stored = session.get(Setting, KEY).value_json
        meta = session.get(Setting, META_KEY).value_json
    assert stored == {
        "mode": "live",
        "base_url": payload["base_url"],
        "model": payload["model"],
    }
    assert meta == {
        "provider_id": "opencode-go",
        "protocol": "openai-responses",
        "reasoning_effort": "max",
        "config_revision": "cfg_7_a1b2",
    }
    assert "review-runtime-token" not in str(stored) + str(meta)
    log_text = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "logs").glob("*") if path.is_file())
    assert "review-runtime-token" not in log_text


@pytest.mark.parametrize(
    "field",
    ["headers", "api_key"],
)
async def test_provider_hot_apply_rejects_secret_fields(tmp_path, field) -> None:
    settings = _runtime_settings(tmp_path)
    app = create_app(settings, token="review-token")
    payload = {**_provider_payload(), field: {"x-opencode-session": "canary"} if field == "headers" else "canary-key"}

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)

    assert response.status_code == 422, response.text
    assert "canary" not in response.text
    assert "runtime" in response.json()["message"]
    with app.state.db.session() as session:
        assert session.get(Setting, KEY) is None
        assert session.get(Setting, META_KEY) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [("reasoning_effort", "extreme"), ("protocol", "unsupported"), ("config_revision", "x" * 65)],
)
async def test_provider_hot_apply_rejects_invalid_values_without_mutation(tmp_path, field, value) -> None:
    settings = _runtime_settings(tmp_path)
    app = create_app(settings, token="review-token")
    before = (
        settings.mode,
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_protocol,
        settings.llm_reasoning_effort,
        settings.ai_runtime_config_revision,
    )
    payload = {**_provider_payload(), field: value}

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)

    assert response.status_code == 422, response.text
    after = (
        settings.mode,
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_protocol,
        settings.llm_reasoning_effort,
        settings.ai_runtime_config_revision,
    )
    assert after == before
    with app.state.db.session() as session:
        assert session.get(Setting, KEY) is None
        assert session.get(Setting, META_KEY) is None


async def test_provider_hot_apply_works_without_any_key(tmp_path) -> None:
    from app.ai.client import HttpAiRuntimeClient
    from app.main import MockAiRuntimeClient

    runtime = _FakeRuntimeServer()
    settings = _runtime_settings(tmp_path, mode="mock", ai_runtime_base_url=runtime.url)
    app = create_app(settings, token="review-token")
    with app.state.db.session() as session:
        session.add(Project(id="p1", name="项目"))

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=_provider_payload())
        view = await http.get("/api/v1/settings")

        assert response.status_code == 200, response.text
        assert isinstance(app.state.ai_client, HttpAiRuntimeClient)
        assert app.state.gateway.ai_client is app.state.ai_client
        live = await app.state.gateway.complete_structured(
            "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p1"
        )
        assert live["keywords"] == ["live", "runtime"]
        assert runtime.requests and runtime.requests[-1]["stage"] == "query_rewrite"

        served_before = len(runtime.requests)
        offline_payload = {
            **_provider_payload(),
            "mode": "mock",
            "base_url": "http://127.0.0.1:8765/mock/v1",
            "model": "coscience-mock-1",
        }
        back = await http.put("/api/v1/settings/provider", json=offline_payload)
        assert back.status_code == 200, back.text
        assert isinstance(app.state.ai_client, MockAiRuntimeClient)
        text = await app.state.gateway.complete_text_contract("chat_text", {"question": "你好"}, project_id="p1")
        assert text["text"]
        assert len(runtime.requests) == served_before
        view = await http.get("/api/v1/settings")
        assert view.json()["ai_runtime"]["revision"] == offline_payload["config_revision"]
    runtime.close()

    body = view.json()
    assert body["key_configured"] is True  # the offline runtime reports a key
    assert body["ai_runtime"]["status"] == "ready"
    assert set(body["ai_runtime"]) >= {"status", "revision", "model", "key_configured", "tools", "strict_json_schema"}
    assert "key" not in body["ai_runtime"]
    assert "token" not in body["ai_runtime"]


async def test_gateway_uses_one_settings_snapshot_for_a_complete_call(tmp_path) -> None:
    settings = _runtime_settings(
        tmp_path,
        ai_runtime_config_revision="cfg_old",
        llm_model="old-model",
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_snapshot", name="Snapshot"))

    class _MutatingFake(FakeAiRuntimeClient):
        async def generate(self, request, **kwargs):
            settings.llm_model = "new-model"
            settings.ai_runtime_config_revision = "cfg_new"
            self.queue(
                request.request_id,
                result=fake_structured_result(
                    {"keywords": ["feedback", "scaffold"]},
                    tool_name="submit_keywords",
                    model="old-model",
                ),
            )
            return await super().generate(request, **kwargs)

    fake = _MutatingFake(mode="live")
    gateway = ModelGateway(settings, db, "review-token", ai_client=fake)
    try:
        result = await gateway.complete_structured(
            "query_rewrite",
            {"question": "feedback"},
            alias_map={},
            project_id="prj_snapshot",
        )
    finally:
        db.dispose()

    request = fake.requests[0]
    assert request.model == "old-model"
    assert request.config_revision == "cfg_old"
    assert result["_meta"]["model_id"] == "old-model"


async def test_live_only_desktop_starts_with_real_configuration_instead_of_mock(tmp_path) -> None:
    settings = Settings(
        mode="mock",
        allow_mock=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="https://api.deepseek.com",
        llm_model="deepseek-flash",
    )
    app = create_app(settings, token="review-token")
    assert settings.mode == "live"
    assert settings.llm_model == "deepseek-flash"
    async with _http(app) as http:
        response = await http.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "live"
    assert body["live_configured"] is False
    assert body["ai_runtime"]["status"] == "degraded"
    with app.state.db.session() as session:
        session.add(Project(id="p-live-only", name="项目"))
    with pytest.raises(CoScienceError) as excinfo:
        await app.state.gateway.complete_structured(
            "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p-live-only"
        )
    assert excinfo.value.code == "SIDECAR_UNAVAILABLE"


async def test_persisted_live_restart_without_config_never_falls_back_to_mock(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.ai.client import HttpAiRuntimeClient
    from app.main import MockAiRuntimeClient

    settings = Settings(
        mode="mock",
        allow_mock=True,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="https://provider.example/v1",
        llm_model="live-model",
        ai_runtime_base_url="",
        ai_runtime_token="",
    )
    db = Database(settings)
    db.migrate()
    with db.session() as session:
        session.add(
            Setting(
                key=KEY,
                value_json={"mode": "live", "base_url": "https://provider.example/v1", "model": "live-model"},
            )
        )
    db.dispose()

    def _mock_must_not_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("a persisted live mode must not use the mock builder")

    monkeypatch.setattr("app.main.mock_responses.build", _mock_must_not_run)

    app = create_app(settings, token="review-token")
    assert settings.mode == "live"
    assert isinstance(app.state.ai_client, HttpAiRuntimeClient)
    assert not isinstance(app.state.ai_client, MockAiRuntimeClient)

    with app.state.db.session() as session:
        session.add(Project(id="p1", name="项目"))
    with pytest.raises(CoScienceError) as caught:
        await app.state.gateway.complete_structured(
            "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p1"
        )
    assert caught.value.code == "SIDECAR_UNAVAILABLE"
    assert isinstance(app.state.ai_client, HttpAiRuntimeClient)

    async with _http(app) as http:
        ready = await http.get("/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "degraded"
    assert body["mode"] == "live"
    assert body["ai_runtime"]["status"] == "degraded"
    assert isinstance(app.state.ai_client, HttpAiRuntimeClient)


async def test_live_only_desktop_rejects_mock_hot_apply(tmp_path) -> None:
    settings = Settings(
        mode="live",
        allow_mock=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="https://api.deepseek.com",
        llm_model="deepseek-flash",
        ai_runtime_base_url="http://127.0.0.1:43210",
        ai_runtime_token="runtime-token",
    )
    app = create_app(settings, token="review-token")
    payload = {
        **_provider_payload(),
        "provider_id": "mock",
        "mode": "mock",
        "protocol": "openai-chat",
        "base_url": "http://127.0.0.1:8765/mock/v1",
        "model": "coscience-mock-1",
        "reasoning_effort": "",
    }
    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)
    assert response.status_code == 422, response.text
    assert settings.mode == "live"
    assert settings.llm_model == "deepseek-flash"
    with app.state.db.session() as session:
        assert session.get(Setting, KEY) is None


# ---------------------------------------------------------------------------
# startup reconciliation of possibly-billed intents
# ---------------------------------------------------------------------------


class _ReconcileStub:
    def __init__(self, states: dict[str, dict[str, Any]]) -> None:
        self.states = states
        self.asked: list[str] = []

    async def reconcile(self, request_id: str) -> dict[str, Any]:
        self.asked.append(request_id)
        return self.states[request_id]


async def test_startup_reconciliation_adopts_known_outcomes(tmp_path) -> None:
    from app.main import _reconcile_startup_calls

    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
        session.add(
            ModelCall(
                id="mc_done",
                project_id="p1",
                state="intent",
                config_revision="cfg_live",
                ai_request_id="air_done",
            )
        )
        session.add(
            ModelCall(
                id="mc_failed",
                project_id="p1",
                state="intent",
                config_revision="cfg_live",
                ai_request_id="air_failed",
            )
        )
        session.add(
            ModelCall(
                id="mc_running",
                project_id="p1",
                state="intent",
                config_revision="cfg_live",
                ai_request_id="air_running",
            )
        )
        session.add(
            ModelCall(
                id="mc_old_revision",
                project_id="p1",
                state="intent",
                config_revision="cfg_previous",
                ai_request_id="air_old",
            )
        )
    stub = _ReconcileStub(
        {
            "air_done": {
                "state": "completed",
                "result": {"kind": "structured", "arguments": {}, "stop_reason": "toolUse", "agent_steps": 2},
                "usage": {"input": 10, "output": 5, "cache_read": 2, "cost_usd": 0.002},
                "model": "served-model",
                "provider_request_id": "req_done",
                "provider_status": 200,
                "attempts": 1,
            },
            "air_failed": {
                "state": "failed",
                "error": {"code": "PROVIDER_REJECTED", "provider_status": 400, "detail": {}},
                "usage": {"input": 3, "output": 1},
            },
            "air_running": {"state": "running"},
        }
    )
    try:
        reconciled = await _reconcile_startup_calls(db, stub, revision="cfg_live")
        with db.session() as session:
            done = session.get(ModelCall, "mc_done")
            failed = session.get(ModelCall, "mc_failed")
            running = session.get(ModelCall, "mc_running")
            old = session.get(ModelCall, "mc_old_revision")
    finally:
        db.dispose()

    assert reconciled == 2
    assert stub.asked == ["air_done", "air_failed", "air_running"]
    assert done is not None
    assert (done.state, done.model_id) == ("succeeded", "served-model")
    assert (done.tokens_in, done.tokens_out, done.cache_read_tokens) == (10, 5, 2)
    assert done.cost_usd == pytest.approx(0.002)
    assert done.agent_steps == 2
    assert failed is not None and (failed.state, failed.error_code) == ("failed", "MODEL_REQUEST_REJECTED")
    # A running request keeps its intent so the normal recovery marks it unknown.
    assert running is not None and running.state == "intent"
    # A call from another runtime revision cannot be reconciled by this runtime.
    assert old is not None and old.state == "intent"


# ---------------------------------------------------------------------------
# mode switches replace the runtime client atomically
# ---------------------------------------------------------------------------


class _FakeRuntimeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(
                200,
                {
                    "status": "ready",
                    "protocol_version": 1,
                    "revision": "cfg_live",
                    "model": "live-model",
                    "key_configured": True,
                    "capabilities": {"tools": True, "strict_json_schema": False},
                    "limits": {"context_window": 8000, "max_output_tokens": 2000},
                },
            )
            return
        self._json(404, {"error": {"code": "REQUEST_NOT_FOUND"}})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/generate":
            self._json(404, {"error": {"code": "REQUEST_NOT_FOUND"}})
            return
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        self.server.requests.append(body)
        tool = ((body.get("tools") or [{}])[0] or {}).get("name") or "submit_keywords"
        self._json(
            200,
            {
                "protocol_version": 1,
                "request_id": body.get("request_id"),
                "ok": True,
                "result": {
                    "kind": "structured",
                    "arguments": {"keywords": ["live", "runtime"]},
                    "text": None,
                    "degraded": None,
                    "json_valid": None,
                    "stop_reason": "toolUse",
                    "tool_name": tool,
                    "tool_calls": 1,
                    "agent_steps": 0,
                },
                "usage": {"input": 5, "output": 2, "total_tokens": 7},
                "model": "live-model",
                "provider": "provider-live",
                "provider_request_id": "req_live",
                "provider_status": 200,
                "request_attempted": True,
                "attempts": 1,
                "agent_steps": 0,
                "latency_ms": 3,
            },
        )

    def log_message(self, *_args: Any) -> None:
        pass


class _FakeRuntimeServer:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRuntimeHandler)
        self.server.daemon_threads = True
        self.server.requests = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.server.requests

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _runtime_settings_for_switch(tmp_path, runtime_url: str, *, mode: str = "mock") -> Settings:
    return Settings(
        mode=mode,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="deepseek-v4.1-flash",
        llm_base_url="https://provider.example/v1",
        ai_runtime_base_url=runtime_url,
        ai_runtime_token="runtime-token",
    )


async def test_mode_switch_rebuilds_the_client_and_generates_both_ways(tmp_path) -> None:
    from app.ai.client import FakeAiRuntimeClient, HttpAiRuntimeClient

    runtime = _FakeRuntimeServer()
    settings = _runtime_settings_for_switch(tmp_path, runtime.url, mode="mock")
    app = create_app(settings, token="review-token")
    with app.state.db.session() as session:
        session.add(Project(id="p1", name="项目"))
    old_mock = app.state.ai_client
    assert isinstance(old_mock, FakeAiRuntimeClient)

    async with _http(app) as http:
        live = await http.put("/api/v1/settings", json={"mode": "live"})
        assert live.status_code == 200, live.text
        assert settings.mode == "live"
        assert isinstance(app.state.ai_client, HttpAiRuntimeClient)
        assert app.state.gateway.ai_client is app.state.ai_client
        assert old_mock.closed is True

        result = await app.state.gateway.complete_structured(
            "query_rewrite",
            {"question": "feedback"},
            alias_map={},
            project_id="p1",
        )
        assert result["keywords"] == ["live", "runtime"]
        assert result["_meta"]["provider_mode"] == "live"
        assert runtime.requests and runtime.requests[-1]["stage"] == "query_rewrite"

        served_before = len(runtime.requests)
        old_http = app.state.ai_client
        mock = await http.put("/api/v1/settings", json={"mode": "mock"})
        assert mock.status_code == 200, mock.text
        assert settings.mode == "mock"
        assert isinstance(app.state.ai_client, FakeAiRuntimeClient)
        assert not isinstance(app.state.ai_client, HttpAiRuntimeClient)
        assert app.state.gateway.ai_client is app.state.ai_client
        assert old_http._closed is True

        offline = await app.state.gateway.complete_text_contract(
            "chat_text",
            {"question": "你好"},
            project_id="p1",
        )
        assert offline["text"]
        assert offline["_meta"]["provider_mode"] == "mock"
        assert len(runtime.requests) == served_before
    runtime.close()


async def test_provider_switch_syncs_the_authoritative_provider_id(tmp_path) -> None:
    from app.services.settings_store import load_runtime_settings

    runtime = _FakeRuntimeServer()
    settings = _runtime_settings_for_switch(tmp_path, runtime.url, mode="mock").model_copy(
        update={"ai_runtime_provider_profile_id": "provider-old", "ai_runtime_config_revision": "cfg_old"}
    )
    app = create_app(settings, token="review-token")
    with app.state.db.session() as session:
        session.add(Project(id="p1", name="项目"))
    payload = {**_provider_payload(), "mode": "mock", "config_revision": "cfg_new", "provider_id": "provider-new"}

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)

    assert response.status_code == 200, response.text
    assert settings.llm_provider == "provider-new"
    assert settings.ai_runtime_provider_profile_id == "provider-new"
    assert settings.ai_runtime_config_revision == "cfg_new"

    await app.state.gateway.complete_structured(
        "query_rewrite",
        {"question": "feedback"},
        alias_map={},
        project_id="p1",
    )
    request = app.state.ai_client.requests[-1]
    assert request.provider_profile_id == "provider-new"
    assert request.config_revision == "cfg_new"
    assert not (request.provider_profile_id == "provider-old" and request.config_revision == "cfg_new")

    with app.state.db.session() as session:
        reloaded = Settings(mode="mock", data_dir=tmp_path / "reload", log_dir=tmp_path / "logs")
        load_runtime_settings(session, reloaded)
    assert reloaded.llm_provider == "provider-new"
    assert reloaded.ai_runtime_provider_profile_id == "provider-new"
    assert reloaded.ai_runtime_config_revision == "cfg_new"
    runtime.close()


class _BlockingClient:
    """A runtime client whose only request blocks until the test releases it."""

    def __init__(self, keywords: list[str], revision: str) -> None:
        self.keywords = keywords
        self.revision = revision
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.request: Any = None

    async def health(self) -> dict[str, Any]:
        return {"status": "ready", "revision": self.revision, "capabilities": {"tools": True}}

    async def close(self) -> None:
        self.closed = True

    async def generate(self, request: Any, **_kwargs: Any) -> Any:
        self.request = request
        self.started.set()
        await self.release.wait()
        return fake_structured_result({"keywords": self.keywords}, tool_name="submit_keywords")


async def test_inflight_request_keeps_its_client_and_settings(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings = _runtime_settings_for_switch(tmp_path, "http://127.0.0.1:9", mode="mock").model_copy(
        update={"ai_runtime_provider_profile_id": "provider-old", "ai_runtime_config_revision": "cfg_old"}
    )
    db = Database(settings)
    db.migrate()
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
    first = _BlockingClient(["old", "keywords"], "cfg_old")
    second = _BlockingClient(["new", "keywords"], "cfg_new")
    gateway = ModelGateway(settings, db, "token", ai_client=first)
    try:
        task = asyncio.create_task(
            gateway.complete_structured("query_rewrite", {"question": "q"}, alias_map={}, project_id="p1")
        )
        await asyncio.wait_for(first.started.wait(), timeout=2)
        settings.ai_runtime_provider_profile_id = "provider-new"
        settings.ai_runtime_config_revision = "cfg_new"
        await gateway.replace_runtime(second)
        assert first.request.provider_profile_id == "provider-old"
        assert first.request.config_revision == "cfg_old"
        assert first.closed is False
        first.release.set()
        data = await asyncio.wait_for(task, timeout=2)
        assert data["keywords"] == ["old", "keywords"]
        assert first.closed is True
        assert gateway.ai_client is second
    finally:
        db.dispose()


# ---------------------------------------------------------------------------
# offline runtime: replay authority and mock conformance
# ---------------------------------------------------------------------------


def _offline_runtime(tmp_path, mode: str = "mock") -> tuple[Settings, Database, Any]:
    from app.ai.client import FakeAiRuntimeClient
    from app.main import MockAiRuntimeClient

    settings = Settings(
        mode=mode,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="offline-model",
    )
    db = Database(settings)
    db.migrate()
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
    runtime = MockAiRuntimeClient(settings)
    assert isinstance(runtime, FakeAiRuntimeClient)
    return settings, db, runtime


async def test_replay_missing_fixture_fails_instead_of_falling_back(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path, mode="replay")
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    try:
        with pytest.raises(CoScienceError) as caught:
            await gateway.complete_structured(
                "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p1"
            )
    finally:
        db.dispose()
    assert caught.value.code == "INTERNAL_ERROR"
    assert not (settings.data_dir / "replay" / "query_rewrite.json").exists()


async def test_replay_uses_a_valid_fixture_and_rejects_a_bad_shape(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path, mode="replay")
    replay = settings.data_dir / "replay"
    replay.mkdir(parents=True, exist_ok=True)
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    try:
        (replay / "query_rewrite.json").write_text('{"keywords": ["replay", "answer"]}', encoding="utf-8")
        data = await gateway.complete_structured(
            "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p1"
        )
        assert data["keywords"] == ["replay", "answer"]

        (replay / "query_rewrite.json").write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(CoScienceError) as caught:
            await gateway.complete_structured(
                "query_rewrite", {"question": "feedback"}, alias_map={}, project_id="p1"
            )
        assert caught.value.code == "INTERNAL_ERROR"
    finally:
        db.dispose()


def test_mock_paper_card_and_matrix_fixtures_use_contract_enums() -> None:
    from app.ai.contracts import MATRIX_COMPARABILITY, STATEMENT_TYPES
    from app.llm import mock_responses

    card = mock_responses.paper_card(
        {
            "document_id": "doc1",
            "paper_no": "P1",
            "title": "P1",
            "evidence": [{"alias": "E1", "text": "96 名参与者。"}],
        }
    )
    assert len(card["summary_sentences"]) == 5
    for sentence in card["summary_sentences"]:
        assert sentence["statement_type"] in STATEMENT_TYPES
        assert isinstance(sentence["verification_note"], str)

    matrix = mock_responses.matrix(
        {
            "documents": [
                {
                    "document_id": "doc1",
                    "paper_no": "P1",
                    "evidence": [{"alias": "E1", "text": "结论一。", "source": "text"}],
                },
                {
                    "document_id": "doc2",
                    "paper_no": "P2",
                    "evidence": [{"alias": "E2", "text": "结论二。", "source": "text"}],
                },
            ],
            "dimensions": [
                {"key": "main_conclusion", "label": "主要结论", "source": "text"},
                {"key": "theory_method", "label": "理论与方法", "source": "text"},
            ],
        }
    )
    assert matrix["groups"], "the new matrix diff contract requires groups"
    assert matrix["groups"] == matrix["difference_groups"]
    for group in matrix["groups"]:
        assert group["comparability"] in MATRIX_COMPARABILITY
        assert group["relation"] == "genuine_difference"


async def test_mock_fake_quote_is_rejected_by_l2(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path)
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    payload = {
        "question": "q",
        "evidence": [{"alias": "E1", "document_id": "doc1", "text": "证据原文。"}],
    }
    try:
        with pytest.raises(CoScienceError) as caught:
            await gateway.run_agent(
                "chat",
                payload,
                alias_map={"E1": "ev1"},
                project_id="p1",
                stream=True,
                fault="fake_quote",
            )
    finally:
        db.dispose()
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    violations = caught.value.detail.get("violations") or []
    rejected = {field for item in violations for field in item.get("fields", [])}
    assert {"quote", "page"} <= rejected


async def test_mock_normal_answer_adapts_harmless_legacy_fields(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path)
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    payload = {
        "question": "q",
        "evidence": [{"alias": "E1", "document_id": "doc1", "text": "证据原文。"}],
    }
    try:
        data = await gateway.run_agent(
            "chat",
            payload,
            alias_map={"E1": "ev1"},
            project_id="p1",
            stream=True,
        )
    finally:
        db.dispose()
    assert data["answer_status"] == "answered"
    assert data["statements"] and data["statements"][0]["verification_note"] == ""
    assert "schema_version" not in data and "used_document_ids" not in data


async def test_mock_invalid_json_fault_is_a_runtime_error(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path)
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    try:
        with pytest.raises(CoScienceError) as caught:
            await gateway.complete_structured(
                "query_rewrite",
                {"question": "feedback"},
                alias_map={},
                project_id="p1",
                fault="invalid_json",
            )
    finally:
        db.dispose()
    assert caught.value.code == "MODEL_SCHEMA_VIOLATION"
    assert caught.value.detail["reason"] == "invalid_json"


class _GatedRuntime:
    """A runtime whose health probe can be held open by the test."""

    mode: str | None = None

    def __init__(self, *, revision: str, tools: bool) -> None:
        self.revision = revision
        self.tools = tools
        self.health_started = asyncio.Event()
        self.health_release = asyncio.Event()
        self.requests: list[Any] = []
        self.closed = False

    async def health(self) -> dict[str, Any]:
        self.health_started.set()
        await self.health_release.wait()
        return {
            "status": "ready",
            "revision": self.revision,
            "model": "gated-model",
            "capabilities": {"tools": self.tools, "strict_json_schema": False},
        }

    async def close(self) -> None:
        self.closed = True

    async def generate(self, request: Any, **_kwargs: Any) -> Any:
        self.requests.append(request)
        return fake_structured_result(
            {"answer_status": "answered", "statements": [], "uncertainties": []},
            tool_name="submit_answer",
        )


class _GatedFakeRuntime(_GatedRuntime, FakeAiRuntimeClient):
    """The mock/replay generation: still a FakeAiRuntimeClient."""

    def __init__(self, *, revision: str, tools: bool) -> None:
        FakeAiRuntimeClient.__init__(self, mode="mock")
        _GatedRuntime.__init__(self, revision=revision, tools=tools)


def _gated(kind: str, *, revision: str, tools: bool) -> _GatedRuntime:
    if kind == "mock":
        return _GatedFakeRuntime(revision=revision, tools=tools)
    return _GatedRuntime(revision=revision, tools=tools)


@pytest.mark.parametrize(("old_kind", "new_kind"), [("mock", "live"), ("live", "mock")])
async def test_health_preflight_race_binds_one_generation(tmp_path, old_kind, new_kind) -> None:
    from app.llm.gateway import ModelGateway

    settings = Settings(
        mode="mock",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_model="old-model",
        llm_provider="provider-old",
    ).model_copy(update={"ai_runtime_provider_profile_id": "provider-old", "ai_runtime_config_revision": "cfg_old"})
    db = Database(settings)
    db.migrate()
    with db.session() as session:
        session.add(Project(id="p1", name="项目"))
    first = _gated(old_kind, revision="cfg_old", tools=False)
    second = _gated(new_kind, revision="cfg_new", tools=True)
    second.health_release.set()  # the new generation's health answers immediately
    gateway = ModelGateway(settings, db, "token", ai_client=first)
    old_handle = gateway._handle
    assert old_handle is not None
    payload = {"question": "q", "evidence": [{"alias": "E1", "text": "证据原文。"}]}
    try:
        task = asyncio.create_task(
            gateway.run_agent(
                "chat",
                payload,
                alias_map={"E1": "ev1"},
                project_id="p1",
                stream=True,
                on_tool_delta=lambda _delta: None,
            )
        )
        await asyncio.wait_for(first.health_started.wait(), timeout=2)

        # The old health probe is still pending; switch generations now.
        settings.llm_model = "new-model"
        settings.llm_provider = "provider-new"
        settings.ai_runtime_provider_profile_id = "provider-new"
        settings.ai_runtime_config_revision = "cfg_new"
        await gateway.replace_runtime(second, settings)
        assert gateway.ai_client is second
        assert first.closed is False, "a client with a health probe in flight must not be retired"
        assert second.requests == []
        # The new generation's own health describes it; the pending old answer
        # must not have leaked into it.
        assert gateway.capabilities.get("tools") is True
        assert gateway._handle is not None and gateway._handle.capabilities_revision == "cfg_new"

        first.health_release.set()
        data = await asyncio.wait_for(task, timeout=2)
        assert data["answer_status"] == "answered"
        assert [request.model for request in first.requests] == ["old-model"]
        assert first.requests[0].provider_profile_id == "provider-old"
        assert first.requests[0].config_revision == "cfg_old"
        assert second.requests == [], "the in-flight request must stay on its own generation"
        assert data["_meta"]["config_revision"] == "cfg_old"
        assert data["_meta"]["provider_mode"] == ("mock" if old_kind == "mock" else "live")
        # The old health was applied to the old handle only, and the old client
        # closes after its last request returns.
        assert old_handle.capabilities.get("tools") is False
        assert old_handle.capabilities_revision == "cfg_old"
        assert gateway.capabilities.get("tools") is True
        assert first.closed is True
        assert second.closed is False

        follow = await asyncio.wait_for(
            gateway.run_agent(
                "chat",
                payload,
                alias_map={"E1": "ev1"},
                project_id="p1",
                stream=True,
                on_tool_delta=lambda _delta: None,
            ),
            timeout=2,
        )
        assert follow["answer_status"] == "answered"
        assert [request.model for request in second.requests] == ["new-model"]
        assert second.requests[0].provider_profile_id == "provider-new"
        assert second.requests[0].config_revision == "cfg_new"
        assert follow["_meta"]["provider_mode"] == ("mock" if new_kind == "mock" else "live")
    finally:
        db.dispose()


async def test_pending_health_probe_is_never_closed_by_a_swap(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs").model_copy(
        update={"ai_runtime_config_revision": "cfg_old"}
    )
    db = Database(settings)
    db.migrate()
    first = _gated("mock", revision="cfg_old", tools=True)
    second = _gated("mock", revision="cfg_new", tools=True)
    second.health_release.set()
    gateway = ModelGateway(settings, db, "token", ai_client=first)
    try:
        refresh = asyncio.create_task(gateway.refresh_runtime())
        await asyncio.wait_for(first.health_started.wait(), timeout=2)
        settings.ai_runtime_config_revision = "cfg_new"
        await gateway.replace_runtime(second, settings)
        assert first.closed is False, "a probe in flight must keep its client alive"
        first.health_release.set()
        snapshot = await asyncio.wait_for(refresh, timeout=2)
        # The stale answer was discarded and the new generation was probed.
        assert snapshot["revision"] == "cfg_new"
        assert first.closed is True
    finally:
        db.dispose()


def test_mock_card_fields_group_wraps_only_the_requested_fields() -> None:
    from app.llm import mock_responses

    base = {
        "document_id": "doc1",
        "paper_no": "P1",
        "title": "P1",
        "evidence": [{"alias": "E1", "text": "96 名参与者。", "document_id": "doc1"}],
    }
    card = mock_responses.paper_card(
        {**base, "group": {"kind": "fields", "keys": ["methods", "main_results"], "document_ids": ["doc1"]}}
    )
    assert card["document_id"] == "doc1"
    assert set(card["fields"]) == {"methods", "main_results"}
    assert card["fields"]["methods"] and "text" in card["fields"]["methods"][0]

    summary = mock_responses.paper_card({**base, "group": {"kind": "summary", "document_ids": ["doc1"]}})
    assert summary["summary_sentences"] and "fields" not in summary


async def test_mock_card_fields_group_passes_the_contract(tmp_path) -> None:
    from app.llm.gateway import ModelGateway

    settings, db, runtime = _offline_runtime(tmp_path)
    gateway = ModelGateway(settings, db, "token", ai_client=runtime)
    payload = {
        "document_id": "doc1",
        "paper_no": "P1",
        "title": "P1",
        "evidence": [{"alias": "E1", "text": "96 名参与者。", "document_id": "doc1"}],
        "group": {"kind": "fields", "keys": ["methods"], "document_ids": ["doc1"]},
    }
    try:
        data = await gateway.complete_structured(
            "paper_card",
            payload,
            alias_map={"E1": "ev1"},
            project_id="p1",
        )
    finally:
        db.dispose()
    assert data["document_id"] == "doc1"
    assert set(data["fields"]) == {"methods"}
    assert data["fields"]["methods"]
    assert data["fields"]["methods"][0]["statement_type"] == "direct"
