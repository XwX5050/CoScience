"""Desktop path-based multi-file import (native open dialog → sidecar reads)."""


def test_import_paths_imports_multiple(client, project, corpus) -> None:
    paths = [str(path) for path in corpus[:3]]
    response = client.post(f"/api/v1/projects/{project['id']}/imports/paths", json={"paths": paths})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["imported"] == 3
    assert {item["status"] for item in data["files"]} == {"imported"}


def test_import_paths_missing_file_is_failed_not_fatal(client, project, corpus, tmp_path) -> None:
    paths = [str(corpus[0]), str(tmp_path / "missing.pdf")]
    response = client.post(f"/api/v1/projects/{project['id']}/imports/paths", json={"paths": paths})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["imported"] == 1
    by_name = {item["filename"]: item for item in data["files"]}
    assert by_name["missing.pdf"]["status"] == "failed"


def test_import_paths_requires_nonempty_list(client, project) -> None:
    response = client.post(f"/api/v1/projects/{project['id']}/imports/paths", json={"paths": []})
    assert response.status_code == 422


def test_import_paths_rejects_non_pdf(client, project, tmp_path) -> None:
    bad = tmp_path / "notes.txt"
    bad.write_text("not a pdf")
    response = client.post(f"/api/v1/projects/{project['id']}/imports/paths", json={"paths": [str(bad)]})
    data = response.json()
    assert data["imported"] == 0
    assert data["files"][0]["status"] == "failed"
