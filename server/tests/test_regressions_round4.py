"""Round-4 regressions: two-column real PDFs, evidence versions, reuse, project UI, numeric support, desktop runtime."""

from __future__ import annotations

import pathlib
from typing import Any

from app.parsing.pdf import parse_pdf_file

OPEN = pathlib.Path(__file__).resolve().parents[2] / "fixtures/open-papers"


def _page_blocks(name: str, page_index: int) -> list[dict[str, Any]]:
    parsed = parse_pdf_file(str(OPEN / name))
    return parsed["pages"][page_index]["blocks"]


def _compact(text: str) -> str:
    return "".join(text.split()).lower()


def test_p2_two_column_facts_are_not_merged() -> None:
    blocks = _page_blocks("P2_generic_feedback_children.pdf", 1)
    left_marker = "thoseparticipantswhoperformedthetask"
    right_marker = "pelotasapprovedallprocedures"
    left_blocks = [block for block in blocks if left_marker in _compact(block["text"])]
    right_blocks = [block for block in blocks if right_marker in _compact(block["text"])]
    assert left_blocks, "left-column sentence missing"
    assert right_blocks, "right-column sentence missing"
    for block in left_blocks:
        assert right_marker not in _compact(block["text"]), block["text"][:200]
        assert block["bbox"][2] < 0.52, block["bbox"]
    for block in right_blocks:
        assert left_marker not in _compact(block["text"]), block["text"][:200]
        assert block["bbox"][0] > 0.48, block["bbox"]
    # Reading order: left column precedes right column in the same band.
    assert blocks.index(left_blocks[0]) < blocks.index(right_blocks[0])


def test_p2_participant_fact_stays_in_its_column() -> None:
    blocks = _page_blocks("P2_generic_feedback_children.pdf", 1)
    participants = [block for block in blocks if "forty10-year-oldchildren" in _compact(block["text"])]
    assert participants, "participants paragraph missing"
    for block in participants:
        assert "thoseparticipants" not in _compact(block["text"])
        assert block["bbox"][0] > 0.48


def test_p5_sidebar_and_main_text_are_separate() -> None:
    blocks = _page_blocks("P5_vr_simulator_feedback.pdf", 1)
    main = [block for block in blocks if "dentalsurgeonskill" in _compact(block["text"])]
    funding = [block for block in blocks if "funding:thiswork" in _compact(block["text"])]
    assert main and funding
    for block in main:
        assert "funding:thiswork" not in _compact(block["text"])
    for block in funding:
        assert "dentalsurgeonskill" not in _compact(block["text"])


def test_real_page_blocks_are_bounded_to_text_areas() -> None:
    for name, page_index in (("P2_generic_feedback_children.pdf", 1), ("P5_vr_simulator_feedback.pdf", 1)):
        blocks = _page_blocks(name, page_index)
        assert blocks
        for block in blocks:
            x0, y0, x1, y1 = block["bbox"]
            assert (x1 - x0) < 0.8, (name, block["bbox"], block["text"][:80])
            assert (y1 - y0) < 0.3, (name, block["bbox"], block["text"][:80])
            assert not (x1 - x0 > 0.85 and y1 - y0 > 0.8)


def test_two_column_reading_order_left_then_right() -> None:
    blocks = _page_blocks("P2_generic_feedback_children.pdf", 1)
    left_indexes = [i for i, block in enumerate(blocks) if block["bbox"][2] < 0.52]
    right_indexes = [i for i, block in enumerate(blocks) if block["bbox"][0] > 0.48]
    assert left_indexes and right_indexes
    # All blocks of the first band are left-column then right-column.
    first_right = min(right_indexes)
    assert all(index < first_right for index in left_indexes if index < first_right)


# --------------------------------------------------------------------------
# 2. Evidence versions: latest location, human adjudication, validation
# --------------------------------------------------------------------------
def _project_with_doc(client, corpus, name: str = "证据版本") -> tuple[str, str]:
    from tests.conftest import import_corpus, wait_task

    project = client.post("/api/v1/projects", json={"name": name}).json()
    imported = import_corpus(client, project["id"], corpus[:1])
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    wait_task(client, task["task_id"])
    return project["id"], document_id


