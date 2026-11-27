"""Independent local-library filters, tag boundaries and offline retrieval."""

from __future__ import annotations

import re

import httpx
from sqlalchemy import select

from app.models import Document, ModelCall, Tag
from tests.conftest import import_corpus, wait_task


def _project_with_two_documents(client: httpx.Client, corpus) -> tuple[dict, list[str]]:
    project = client.post("/api/v1/projects", json={"name": "本地文献筛选"}).json()
    imported = import_corpus(client, project["id"], corpus[:2])
    return project, [item["document_id"] for item in imported["files"]]


def test_document_filters_title_author_year_and_reading_annotation(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _project_with_two_documents(client, corpus)
    first, second = document_ids
    with live_server["app"].state.db.session() as session:
        for document_id, author, year in ((first, "Alice Example", 2023), (second, "Bob Example", 2024)):
            document = session.get(Document, document_id)
            document.authors_json = [author]
            document.year = year
    client.put(f"/api/v1/documents/{second}/progress", json={"page_index": 2})
    created = client.post(f"/api/v1/documents/{first}/annotations", json={"kind": "question", "comment": "需要复核"})
    assert created.status_code == 201, created.text

    response = client.get(
        f"/api/v1/projects/{project['id']}/documents",
        params={"query": "Immediate", "author": "Alice", "year_from": 2023, "year_to": 2023},
    )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [first]
    unread = client.get(f"/api/v1/projects/{project['id']}/documents", params={"reading_status": "unread"})
    assert [item["id"] for item in unread.json()["items"]] == [first]
    annotated = client.get(f"/api/v1/projects/{project['id']}/documents", params={"has_annotations": "true"})
    assert [item["id"] for item in annotated.json()["items"]] == [first]


def test_tag_filter_and_cross_project_or_duplicate_tags_are_rejected(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _project_with_two_documents(client, corpus)
    other = client.post("/api/v1/projects", json={"name": "其他项目"}).json()
    outsider = import_corpus(client, other["id"], corpus[:1])["files"][0]["document_id"]
    tag = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "待读", "color": "slate", "document_ids": [document_ids[0]]})
    assert tag.status_code == 201, tag.text
    filtered = client.get(f"/api/v1/projects/{project['id']}/documents", params={"tag_id": tag.json()["id"]})
    assert [item["id"] for item in filtered.json()["items"]] == [document_ids[0]]

    cross = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "越界", "document_ids": [outsider]})
    assert cross.status_code == 422, cross.text
    duplicate = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "待读", "document_ids": []})
    assert duplicate.status_code == 409, duplicate.text
    with live_server["app"].state.db.session() as session:
        names = session.execute(select(Tag.name).where(Tag.project_id == project["id"])).scalars().all()
        assert names.count("待读") == 1
        assert "越界" not in names


def test_local_evidence_search_does_not_create_model_calls(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _project_with_two_documents(client, corpus)
    task = client.post(f"/api/v1/documents/{document_ids[0]}/reprocess", json={"stage": "parse"}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"
    evidence = client.get(f"/api/v1/evidence?project_id={project['id']}&document_id={document_ids[0]}&limit=1").json()["results"][0]
    match = re.search(r"[A-Za-z]{4,}", evidence["quote"])
    query = match.group(0) if match else evidence["quote"][:4]
    with live_server["app"].state.db.session() as session:
        before = len(session.execute(select(ModelCall)).scalars().all())
    response = client.get(
        "/api/v1/evidence",
        params={"project_id": project["id"], "document_id": document_ids[0], "query": query, "rewrite": "local"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"], query
    assert response.json().get("rewrite_source") in {"local", "none"}
    with live_server["app"].state.db.session() as session:
        after = len(session.execute(select(ModelCall)).scalars().all())
    assert after == before, "独立本地检索不应产生大模型调用"
