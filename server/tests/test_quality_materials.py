"""Focused correctness probes for artifact reads, storage errors and recovery.

The contract under test:
- only a missing file or corrupt JSON makes an artifact "unavailable";
- permission or transient I/O failures are real errors, never a 404 and never a
  silent paid regeneration;
- ENOSPC/EACCES writes map to DISK_FULL;
- a database commit failure discards the final artifact file written for it;
- a failed report keeps a readable status/error_json on every exception path.
"""

from __future__ import annotations

import errno
import hashlib
import json
import pathlib
import types

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import CoScienceError
from app.ids import new_id
from app.models import Artifact, ModelCall, Report
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client) -> dict:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": "材料产物正确性项目",
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _parsed_project(client: httpx.Client, corpus) -> tuple[dict, list[str]]:
    project = _project(client)
    imported = import_corpus(client, project["id"], corpus[:1])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, document_ids


def _call_count(db, project_id: str, stage: str) -> int:
    with db.session() as session:
        return int(
            session.execute(
                select(func.count())
                .select_from(ModelCall)
                .where(ModelCall.project_id == project_id, ModelCall.stage == stage)
            ).scalar()
            or 0
        )


def _stored_path(db, artifact_id: str) -> pathlib.Path:
    with db.session() as session:
        artifact = session.get(Artifact, artifact_id)
        assert artifact is not None and artifact.path
        return pathlib.Path(artifact.path)


def _deny_read(monkeypatch, path: pathlib.Path, error_factory) -> None:
    original = pathlib.Path.read_text

    def guarded(self, *args, **kwargs):
        if self == path:
            raise error_factory(path)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", guarded)


def _artifact(tmp_path: pathlib.Path, text: str) -> tuple[Artifact, pathlib.Path]:
    path = tmp_path / f"artifact-{new_id('a')[-8:]}.json"
    path.write_text(text, encoding="utf-8")
    artifact = Artifact(
        id=new_id("art"),
        project_id="project-x",
        kind="materials",
        key="key",
        path=str(path),
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
        validity_key="validity",
        is_current=True,
    )
    return artifact, path


def _fail_commits_that_persist(monkeypatch, kind: str) -> None:
    """Fail the commit after an artifact of ``kind`` has been written+flushed."""
    original = Session.commit

    def guarded(self):
        if any(isinstance(obj, Artifact) and obj.kind == kind for obj in self.identity_map.values()):
            raise RuntimeError("simulated database commit failure")
        return original(self)

    monkeypatch.setattr(Session, "commit", guarded)


# ---------------------------------------------------------------------------
# reader semantics
# ---------------------------------------------------------------------------


def test_artifact_content_only_treats_missing_and_corrupt_files_as_unavailable(tmp_path: pathlib.Path) -> None:
    from app.services.materials_reports import artifacts as store

    artifact, path = _artifact(tmp_path, json.dumps({"cards": []}))
    assert store.artifact_content(artifact) == {"cards": []}

    path.unlink()
    assert store.artifact_content(artifact) is None

    broken = "{this is not json"
    path.write_text(broken, encoding="utf-8")
    artifact.content_hash = hashlib.sha256(broken.encode()).hexdigest()
    assert store.artifact_content(artifact) is None

    path.write_bytes(b"\xff\xfe\x00")
    artifact.content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    assert store.artifact_content(artifact) is None


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda path: PermissionError(errno.EACCES, "permission denied", str(path)),
        lambda path: OSError(errno.EIO, "temporary I/O failure", str(path)),
    ],
    ids=["permission-denied", "transient-io"],
)
def test_artifact_content_io_failures_are_not_reported_as_unavailable(
    tmp_path: pathlib.Path, monkeypatch, error_factory
) -> None:
    from app.services.materials_reports import artifacts as store

    artifact, path = _artifact(tmp_path, json.dumps({"cards": []}))
    _deny_read(monkeypatch, path, error_factory)
    with pytest.raises(CoScienceError) as raised:
        store.artifact_content(artifact)
    assert raised.value.code == "INTERNAL_ERROR"


def test_materials_module_exposes_the_shared_artifact_reader() -> None:
    from app.services import materials
    from app.services.materials_reports import artifacts as store

    assert materials.artifact_content is store.artifact_content


# ---------------------------------------------------------------------------
# write error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EACCES], ids=["enospc", "eacces"])
def test_write_artifact_maps_storage_errors_to_disk_full(
    tmp_path: pathlib.Path, monkeypatch, code: int
) -> None:
    from app.services.materials_reports import artifacts as store

    settings = types.SimpleNamespace(projects_dir=tmp_path)

    def fail_replace(source, destination):
        raise OSError(code, f"simulated {errno.errorcode.get(code, code)}")

    monkeypatch.setattr(store.os, "replace", fail_replace)
    with pytest.raises(CoScienceError) as raised:
        store.write_artifact(settings, "project-x", "materials", {"cards": []})
    assert raised.value.code == "DISK_FULL"
    directory = tmp_path / "project-x" / "artifacts"
    assert not list(directory.iterdir())


