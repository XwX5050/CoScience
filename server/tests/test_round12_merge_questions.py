"""Round-12: document version merge with reversible snapshots + user-driven
question follow-ups + evidence backlinks (messages & notes).

Merge policy under test:
- candidates need an explicit DOI / file-hash reason (never title similarity);
- validation errors are explicit, never silently skipped;
- user-linked rows (reading progress, annotations, questions, tags) are
  migrated with a full reversible snapshot in ONE transaction;
- original provenance rows (evidence/claims/matrix/message links) are NEVER
  re-pointed across documents; the affected matrix is marked stale for an
  explicit user rerun, not auto-regenerated;
- undo only reverts what the operation changed; conflicts (later independent
  changes) abort without half-migration; repeat undo fails explicitly.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from app.models import (
    Annotation,
    Document,
    DocumentTag,
    EvidenceLink,
    Matrix,
    Question,
    ReadingProgress,
)
from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, name: str) -> dict:
    return client.post(
        "/api/v1/projects",
        json={"name": name, "research_direction": "反馈与学习", "research_question": "反馈如何影响学习？", "purpose": "综述"},
    ).json()


def _duplicate_project(client: httpx.Client, live_server, one_pdf) -> tuple[dict, list[str]]:
    """Two documents of the SAME file: archive → re-import → restore. The
    import layer rejects exact duplicates, so this is the reachable state for
    "duplicate file" version candidates."""
    project = _project(client, f"版本合并-{one_pdf.name}")
    first = import_corpus(client, project["id"], [one_pdf])
    doc1 = first["files"][0]["document_id"]
    client.delete(f"/api/v1/documents/{doc1}")
    second = import_corpus(client, project["id"], [one_pdf])
    doc2 = second["files"][0]["document_id"]
    restored = client.post(f"/api/v1/documents/{doc1}/restore")
    assert restored.status_code == 200, restored.text
    assert doc1 != doc2
    for document_id in (doc1, doc2):
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    return project, [doc1, doc2]


def _doi_duplicate_project(client: httpx.Client, live_server, pdf_a, pdf_b) -> tuple[dict, list[str]]:
    """Two DIFFERENT files carrying the same DOI (preprint vs published): an
    explicit DOI-level version candidate."""
    project = _project(client, "DOI版本合并")
    imported = import_corpus(client, project["id"], [pdf_a, pdf_b])
    document_ids = [item["document_id"] for item in imported["files"]]
    for document_id in document_ids:
        task = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
        assert wait_task(client, task["task_id"])["state"] == "complete"
    # parse assigns DOI from PDF metadata; set it AFTER parsing so the two
    # different files carry the same DOI (preprint vs published versions)
    with live_server["app"].state.db.session() as session:
        for document_id in document_ids:
            document = session.get(Document, document_id)
            document.doi = "10.9999/version-test"
    return project, document_ids


# ---------------------------------------------------------------------------
# candidate detection
# ---------------------------------------------------------------------------


def test_merge_preview_reports_explicit_reasons_never_titles(client: httpx.Client, live_server, corpus) -> None:
    if corpus[0].read_bytes() == corpus[1].read_bytes():
        pytest.skip("corpus files must differ for this scenario")
    # different files, same DOI -> one candidate group with an explicit DOI reason
    project, document_ids = _doi_duplicate_project(client, live_server, corpus[0], corpus[1])
    groups = client.post(f"/api/v1/projects/{project['id']}/merge-preview").json()["groups"]
    assert len(groups) == 1, groups
    group = groups[0]
    assert len(group["documents"]) == 2
    assert "DOI 相同" in group["reason"]
    assert "10.9999/version-test" in group["reason"]

    # the same file imported twice (archive → re-import → restore) -> hash reason
    hash_project, hash_ids = _duplicate_project(client, live_server, corpus[0])
    groups = client.post(f"/api/v1/projects/{hash_project['id']}/merge-preview").json()["groups"]
    assert groups and any("SHA-256" in g["reason"] for g in groups), groups

    # different files with no shared DOI/hash must NOT be grouped (no title matching)
    other = _project(client, "相似标题不合并")
    import_corpus(client, other["id"], [corpus[0], corpus[1]])
    groups = client.post(f"/api/v1/projects/{other['id']}/merge-preview").json()["groups"]
    assert groups == []


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def test_merge_rejects_illegal_inputs_explicitly(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _duplicate_project(client, live_server, corpus[0])
    master_id, duplicate_id = document_ids

    # master inside merged list
    response = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [master_id, duplicate_id]},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"

    # cross-project document
    stranger = _project(client, "外部项目")
    stranger_docs = import_corpus(client, stranger["id"], [corpus[0]])["files"]
    response = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [stranger_docs[0]["document_id"]]},
    )
    assert response.status_code == 422
    assert "不属于当前项目" in response.json()["message"]

    # missing master
    response = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": "doc_missing", "merged_ids": [duplicate_id]},
    )
    assert response.status_code == 404

    # duplicate ids in the merged list are deduped, not an error
    response = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id, duplicate_id]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["merged"] == [duplicate_id]


# ---------------------------------------------------------------------------
# migration + reversible snapshot
# ---------------------------------------------------------------------------


def _seed_user_data(client: httpx.Client, db, project: dict, master_id: str, duplicate_id: str) -> None:
    # reading progress on the duplicate version only
    client.put(f"/api/v1/documents/{duplicate_id}/progress", json={"page_index": 4, "max_page_read": 4})
    # annotation bound to the duplicate version (quote from its real text)
    evidence = client.get(
        f"/api/v1/evidence?project_id={project['id']}&document_id={duplicate_id}&limit=1"
    ).json()["results"]
    assert evidence
    annotation = client.post(
        f"/api/v1/documents/{duplicate_id}/annotations",
        json={"evidence_id": evidence[0]["evidence_id"], "kind": "support", "comment": "版本批注", "quote": evidence[0]["quote"][:60]},
    )
    assert annotation.status_code == 201, annotation.text
    # a question pinned to the duplicate version
    client.post(f"/api/v1/projects/{project['id']}/questions", json={"body": "两个版本的样本一致吗？", "document_id": duplicate_id})
    # a tag applied to the duplicate version
    client.post(f"/api/v1/projects/{project['id']}/tags", json={"name": "需核对", "document_ids": [duplicate_id]})


def test_merge_migrates_user_data_and_undo_restores_everything(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _duplicate_project(client, live_server, corpus[0])
    master_id, duplicate_id = document_ids
    db = live_server["app"].state.db

    # build artifacts (cards + matrix) so the stale-marking path is real
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": document_ids}).json()
    assert wait_task(client, task["task_id"])["state"] == "complete"

    _seed_user_data(client, db, project, master_id, duplicate_id)

    # pre-state snapshot via direct DB reads (not the API)
    with db.session() as session:
        dup_progress = session.get(ReadingProgress, duplicate_id)
        assert dup_progress is not None and dup_progress.max_page_read == 4
        annotation = session.execute(select(Annotation).where(Annotation.document_id == duplicate_id)).scalars().first()
        assert annotation is not None
        question = session.execute(select(Question).where(Question.document_id == duplicate_id)).scalars().first()
        assert question is not None
        tag_link = session.execute(select(DocumentTag).where(DocumentTag.document_id == duplicate_id)).scalars().first()
        assert tag_link is not None
        matrix = session.execute(select(Matrix).where(Matrix.project_id == project["id"])).scalars().first()
        assert matrix is not None and matrix.status == "complete"
        # original provenance rows exist for BOTH versions
        dup_claims = session.execute(select(EvidenceLink).where(EvidenceLink.id is not None)).scalars().all()
        assert dup_claims

    merge = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    )
    assert merge.status_code == 200, merge.text
    operation_id = merge.json()["operation_id"]

    with db.session() as session:
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id
        # user data migrated to the master version
        master_progress = session.get(ReadingProgress, master_id)
        assert master_progress is not None and master_progress.max_page_read == 4
        assert session.get(ReadingProgress, duplicate_id) is None
        # An evidence-bearing annotation remains on its actual source version;
        # the merged_into relation connects that version to the chosen master.
        assert session.get(Annotation, annotation.id).document_id == duplicate_id
        assert session.get(Question, question.id).document_id == master_id
        assert session.get(DocumentTag, tag_link.id).document_id == master_id
        # original provenance was NOT re-pointed: evidence of the duplicate
        # version still belongs to the duplicate document
        from app.models import Evidence

        stale_evidence = session.execute(select(Evidence).where(Evidence.document_id == duplicate_id)).scalars().all()
        assert stale_evidence, "旧版本证据必须保留（历史可追溯）"
        # matrix marked stale, rows kept, nothing auto-regenerated
        matrix_after = session.execute(select(Matrix).where(Matrix.project_id == project["id"])).scalars().all()
        assert any(m.status == "stale" for m in matrix_after)
        # operation recorded a reversible snapshot
        operation = session.get(__import__("app.models", fromlist=["MergeOperation"]).MergeOperation, operation_id)
        snapshot = operation.undo_json
        assert snapshot["documents"][duplicate_id]["deleted_at"] is None
        assert annotation.id not in snapshot["annotations"], "未迁移的原文批注不应被撤销操作改写"
        assert snapshot["questions"][question.id]["document_id"] == duplicate_id
        assert "reading_progress" in snapshot

    # undo restores everything to the pre-merge state
    undo = client.post(f"/api/v1/projects/{project['id']}/merge/{operation_id}/undo")
    assert undo.status_code == 200, undo.text
    with db.session() as session:
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is None
        assert duplicate.merged_into is None
        master_progress = session.get(ReadingProgress, master_id)
        assert master_progress is not None
        assert master_progress.last_page_index == 0
        assert master_progress.max_page_read == 0
        assert master_progress.status == "unread"
        assert master_progress.last_reviewed_at is None
        restored = session.get(ReadingProgress, duplicate_id)
        assert restored is not None and restored.max_page_read == 4
        assert session.get(Annotation, annotation.id).document_id == duplicate_id
        assert session.get(Question, question.id).document_id == duplicate_id
        assert session.get(DocumentTag, tag_link.id).document_id == duplicate_id


def test_undo_conflicts_on_later_independent_changes(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _duplicate_project(client, live_server, corpus[0])
    master_id, duplicate_id = document_ids
    merge = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    ).json()
    operation_id = merge["operation_id"]

    # the user independently re-deletes / modifies the merged document later
    client.delete(f"/api/v1/documents/{duplicate_id}")

    conflict = client.post(f"/api/v1/projects/{project['id']}/merge/{operation_id}/undo")
    assert conflict.status_code in (409, 422), conflict.text
    assert conflict.json()["code"] == "CONFLICT"

    # no half-migration: the merge state itself must be untouched
    with live_server["app"].state.db.session() as session:
        duplicate = session.get(Document, duplicate_id)
        assert duplicate.deleted_at is not None
        assert duplicate.merged_into == master_id
        from app.models import MergeOperation

        operation = session.get(MergeOperation, operation_id)
        assert operation.undone_at is None

    # repeat undo on a cleanly undone operation fails explicitly (idempotency contract)
    client.post(f"/api/v1/documents/{duplicate_id}/restore")
    merge2 = client.post(
        f"/api/v1/projects/{project['id']}/merge",
        json={"master_document_id": master_id, "merged_ids": [duplicate_id]},
    ).json()
    undo1 = client.post(f"/api/v1/projects/{project['id']}/merge/{merge2['operation_id']}/undo")
    assert undo1.status_code == 200
    undo2 = client.post(f"/api/v1/projects/{project['id']}/merge/{merge2['operation_id']}/undo")
    assert undo2.status_code in (404, 409)
    assert undo2.json()["code"] in ("NOT_FOUND", "CONFLICT")


# ---------------------------------------------------------------------------
# question follow-ups: conversation/message/evidence persistence
# ---------------------------------------------------------------------------


def _ask_with_question(client: httpx.Client, project_id: str, question_id: str, body: str) -> dict:
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": body, "project_id": project_id, "kind": "question", "question_id": question_id},
    )
    assert turn.status_code == 202, turn.text
    return wait_turn(client, conversation["id"], turn.json()["turn_id"])


def wait_turn(client: httpx.Client, conversation_id: str, turn_id: str, timeout: float = 60.0) -> dict:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        turns = client.get(f"/api/v1/conversations/{conversation_id}/turns").json()["items"]
        match = next((item for item in turns if item["id"] == turn_id), None)
        if match and match["status"] in ("complete", "failed", "cancelled"):
            return match
        time.sleep(0.2)
    raise AssertionError("turn did not finish")


def test_question_followup_persists_conversation_message_and_evidence(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _duplicate_project(client, live_server, corpus[1])
    # analyse is not required for retrieval over parsed evidence
    question = client.post(
        f"/api/v1/projects/{project['id']}/questions", json={"body": "这篇论文的样本量是多少？"}
    ).json()

    turn = _ask_with_question(client, project["id"], question["id"], "这篇论文的样本量是多少？")
    assert turn["status"] == "complete", turn

    questions = client.get(f"/api/v1/projects/{project['id']}/questions").json()["items"]
    stored = next(item for item in questions if item["id"] == question["id"])
    assert stored["conversation_id"], stored
    assert stored["answer_message_id"], stored
    assert stored["evidence_ids"], stored  # mock answers always cite parsed evidence
    first_conversation_id = stored["conversation_id"]

    # a second follow-up in the SAME conversation must not duplicate links
    second = _ask_with_question(client, project["id"], question["id"], "样本量与结论的关系？")
    assert second["status"] == "complete", second
    questions = client.get(f"/api/v1/projects/{project['id']}/questions").json()["items"]
    stored = next(item for item in questions if item["id"] == question["id"])
    assert stored["conversation_id"] == first_conversation_id
    assert len(set(stored["evidence_ids"])) == len(stored["evidence_ids"])

    # cross-project question link is rejected
    stranger = _project(client, "疑问跨项目")
    response = client.post(
        "/api/v1/conversations",
        json={"global": True, "project_id": stranger["id"]},
    )
    conversation = response.json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": "为什么？", "project_id": stranger["id"], "kind": "question", "question_id": question["id"]},
    )
    assert turn.status_code == 422, turn.text

    # question status only changes through the user PATCH, never automatically
    assert stored["status"] == "open"


# ---------------------------------------------------------------------------
# evidence backlinks: messages + notes (not only claims)
# ---------------------------------------------------------------------------


def test_evidence_backlinks_include_conversations_and_notes(client: httpx.Client, live_server, corpus) -> None:
    project, document_ids = _duplicate_project(client, live_server, corpus[1])
    question = client.post(f"/api/v1/projects/{project['id']}/questions", json={"body": "这篇论文的样本量是多少？"}).json()
    turn = _ask_with_question(client, project["id"], question["id"], "这篇论文的样本量是多少？")
    assert turn["status"] == "complete", turn

    stored = next(
        item for item in client.get(f"/api/v1/projects/{project['id']}/questions").json()["items"] if item["id"] == question["id"]
    )
    evidence_id = stored["evidence_ids"][0]
    detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
    message_backlinks = [link for link in detail["backlinks"] if link["type"] == "message"]
    assert message_backlinks, detail["backlinks"]
    link = message_backlinks[0]
    assert link["conversation_id"] == stored["conversation_id"]
    assert link["message_id"] == stored["answer_message_id"]
    assert link["question_id"] == question["id"]
    assert link.get("preview")

    # note link appears as well
    note = client.post(
        f"/api/v1/projects/{project['id']}/notes",
        json={"title": "证据笔记", "body": "核对干预描述", "links": [{"type": "evidence", "id": evidence_id}]},
    )
    assert note.status_code == 201, note.text
    detail = client.get(f"/api/v1/evidence/{evidence_id}").json()
    note_backlinks = [item for item in detail["backlinks"] if item["type"] == "note"]
    assert note_backlinks and note_backlinks[0]["note_id"] == note.json()["id"]
    assert note_backlinks[0]["title"] == "证据笔记"

    # a missing evidence id stays a clean 404
    missing = client.get("/api/v1/evidence/EV-does-not-exist")
    assert missing.status_code == 404
