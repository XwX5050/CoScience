"""Final-round regressions: verification template errors and depends_on metadata.

- A non-empty but invalid ``fields_json`` must not be swallowed by the
  verification helper: the template is corrupt input and VALIDATION_FAILED has
  to reach the task instead of silently verifying against the default columns.
- An actually empty legacy ``fields_json`` still falls back to the built-in
  eight columns.
- The built-in dependency map only advertises the real relation
  (matrix needs PaperCards); materials identity never contains paper cards or
  the template hash, so ``materials -> paper_card`` is false.
- GET templates normalizes historical rows at read time: old rows that stored
  the false materials declaration still read back as the real relation, while
  the database row itself is not rewritten.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.ids import new_id
from app.main import create_app
from app.models import Project, Template
from app.services.task_verify import build_verification
from app.services.templates import (
    DEFAULT_TEMPLATE_DEPENDS_ON,
    build_default_template,
    create_template,
)

FIELDS = [
    {"key": "core_claim", "label": "核心论点", "source": "body", "depends_on": []},
    {"key": "limitation", "label": "研究局限", "source": "body", "depends_on": []},
]
INVALID_FIELDS = [{"key": "BAD-KEY", "label": "非法"}]
REAL_DEPENDS_ON = {"matrix": ["paper_card"]}


@pytest.fixture()
def runtime(tmp_path):
    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    yield db
    db.dispose()


def _project(db: Database, name: str = "模板验证项目") -> str:
    with db.session() as session:
        project = Project(id=new_id("prj"), name=name)
        session.add(project)
        session.flush()
        return project.id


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


@pytest.mark.parametrize("explicit_id", [True, False])
def test_build_verification_propagates_invalid_non_empty_fields(runtime, explicit_id: bool) -> None:
    project_id = _project(runtime)
    template_id = _stored_template(runtime, project_id, INVALID_FIELDS)

    with runtime.session() as session:
        with pytest.raises(CoScienceError) as excinfo:
            build_verification(
                session,
                project_id=project_id,
                document_ids=[],
                template_id=template_id if explicit_id else None,
            )

    assert excinfo.value.code == "VALIDATION_FAILED"
    assert excinfo.value.scope.get("template_id") == template_id


@pytest.mark.parametrize("empty", [[], {}])
def test_build_verification_still_defaults_empty_legacy_fields(runtime, empty: Any) -> None:
    project_id = _project(runtime)
    template_id = _stored_template(runtime, project_id, empty)

    with runtime.session() as session:
        detail = build_verification(
            session,
            project_id=project_id,
            document_ids=[],
            template_id=template_id,
        )

    assert detail["dimensions"] == 8
    assert detail["verified"] is True


def test_default_template_depends_only_on_matrix_paper_card(runtime) -> None:
    assert DEFAULT_TEMPLATE_DEPENDS_ON == REAL_DEPENDS_ON

    project_id = _project(runtime)
    template = build_default_template(project_id)
    assert template.depends_on_json == REAL_DEPENDS_ON

    template.depends_on_json["matrix"].append("ghost")
    assert DEFAULT_TEMPLATE_DEPENDS_ON == REAL_DEPENDS_ON

    with runtime.session() as session:
        created = create_template(session, project_id, name="自定义模板", fields=FIELDS)
        assert created.depends_on_json == REAL_DEPENDS_ON


async def test_list_templates_reads_historical_depends_on_as_real_relation(tmp_path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    app = create_app(settings, token="final-template-token")
    headers = {"X-CoScience-Token": "final-template-token"}
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=headers) as http:
            created = await http.post("/api/v1/projects", json={"name": "依赖元数据项目"})
            assert created.status_code == 201, created.text
            project_id = created.json()["id"]

            with app.state.db.session() as session:
                historical = Template(
                    id=new_id("tpl"),
                    project_id=project_id,
                    name="历史模板",
                    version=2,
                    fields_json=FIELDS,
                    depends_on_json={"matrix": ["paper_card"], "materials": ["paper_card"]},
                    is_active=True,
                )
                session.add(historical)
                session.flush()
                historical_id = historical.id

            listing = await http.get(f"/api/v1/projects/{project_id}/templates")
            assert listing.status_code == 200, listing.text
            items = {item["id"]: item for item in listing.json()["items"]}
            assert historical_id in items
            assert items[historical_id]["depends_on"] == REAL_DEPENDS_ON
            assert all(item["depends_on"] == REAL_DEPENDS_ON for item in items.values())

            with app.state.db.session() as session:
                row = session.get(Template, historical_id)
                assert row is not None
                assert row.depends_on_json == {"matrix": ["paper_card"], "materials": ["paper_card"]}
    finally:
        app.state.db.dispose()
