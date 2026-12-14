"""Focused export write-failure contract.

The production file under test is ``app/services/exports.py``:

- mkdir, content write, manifest write and ``session.flush`` failures map
  ENOSPC/EACCES/PermissionError to ``DISK_FULL`` (HTTP 507) and any other
  ``OSError`` to ``INTERNAL_ERROR`` (HTTP 500);
- a failure after content was written removes every file written for that
  export, so no orphan content/manifest survives without an ``Export`` row;
- a failed flush leaves no ``Export`` row behind.
"""

from __future__ import annotations

import errno
import pathlib
import types
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.errors import CoScienceError
from app.ids import new_id
from app.models import Base, Export, Project
from app.services.exports import create_export

_STORAGE_ERROR_CASES = [
    pytest.param(errno.ENOSPC, "DISK_FULL", 507, id="enospc"),
    pytest.param(errno.EACCES, "DISK_FULL", 507, id="eacces"),
    pytest.param(None, "DISK_FULL", 507, id="permission-error"),
    pytest.param(errno.EIO, "INTERNAL_ERROR", 500, id="other-oserror"),
]


def _project(client: httpx.Client) -> str:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": f"导出写盘项目{new_id('t')[-6:]}",
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _error(errno_code: int | None) -> OSError:
    if errno_code is None:
        return PermissionError("permission denied for test")
    return OSError(errno_code, errno.errorcode.get(errno_code, str(errno_code)))


def _create_export(live_server: dict[str, Any], project_id: str) -> None:
    db = live_server["app"].state.db
    with db.session() as session:
        create_export(live_server["settings"], session, project_id, "json", {})


def _out_dir(settings: Any, project_id: str) -> pathlib.Path:
    return settings.projects_dir / project_id / "exports"


def _assert_no_export_files(settings: Any, project_id: str) -> None:
    out_dir = _out_dir(settings, project_id)
    assert not out_dir.exists() or not list(out_dir.iterdir())


def _assert_no_orphans(live_server: dict[str, Any], project_id: str) -> None:
    _assert_no_export_files(live_server["settings"], project_id)
    db = live_server["app"].state.db
    with db.session() as session:
        rows = list(session.execute(select(Export).where(Export.project_id == project_id)).scalars())
    assert rows == []


@pytest.fixture()
def isolated_export_db(tmp_path: pathlib.Path) -> Any:
    """A real SQLite database with the full schema and one empty project."""
    settings = types.SimpleNamespace(projects_dir=tmp_path / "projects", mode="mock")
    engine = create_engine(
        f"sqlite:///{tmp_path / 'state.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        session.add(Project(id="prj_export_io", name="导出磁盘错误"))
        session.commit()
    yield settings, factory
    engine.dispose()


def _assert_export_error(raised: pytest.ExceptionInfo[CoScienceError], code: str, status: int) -> None:
    assert raised.value.code == code
    assert raised.value.http_status == status


@pytest.mark.parametrize("errno_code,code,status", _STORAGE_ERROR_CASES)
def test_export_mkdir_failure_maps_storage_error_without_orphans(
    client: httpx.Client,
    live_server: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    errno_code: int | None,
    code: str,
    status: int,
) -> None:
    project_id = _project(client)
    real_mkdir = pathlib.Path.mkdir

    def failing_mkdir(self: pathlib.Path, *args: Any, **kwargs: Any) -> None:
        if self.name == "exports":
            raise _error(errno_code)
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "mkdir", failing_mkdir)
    with pytest.raises(CoScienceError) as raised:
        _create_export(live_server, project_id)
    _assert_export_error(raised, code, status)
    _assert_no_orphans(live_server, project_id)


