"""Round-14: local document filtering, tag safety, relevance ratings and
note<->evidence linking.

Red tests first: every feature below is asserted as MISSING currently.
"""

from __future__ import annotations

import httpx
from sqlalchemy import func, select

from app.models import ModelCall, Note, Tag
from tests.conftest import import_corpus, wait_task
from tests.test_round12_merge_questions import _project


def _parsed(client: httpx.Client, project_id: str, corpus, count: int) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return document_ids


# ---------------------------------------------------------------------------
# 1) document listing filters (real data filtering, strict project isolation)
# ---------------------------------------------------------------------------


def test_document_filters_title_author_year_and_tags(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "筛选项目")
    document_ids = _parsed(client, project["id"], corpus, 2)
    first_id = document_ids[0]

    # a tag on the first document only
    tag = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "重点", "document_ids": [first_id]})
    assert tag.status_code == 201, tag.text

    base = client.get(f"/api/v1/projects/{project['id']}/documents").json()["items"]

    # title keyword filter narrows results server-side
    title_keyword = base[0]["title"].split()[0]
    by_title = client.get(f"/api/v1/projects/{project['id']}/documents", params={"title": title_keyword}).json()["items"]
    assert 0 < len(by_title) <= len(base)
    assert all(title_keyword.lower() in item["title"].lower() for item in by_title)

    # author keyword filter
    authors = base[0]["authors"] or []
    if authors:
        author_keyword = authors[0].split()[-1]
        by_author = client.get(f"/api/v1/projects/{project['id']}/documents", params={"author": author_keyword}).json()["items"]
        assert by_author and any(author_keyword.lower() in " ".join(item["authors"]).lower() for item in by_author)

    # year range filter (both bounds)
    year = base[0]["year"] or 2024
    in_range = client.get(
        f"/api/v1/projects/{project['id']}/documents", params={"year_from": year - 1, "year_to": year + 1}
    ).json()["items"]
    assert any(item["id"] == base[0]["id"] for item in in_range)
    out_of_range = client.get(f"/api/v1/projects/{project['id']}/documents", params={"year_from": 1900, "year_to": 1901}).json()["items"]
    assert all(item["year"] is None or not (1900 <= item["year"] <= 1901) for item in out_of_range)

    # tag filter selects exactly the tagged document
    by_tag = client.get(f"/api/v1/projects/{project['id']}/documents", params={"tag": "重点"}).json()["items"]
    assert [item["id"] for item in by_tag] == [first_id]


def test_document_filters_reading_annotation_and_status(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "状态筛选项目")
    document_ids = _parsed(client, project["id"], corpus, 2)
    read_id, unread_id = document_ids

    client.put(f"/api/v1/documents/{read_id}/progress", json={"page_index": 3, "max_page_read": 3})
    progress = client.get(f"/api/v1/documents/{read_id}/progress").json()
    assert progress["status"] in {"reading", "in_progress"}
    annotation = client.post(
        f"/api/v1/documents/{unread_id}/annotations",
        json={"evidence_id": None, "kind": "support", "comment": "待查", "quote": ""},
    )
    assert annotation.status_code in (201, 422)  # quote-less may be rejected; the annotation filter is what matters

    read_status = progress["status"]
    reading = client.get(f"/api/v1/projects/{project['id']}/documents", params={"reading_status": read_status}).json()["items"]
    assert {item["id"] for item in reading} == {read_id}
    unread = client.get(f"/api/v1/projects/{project['id']}/documents", params={"reading_status": "unread"}).json()["items"]
    assert read_id not in {item["id"] for item in unread}

    parsed_only = client.get(f"/api/v1/projects/{project['id']}/documents", params={"parse_status": "parsed"}).json()["items"]
    assert {item["id"] for item in parsed_only} == set(document_ids)

    with_annotation = client.get(f"/api/v1/projects/{project['id']}/documents", params={"has_annotation": "true"}).json()["items"]
    assert {item["id"] for item in with_annotation} == ({unread_id} if annotation.status_code == 201 else set())
    without_annotation = client.get(f"/api/v1/projects/{project['id']}/documents", params={"has_annotation": "false"}).json()["items"]
    assert unread_id not in {item["id"] for item in without_annotation} or annotation.status_code != 201


