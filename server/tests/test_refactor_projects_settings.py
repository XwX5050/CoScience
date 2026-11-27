"""Focused regressions for the projects/settings/validity refactor domain.

Covers whitespace-only project patches, project input validation, runtime
settings URL/model validation and timezone-safe project timestamps.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import delete, func, select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.models import Artifact, Document, Matrix, PaperCard, Project, ResearchProfile, Revision, Setting
from app.services import projects as projects_service
from app.services import validity
from app.services.settings_store import KEY, load_runtime_settings, save_runtime_settings


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def _new_project(db: Database, name: str = "项目 A") -> str:
    with db.session() as session:
        project = projects_service.create_project(
            session,
            name=name,
            research_direction="方向 A",
            research_question="问题 A",
            purpose="目的 A",
        )
        return project.id


def _seed_artifacts(db: Database, project_id: str) -> dict[str, str]:
    with db.session() as session:
        document = Document(
            id=new_id("doc"),
            project_id=project_id,
            paper_no="P1",
            title="论文",
            file_sha256="a" * 64,
            file_size=1,
            stored_path="/tmp/paper.pdf",
            page_count=1,
        )
        session.add(document)
        session.flush()
        card = PaperCard(id=new_id("pc"), project_id=project_id, document_id=document.id, artifact_version=1, is_current=True)
        matrix = Matrix(id=new_id("mx"), project_id=project_id, is_current=True, status="complete")
        artifact = Artifact(id=new_id("art"), project_id=project_id, kind="materials", is_current=True)
        session.add_all([card, matrix, artifact])
        session.flush()
        return {"card": card.id, "matrix": matrix.id, "artifact": artifact.id}


# --------------------------------------------------------------------------
# project PATCH: whitespace-only differences are no-ops
# --------------------------------------------------------------------------
def test_patch_whitespace_only_profile_fields_keep_profile_and_artifacts(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    ids = _seed_artifacts(db, project_id)

    with db.session() as session:
        result = projects_service.update_project(
            session,
            project_id,
            {
                "research_direction": "  方向 A  ",
                "research_question": "\t问题 A\n",
                "purpose": " 目的 A ",
            },
        )
        assert result["changed"] == []
        assert not result.get("previous")
        assert result.get("invalidated_cards", 0) == 0
        assert session.scalar(select(func.count()).select_from(ResearchProfile)) == 1
        assert session.get(PaperCard, ids["card"]).is_current is True
        assert session.get(Matrix, ids["matrix"]).is_current is True
        assert session.get(Artifact, ids["artifact"]).is_current is True


def test_patch_whitespace_only_name_is_noop(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)

    with db.session() as session:
        result = projects_service.update_project(session, project_id, {"name": "  项目 A  "})
        assert result["changed"] == []
        assert not result.get("previous")
        project = session.get(Project, project_id)
        assert project.name == "项目 A"


def test_patch_whitespace_only_matches_legacy_untrimmed_stored_value(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        session.get(Project, project_id).research_direction = " 方向 A "
    with db.session() as session:
        result = projects_service.update_project(session, project_id, {"research_direction": "方向 A"})
        assert result["changed"] == []
        assert session.scalar(select(func.count()).select_from(ResearchProfile)) == 1


def test_name_only_change_does_not_touch_profile_or_artifacts(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    ids = _seed_artifacts(db, project_id)

    with db.session() as session:
        result = projects_service.update_project(session, project_id, {"name": " 新名称 "})
        assert result["changed"] == ["name"]
        assert result["previous"] == {"name": "项目 A"}
        assert session.scalar(select(func.count()).select_from(ResearchProfile)) == 1
        assert session.get(PaperCard, ids["card"]).is_current is True
        assert session.get(Project, project_id).name == "新名称"


def test_api_patch_whitespace_only_is_noop(client, live_server) -> None:
    created = client.post(
        "/api/v1/projects",
        json={
            "name": "API 空白项目",
            "research_direction": "方向 B",
            "research_question": "问题 B",
            "purpose": "目的 B",
        },
    )
    assert created.status_code == 201, created.text
    project = created.json()
    response = client.patch(
        f"/api/v1/projects/{project['id']}",
        json={
            "name": "  API 空白项目  ",
            "research_direction": "方向 B ",
            "research_question": " 问题 B",
            "purpose": "目的 B\n",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] == []
    assert "previous" not in body
    assert client.get(f"/api/v1/projects/{project['id']}").json()["name"] == "API 空白项目"
    with live_server["app"].state.db.session() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(ResearchProfile)
                .where(ResearchProfile.project_id == project["id"])
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(Revision)
                .where(Revision.project_id == project["id"])
            )
            == 0
        )


def test_api_create_project_with_non_string_name_is_problem_json(client) -> None:
    response = client.post("/api/v1/projects", json={"name": 123})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["message"]


def test_real_profile_change_creates_version_and_invalidates(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    ids = _seed_artifacts(db, project_id)

    with db.session() as session:
        result = projects_service.update_project(session, project_id, {"research_direction": "真正的新方向"})
        assert result["changed"] == ["research_direction"]
        assert result["invalidated_cards"] == 1
        profiles = list(
            session.execute(
                select(ResearchProfile)
                .where(ResearchProfile.project_id == project_id)
                .order_by(ResearchProfile.version)
            ).scalars()
        )
        assert [profile.version for profile in profiles] == [1, 2]
        assert [profile.is_current for profile in profiles] == [False, True]
        assert session.get(PaperCard, ids["card"]).is_current is False
        matrix = session.get(Matrix, ids["matrix"])
        assert matrix.is_current is False
        assert matrix.status == "stale"
        assert session.get(Artifact, ids["artifact"]).is_current is False


# --------------------------------------------------------------------------
# project create/patch input validation
# --------------------------------------------------------------------------
@pytest.mark.parametrize("bad_name", [None, 123, ["项目"], "", "   "])
def test_create_project_rejects_non_string_or_blank_name(runtime, bad_name) -> None:
    db, _settings = runtime
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            projects_service.create_project(session, name=bad_name)
        assert excinfo.value.code == "VALIDATION_FAILED"
        assert session.scalar(select(func.count()).select_from(Project)) == 0


def test_create_project_rejects_non_string_profile_field(runtime) -> None:
    db, _settings = runtime
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            projects_service.create_project(session, name="项目", research_direction=42)
        assert excinfo.value.code == "VALIDATION_FAILED"
        assert session.scalar(select(func.count()).select_from(Project)) == 0


@pytest.mark.parametrize("bad_name", [None, 123, ["项目"], "", "   "])
def test_patch_rejects_non_string_or_blank_name_without_mutating(runtime, bad_name) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            projects_service.update_project(session, project_id, {"name": bad_name})
        assert excinfo.value.code == "VALIDATION_FAILED"
        assert session.get(Project, project_id).name == "项目 A"
        assert session.scalar(select(func.count()).select_from(ResearchProfile)) == 1


def test_patch_rejects_non_string_profile_field(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            projects_service.update_project(session, project_id, {"research_direction": 42})
        assert excinfo.value.code == "VALIDATION_FAILED"
        project = session.get(Project, project_id)
        assert project.research_direction == "方向 A"
        assert session.scalar(select(func.count()).select_from(ResearchProfile)) == 1


def test_create_project_still_seeds_profile_and_default_template(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        profile = session.execute(
            select(ResearchProfile).where(ResearchProfile.project_id == project_id)
        ).scalar_one()
        assert profile.version == 1
        assert profile.is_current is True
        assert profile.direction_hash == validity.research_profile_hash("方向 A", "问题 A", "目的 A")
        from app.models import Template

        template = session.execute(select(Template).where(Template.project_id == project_id)).scalar_one()
        assert template.version == 1
        assert template.is_active is True
        assert template.fields_json


# --------------------------------------------------------------------------
# runtime settings validation
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://",
        "https:///v1",
        "http://user:secret@example.com/v1",
        "http://@example.com/v1",
        "ftp://example.com/v1",
        "http://exa mple.com/v1",
        "http://example.com:bad/v1",
        123,
        ["https://example.com/v1"],
    ],
)
def test_save_runtime_settings_rejects_invalid_base_url(runtime, bad_url) -> None:
    db, settings = runtime
    original = settings.llm_base_url
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            save_runtime_settings(session, settings, base_url=bad_url)
        assert excinfo.value.code == "VALIDATION_FAILED"
        assert session.get(Setting, KEY) is None
    assert settings.llm_base_url == original


@pytest.mark.parametrize("bad_model", ["", "   ", 123, ["model"]])
def test_save_runtime_settings_rejects_invalid_model(runtime, bad_model) -> None:
    db, settings = runtime
    original = settings.llm_model
    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            save_runtime_settings(session, settings, model=bad_model)
        assert excinfo.value.code == "VALIDATION_FAILED"
        assert session.get(Setting, KEY) is None
    assert settings.llm_model == original


def test_save_runtime_settings_validates_before_mutating_settings(runtime) -> None:
    db, settings = runtime
    original = (settings.mode, settings.llm_base_url, settings.llm_model)
    with db.session() as session:
        with pytest.raises(CoScienceError):
            save_runtime_settings(session, settings, mode="replay", base_url="http://", model="new-model")
        assert session.get(Setting, KEY) is None
    assert (settings.mode, settings.llm_base_url, settings.llm_model) == original


def test_save_runtime_settings_normalizes_valid_values(runtime) -> None:
    db, settings = runtime
    with db.session() as session:
        save_runtime_settings(
            session,
            settings,
            mode="mock",
            base_url=" https://api.example.com/v1/ ",
            model=" model-1 ",
        )
    assert settings.llm_base_url == "https://api.example.com/v1"
    assert settings.llm_model == "model-1"

    reloaded = Settings(mode="mock", data_dir=settings.data_dir, log_dir=settings.log_dir)
    with db.session() as session:
        loaded = load_runtime_settings(session, reloaded)
    assert loaded["base_url"] == "https://api.example.com/v1"
    assert reloaded.llm_model == "model-1"


def test_load_runtime_settings_ignores_invalid_stored_values(runtime) -> None:
    db, _settings = runtime
    with db.session() as session:
        session.add(Setting(key=KEY, value_json={"base_url": "http://", "model": "   ", "mode": "bogus"}))
    reloaded = Settings(mode="mock", data_dir=db.settings.data_dir, log_dir=db.settings.log_dir)
    original = (reloaded.mode, reloaded.llm_base_url, reloaded.llm_model)
    with db.session() as session:
        loaded = load_runtime_settings(session, reloaded)
    assert (reloaded.mode, reloaded.llm_base_url, reloaded.llm_model) == original
    assert loaded["base_url"] == original[1]
    assert loaded["model"] == original[2]


def test_save_runtime_settings_drops_legacy_invalid_stored_values(runtime) -> None:
    db, settings = runtime
    original_base_url = settings.llm_base_url
    with db.session() as session:
        session.add(Setting(key=KEY, value_json={"base_url": "http:", "model": "   ", "mode": "bogus"}))
    with db.session() as session:
        saved = save_runtime_settings(session, settings, mode="mock")
        row = session.get(Setting, KEY)
        assert "base_url" not in row.value_json
        assert "model" not in row.value_json
        assert row.value_json["mode"] == "mock"
    assert not saved.get("base_url")
    assert settings.llm_base_url == original_base_url


def test_settings_api_put_survives_legacy_invalid_row(client, live_server) -> None:
    db = live_server["app"].state.db
    original_base_url = live_server["settings"].llm_base_url
    with db.session() as session:
        row = session.get(Setting, KEY)
        snapshot = dict(row.value_json or {}) if row else None
    with db.session() as session:
        row = session.get(Setting, KEY)
        if row is None:
            row = Setting(key=KEY, value_json={})
            session.add(row)
        row.value_json = {"base_url": "http:", "model": "   "}
    try:
        response = client.put("/api/v1/settings", json={"mode": "mock"})
        assert response.status_code == 200, response.text
        assert response.json()["llm_base_url"] == original_base_url
    finally:
        with db.session() as session:
            row = session.get(Setting, KEY)
            if snapshot is None:
                if row is not None:
                    session.delete(row)
            elif row is not None:
                row.value_json = snapshot


def test_settings_api_rejects_invalid_values_without_persisting(client, live_server) -> None:
    settings = live_server["settings"]
    original = (settings.mode, settings.llm_base_url, settings.llm_model)
    db = live_server["app"].state.db
    try:
        bad_url = client.put("/api/v1/settings", json={"llm_base_url": "http://"})
        assert bad_url.status_code == 422, bad_url.text
        assert bad_url.json()["code"] == "VALIDATION_FAILED"

        bad_model = client.put("/api/v1/settings", json={"llm_model": 123})
        assert bad_model.status_code == 422, bad_model.text
        assert bad_model.json()["code"] == "VALIDATION_FAILED"

        still_ok = client.put("/api/v1/settings", json={})
        assert still_ok.status_code == 200, still_ok.text
        assert (settings.mode, settings.llm_base_url, settings.llm_model) == original

        with db.session() as session:
            row = session.get(Setting, KEY)
            stored = dict(row.value_json or {}) if row else {}
        assert stored.get("base_url") != "http://"
        assert stored.get("model") != ""
    finally:
        settings.mode, settings.llm_base_url, settings.llm_model = original
        with db.session() as session:
            row = session.get(Setting, KEY)
            if row is not None:
                value = dict(row.value_json or {})
                if value.get("base_url") == "http://":
                    value.pop("base_url", None)
                row.value_json = value


# --------------------------------------------------------------------------
# UTC serialization and bootstrap query bound
# --------------------------------------------------------------------------
def test_isoformat_utc_handles_naive_and_offset_datetimes() -> None:
    from app.services.datetimes import isoformat_utc

    assert isoformat_utc(None) is None
    assert isoformat_utc(dt.datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05Z"
    plus_eight = dt.datetime(2026, 1, 2, 11, 4, 5, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    assert isoformat_utc(plus_eight) == "2026-01-02T03:04:05Z"
    already_utc = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
    assert isoformat_utc(already_utc) == "2026-01-02T03:04:05Z"


def test_bootstrap_project_created_at_is_aware_utc(runtime) -> None:
    db, _settings = runtime
    _new_project(db)
    with db.session() as session:
        session.expire_all()
        payload = projects_service.bootstrap(session, "mock", False)
        project = session.get(Project, payload["recent_project"]["id"])
        assert project.created_at.tzinfo is None  # SQLite drops tzinfo on read-back
    stamp = payload["recent_project"]["created_at"]
    assert stamp.endswith("Z")
    parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.utcoffset() == dt.timedelta(0)
    assert payload["server_time"].endswith("Z")


def test_project_payload_serializes_endpoint_times_as_utc(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        session.expire_all()
        project = session.get(Project, project_id)
        assert project.created_at.tzinfo is None
        payload = projects_service.project_payload(project)
    assert set(payload) == {
        "id",
        "name",
        "research_direction",
        "research_question",
        "purpose",
        "status",
        "schema_version",
        "created_at",
        "updated_at",
    }
    assert payload["created_at"].endswith("Z")
    assert payload["updated_at"].endswith("Z")


def test_bootstrap_limits_recent_documents_to_six(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    with db.session() as session:
        for index in range(1, 8):
            session.add(
                Document(
                    id=new_id("doc"),
                    project_id=project_id,
                    paper_no=f"P{index}",
                    title=f"论文 {index}",
                    file_sha256=f"{index:064d}",
                    file_size=1,
                    stored_path=f"/tmp/p{index}.pdf",
                    page_count=1,
                )
            )
    with db.session() as session:
        payload = projects_service.bootstrap(session, "mock", False)
    assert [row["paper_no"] for row in payload["recent_documents"]] == ["P1", "P2", "P3", "P4", "P5", "P6"]


# --------------------------------------------------------------------------
# validity helpers for future integration (not wired into tasks/analysis yet)
# --------------------------------------------------------------------------
def test_current_profile_hash_prefers_current_profile_then_project(runtime) -> None:
    db, _settings = runtime
    project_id = _new_project(db)
    expected = validity.research_profile_hash("方向 A", "问题 A", "目的 A")
    with db.session() as session:
        assert validity.current_profile_hash(session, project_id) == expected
        projects_service.update_project(session, project_id, {"research_direction": "真正的新方向"})
        expected_new = validity.research_profile_hash("真正的新方向", "问题 A", "目的 A")
        assert validity.current_profile_hash(session, project_id) == expected_new
        session.execute(delete(ResearchProfile).where(ResearchProfile.project_id == project_id))
        session.flush()
        assert validity.current_profile_hash(session, project_id) == validity.research_profile_hash(
            "真正的新方向", "问题 A", "目的 A"
        )
    with db.session() as session:
        assert validity.current_profile_hash(session, "prj_missing") == ""


def test_current_validity_key_uses_runtime_model_and_given_prompt() -> None:
    settings = Settings(mode="mock", llm_model="current-model")
    key = validity.current_validity_key(
        settings,
        prompt_hash="prompt-v1",
        profile_hash="profile-v1",
        template_hash="template-v1",
        stage_params={"stage": "paper_card"},
    )
    expected = validity.compute_validity_key(
        file_hash="",
        parser_version="",
        prompt_hash="prompt-v1",
        model_id="current-model",
        profile_hash="profile-v1",
        template_hash="template-v1",
        stage_params={"stage": "paper_card"},
    )
    assert key == expected
    assert key != validity.current_validity_key(
        Settings(mode="mock", llm_model="other-model"),
        prompt_hash="prompt-v1",
        profile_hash="profile-v1",
        template_hash="template-v1",
        stage_params={"stage": "paper_card"},
    )
