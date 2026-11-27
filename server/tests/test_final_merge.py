"""Final merge integrity: authoritative undo set, complete progress coverage, preview order.

These probes drive the real HTTP sidecar and tamper with the persisted
``MergeOperation`` snapshot only where a damaged or older snapshot is the
subject. They pin three policies:

- ``merged_ids_json`` is the authority for what a merge changed: it must be a
  non-empty list of non-empty strings and the snapshot's document set must
  equal it exactly. A self-consistent truncation or an extra document is a
  CONFLICT, never a partial restore.
- both progress maps must cover the merged documents plus the master exactly.
  A missing or extra entry is a CONFLICT and nothing is restored.
- ``merge-preview`` orders the documents inside each group by numeric
  ``paper_no`` (P1, P2, ... P12), not by string order.

A normal snapshot still undoes cleanly, and older operations stay locked
behind strict reverse order.
"""

from __future__ import annotations

import copy

import httpx
import pytest

from app.models import Document, MergeOperation, ReadingProgress
from tests.conftest import import_corpus


def _project(client: httpx.Client, name: str) -> dict:
    response = client.post("/api/v1/projects", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _documents(client: httpx.Client, project_id: str, corpus, count: int) -> list[str]:
    imported = import_corpus(client, project_id, corpus[:count])
    assert imported["imported"] == count, imported
    return [item["document_id"] for item in imported["files"]]


def _merge(client: httpx.Client, project_id: str, master_id: str, merged_ids: list[str]) -> httpx.Response:
    return client.post(
        f"/api/v1/projects/{project_id}/merge",
        json={"master_document_id": master_id, "merged_ids": merged_ids},
    )


def _undo(client: httpx.Client, project_id: str, operation_id: str) -> httpx.Response:
    return client.post(f"/api/v1/projects/{project_id}/merge/{operation_id}/undo")


def _set_progress(client: httpx.Client, document_id: str, page_index: int) -> None:
    response = client.put(f"/api/v1/documents/{document_id}/progress", json={"page_index": page_index})
    assert response.status_code == 200, response.text


def _assert_operation_still_applied(live_server, operation_id: str, master_id: str, merged_ids: list[str]) -> None:
    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        assert operation.undone_at is None
        for document_id in merged_ids:
            document = session.get(Document, document_id)
            assert document.deleted_at is not None, "冲突后不得恢复文献"
            assert document.merged_into == master_id
            assert session.get(ReadingProgress, document_id) is None


def _stored_progress(live_server, document_id: str) -> ReadingProgress | None:
    with live_server["app"].state.db.session() as session:
        return session.get(ReadingProgress, document_id)


# ---------------------------------------------------------------------------
# merged_ids_json is the authority for the undo set
# ---------------------------------------------------------------------------


def test_undo_rejects_self_consistent_truncated_snapshot(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "快照自洽截断")
    master_id, first_duplicate, second_duplicate = _documents(client, project["id"], corpus, 3)
    _set_progress(client, second_duplicate, 6)
    merged = _merge(client, project["id"], master_id, [first_duplicate, second_duplicate])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        assert operation.merged_ids_json == [first_duplicate, second_duplicate]
        snapshot = copy.deepcopy(operation.undo_json)
        # remove one merged document from every section: the snapshot remains
        # internally consistent, so only merged_ids_json can expose the loss
        snapshot["documents"].pop(second_duplicate)
        snapshot["reading_progress"].pop(second_duplicate)
        snapshot["reading_progress_after"].pop(second_duplicate)
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    _assert_operation_still_applied(live_server, operation_id, master_id, [first_duplicate, second_duplicate])
    assert _stored_progress(live_server, master_id).last_page_index == 6


def test_undo_rejects_snapshot_document_outside_merged_ids(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "快照多余文献")
    master_id, duplicate_id, bystander_id = _documents(client, project["id"], corpus, 3)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        snapshot = copy.deepcopy(operation.undo_json)
        merged_at = snapshot["documents"][duplicate_id]["merged_at"]
        snapshot["documents"][bystander_id] = {
            "deleted_at": None,
            "merged_into": None,
            "merged_at": merged_at,
        }
        snapshot["reading_progress"][bystander_id] = None
        snapshot["reading_progress_after"][bystander_id] = None
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    _assert_operation_still_applied(live_server, operation_id, master_id, [duplicate_id])
    assert _stored_progress(live_server, bystander_id).last_page_index == 0


@pytest.mark.parametrize("corruption", ["empty", "blank", "non_string", "scalar", "missing"])
def test_undo_requires_merged_ids_json_to_be_non_empty_string_list(
    client: httpx.Client, live_server, corpus, corruption: str
) -> None:
    project = _project(client, f"合并文献列表-{corruption}")
    master_id, duplicate_id = _documents(client, project["id"], corpus, 2)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        operation.merged_ids_json = {
            "empty": [],
            "blank": ["  "],
            "non_string": [duplicate_id, 17],
            "scalar": duplicate_id,
            "missing": None,
        }[corruption]

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    _assert_operation_still_applied(live_server, operation_id, master_id, [duplicate_id])


# ---------------------------------------------------------------------------
# both progress maps must cover merged documents plus the master exactly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("map_name", "corruption"),
    [
        ("reading_progress", "missing_merged"),
        ("reading_progress", "missing_master"),
        ("reading_progress", "extra"),
        ("reading_progress_after", "missing_merged"),
        ("reading_progress_after", "missing_master"),
        ("reading_progress_after", "extra"),
    ],
)
def test_undo_requires_progress_maps_to_cover_documents_and_master(
    client: httpx.Client, live_server, corpus, map_name: str, corruption: str
) -> None:
    project = _project(client, f"进度覆盖-{map_name}-{corruption}")
    master_id, duplicate_id, bystander_id = _documents(client, project["id"], corpus, 3)
    _set_progress(client, duplicate_id, 4)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]

    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        snapshot = copy.deepcopy(operation.undo_json)
        if corruption == "missing_merged":
            snapshot[map_name].pop(duplicate_id)
        elif corruption == "missing_master":
            snapshot[map_name].pop(master_id)
        else:
            snapshot[map_name][bystander_id] = {
                "last_page_index": 99,
                "max_page_read": 99,
                "status": "reading",
                "last_reviewed_at": None,
            }
        operation.undo_json = snapshot

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "CONFLICT"
    _assert_operation_still_applied(live_server, operation_id, master_id, [duplicate_id])
    assert _stored_progress(live_server, master_id).last_page_index == 4
    assert _stored_progress(live_server, bystander_id).last_page_index == 0


