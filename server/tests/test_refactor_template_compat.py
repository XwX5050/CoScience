"""Template version-chain compatibility regressions.

Existing API tests keep patching the id they last received, including the id of
a version that has since been superseded. That edit path stays supported, but
each patch must still produce one immutable row: its version is the maximum of
the whole chain plus one, every other active row in the chain is deactivated,
and change reporting plus the Revision snapshot stay relative to the row the
user actually patched.

The table has no ``family_id``. Chain identity comes from the Revision
``previous_json`` -> ``entity_id`` lineage; same-name rows with ``version > 1``
and no Revision provenance are legacy rows from before this fix and belong to
the chain too. Independently created templates are always ``version == 1`` and
are never absorbed into another chain, even when their names match.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.ids import new_id
from app.models import Project, Revision, Template
from app.services.templates import content_hash, create_template, patch_template

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
]


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db
    db.dispose()


def _project_id(db: Database) -> str:
    with db.session() as session:
        project = Project(id=new_id("prj"), name="模板兼容项目")
        session.add(project)
        session.flush()
        return project.id


def _create(db: Database, project_id: str, name: str = "模板", fields: list[dict[str, Any]] | None = None) -> str:
    with db.session() as session:
        return create_template(session, project_id, name=name, fields=fields or FIELDS).id


def _patch(db: Database, template_id: str, *, fields: list[dict[str, Any]], name: str | None = None) -> dict[str, Any]:
    with db.session() as session:
        return patch_template(session, template_id, name=name, fields=fields)


def _rows(db: Database, project_id: str) -> list[Template]:
    with db.session() as session:
        return list(
            session.execute(
                select(Template).where(Template.project_id == project_id).order_by(Template.version, Template.created_at)
            ).scalars()
        )


def _row(db: Database, template_id: str) -> Template:
    with db.session() as session:
        row = session.get(Template, template_id)
        assert row is not None
        return row


def _with_label(fields: list[dict[str, Any]], key: str, label: str) -> list[dict[str, Any]]:
    return [{**field, "label": label if field["key"] == key else field["label"]} for field in fields]


def test_patch_superseded_version_uses_chain_max_and_leaves_one_active(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    second = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "第二版核心论点"))
    assert second["version"] == 2

    third = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "第三版核心论点"))

    assert third["version"] == 3
    rows = _rows(runtime, project_id)
    assert sorted(row.version for row in rows) == [1, 2, 3]
    active = [row for row in rows if row.is_active]
    assert [row.id for row in active] == [third["id"]]
    assert _row(runtime, first_id).fields_json == FIELDS
    assert _row(runtime, second["id"]).fields_json == _with_label(FIELDS, "core_claim", "第二版核心论点")


def test_patch_old_version_absorbs_legacy_duplicate_versions(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    second = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "已存在第二版"))

    # Reproduce the pre-fix state: a second patch of the same old row wrote
    # another v2 and left both v2 rows active. One duplicate mirrors the old
    # Revision provenance; the other predates provenance entirely.
    with runtime.session() as session:
        first_payload = {
            "id": first_id,
            "name": "模板",
            "version": 1,
            "fields": FIELDS,
            "depends_on": {"matrix": ["paper_card"], "materials": ["paper_card"]},
        }
        traced = Template(
            id=new_id("tpl"),
            project_id=project_id,
            name="模板",
            version=2,
            fields_json=_with_label(FIELDS, "core_claim", "遗留重复第二版"),
            depends_on_json=first_payload["depends_on"],
            is_active=True,
        )
        session.add(traced)
        session.flush()
        traced_id = traced.id
        session.add(
            Revision(
                id=new_id("rev"),
                project_id=project_id,
                entity_type="template",
                entity_id=traced_id,
                actor="user",
                previous_json=first_payload,
                next_json={"id": traced_id, "version": 2},
                reason="创建新模板版本",
            )
        )
        orphan = Template(
            id=new_id("tpl"),
            project_id=project_id,
            name="模板",
            version=2,
            fields_json=_with_label(FIELDS, "core_claim", "无溯源重复第二版"),
            depends_on_json=first_payload["depends_on"],
            is_active=True,
        )
        session.add(orphan)
        session.flush()
        orphan_id = orphan.id

    third = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "修复后第三版"))

    assert third["version"] == 3
    rows = _rows(runtime, project_id)
    assert sorted(row.version for row in rows) == [1, 2, 2, 2, 3]
    assert [row.id for row in rows if row.is_active] == [third["id"]]
    assert not _row(runtime, second["id"]).is_active
    assert not _row(runtime, traced_id).is_active
    assert not _row(runtime, orphan_id).is_active


def test_patch_branch_uses_max_over_every_chain_row(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    second = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "第二版"))
    third = _patch(runtime, second["id"], fields=_with_label(FIELDS, "core_claim", "第三版"))
    assert third["version"] == 3

    branch = _patch(runtime, first_id, fields=_with_label(FIELDS, "limitation", "从旧版分叉"))

    assert branch["version"] == 4
    rows = _rows(runtime, project_id)
    assert sorted(row.version for row in rows) == [1, 2, 3, 4]
    assert [row.id for row in rows if row.is_active] == [branch["id"]]


def test_old_version_patch_reports_against_that_version_and_records_real_previous(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    _patch(runtime, first_id, fields=_with_label(FIELDS, "limitation", "第二版局限"))

    result = _patch(runtime, first_id, fields=FIELDS)

    assert result["version"] == 3
    assert result["previous_content_hash"] == content_hash(FIELDS)
    assert result["affected"] == {"added": [], "removed": [], "modified": []}
    assert result["reordered"] is False
    assert result["changed"] is False
    with runtime.session() as session:
        revision = session.execute(
            select(Revision).where(Revision.entity_id == result["id"], Revision.entity_type == "template")
        ).scalar_one()
        assert revision.previous_json["id"] == first_id
        assert revision.previous_json["version"] == 1
        assert revision.previous_json["content_hash"] == content_hash(FIELDS)


def test_reorder_is_reported_against_patched_version_not_latest(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    _patch(runtime, first_id, fields=list(reversed(FIELDS)))

    same_as_patched = _patch(runtime, first_id, fields=FIELDS)

    assert same_as_patched["version"] == 3
    assert same_as_patched["reordered"] is False
    assert same_as_patched["changed"] is False


def test_independent_version_one_templates_stay_active_even_with_same_name(runtime) -> None:
    project_id = _project_id(runtime)
    first_id = _create(runtime, project_id)
    other_id = _create(runtime, project_id, name="另一个模板")
    same_name_id = _create(runtime, project_id)
    second = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "第二版"))

    third = _patch(runtime, first_id, fields=_with_label(FIELDS, "core_claim", "第三版"))

    assert third["version"] == 3
    active_ids = {row.id for row in _rows(runtime, project_id) if row.is_active}
    assert active_ids == {third["id"], other_id, same_name_id}
    assert _row(runtime, other_id).version == 1
    assert _row(runtime, same_name_id).version == 1
    assert not _row(runtime, second["id"]).is_active