def test_document_filters_reject_illegal_params(client: httpx.Client, corpus) -> None:
    project = _project(client, "非法筛选项目")
    response = client.get(f"/api/v1/projects/{project['id']}/documents", params={"year_from": "not-a-year"})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"
    response = client.get(f"/api/v1/projects/{project['id']}/documents", params={"reading_status": "bogus"})
    assert response.status_code == 422
    response = client.get(f"/api/v1/projects/{project['id']}/documents", params={"year_from": 2030, "year_to": 2000})
    assert response.status_code == 422
    # filter evidence states are restricted too
    response = client.get(f"/api/v1/projects/{project['id']}/documents", params={"evidence_state": "bogus"})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 2) local search must not call the model
# ---------------------------------------------------------------------------


def test_local_search_does_not_call_model(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "本地检索项目")
    _parsed(client, project["id"], corpus, 1)
    db = live_server["app"].state.db
    with db.session() as session:
        before = int(session.execute(select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project["id"])).scalar() or 0)

    response = client.get(f"/api/v1/evidence?project_id={project['id']}&query=反馈")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rewrite_source"] == "local"
    assert body.get("degraded_reason") in (None, "")
    assert body["keywords"], body
    assert body["results"], body

    with db.session() as session:
        after = int(session.execute(select(func.count()).select_from(ModelCall).where(ModelCall.project_id == project["id"])).scalar() or 0)
    assert after == before, "独立本地检索不得触发任何 ModelCall"


# ---------------------------------------------------------------------------
# 3) tags via a service layer
# ---------------------------------------------------------------------------


def test_tag_service_validates_name_duplicates_and_scope(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "标签安全项目")
    document_ids = _parsed(client, project["id"], corpus, 1)

    # empty name
    response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "   "})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"

    # overly long name
    response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "长" * 81})
    assert response.status_code == 422

    # duplicate name is an explicit conflict
    first_response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "方法类"})
    assert first_response.status_code == 201
    duplicate = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "方法类"})
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "CONFLICT"

    # duplicate document_ids in the request are deduped silently (not an error)
    created = client.post(
        f"/api/v1/projects/{project['id']}/tags", json={"name": "去重标签", "document_ids": [document_ids[0], document_ids[0]]}
    )
    assert created.status_code == 201, created.text
    assert created.json()["document_ids"] == [document_ids[0]]

    # cross-project ids are rejected without partial writes
    stranger = _project(client, "标签外部项目")
    stranger_docs = client.get(f"/api/v1/projects/{stranger['id']}/documents").json()["items"]
    response = client.post(
        f"/api/v1/projects/{project['id']}/tags",
        json={"name": "跨项目标签", "document_ids": [stranger_docs[0]["id"] if stranger_docs else "doc_unknown"]},
    )
    assert response.status_code == 422
    db = live_server["app"].state.db
    with db.session() as session:
        exists = session.execute(select(Tag).where(Tag.name == "跨项目标签")).scalars().first()
        assert exists is None, "非法输入不得留下标签"

    # color must come from the enum
    response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "颜色标签", "color": "neon-pink"})
    assert response.status_code == 422


def test_tag_filter_survives_document_merge(client: httpx.Client, live_server, corpus) -> None:
    """A tag attached to both versions stays usable after merging versions."""
    project = _project(client, "合并后标签项目")
    first = import_corpus(client, project["id"], [corpus[0]])
    doc1 = first["files"][0]["document_id"]
    client.delete(f"/api/v1/documents/{doc1}")
    second = import_corpus(client, project["id"], [corpus[0]])
    doc2 = second["files"][0]["document_id"]
    client.post(f"/api/v1/documents/{doc1}/restore")

    tag_response = client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "版本保留", "document_ids": [doc1, doc2]})
    assert tag_response.status_code == 201, tag_response.text
    merge = client.post(f"/api/v1/projects/{project['id']}/merge", json={"master_document_id": doc1, "merged_ids": [doc2]})
    assert merge.status_code == 200, merge.text

    by_tag = client.get(f"/api/v1/projects/{project['id']}/documents", params={"tag": "版本保留"}).json()["items"]
    assert [item["id"] for item in by_tag] == [doc1]