def test_reparse_updates_current_evidence_location_and_keeps_revision(client, live_server, corpus) -> None:
    from sqlalchemy import select

    from app.models import Document, Revision
    from app.parsing.pdf import parse_pdf_file
    from app.services import documents as documents_service

    project_id, document_id = _project_with_doc(client, corpus)
    evidence = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=1").json()["results"][0]
    before = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()

    db = live_server["app"].state.db
    with db.session() as session:
        document = session.get(Document, document_id)
        parsed = parse_pdf_file(document.stored_path)
    block = next(
        b
        for page in parsed["pages"]
        for b in page["blocks"]
        if b["indexed"] and b["text"].strip()
    )
    x0, y0, x1, y1 = block["bbox"]
    block["bbox"] = [min(x0 + 0.01, 0.95), min(y0 + 0.01, 0.95), min(x1 + 0.01, 0.99), min(y1 + 0.01, 0.99)]
    with db.session() as session:
        documents_service.persist_parse(session, live_server["settings"], document_id, parsed)

    after = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()
    assert after["bbox"] != before["bbox"]
    with db.session() as session:
        revisions = session.execute(
            select(Revision).where(Revision.entity_type == "evidence", Revision.entity_id == evidence["evidence_id"])
        ).scalars().all()
    assert any(rev.previous_json.get("bbox") == before["bbox"] for rev in revisions)


def test_page_payload_reads_latest_parse_run(client, live_server, corpus) -> None:
    from sqlalchemy import select

    from app.models import Document, Page
    from app.parsing.pdf import parse_pdf_file
    from app.services import documents as documents_service

    project_id, document_id = _project_with_doc(client, corpus, "页面版本")
    db = live_server["app"].state.db
    with db.session() as session:
        document = session.get(Document, document_id)
        parsed = parse_pdf_file(document.stored_path)
    parsed["pages"][0]["text"] = "CURRENT PARSE PAGE TEXT"
    with db.session() as session:
        documents_service.persist_parse(session, live_server["settings"], document_id, parsed)

    page = client.get(f"/api/v1/documents/{document_id}/pages/0").json()
    assert page["text"] == "CURRENT PARSE PAGE TEXT"
    with db.session() as session:
        pages = session.execute(select(Page).where(Page.document_id == document_id)).scalars().all()
    assert len(pages) >= 2  # old page kept, new page current


def test_human_invalid_evidence_is_not_revived_by_reparse(client, corpus) -> None:
    project_id, document_id = _project_with_doc(client, corpus, "人工失效")
    evidence = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=1").json()["results"][0]
    marked = client.post(
        f"/api/v1/evidence/{evidence['evidence_id']}/verify",
        json={"state": "invalid", "confidence": "low_confidence", "reason": "人工判定不可引用"},
    )
    assert marked.status_code == 200
    reprocess = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    from tests.conftest import wait_task

    assert wait_task(client, reprocess["task_id"])["state"] == "complete"
    after = client.get(f"/api/v1/evidence/{evidence['evidence_id']}").json()
    assert after["state"] == "invalid"
    assert after["confidence"] == "low_confidence"


def test_annotation_mismatched_quote_saves_verbatim_while_cross_scope_fails(client, corpus) -> None:
    project_id, document_id = _project_with_doc(client, corpus, "批注引文校验")
    other_project_id, other_document_id = _project_with_doc(client, corpus, "批注越权项目")
    evidence = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=1").json()["results"][0]
    other_evidence = client.get(
        f"/api/v1/evidence?project_id={other_project_id}&document_id={other_document_id}&limit=1"
    ).json()["results"][0]

    mismatched = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"evidence_id": evidence["evidence_id"], "kind": "support", "quote": "完全不同的另一句话"},
    )
    assert mismatched.status_code == 201, mismatched.text
    assert mismatched.json()["quote"] == "完全不同的另一句话"
    assert mismatched.json()["evidence_id"] == evidence["evidence_id"]

    cross = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"evidence_id": other_evidence["evidence_id"], "kind": "support", "quote": "跨项目引文"},
    )
    assert cross.status_code == 422
    assert cross.json()["code"] == "EVIDENCE_CROSS_PROJECT"


