"""Correctness regressions for projects, runtime settings, templates and validity.

Covers the quality-review probes:
- a legacy orphan version component must be absorbed as a whole, so patching an
  old row never duplicates a version or leaves several active rows behind;
- non-empty invalid ``fields_json`` fails explicitly instead of silently
  rendering the default eight columns, while empty legacy rows still default
  with a deep copy;
- ``Setting.value_json`` may be legacy junk: startup ignores it, a save repairs
  it, only mode/base_url/model survive and a legacy api_key is removed;
- live mode requires the full candidate configuration (URL, model and key);
- a real template content change stales the associated current matrix and
  demotes verification, while PaperCards stay current for unchanged-field
  carry-over; an identical patch invalidates nothing;
- impact dependencies match the objects the services really demote;
- bootstrap tolerates a message whose text is None or whose content is not a dict;
- the shared ``current_validity_key`` formula is the one card/matrix keys use.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.models import (
    Artifact,
    Conversation,
    Document,
    Matrix,
    MatrixCell,
    Message,
    PaperCard,
    Project,
    Revision,
    Setting,
    Template,
)
from app.services import validity
from app.services.projects import bootstrap
from app.services.settings_store import KEY, load_runtime_settings, save_runtime_settings
from app.services.templates import (
    DEFAULT_TEMPLATE_FIELDS,
    create_template,
    patch_template,
    template_fields,
)
from app.services.validity import impact_preview

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
]


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(
        mode="mock",
        data_dir=tmp_path,
        log_dir=tmp_path / "logs",
        llm_base_url="http://127.0.0.1:8765/mock/v1",
        llm_model="coscience-mock-1",
    )
    db = Database(settings)
    db.migrate()
    yield db, settings
    db.dispose()


def _project(db: Database, name: str = "质量项目") -> str:
    with db.session() as session:
        project = Project(id=new_id("prj"), name=name)
        session.add(project)
        session.flush()
        return project.id


def _with_label(fields: list[dict[str, Any]], key: str, label: str) -> list[dict[str, Any]]:
    return [{**field, "label": label if field["key"] == key else field["label"]} for field in fields]


def _rows(db: Database, project_id: str) -> list[Template]:
    with db.session() as session:
        return list(
            session.execute(
                select(Template).where(Template.project_id == project_id).order_by(Template.version, Template.created_at)
            ).scalars()
        )


# ---------------------------------------------------------------------------
# 1. legacy orphan version components
# ---------------------------------------------------------------------------


def test_patching_old_row_absorbs_orphan_component_without_duplicate_versions(runtime) -> None:
    db, _settings = runtime
    project_id = _project(db)
    with db.session() as session:
        first = create_template(session, project_id, name="同名模板", fields=FIELDS)
        first_id = first.id
        independent = create_template(session, project_id, name="同名模板", fields=FIELDS)
        independent_id = independent.id
        orphan = Template(
            id=new_id("tpl"),
            project_id=project_id,
            name="同名模板",
            version=2,
            fields_json=_with_label(FIELDS, "core_claim", "遗留第二版"),
            depends_on_json={},
            is_active=True,
        )
        session.add(orphan)
        session.flush()
        orphan_id = orphan.id

    # A pre-fix client could patch the orphan first: version 3 now has a
    # recorded parent (the orphan), so the v1 chain no longer sees it directly.
    with db.session() as session:
        orphan_patch = patch_template(session, orphan_id, fields=_with_label(FIELDS, "core_claim", "孤儿第三版"))
    assert orphan_patch["version"] == 3

    with db.session() as session:
        fourth = patch_template(session, first_id, fields=_with_label(FIELDS, "core_claim", "修复后第四版"))

    # The orphan component {v2, v3} belongs to the same chain: max is 3, so the
    # next version is 4 (not a duplicate 3), and every chain row is inactive
    # except the new row. The independent same-name v1 stays untouched.
    assert fourth["version"] == 4
    rows = _rows(db, project_id)
    chain_rows = [row for row in rows if row.id != independent_id]
    assert sorted(row.version for row in chain_rows) == [1, 2, 3, 4]
    assert not _row(db, orphan_id).is_active
    assert _row(db, independent_id).is_active
    assert _row(db, independent_id).version == 1
    active_ids = {row.id for row in rows if row.is_active}
    assert active_ids == {fourth["id"], independent_id}

    # The Revision still records the row the caller actually patched.
    with db.session() as session:
        revision = session.execute(
            select(Revision).where(Revision.entity_id == fourth["id"], Revision.entity_type == "template")
        ).scalar_one()
        assert revision.previous_json["id"] == first_id
        assert revision.previous_json["version"] == 1

    # A second patch of the same old row must not reuse version 4 either.
    with db.session() as session:
        fifth = patch_template(session, first_id, fields=_with_label(FIELDS, "core_claim", "修复后第五版"))
    assert fifth["version"] == 5
    rows = _rows(db, project_id)
    chain_versions = sorted(row.version for row in rows if row.id != independent_id)
    assert chain_versions == [1, 2, 3, 4, 5]
    assert {row.id for row in rows if row.is_active} == {fifth["id"], independent_id}


def _row(db: Database, template_id: str) -> Template:
    with db.session() as session:
        row = session.get(Template, template_id)
        assert row is not None
        return row


# ---------------------------------------------------------------------------
# 2. template field snapshots: invalid fails, empty defaults with a deep copy
# ---------------------------------------------------------------------------


def _stored_template(db: Database, project_id: str, fields_json: Any) -> str:
    with db.session() as session:
        template = Template(
            id=new_id("tpl"),
            project_id=project_id,
            name="遗留模板",
            version=1,
            fields_json=fields_json,
            depends_on_json={},
            is_active=True,
        )
        session.add(template)
        session.flush()
        return template.id


@pytest.mark.parametrize(
    "fields_json",
    [
        [{"key": "BAD-KEY", "label": "非法"}],
        [{"key": "core_claim", "label": "", "source": "body", "depends_on": []}],
        "not-a-list",
        {"unexpected": []},
    ],
)
def test_non_empty_invalid_fields_json_fails_explicitly(runtime, fields_json) -> None:
    db, _settings = runtime
    project_id = _project(db)
    template_id = _stored_template(db, project_id, fields_json)

    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            template_fields(session.get(Template, template_id))
    assert excinfo.value.code == "VALIDATION_FAILED"
    assert "模板" in excinfo.value.message


@pytest.mark.parametrize("empty", [[], {}])
def test_empty_legacy_fields_default_to_independent_deep_copies(runtime, empty) -> None:
    db, _settings = runtime
    project_id = _project(db)
    template_id = _stored_template(db, project_id, empty)

    with db.session() as session:
        first = template_fields(session.get(Template, template_id))
    assert first == DEFAULT_TEMPLATE_FIELDS
    first[0]["label"] = "被调用方修改"
    first[0]["depends_on"].append("ghost")
    assert DEFAULT_TEMPLATE_FIELDS[0]["label"] != "被调用方修改"
    assert DEFAULT_TEMPLATE_FIELDS[0]["depends_on"] == []

    with db.session() as session:
        second = template_fields(session.get(Template, template_id))
    assert second == DEFAULT_TEMPLATE_FIELDS

    fallback = template_fields(None)
    assert fallback == DEFAULT_TEMPLATE_FIELDS
    assert fallback is not DEFAULT_TEMPLATE_FIELDS
    fallback[1]["label"] = "另一个调用方修改"
    assert DEFAULT_TEMPLATE_FIELDS[1]["label"] != "另一个调用方修改"


# ---------------------------------------------------------------------------
# 3. runtime settings: legacy shapes, whitelist and live gate
# ---------------------------------------------------------------------------


def _fresh_settings(db: Database, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "mock",
        "data_dir": db.settings.data_dir,
        "log_dir": db.settings.log_dir,
        "llm_base_url": "http://127.0.0.1:8765/mock/v1",
        "llm_model": "coscience-mock-1",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize("legacy", [["stale", "list"], "legacy-string", 42])
def test_load_runtime_settings_ignores_and_repairs_non_dict_value_json(runtime, legacy) -> None:
    db, _settings = runtime
    with db.session() as session:
        session.add(Setting(key=KEY, value_json=legacy))

    reloaded = _fresh_settings(db)
    with db.session() as session:
        loaded = load_runtime_settings(session, reloaded)
    assert set(loaded) == {"base_url", "model", "mode"}
    assert reloaded.mode == "mock"
    with db.session() as session:
        assert session.get(Setting, KEY).value_json == {}


def test_load_runtime_settings_whitelists_and_removes_legacy_api_key(runtime) -> None:
    db, _settings = runtime
    with db.session() as session:
        session.add(
            Setting(
                key=KEY,
                value_json={
                    "mode": "mock",
                    "base_url": "https://api.example.com/v1",
                    "model": "legacy-model",
                    "api_key": "sk-legacy-must-not-survive",
                    "headers": {"X-Trace": "leak"},
                },
            )
        )

    reloaded = _fresh_settings(db)
    with db.session() as session:
        loaded = load_runtime_settings(session, reloaded)
    assert loaded == {
        "base_url": "https://api.example.com/v1",
        "model": "legacy-model",
        "mode": "mock",
    }
    with db.session() as session:
        stored = session.get(Setting, KEY).value_json
    assert stored == {"mode": "mock", "base_url": "https://api.example.com/v1", "model": "legacy-model"}
    assert "sk-legacy-must-not-survive" not in str(stored)


def test_save_runtime_settings_repairs_non_dict_value_json(runtime) -> None:
    db, settings = runtime
    with db.session() as session:
        session.add(Setting(key=KEY, value_json=["legacy", "non-dict"]))

    with db.session() as session:
        saved = save_runtime_settings(session, settings, mode="mock")
        stored = session.get(Setting, KEY).value_json
    assert saved == {"mode": "mock"}
    assert stored == {"mode": "mock"}


def test_save_runtime_settings_whitelists_and_drops_legacy_api_key(runtime) -> None:
    db, settings = runtime
    with db.session() as session:
        session.add(
            Setting(
                key=KEY,
                value_json={
                    "mode": "mock",
                    "base_url": "https://api.example.com/v1",
                    "model": "legacy-model",
                    "api_key": "sk-legacy",
                    "nested": {"secret": "no"},
                },
            )
        )

    with db.session() as session:
        saved = save_runtime_settings(session, settings, mode="mock")
        stored = session.get(Setting, KEY).value_json
    assert set(saved) <= {"mode", "base_url", "model"}
    assert set(stored) <= {"mode", "base_url", "model"}
    assert "api_key" not in stored
    assert "nested" not in stored


@pytest.mark.parametrize("missing", ["base_url", "model", "runtime"])
def test_live_save_rejects_incomplete_candidate_before_persisting(runtime, missing) -> None:
    db, _settings = runtime
    values: dict[str, Any] = {
        "mode": "mock",
        "llm_base_url": "https://api.example.com/v1",
        "llm_model": "model-1",
        "ai_runtime_base_url": "http://127.0.0.1:9911",
        "ai_runtime_token": "runtime-token",
    }
    if missing == "base_url":
        values["llm_base_url"] = ""
    elif missing == "model":
        values["llm_model"] = ""
    else:
        values["ai_runtime_token"] = ""
    settings = _fresh_settings(db, **values)

    with db.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            save_runtime_settings(session, settings, mode="live")
        assert excinfo.value.code == "MODEL_AUTH_FAILED"
        assert session.get(Setting, KEY) is None
    assert settings.mode == "mock"
    assert settings.llm_base_url == values["llm_base_url"]
    assert settings.llm_model == values["llm_model"]


def test_live_save_accepts_fully_configured_candidate(runtime) -> None:
    db, _settings = runtime
    settings = _fresh_settings(
        db,
        llm_base_url="https://api.example.com/v1",
        llm_model="model-1",
        ai_runtime_base_url="http://127.0.0.1:9911",
        ai_runtime_token="runtime-token",
    )
    with db.session() as session:
        saved = save_runtime_settings(
            session,
            settings,
            mode="live",
            base_url="https://api.example.com/v1",
            model="model-1",
        )
        stored = session.get(Setting, KEY).value_json
    assert settings.mode == "live"
    assert saved == {"mode": "live", "base_url": "https://api.example.com/v1", "model": "model-1"}
    assert stored == saved
    assert "api_key" not in stored


# ---------------------------------------------------------------------------
# 4. template content changes invalidate the right downstream objects
# ---------------------------------------------------------------------------


def _seed_downstream(db: Database, project_id: str, template_id: str) -> dict[str, str]:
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
        card = PaperCard(
            id=new_id("pc"),
            project_id=project_id,
            document_id=document.id,
            artifact_version=1,
            is_current=True,
        )
        matrix = Matrix(
            id=new_id("mx"),
            project_id=project_id,
            template_id=template_id,
            template_version=1,
            is_current=True,
            status="complete",
        )
        session.add_all([card, matrix])
        session.flush()
        changed_cell = MatrixCell(
            id=new_id("cell"),
            matrix_id=matrix.id,
            project_id=project_id,
            document_id=document.id,
            dimension_key="core_claim",
            text="核心论点内容",
            stance="reported",
            review_state="verified",
            evidence_count=1,
        )
        untouched_cell = MatrixCell(
            id=new_id("cell"),
            matrix_id=matrix.id,
            project_id=project_id,
            document_id=document.id,
            dimension_key="limitation",
            text="局限内容",
            stance="reported",
            review_state="verified",
            evidence_count=1,
        )
        verify = Artifact(
            id=new_id("art"),
            project_id=project_id,
            kind="verify",
            key="task-1",
            is_current=True,
        )
        session.add_all([changed_cell, untouched_cell, verify])
        session.flush()
        return {
            "card": card.id,
            "matrix": matrix.id,
            "changed_cell": changed_cell.id,
            "untouched_cell": untouched_cell.id,
            "verify": verify.id,
        }


def _seed_template(db: Database, project_id: str) -> str:
    with db.session() as session:
        template = create_template(session, project_id, name="失效模板", fields=FIELDS)
        return template.id


def test_identical_template_patch_invalidates_nothing(runtime) -> None:
    db, _settings = runtime
    project_id = _project(db)
    template_id = _seed_template(db, project_id)
    ids = _seed_downstream(db, project_id, template_id)

    with db.session() as session:
        result = patch_template(session, template_id, fields=FIELDS)

    assert result["version"] == 2
    assert result["changed"] is False
    assert result["impact"]["invalidated"] == []
    assert "matrix" in result["impact"]["preserved"]
    assert "verify" in result["impact"]["preserved"]
    with db.session() as session:
        assert session.get(Matrix, ids["matrix"]).status == "complete"
        assert session.get(Matrix, ids["matrix"]).is_current is True
        assert session.get(Artifact, ids["verify"]).is_current is True
        assert session.get(PaperCard, ids["card"]).is_current is True
        assert session.get(MatrixCell, ids["changed_cell"]).review_state == "verified"
        assert session.get(MatrixCell, ids["untouched_cell"]).review_state == "verified"


def test_real_template_change_stales_matrix_and_demotes_verification(runtime) -> None:
    db, _settings = runtime
    project_id = _project(db)
    template_id = _seed_template(db, project_id)
    ids = _seed_downstream(db, project_id, template_id)

    with db.session() as session:
        result = patch_template(session, template_id, fields=_with_label(FIELDS, "core_claim", "核心论点（新）"))

    assert result["changed"] is True
    assert result["affected"]["modified"] == ["core_claim"]
    assert "matrix" in result["impact"]["invalidated"]
    assert "verify" in result["impact"]["invalidated"]
    assert "parse" not in result["impact"]["invalidated"]
    with db.session() as session:
        matrix = session.get(Matrix, ids["matrix"])
        assert matrix.status == "stale"
        assert matrix.is_current is True
        assert session.get(Artifact, ids["verify"]).is_current is False
        # Paper cards stay current so unchanged fields can carry over.
        assert session.get(PaperCard, ids["card"]).is_current is True
        assert session.get(MatrixCell, ids["changed_cell"]).review_state == "unreviewed"
        assert session.get(MatrixCell, ids["untouched_cell"]).review_state == "verified"


def test_template_change_does_not_stale_matrix_built_from_another_template(runtime) -> None:
    db, _settings = runtime
    project_id = _project(db)
    template_id = _seed_template(db, project_id)
    with db.session() as session:
        independent = create_template(session, project_id, name="另一个独立模板", fields=FIELDS)
        independent_id = independent.id
    ids = _seed_downstream(db, project_id, independent_id)

    with db.session() as session:
        patch_template(session, template_id, fields=_with_label(FIELDS, "core_claim", "只改另一个模板"))

    with db.session() as session:
        assert session.get(Matrix, ids["matrix"]).status == "complete"
        assert session.get(Artifact, ids["verify"]).is_current is True


def test_impact_dependencies_match_real_invalidation() -> None:
    template_impact = impact_preview({"template_hash"})
    assert "matrix" in template_impact["invalidated"]
    assert "verify" in template_impact["invalidated"]
    assert "parse" in template_impact["preserved"]

    profile_impact = impact_preview({"profile_hash"})
    assert "matrix" in profile_impact["invalidated"]
    assert "materials" in profile_impact["invalidated"]
    assert "verify" in profile_impact["invalidated"]
    assert "parse" in profile_impact["preserved"]

    assert "parser_version" in validity.ARTIFACT_DEPENDENCIES["matrix"]
    empty = impact_preview(set())
    assert empty["invalidated"] == []
    assert set(empty["preserved"]) == set(validity.ARTIFACT_DEPENDENCIES)


# ---------------------------------------------------------------------------
# 5. bootstrap message preview safety
# ---------------------------------------------------------------------------


def _message(db: Database, conversation_id: str, content: Any) -> None:
    with db.session() as session:
        session.add(
            Message(
                id=new_id("msg"),
                conversation_id=conversation_id,
                seq=1,
                role="assistant",
                content_json=content,
            )
        )


def test_bootstrap_tolerates_none_text_and_non_dict_content(runtime) -> None:
    db, _settings = runtime
    project_id = _project(db)
    with db.session() as session:
        conversation = Conversation(id=new_id("conv"), project_id=project_id, title="会话")
        session.add(conversation)
        session.flush()
        conversation_id = conversation.id
    _message(db, conversation_id, {"text": None})

    with db.session() as session:
        payload = bootstrap(session, "mock", False)
    assert payload["last_message_preview"] == ""
    assert payload["recent_conversation"]["id"] == conversation_id

    with db.session() as session:
        message = session.execute(select(Message)).scalar_one()
        message.content_json = ["legacy", "block"]
    with db.session() as session:
        payload = bootstrap(session, "mock", False)
    assert payload["last_message_preview"] == ""


# ---------------------------------------------------------------------------
# 6. one shared current-validity formula
# ---------------------------------------------------------------------------


def test_card_and_matrix_keys_delegate_to_current_validity_key(monkeypatch) -> None:
    real = validity.current_validity_key
    calls: list[dict[str, Any]] = []

    def spy(settings, **kwargs):
        calls.append({"settings": settings, **kwargs})
        return real(settings, **kwargs)

    monkeypatch.setattr(validity, "current_validity_key", spy)
    validity.card_validity_key(
        file_hash="f",
        parser_version="p",
        model_id="model-1",
        profile_hash="profile-1",
        template_hash="template-1",
    )
    validity.matrix_validity_key(
        parser_version="p",
        model_id="model-1",
        profile_hash="profile-1",
        template_hash="template-1",
        document_ids=["doc-1"],
        card_versions={"doc-1": 1},
    )
    assert len(calls) == 2
    assert all(call["settings"].llm_model == "model-1" for call in calls)