# ---------------------------------------------------------------------------
# 4) relevance ratings
# ---------------------------------------------------------------------------


def test_materials_relevance_levels_only_enum(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "相关度项目")
    _parsed(client, project["id"], corpus, 1)
    created = client.post(f"/api/v1/projects/{project['id']}/materials", json={}).json()
    assert created["reused"] is False

    # store relevance levels on cards via the payload contract
    updated = client.post(f"/api/v1/projects/{project['id']}/materials", json={"relevance": "high"})
    assert updated.status_code == 200, updated.text

    # invalid level is rejected
    rejected = client.post(f"/api/v1/projects/{project['id']}/materials", json={"relevance": "very-relevant"})
    assert rejected.status_code == 422
    assert rejected.json()["code"] == "VALIDATION_FAILED"

    # filtering by relevance only accepts the enum
    response = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "extreme"})
    assert response.status_code == 422

    # unrated is the default for old material (not low)
    current = client.get(f"/api/v1/projects/{project['id']}/materials/current").json()
    assert current["content"]["cards"][0].get("relevance_level", "unrated") in {"unrated", "high", "medium", "low"}
    low = client.get(f"/api/v1/projects/{project['id']}/materials/current", params={"relevance": "low"}).json()
    assert low["content"]["cards"] == [], "unrated 不得当作 low 参与筛选"


# ---------------------------------------------------------------------------
# 5) note <-> evidence links from the evidence page
# ---------------------------------------------------------------------------


def _evidence_rows(client: httpx.Client, project_id: str, document_id: str, limit: int = 3) -> list[dict]:
    return client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit={limit}").json()["results"]


def test_note_evidence_linking_multi_select_and_cross_project_rejected(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "笔记关联项目")
    document_ids = _parsed(client, project["id"], corpus, 1)
    rows = _evidence_rows(client, project["id"], document_ids[0])
    assert len(rows) >= 2

    note = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"title": "双证据笔记", "body": "两条证据相互支撑。", "links": [
            {"type": "evidence", "id": rows[0]["evidence_id"]},
            {"type": "evidence", "id": rows[1]["evidence_id"]},
        ]},
    )
    assert note.status_code == 201, note.text
    stored = client.get(f"/api/v1/projects/{project['id']}/notes").json()["items"]
    mine = next(item for item in stored if item["id"] == note.json()["id"])
    assert {link["id"] for link in mine["links"]} == {rows[0]["evidence_id"], rows[1]["evidence_id"]}
    # no forged duplicates
    assert len(mine["links"]) == 2

    # the backlink resolves on the evidence side
    detail = client.get(f"/api/v1/evidence/{rows[0]['evidence_id']}").json()
    note_backlinks = [link for link in detail["backlinks"] if link["type"] == "note" and link["note_id"] == note.json()["id"]]
    assert note_backlinks, detail["backlinks"]

    # cross-project evidence is rejected
    stranger = _project(client, "笔记外部项目")
    stranger_ids = _parsed(client, stranger["id"], corpus, 1)
    stranger_rows = _evidence_rows(client, stranger["id"], stranger_ids[0], 1)
    response = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"title": "跨项目", "body": "x", "links": [{"type": "evidence", "id": stranger_rows[0]["evidence_id"]}]},
    )
    assert response.status_code in (404, 422)
    db = live_server["app"].state.db
    with db.session() as session:
        exists = session.execute(select(Note).where(Note.title == "跨项目")).scalars().first()
        assert exists is None

    # plain-text forged ids never pass
    response = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"title": "伪造", "body": "x", "links": [{"type": "evidence", "id": "EV-forged-by-user"}]},
    )
    assert response.status_code == 404