def test_note_link_must_belong_to_project(client, corpus) -> None:
    project_a, document_a = _project_with_doc(client, corpus, "笔记项目 A")
    project_b, _ = _project_with_doc(client, corpus, "笔记项目 B")
    evidence = client.get(f"/api/v1/evidence?project_id={project_a}&document_id={document_a}&limit=1").json()["results"][0]
    bad = client.post(
        f"/api/v1/projects/{project_b}/notes",
        json={"body": "跨项目链接", "links": [{"type": "evidence", "id": evidence["evidence_id"]}]},
    )
    assert bad.status_code == 404, bad.text


# --------------------------------------------------------------------------
# 3. Cross-task reuse and duplicate enqueue
# --------------------------------------------------------------------------
def _count(db, model) -> int:  # type: ignore[no-untyped-def]
    from sqlalchemy import func, select

    with db.session() as session:
        return session.execute(select(func.count()).select_from(model)).scalar_one()


def _model_calls(db) -> int:
    from app.models import ModelCall

    return _count(db, ModelCall)


def _parse_runs(db) -> int:
    from app.models import ParseRun

    return _count(db, ParseRun)


def _project_docs(client, corpus, name: str, count: int = 2) -> tuple[str, list[str]]:
    from tests.conftest import import_corpus

    project = client.post("/api/v1/projects", json={"name": name, "research_direction": "反馈机制"}).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    return project["id"], [item["document_id"] for item in imported["files"]]


def _expected_card_group_calls(db, project_id: str, document_id: str) -> int:
    from app.ai.grouping import plan_card_groups
    from app.services.templates import resolve_template, template_fields

    with db.session() as session:
        template = resolve_template(session, project_id, None)
        fields = template_fields(template)
    return len(plan_card_groups(document_id=document_id, template_fields=fields))


def test_second_analyze_reuses_work_without_new_model_calls(client, live_server, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "跨任务复用", 2)
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    assert wait_task(client, first["task_id"])["state"] == "complete"
    db = live_server["app"].state.db
    calls_before, runs_before = _model_calls(db), _parse_runs(db)

    second = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    task = wait_task(client, second["task_id"])
    assert task["state"] == "complete", task
    assert _model_calls(db) == calls_before, "no new model calls for unchanged inputs"
    assert _parse_runs(db) == runs_before, "parse must be reused"
    reused = [step for step in task["steps"] if (step.get("detail") or {}).get("reused")]
    assert reused, task["steps"]


def test_only_failed_document_is_retried(client, live_server, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "单篇重试", 3)
    first = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {docs[2]: "invalid_json"}},
    ).json()
    assert wait_task(client, first["task_id"])["state"] == "partial"
    db = live_server["app"].state.db
    from sqlalchemy import func, select

    from app.models import ModelCall

    with db.session() as session:
        card_calls_before = session.execute(
            select(func.count()).select_from(ModelCall).where(ModelCall.stage == "paper_card")
        ).scalar_one()
    runs_before = _parse_runs(db)

    second = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    task = wait_task(client, second["task_id"])
    assert task["state"] == "complete", task
    with db.session() as session:
        card_calls_after = session.execute(
            select(func.count()).select_from(ModelCall).where(ModelCall.stage == "paper_card")
        ).scalar_one()
    expected_groups = _expected_card_group_calls(db, project_id, docs[2])
    assert card_calls_after - card_calls_before == expected_groups, "only the failed paper is re-analyzed"
    assert _parse_runs(db) == runs_before, "successful parse results are reused"
    card_steps = {step["document_id"]: step for step in task["steps"] if step["stage"] == "card"}
    assert card_steps[docs[2]]["detail"].get("reused") is not True
    assert all(card_steps[document_id]["detail"].get("reused") is True for document_id in docs[:2])


