"""Export history compatibility and download path safety.

The pre-refactor service wrote every export below
``projects_dir/<project>/exports`` but validated downloads against the whole
``projects_dir/<project>`` tree. The refactor keeps the write location and
narrows the read root to the ``exports`` directory. These tests pin that
contract: rows created before the refactor remain downloadable, new exports
still land in the current directory, and neither the wider legacy read root nor
a symlinked directory can turn the check into an arbitrary file read.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import httpx
import pytest

from app.models import Export


def _project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _insert_export(
    db,
    *,
    export_id: str,
    project_id: str,
    content_path: pathlib.Path | str,
    checksum: str,
    manifest_path: pathlib.Path | str | None = None,
    kind: str = "markdown",
) -> None:
    with db.session() as session:
        session.add(
            Export(
                id=export_id,
                project_id=project_id,
                kind=kind,
                scope_json={},
                status="ready",
                manifest_path=str(manifest_path) if manifest_path is not None else None,
                content_path=str(content_path),
                checksum=checksum,
            )
        )


def _download(client: httpx.Client, export_id: str) -> httpx.Response:
    return client.get(f"/api/v1/exports/{export_id}/download")


def test_export_download_rejects_exports_directory_symlink_escape(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "导出符号链接拥有者")
    target = _project(client, "导出符号链接目标")

    created = client.post("/api/v1/exports", json={"project_id": target["id"], "kind": "markdown"})
    assert created.status_code == 201, created.text
    target_file = pathlib.Path(created.json()["content_path"])
    assert target_file.is_file()

    owner_exports = settings.projects_dir / owner["id"] / "exports"
    owner_exports.parent.mkdir(parents=True, exist_ok=True)
    owner_exports.symlink_to(target_file.parent, target_is_directory=True)

    export_id = "exp_symlink_root_escape"
    _insert_export(
        live_server["app"].state.db,
        export_id=export_id,
        project_id=owner["id"],
        content_path=owner_exports / target_file.name,
        checksum=hashlib.sha256(target_file.read_bytes()).hexdigest(),
    )

    response = _download(client, export_id)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


def test_export_row_created_before_refactor_still_downloads(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    project = _project(client, "重构前导出项目")
    project_id = project["id"]

    # Exactly where the pre-refactor create_export wrote: <project>/exports.
    exports_dir = settings.projects_dir / project_id / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    export_id = "exp_created_before_refactor"
    content = "# 历史导出\n\n重构前创建，路径与 checksum 均合法。\n"
    content_path = exports_dir / f"{export_id}_coscience_export.md"
    content_path.write_text(content, encoding="utf-8")
    checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
    manifest_path = exports_dir / f"{export_id}_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "export_id": export_id,
                "schema_version": 1,
                "project_id": project_id,
                "kind": "markdown",
                "provider_mode": "mock",
                "checksum": checksum,
                "checks": {"ok": True, "issues": []},
                "created_at": "2026-11-20T00:00:00Z",
                "file": content_path.name,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _insert_export(
        live_server["app"].state.db,
        export_id=export_id,
        project_id=project_id,
        content_path=content_path,
        checksum=checksum,
        manifest_path=manifest_path,
    )

    from app.services import exports as exports_service

    with live_server["app"].state.db.session() as session:
        resolved_path, stored_checksum = exports_service.export_path(session, settings, export_id)
    assert resolved_path == content_path.resolve()
    assert stored_checksum == checksum

    response = _download(client, export_id)
    assert response.status_code == 200, response.text
    assert response.content == content.encode("utf-8")
    assert response.headers["x-checksum-sha256"] == checksum


@pytest.mark.parametrize(("kind", "suffix"), [("markdown", "md"), ("csv", "csv"), ("json", "json")])
def test_new_export_still_writes_to_current_exports_root(client: httpx.Client, live_server, kind: str, suffix: str) -> None:
    settings = live_server["settings"]
    project = _project(client, f"当前导出落点{kind}")

    created = client.post("/api/v1/exports", json={"project_id": project["id"], "kind": kind})
    assert created.status_code == 201, created.text
    body = created.json()

    root = settings.projects_dir / project["id"] / "exports"
    content_path = pathlib.Path(body["content_path"])
    manifest_path = pathlib.Path(body["manifest_path"])
    assert content_path.parent == root
    assert content_path.resolve().parent == root.resolve()
    assert manifest_path.parent == root
    assert content_path.name == f"{body['export_id']}_coscience_export.{suffix}"
    assert content_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["export_id"] == body["export_id"]
    assert manifest["file"] == content_path.name
    assert manifest["checksum"] == body["checksum"]

    with live_server["app"].state.db.session() as session:
        row = session.get(Export, body["export_id"])
        assert row is not None
        assert pathlib.Path(row.content_path) == content_path
        assert pathlib.Path(row.manifest_path) == manifest_path
        assert row.checksum == body["checksum"]

    download = _download(client, body["export_id"])
    assert download.status_code == 200, download.text
    assert hashlib.sha256(download.content).hexdigest() == body["checksum"]
    assert download.headers["x-checksum-sha256"] == body["checksum"]


def test_download_rejects_legacy_project_root_and_other_outside_paths(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "导出边界拥有者")
    other = _project(client, "导出边界其他项目")

    other_export = client.post("/api/v1/exports", json={"project_id": other["id"], "kind": "markdown"})
    assert other_export.status_code == 201, other_export.text
    other_file = pathlib.Path(other_export.json()["content_path"])

    owner_dir = settings.projects_dir / owner["id"]
    owner_dir.mkdir(parents=True, exist_ok=True)
    project_root_file = owner_dir / "exp_legacy_probe_coscience_export.md"
    project_root_file.write_text("项目根目录下的普通文件", encoding="utf-8")
    artifacts_file = owner_dir / "artifacts" / "leak.md"
    artifacts_file.parent.mkdir(parents=True, exist_ok=True)
    artifacts_file.write_text("产物目录下的文件", encoding="utf-8")
    outside_file = settings.data_dir / "outside-export-probe.md"
    outside_file.write_text("数据目录下的文件", encoding="utf-8")

    cases = {
        # The old download root was the whole project directory; a row there
        # must not be revived as a "historical" export.
        "exp_legacy_project_root": project_root_file,
        "exp_project_artifacts": artifacts_file,
        "exp_other_project_exports": other_file,
        "exp_exports_parent_traversal": owner_dir / "exports" / ".." / project_root_file.name,
        "exp_data_dir_outside": outside_file,
    }
    db = live_server["app"].state.db
    for export_id, path in cases.items():
        _insert_export(db, export_id=export_id, project_id=owner["id"], content_path=path, checksum="0" * 64)
        response = _download(client, export_id)
        assert response.status_code == 422, (export_id, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED"
        assert "项目根目录".encode() not in response.content
        assert "产物目录".encode() not in response.content
        assert "数据目录".encode() not in response.content

    # A crafted project_id must not be able to point the root at another project.
    _insert_export(
        db,
        export_id="exp_project_id_traversal",
        project_id=f"../{other['id']}",
        content_path=other_file,
        checksum=hashlib.sha256(other_file.read_bytes()).hexdigest(),
    )
    response = _download(client, "exp_project_id_traversal")
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


def test_download_rejects_symlink_escapes_inside_exports(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "导出符号链接文件拥有者")
    other = _project(client, "导出符号链接文件目标")

    other_export = client.post("/api/v1/exports", json={"project_id": other["id"], "kind": "markdown"})
    assert other_export.status_code == 201, other_export.text
    other_file = pathlib.Path(other_export.json()["content_path"])

    exports_dir = settings.projects_dir / owner["id"] / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = settings.data_dir / "symlink-target-dir"
    outside_dir.mkdir(parents=True, exist_ok=True)
    secret = outside_dir / "secret.md"
    secret.write_text("符号链接目标秘密", encoding="utf-8")

    file_link = exports_dir / "file-link.md"
    file_link.symlink_to(secret)
    dir_link = exports_dir / "dir-link"
    dir_link.symlink_to(outside_dir, target_is_directory=True)
    sibling_link = exports_dir / "sibling-link.md"
    sibling_link.symlink_to(other_file)

    db = live_server["app"].state.db
    cases = {
        "exp_symlink_file_escape": file_link,
        "exp_symlink_directory_escape": dir_link / secret.name,
        "exp_symlink_sibling_project": sibling_link,
    }
    for export_id, path in cases.items():
        _insert_export(
            db,
            export_id=export_id,
            project_id=owner["id"],
            content_path=path,
            checksum=hashlib.sha256(other_file.read_bytes()).hexdigest(),
        )
        response = _download(client, export_id)
        assert response.status_code == 422, (export_id, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED"
        assert "符号链接目标秘密".encode() not in response.content


def test_new_export_refuses_symlinked_exports_directory(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "新导出符号链接拥有者")
    target = _project(client, "新导出符号链接目标")

    created = client.post("/api/v1/exports", json={"project_id": target["id"], "kind": "markdown"})
    assert created.status_code == 201, created.text
    target_exports = pathlib.Path(created.json()["content_path"]).parent
    before = {path.name for path in target_exports.iterdir()}

    owner_exports = settings.projects_dir / owner["id"] / "exports"
    owner_exports.parent.mkdir(parents=True, exist_ok=True)
    owner_exports.symlink_to(target_exports, target_is_directory=True)

    response = client.post("/api/v1/exports", json={"project_id": owner["id"], "kind": "markdown"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert {path.name for path in target_exports.iterdir()} == before


def test_new_export_refuses_symlinked_project_directory(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "新导出项目目录链接拥有者")
    target = _project(client, "新导出项目目录链接目标")

    created = client.post("/api/v1/exports", json={"project_id": target["id"], "kind": "markdown"})
    assert created.status_code == 201, created.text
    target_exports = pathlib.Path(created.json()["content_path"]).parent
    before = {path.name for path in target_exports.iterdir()}

    owner_dir = settings.projects_dir / owner["id"]
    owner_dir.parent.mkdir(parents=True, exist_ok=True)
    owner_dir.symlink_to(settings.projects_dir / target["id"], target_is_directory=True)

    response = client.post("/api/v1/exports", json={"project_id": owner["id"], "kind": "markdown"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    assert {path.name for path in target_exports.iterdir()} == before


def test_export_download_rejects_project_directory_symlink_escape(client: httpx.Client, live_server) -> None:
    settings = live_server["settings"]
    owner = _project(client, "导出项目目录符号链接拥有者")
    target = _project(client, "导出项目目录符号链接目标")

    created = client.post("/api/v1/exports", json={"project_id": target["id"], "kind": "markdown"})
    assert created.status_code == 201, created.text
    target_file = pathlib.Path(created.json()["content_path"])

    owner_dir = settings.projects_dir / owner["id"]
    owner_dir.parent.mkdir(parents=True, exist_ok=True)
    owner_dir.symlink_to(settings.projects_dir / target["id"], target_is_directory=True)

    export_id = "exp_project_dir_symlink_escape"
    _insert_export(
        live_server["app"].state.db,
        export_id=export_id,
        project_id=owner["id"],
        content_path=owner_dir / "exports" / target_file.name,
        checksum=hashlib.sha256(target_file.read_bytes()).hexdigest(),
    )

    response = _download(client, export_id)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
