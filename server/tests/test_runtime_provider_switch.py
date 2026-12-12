"""Provider switch: only non-secret metadata crosses the Python boundary.

The desktop injects the provider key and custom headers into the local AI
runtime; Python stores the public half (provider id, protocol, model, reasoning
effort, config revision) and reports the runtime's own health snapshot.
"""

from __future__ import annotations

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
    settings = _runtime_settings(tmp_path, mode="mock")
    app = create_app(settings, token="review-token")

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=_provider_payload())
        view = await http.get("/api/v1/settings")

    assert response.status_code == 200, response.text
    assert settings.llm_api_key == ""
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
        llm_api_key="",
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
    with pytest.raises(CoScienceError) as excinfo:
        app.state.gateway.resolve_target()
    assert excinfo.value.code == "MODEL_AUTH_FAILED"


async def test_live_only_desktop_rejects_mock_hot_apply(tmp_path) -> None:
    settings = Settings(
        mode="live",
        allow_mock=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="https://api.deepseek.com",
        llm_model="deepseek-flash",
        llm_api_key="",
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
