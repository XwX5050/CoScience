"""HTTP and first-round cross-domain handoff regressions.

These tests lock the contracts that span router modules: the analyze deadline
budget, turn event URLs, UTC project serialisation, settings mode validation,
the central error catalog and Mock-stub startup gating.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import subprocess
import sys

import httpx
import pytest

from app.config import Settings
from tests.conftest import import_corpus

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _new_project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# analyze: deadline_seconds only checks the integer type, never a minimum
# ---------------------------------------------------------------------------
def test_analyze_accepts_negative_deadline_budget(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project = _new_project(client, "负预算 HTTP 项目")
    imported = import_corpus(client, project["id"], corpus[:1])
    document_ids = [item["document_id"] for item in imported["files"]]
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"document_ids": document_ids, "deadline_seconds": -1},
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["task_id"].startswith("task_")
    assert payload["events_url"] == f"/api/v1/events?project_id={project['id']}&cursor=0"


@pytest.mark.parametrize("value", [1.5, "abc", True])
def test_analyze_rejects_non_integer_deadline_budget(client: httpx.Client, value: object) -> None:
    project = _new_project(client, f"非法预算 HTTP 项目 {value!r}")
    response = client.post(
        f"/api/v1/projects/{project['id']}/analyze",
        json={"deadline_seconds": value},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# create_turn: events_url uses the resolved project; internal key is consumed
# ---------------------------------------------------------------------------
def test_create_turn_uses_resolved_project_for_events_url(client: httpx.Client) -> None:
    project = _new_project(client, "Turn 事件流项目")
    conversation = client.post("/api/v1/conversations", json={"project_id": project["id"]})
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    response = client.post(
        f"/api/v1/conversations/{conversation_id}/turns",
        json={"question": "这个项目的核心研究问题是什么？"},
    )
    assert response.status_code == 202, response.text
    body = response.json()

    assert body["events_url"] == f"/api/v1/events?project_id={project['id']}&cursor=0"
    assert "project_id" not in body
    assert set(body) == {
        "turn_id",
        "run_id",
        "message_id",
        "user_message_id",
        "conversation_id",
        "events_url",
    }


# ---------------------------------------------------------------------------
# projects: every timestamp is explicit UTC with a Z suffix
# ---------------------------------------------------------------------------
def test_project_timestamps_are_utc_z_on_create_and_read_back(client: httpx.Client) -> None:
    created = _new_project(client, "UTC 序列化项目")
    for key in ("created_at", "updated_at"):
        assert created[key].endswith("Z"), created
        parsed = dt.datetime.fromisoformat(created[key].replace("Z", "+00:00"))
        assert parsed.utcoffset() == dt.timedelta(0)

    fetched = client.get(f"/api/v1/projects/{created['id']}")
    assert fetched.status_code == 200, fetched.text
    detail = fetched.json()
    assert detail["created_at"].endswith("Z")
    assert detail["updated_at"].endswith("Z")
    assert set(detail) == {
        "id",
        "name",
        "research_direction",
        "research_question",
        "purpose",
        "status",
        "schema_version",
        "created_at",
        "updated_at",
        "documents",
        "matrix",
    }

    listed = client.get("/api/v1/projects")
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == created["id"])
    assert row["created_at"].endswith("Z")
    assert row["updated_at"].endswith("Z")


# ---------------------------------------------------------------------------
# settings: mode reuses settings_store.validate_mode for every JSON type
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", [["mock"], {"mode": "mock"}, 7, None, "bogus"])
def test_put_settings_rejects_invalid_mode_with_422(client: httpx.Client, mode: object) -> None:
    before = client.get("/api/v1/settings")
    assert before.status_code == 200, before.text

    response = client.put("/api/v1/settings", json={"mode": mode})
    assert response.status_code == 422, response.text
    problem = response.json()
    assert problem["code"] == "VALIDATION_FAILED"
    assert "模式" in problem["message"]

    after = client.get("/api/v1/settings")
    assert after.status_code == 200, after.text
    assert after.json()["mode"] == before.json()["mode"]


def test_put_settings_accepts_valid_mode_and_keeps_response_shape(client: httpx.Client) -> None:
    response = client.put("/api/v1/settings", json={"mode": "mock"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "mock"
    assert {"mode", "live_configured", "key_configured", "model_id", "llm_model"} <= set(body)


# ---------------------------------------------------------------------------
# MODEL_REQUEST_REJECTED lives in the shared error catalog, not in transport
# ---------------------------------------------------------------------------
def test_model_request_rejected_is_defined_by_errors_catalog_alone() -> None:
    script = (
        "from app.errors import ERROR_CATALOG\n"
        "status, message, retryable = ERROR_CATALOG['MODEL_REQUEST_REJECTED']\n"
        "assert (status, retryable) == (422, False), (status, retryable)\n"
        "assert message\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=SERVER_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_provider_rejection_keeps_model_request_rejected_mapping() -> None:
    from app.ai.errors import AiRuntimeError, map_runtime_error
    from app.errors import ERROR_CATALOG

    status, message, retryable = ERROR_CATALOG["MODEL_REQUEST_REJECTED"]
    assert status == 422
    assert retryable is False
    assert message

    error = map_runtime_error(
        AiRuntimeError(
            "PROVIDER_REJECTED",
            detail={"provider_message": "Invalid request"},
            request_attempted=True,
            provider_status=400,
        )
    )
    assert error.code == "MODEL_REQUEST_REJECTED"
    assert error.http_status == 422
    assert error.retryable is False
    assert error.detail["runtime_code"] == "PROVIDER_REJECTED"
    # Provider text is never echoed into the user-visible problem.
    assert "Invalid request" not in error.message


# ---------------------------------------------------------------------------
# Mock stub mounting and startup validation
# ---------------------------------------------------------------------------
def test_default_configuration_keeps_mock_stub_enabled() -> None:
    assert Settings.model_fields["mode"].default == "mock"
    assert Settings.model_fields["mock_stub_enabled"].default is True


def test_default_configuration_mounts_mock_router(client: httpx.Client) -> None:
    response = client.get("/mock/v1/models")
    assert response.status_code == 200, response.text
    assert response.json()["data"][0]["id"] == "coscience-mock-1"


def test_stub_gating_follows_persisted_runtime_mode(tmp_path: pathlib.Path) -> None:
    from app.db import Database
    from app.main import create_app
    from app.models import Setting
    from app.services.settings_store import KEY

    settings = Settings(
        mode="mock",
        mock_stub_enabled=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/v1",
        llm_api_key="test-key",
        llm_model="test-model",
    )
    db = Database(settings)
    db.migrate()
    with db.session() as session:
        session.add(Setting(key=KEY, value_json={"mode": "live"}))
    db.dispose()

    app = create_app(settings, token="persisted-mode-token")
    assert settings.mode == "live"
    assert "/mock/v1/models" not in set(app.openapi()["paths"])


def test_mock_mode_with_stub_disabled_fails_fast(tmp_path: pathlib.Path) -> None:
    from app.main import create_app

    settings = Settings(
        mode="mock",
        mock_stub_enabled=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )
    with pytest.raises(RuntimeError, match="mock_stub_enabled"):
        create_app(settings, token="disabled-mock-token")


def _live_app(tmp_path: pathlib.Path):
    from app.main import create_app

    settings = Settings(
        mode="live",
        mock_stub_enabled=False,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:9/v1",
        llm_api_key="test-key",
        llm_model="test-model",
    )
    return create_app(settings, token="disabled-mock-token")


def test_live_mode_with_stub_disabled_does_not_mount_mock_router(tmp_path: pathlib.Path) -> None:
    app = _live_app(tmp_path)
    paths = set(app.openapi()["paths"])
    assert "/mock/v1/chat/completions" not in paths
    assert "/mock/v1/models" not in paths
    assert "/api/v1/projects" in paths


async def test_live_mode_with_stub_disabled_keeps_handshake_and_cors(tmp_path: pathlib.Path) -> None:
    app = _live_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        denied = await http.get("/api/v1/projects")
        assert denied.status_code == 401, denied.text
        assert denied.json()["code"] == "SIDECAR_UNAUTHORIZED"

        allowed = await http.get("/api/v1/projects", headers={"X-CoScience-Token": "disabled-mock-token"})
        assert allowed.status_code == 200, allowed.text

        preflight = await http.options(
            "/api/v1/projects",
            headers={
                "Origin": "tauri://localhost",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-coscience-token",
            },
        )
        assert preflight.status_code in (200, 204), preflight.text
        assert preflight.headers.get("access-control-allow-origin") == "tauri://localhost"

        mock = await http.get("/mock/v1/models", headers={"X-CoScience-Token": "disabled-mock-token"})
        assert mock.status_code == 404, mock.text