def test_write_artifact_maps_bare_permission_error_to_disk_full(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    from app.services.materials_reports import artifacts as store

    settings = types.SimpleNamespace(projects_dir=tmp_path)

    def fail_replace(source, destination):
        raise PermissionError("permission denied without an errno")

    monkeypatch.setattr(store.os, "replace", fail_replace)
    with pytest.raises(CoScienceError) as raised:
        store.write_artifact(settings, "project-x", "materials", {"cards": []})
    assert raised.value.code == "DISK_FULL"


def test_report_enospc_write_maps_to_507_with_disk_full_error_json(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    from app.services.materials_reports import artifacts as store

    def fail_artifact_dir(settings, project_id):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store, "artifact_dir", fail_artifact_dir)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "磁盘写满"})
    assert response.status_code == 507, response.text
    assert response.json()["code"] == "DISK_FULL"

    db = live_server["app"].state.db
    with db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.error_json["error"] == "DISK_FULL"
        assert row.error_json["message"].strip()
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")
            ).scalars()
        )
    artifact_directory = live_server["app"].state.settings.projects_dir / project["id"] / "artifacts"
    assert not list(artifact_directory.glob("*.tmp"))


# ---------------------------------------------------------------------------
# permission/transient read failures must not become 404 or paid regeneration
# ---------------------------------------------------------------------------


def test_materials_permission_error_is_not_404_and_never_regenerates(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    db = live_server["app"].state.db
    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert created.status_code == 200, created.text
    before = _call_count(db, project["id"], "materials")

    _deny_read(
        monkeypatch,
        _stored_path(db, created.json()["artifact_id"]),
        lambda path: PermissionError(errno.EACCES, "permission denied", str(path)),
    )

    restored = client.get(f"/api/v1/projects/{project['id']}/materials/current")
    assert restored.status_code == 500, restored.text
    assert restored.json()["code"] == "INTERNAL_ERROR"

    repeated = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert repeated.status_code == 500, repeated.text
    assert repeated.json()["code"] == "INTERNAL_ERROR"
    assert _call_count(db, project["id"], "materials") == before


def test_report_permission_error_is_not_404_and_never_regenerates(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    db = live_server["app"].state.db
    created = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "权限错误"})
    assert created.status_code == 200, created.text
    before = _call_count(db, project["id"], "report")

    _deny_read(
        monkeypatch,
        _stored_path(db, created.json()["artifact_id"]),
        lambda path: PermissionError(errno.EACCES, "permission denied", str(path)),
    )

    restored = client.get(f"/api/v1/documents/{document_id}/reports/current", params={"focus": "权限错误"})
    assert restored.status_code == 500, restored.text
    assert restored.json()["code"] == "INTERNAL_ERROR"

    repeated = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "权限错误"})
    assert repeated.status_code == 500, repeated.text
    assert repeated.json()["code"] == "INTERNAL_ERROR"
    assert _call_count(db, project["id"], "report") == before


# ---------------------------------------------------------------------------
# commit failure cleanup (no orphan final artifact files)
# ---------------------------------------------------------------------------


def test_materials_commit_failure_discards_the_written_artifact(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, _ = _parsed_project(client, corpus)
    db = live_server["app"].state.db
    from app.services.materials_reports import materials_generation

    written: list[pathlib.Path] = []
    real_write = materials_generation.write_artifact

    def recording_write(*args, **kwargs):
        result = real_write(*args, **kwargs)
        written.append(pathlib.Path(result[0]))
        return result

    monkeypatch.setattr(materials_generation, "write_artifact", recording_write)
    _fail_commits_that_persist(monkeypatch, "materials")

    response = client.post(f"/api/v1/projects/{project['id']}/materials", json={})
    assert response.status_code == 500, response.text
    monkeypatch.undo()

    assert written, "the generation should have written a final artifact before commit"
    assert not written[0].exists(), "a failed commit must not leave an orphan artifact file"
    with db.session() as session:
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "materials")
            ).scalars()
        )


def test_report_commit_failure_discards_artifact_and_keeps_failed_error_readable(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    project, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]
    db = live_server["app"].state.db
    from app.services.materials_reports import report_generation

    written: list[pathlib.Path] = []
    real_write = report_generation.write_artifact

    def recording_write(*args, **kwargs):
        result = real_write(*args, **kwargs)
        written.append(pathlib.Path(result[0]))
        return result

    monkeypatch.setattr(report_generation, "write_artifact", recording_write)
    _fail_commits_that_persist(monkeypatch, "report")

    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "提交失败"})
    assert response.status_code == 500, response.text
    monkeypatch.undo()

    assert written, "the generation should have written a final artifact before commit"
    assert not written[0].exists(), "a failed commit must not leave an orphan artifact file"
    with db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.error_json["error"] == "RuntimeError"
        assert "simulated database commit failure" in row.error_json["message"]
        assert not list(
            session.execute(
                select(Artifact).where(Artifact.project_id == project["id"], Artifact.kind == "report")
            ).scalars()
        )


def test_report_failure_with_empty_message_keeps_error_json_readable(
    client: httpx.Client, live_server, corpus, monkeypatch
) -> None:
    _project_row, document_ids = _parsed_project(client, corpus)
    document_id = document_ids[0]

    async def fail(contract, payload, **kwargs):
        raise RuntimeError()

    monkeypatch.setattr(live_server["app"].state.gateway, "complete_structured", fail)
    response = client.post(f"/api/v1/documents/{document_id}/reports", json={"focus": "空错误信息"})
    assert response.status_code == 500, response.text

    db = live_server["app"].state.db
    with db.session() as session:
        row = session.execute(select(Report).where(Report.document_id == document_id)).scalar_one()
        assert row.status == "failed"
        assert row.error_json["error"] == "RuntimeError"
        message = row.error_json.get("message")
        assert isinstance(message, str) and message.strip()
