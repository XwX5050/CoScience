from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.llm.adapters import AdapterResponse
from app.llm.gateway import ModelGateway
from app.main import create_app
from app.models import Base, Project, Setting
from app.services.settings_store import KEY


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
        "headers": {"x-opencode-session": "resolved-session"},
        "reasoning_effort": "max",
        "api_key": "canary-secret-key",
    }


async def test_provider_hot_apply_updates_full_runtime_without_persisting_secrets(tmp_path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    app = create_app(settings, token="review-token")
    payload = _provider_payload()

    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)

    assert response.status_code == 200, response.text
    assert "canary-secret-key" not in response.text
    assert "resolved-session" not in response.text
    assert app.state.gateway.settings is settings
    assert settings.llm_provider == "opencode-go"
    assert settings.llm_protocol == "openai-responses"
    assert settings.llm_headers == {"x-opencode-session": "resolved-session"}
    assert settings.llm_reasoning_effort == "max"
    assert settings.llm_api_key == "canary-secret-key"
    assert settings.llm_model == "deepseek-v4.1-flash"
    with app.state.db.session() as session:
        stored = session.get(Setting, KEY).value_json
    assert stored == {
        "mode": "live",
        "base_url": payload["base_url"],
        "model": payload["model"],
    }
    assert "canary-secret-key" not in str(stored)
    assert "resolved-session" not in str(stored)
    log_text = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "logs").glob("*") if path.is_file())
    assert "canary-secret-key" not in log_text
    assert "resolved-session" not in log_text


@pytest.mark.parametrize(
    ("field", "value"),
    [("headers", ["not-an-object"]), ("reasoning_effort", "extreme"), ("protocol", "unsupported")],
)
async def test_provider_hot_apply_rejects_invalid_values_without_mutation(tmp_path, field, value) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    app = create_app(settings, token="review-token")
    before = (
        settings.mode,
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_protocol,
        settings.llm_reasoning_effort,
        settings.llm_headers,
        settings.llm_api_key,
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
        settings.llm_headers,
        settings.llm_api_key,
    )
    assert after == before
    with app.state.db.session() as session:
        assert session.get(Setting, KEY) is None


async def test_gateway_uses_one_settings_snapshot_for_a_complete_call(tmp_path, monkeypatch) -> None:
    settings = Settings(
        mode="live",
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="https://old.example/v1",
        llm_api_key="old-secret",
        llm_model="old-model",
        llm_headers={"x-provider": "old-header"},
    )
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_snapshot", name="Snapshot"))
    gateway = ModelGateway(settings, db, "review-token")
    captured = {}

    class MutatingAdapter:
        def __init__(self, adapter_settings, token, *, mode, base_url) -> None:
            captured["adapter_settings"] = adapter_settings.model_copy(deep=True)
            captured["mode"] = mode
            captured["base_url"] = base_url
            settings.llm_model = "new-model"
            settings.llm_api_key = "new-secret"
            settings.llm_headers = {"x-provider": "new-header"}

        async def complete(self, messages, model, **kwargs) -> AdapterResponse:
            captured["request_model"] = model
            return AdapterResponse(content='{"ok": true}', model_id=model)

    monkeypatch.setattr("app.llm.gateway.OpenAICompatAdapter", MutatingAdapter)
    try:
        result = await gateway.complete_json(
            stage="question",
            payload={"question": "snapshot"},
            alias_map={},
            project_id="prj_snapshot",
        )
    finally:
        db.dispose()

    assert captured["adapter_settings"].llm_model == "old-model"
    assert captured["adapter_settings"].llm_api_key == "old-secret"
    assert captured["adapter_settings"].llm_headers == {"x-provider": "old-header"}
    assert captured["request_model"] == "old-model"
    assert captured["base_url"] == "https://old.example/v1"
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
    assert response.json()["mode"] == "live"
    assert response.json()["live_configured"] is False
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
    )
    app = create_app(settings, token="review-token")
    payload = {
        **_provider_payload(),
        "provider_id": "mock",
        "mode": "mock",
        "protocol": "openai-chat",
        "base_url": "http://127.0.0.1:8765/mock/v1",
        "model": "coscience-mock-1",
        "headers": {},
        "reasoning_effort": "",
        "api_key": "",
    }
    async with _http(app) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)
    assert response.status_code == 422, response.text
    assert settings.mode == "live"
    assert settings.llm_model == "deepseek-flash"
    with app.state.db.session() as session:
        assert session.get(Setting, KEY) is None