def test_profile_change_invalidates_cards_but_not_parse(client, live_server, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "方向变化失效", 1)
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, first["task_id"])
    db = live_server["app"].state.db
    runs_before = _parse_runs(db)
    calls_before = _model_calls(db)
    patched = client.patch(f"/api/v1/projects/{project_id}", json={"research_direction": "新的研究方向：反馈时机"})
    assert patched.status_code == 200
    detail = client.get(f"/api/v1/documents/{docs[0]}").json()
    assert detail["card_meta"]["stale"] is True

    second = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    task = wait_task(client, second["task_id"])
    assert task["state"] == "complete", task
    assert _parse_runs(db) == runs_before
    expected_groups = _expected_card_group_calls(db, project_id, docs[0])
    assert _model_calls(db) == calls_before + expected_groups
    card_steps = {step["document_id"]: step for step in task["steps"] if step["stage"] == "card"}
    assert card_steps[docs[0]]["detail"].get("reused") is not True
    parse_steps = [step for step in task["steps"] if step["stage"] == "parse"]
    assert parse_steps and all(step["detail"].get("reused") is True for step in parse_steps)
    assert client.get(f"/api/v1/documents/{docs[0]}").json()["card_meta"]["artifact_version"] == 2


def test_duplicate_enqueue_returns_existing_task(client, corpus) -> None:
    project_id, docs = _project_docs(client, corpus, "重复入队", 2)
    payload = {"document_ids": docs, "faults": {docs[0]: "delay2x"}}
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json=payload)
    second = client.post(f"/api/v1/projects/{project_id}/analyze", json=payload)
    assert first.status_code == second.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]


# --------------------------------------------------------------------------
# 5. Numeric support, negative checks, unexpected errors
# --------------------------------------------------------------------------
def test_numeric_support_rules() -> None:
    from app.services.numeric import verify_numbers

    assert verify_numbers("样本为96名学生", ["本研究招募96 名学生"]).ok
    assert verify_numbers("比例为42%", ["the proportion was 0.42"]).ok
    assert verify_numbers("样本量为96.0名", ["样本为96名"]).ok
    assert not verify_numbers("样本为999名学生", ["本研究招募96 名学生"]).ok
    assert verify_numbers("第2页与2019年的研究", []).ok  # page/year not critical


def test_summary_numbers_must_be_supported_by_evidence(client, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "摘要数值核验", 1)
    task = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {docs[0]: "rewrite_numbers"}},
    ).json()
    result = wait_task(client, task["task_id"])
    assert result["state"] == "complete", result
    verify_step = next(step for step in result["steps"] if step["stage"] == "verify")
    assert verify_step["detail"]["needs_review_count"] >= 1
    detail = client.get(f"/api/v1/documents/{docs[0]}").json()
    assert any(sentence.get("statement_type") == "unverified" for sentence in detail["card"]["summary_sentences"])
    assert any(sentence.get("verification_note") for sentence in detail["card"]["summary_sentences"])
    assert any(claim["status"] == "needs_review" for claim in detail["summary"])


def test_chat_numbers_are_marked_pending(client, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "回答数值核验", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": "P1 的样本量是多少？", "project_id": project_id, "scope": {"fault": "rewrite_numbers"}},
    ).json()
    import time

    deadline = time.time() + 30
    message = None
    while time.time() < deadline:
        items = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=100").json()["items"]
        message = next((item for item in items if item["run_id"] == turn["run_id"] and item["role"] == "assistant"), None)
        if message and message["status"] != "streaming":
            break
        time.sleep(0.15)
    assert message and message["status"] == "complete", message
    citations = [block for block in message["content"]["blocks"] if block["type"] == "citation"]
    assert citations and any(block["citation_state"] == "unverified" for block in citations)
    assert any(block.get("verification", {}).get("checks") for block in citations)
    assert all("待核验" not in block["text"] for block in citations)