# ---------------------------------------------------------------------------
# preview ordering
# ---------------------------------------------------------------------------


def test_merge_preview_orders_group_documents_by_numeric_paper_no(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "预览数值排序")
    document_ids = _documents(client, project["id"], corpus, 6)
    shared_doi = "10.9999/final-preview-order"
    with live_server["app"].state.db.session() as session:
        for document_id in document_ids:
            session.get(Document, document_id).doi = shared_doi
        for number in range(7, 13):
            session.add(
                Document(
                    id=f"doc_final_preview_{number:02d}",
                    project_id=project["id"],
                    paper_no=f"P{number}",
                    title=f"数值排序预印本 {number}",
                    year=2024,
                    doi=shared_doi,
                    file_sha256=f"{number:064x}",
                    file_size=1,
                    stored_path=str(corpus[0]),
                )
            )

    groups = client.post(f"/api/v1/projects/{project['id']}/merge-preview").json()["groups"]
    doi_groups = [group for group in groups if group["basis"] == "doi"]
    assert len(doi_groups) == 1, groups
    assert [item["paper_no"] for item in doi_groups[0]["documents"]] == [f"P{number}" for number in range(1, 13)]


# ---------------------------------------------------------------------------
# normal undo and strict reverse order are preserved
# ---------------------------------------------------------------------------


def test_normal_snapshot_still_undoes_and_restores_progress(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "正常快照撤销")
    master_id, duplicate_id = _documents(client, project["id"], corpus, 2)
    _set_progress(client, duplicate_id, 4)
    merged = _merge(client, project["id"], master_id, [duplicate_id])
    assert merged.status_code == 200, merged.text
    operation_id = merged.json()["operation_id"]
    assert _stored_progress(live_server, master_id).last_page_index == 4

    response = _undo(client, project["id"], operation_id)
    assert response.status_code == 200, response.text
    assert response.json()["restored"] == [duplicate_id]
    with live_server["app"].state.db.session() as session:
        operation = session.get(MergeOperation, operation_id)
        assert operation.undone_at is not None
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is None
        assert duplicate.merged_into is None
    assert _stored_progress(live_server, duplicate_id).last_page_index == 4
    assert _stored_progress(live_server, master_id).last_page_index == 0


def test_undo_keeps_strict_reverse_order_across_two_merges(client: httpx.Client, live_server, corpus) -> None:
    project = _project(client, "严格逆序撤销")
    master_id, first_duplicate, second_duplicate = _documents(client, project["id"], corpus, 3)
    _set_progress(client, first_duplicate, 4)
    _set_progress(client, second_duplicate, 9)
    first = _merge(client, project["id"], master_id, [first_duplicate])
    assert first.status_code == 200, first.text
    first_id = first.json()["operation_id"]
    second = _merge(client, project["id"], master_id, [second_duplicate])
    assert second.status_code == 200, second.text
    second_id = second.json()["operation_id"]

    early = _undo(client, project["id"], first_id)
    assert early.status_code == 409, early.text
    assert early.json()["code"] == "CONFLICT"
    assert early.json()["scope"]["later_operation_id"] == second_id
    _assert_operation_still_applied(live_server, first_id, master_id, [first_duplicate])
    _assert_operation_still_applied(live_server, second_id, master_id, [second_duplicate])

    later = _undo(client, project["id"], second_id)
    assert later.status_code == 200, later.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, second_duplicate).deleted_at is None
        assert session.get(Document, first_duplicate).deleted_at is not None
    assert _stored_progress(live_server, master_id).last_page_index == 4
    assert _stored_progress(live_server, second_duplicate).last_page_index == 9

    earlier = _undo(client, project["id"], first_id)
    assert earlier.status_code == 200, earlier.text
    with live_server["app"].state.db.session() as session:
        assert session.get(Document, first_duplicate).deleted_at is None
    assert _stored_progress(live_server, first_duplicate).last_page_index == 4
    assert _stored_progress(live_server, master_id).last_page_index == 0