@pytest.mark.parametrize("errno_code,code,status", _STORAGE_ERROR_CASES)
def test_export_content_write_failure_maps_storage_error_and_removes_partial_file(
    client: httpx.Client,
    live_server: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    errno_code: int | None,
    code: str,
    status: int,
) -> None:
    project_id = _project(client)
    real_write_bytes = pathlib.Path.write_bytes

    def failing_write_bytes(self: pathlib.Path, data: bytes, *args: Any, **kwargs: Any) -> int:
        if self.name.endswith("_coscience_export.json"):
            real_write_bytes(self, b'{"partial": ')
            raise _error(errno_code)
        return real_write_bytes(self, data, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_bytes", failing_write_bytes)
    with pytest.raises(CoScienceError) as raised:
        _create_export(live_server, project_id)
    _assert_export_error(raised, code, status)
    _assert_no_orphans(live_server, project_id)


@pytest.mark.parametrize("errno_code,code,status", _STORAGE_ERROR_CASES)
def test_export_manifest_write_failure_removes_content_and_manifest(
    client: httpx.Client,
    live_server: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    errno_code: int | None,
    code: str,
    status: int,
) -> None:
    project_id = _project(client)
    real_write_text = pathlib.Path.write_text

    def failing_write_text(self: pathlib.Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self.name.endswith("_manifest.json"):
            self.write_bytes(b'{"partial": ')
            raise _error(errno_code)
        return real_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", failing_write_text)
    with pytest.raises(CoScienceError) as raised:
        _create_export(live_server, project_id)
    _assert_export_error(raised, code, status)
    out_dir = _out_dir(live_server["settings"], project_id)
    assert not list(out_dir.glob("*.json"))
    _assert_no_orphans(live_server, project_id)


@pytest.mark.parametrize("errno_code,code,status", _STORAGE_ERROR_CASES)
def test_export_flush_failure_maps_storage_error_and_removes_written_files(
    client: httpx.Client,
    live_server: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    errno_code: int | None,
    code: str,
    status: int,
) -> None:
    project_id = _project(client)
    db = live_server["app"].state.db
    exports_dir = _out_dir(live_server["settings"], project_id)
    real_flush = Session.flush
    failing_session: list[Session] = []

    def failing_flush(self: Session, *args: Any, **kwargs: Any) -> None:
        # Only the final flush after content+manifest writes must fail; earlier
        # autoflushes during collection happen before any export file exists.
        if failing_session and self is failing_session[0] and list(exports_dir.glob("*_manifest.json")):
            raise _error(errno_code)
        real_flush(self, *args, **kwargs)

    monkeypatch.setattr(Session, "flush", failing_flush)
    with pytest.raises(CoScienceError) as raised:
        with db.session() as session:
            failing_session.append(session)
            create_export(live_server["settings"], session, project_id, "json", {})
    _assert_export_error(raised, code, status)
    out_dir = _out_dir(live_server["settings"], project_id)
    assert not list(out_dir.glob("*.json"))
    _assert_no_orphans(live_server, project_id)


def test_export_flush_real_sqlite_disk_full_maps_to_disk_full(isolated_export_db: Any) -> None:
    settings, factory = isolated_export_db
    project_id = "prj_export_io"
    with factory() as session:
        pages = session.execute(text("PRAGMA page_count")).scalar_one()
        session.execute(text(f"PRAGMA max_page_count = {pages}"))
        session.commit()
        with pytest.raises(CoScienceError) as raised:
            create_export(settings, session, project_id, "json", {"padding": "x" * 200_000})
        assert raised.value.code == "DISK_FULL"
        assert raised.value.http_status == 507
        session.rollback()
    _assert_no_export_files(settings, project_id)
    with factory() as session:
        rows = list(session.execute(select(Export).where(Export.project_id == project_id)).scalars())
    assert rows == []


def test_export_flush_real_sqlite_readonly_maps_to_disk_full(isolated_export_db: Any) -> None:
    settings, factory = isolated_export_db
    project_id = "prj_export_io"
    with factory() as session:
        session.execute(text("PRAGMA query_only=ON"))
        with pytest.raises(CoScienceError) as raised:
            create_export(settings, session, project_id, "json", {})
        assert raised.value.code == "DISK_FULL"
        assert raised.value.http_status == 507
        session.rollback()
        session.execute(text("PRAGMA query_only=OFF"))
    _assert_no_export_files(settings, project_id)
    with factory() as session:
        rows = list(session.execute(select(Export).where(Export.project_id == project_id)).scalars())
    assert rows == []


def test_export_flush_other_dbapi_error_maps_to_internal_error(
    isolated_export_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import exports as exports_service

    settings, factory = isolated_export_db
    project_id = "prj_export_io"
    monkeypatch.setattr(exports_service, "new_id", lambda prefix: "exp_existing")
    with factory() as session:
        session.add(Export(id="exp_existing", project_id="prj_other", kind="json", status="ready", checksum=""))
        session.commit()
    with factory() as session:
        with pytest.raises(CoScienceError) as raised:
            create_export(settings, session, project_id, "json", {})
        assert raised.value.code == "INTERNAL_ERROR"
        assert raised.value.http_status == 500
        session.rollback()
    _assert_no_export_files(settings, project_id)
    with factory() as session:
        rows = list(session.execute(select(Export).where(Export.id == "exp_existing")).scalars())
    assert len(rows) == 1