def test_not_reported_with_search_hits_is_flagged(client, live_server, corpus) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "未报告冲突", 1)
    task = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {docs[0]: "not_reported_with_hit"}},
    ).json()
    result = wait_task(client, task["task_id"])
    assert result["state"] == "complete", result
    verify_step = next(step for step in result["steps"] if step["stage"] == "verify")
    assert verify_step["detail"]["needs_review_count"] >= 1
    detail = client.get(f"/api/v1/documents/{docs[0]}").json()
    conflict = [
        sentence
        for sentence in detail["card"]["summary_sentences"]
        if sentence.get("statement_type") == "not_reported_conflict"
    ]
    assert conflict and "检索命中" in conflict[0]["verification_note"]
    from sqlalchemy import select

    from app.models import NegativeCheck

    with live_server["app"].state.db.session() as session:
        checks = session.execute(select(NegativeCheck).where(NegativeCheck.claim_id.is_not(None))).scalars().all()
    assert any(check.hit_count > 0 for check in checks)


def test_unexpected_turn_exception_marks_failed(client, live_server, corpus, monkeypatch) -> None:
    from tests.conftest import wait_task

    project_id, docs = _project_docs(client, corpus, "异常兜底", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])
    gateway = live_server["app"].state.gateway
    calls: list[tuple[tuple, dict]] = []

    async def explode(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((args, kwargs))
        raise RuntimeError("boom")

    # Chat now runs on the AI-runtime agent contract; an unexpected exception
    # escaping ``run_agent`` must still fail the turn instead of leaving it
    # streaming. ``monkeypatch`` restores the gateway after the test.
    monkeypatch.setattr(gateway, "run_agent", explode)

    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": "P1 的结论？", "project_id": project_id, "scope": {}},
    ).json()
    import time

    deadline = time.time() + 20
    message = None
    while time.time() < deadline:
        items = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=100").json()["items"]
        message = next((item for item in items if item["run_id"] == turn["run_id"] and item["role"] == "assistant"), None)
        if message and message["status"] != "streaming":
            break
        time.sleep(0.15)
    assert calls, "chat must exercise the run_agent contract"
    assert calls[0][0] and calls[0][0][0] in {"chat", "understanding"}, calls[0][0]
    assert message and message["status"] == "failed", message
    turn_row = client.get(f"/api/v1/conversations/{conversation['id']}/turns?status=failed").json()["items"]
    assert any(item["id"] == turn["turn_id"] for item in turn_row)


def test_real_two_column_paper_search_keeps_columns_separate(client) -> None:
    from tests.conftest import wait_task

    project = client.post("/api/v1/projects", json={"name": "真实双栏检索", "research_direction": "反馈"}).json()
    pdf = OPEN / "P2_generic_feedback_children.pdf"
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", (pdf.name, pdf.read_bytes(), "application/pdf"))],
    ).json()
    document_id = imported["files"][0]["document_id"]
    task = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]}).json()
    assert wait_task(client, task["task_id"])["state"] in ("complete", "partial")

    left = client.get(f"/api/v1/evidence?project_id={project['id']}&query=those%20participants&limit=8").json()["results"]
    right = client.get(f"/api/v1/evidence?project_id={project['id']}&query=Pelotas&limit=8").json()["results"]
    assert left and right
    left_hits = [item for item in left if "those participants" in item["quote"].lower()]
    right_hits = [item for item in right if "Pelotas" in item["quote"]]
    assert left_hits and right_hits
    for item in left_hits:
        assert "Pelotas" not in item["quote"]
    for item in right_hits:
        assert "those participants" not in item["quote"].lower()


def test_document_soft_delete_and_restore(client, corpus) -> None:
    project_id, docs = _project_docs(client, corpus, "归档恢复", 1)
    deleted = client.delete(f"/api/v1/documents/{docs[0]}")
    assert deleted.status_code == 200
    assert client.get(f"/api/v1/projects/{project_id}/documents").json()["items"] == []
    archived = client.get(f"/api/v1/projects/{project_id}/documents?include_deleted=true").json()["items"]
    assert archived[0]["deleted"] is True
    restored = client.post(f"/api/v1/documents/{docs[0]}/restore")
    assert restored.status_code == 200
    assert len(client.get(f"/api/v1/projects/{project_id}/documents").json()["items"]) == 1
