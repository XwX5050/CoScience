"""Round-3 regressions: parse history, rotation reading order, acceptance gates, branches, settings."""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import httpx
import pytest

from tests.conftest import import_corpus, wait_task


def _project(client: httpx.Client, corpus: list[pathlib.Path], name: str, count: int = 1) -> tuple[str, list[str]]:
    project = client.post("/api/v1/projects", json={"name": name, "research_direction": "反馈机制"}).json()
    imported = import_corpus(client, project["id"], corpus[:count])
    return project["id"], [item["document_id"] for item in imported["files"]]


def _ask(client: httpx.Client, project_id: str, question: str, conversation_id: str | None = None) -> dict[str, Any]:
    conversation = (
        {"id": conversation_id}
        if conversation_id
        else client.post("/api/v1/conversations", json={"global": True, "project_id": project_id}).json()
    )
    turn = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": question, "project_id": project_id, "scope": {}},
    )
    assert turn.status_code == 202, turn.text
    deadline = time.time() + 60
    while time.time() < deadline:
        items = client.get(f"/api/v1/conversations/{conversation['id']}/messages?limit=300").json()["items"]
        for item in items:
            if item["run_id"] == turn.json()["run_id"] and item["role"] == "assistant" and item["status"] in ("complete", "failed", "cancelled"):
                return {"conversation_id": conversation["id"], **turn.json(), "message": item}
        time.sleep(0.15)
    raise AssertionError("turn did not finish")


# --------------------------------------------------------------------------
# 1. re-parse must preserve the evidence chain
# --------------------------------------------------------------------------
def test_reparse_preserves_history_and_user_data(client: httpx.Client, live_server, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "重解析证据链", 1)
    document_id = docs[0]
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    assert wait_task(client, first["task_id"])["state"] == "complete"

    evidence = client.get(f"/api/v1/evidence?project_id={project_id}&document_id={document_id}&limit=5").json()["results"]
    evidence_id = evidence[0]["evidence_id"]
    annotation = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={"evidence_id": evidence_id, "kind": "support", "comment": "重解析后必须还在", "quote": evidence[0]["quote"]},
    )
    assert annotation.status_code == 201
    note = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={"body": "重解析后必须还在", "links": [{"type": "evidence", "id": evidence_id}]},
    )
    assert note.status_code == 201
    correction = client.post(f"/api/v1/evidence/{evidence_id}/verify", json={"confidence": "low_confidence", "reason": "人工纠错"})
    assert correction.status_code == 200

    answer = _ask(client, project_id, "P1 的主要结论是什么？")
    message = answer["message"]
    assert message["status"] == "complete", message
    cited = [eid for block in message["content"]["blocks"] if block["type"] == "citation" for eid in block.get("evidence_ids", [])]
    assert cited, message["content"]

    db = live_server["app"].state.db
    with db.session() as session:
        from sqlalchemy import func, select

        from app.models import (
            Annotation,
            Claim,
            Evidence,
            EvidenceLink,
            MessageEvidenceLink,
            Note,
            NoteLink,
            Page,
            Revision,
        )

        def count(model):  # type: ignore[no-untyped-def]
            return session.execute(select(func.count()).select_from(model)).scalar_one()

        before = {
            "pages": count(Page),
            "evidence": count(Evidence),
            "claims": count(Claim),
            "links": count(EvidenceLink),
            "message_links": count(MessageEvidenceLink),
            "annotations": count(Annotation),
            "notes": count(Note),
            "note_links": count(NoteLink),
            "revisions": session.execute(select(func.count()).select_from(Revision).where(Revision.actor == "user")).scalar_one(),
        }

    reprocess = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"})
    assert reprocess.status_code == 202, reprocess.text
    task = wait_task(client, reprocess.json()["task_id"])
    assert task["state"] == "complete", task

    # Historical rows must still exist and be readable.
    old = client.get(f"/api/v1/evidence/{evidence_id}")
    assert old.status_code == 200, old.text
    assert old.json()["state"] in ("superseded", "stale", "active")
    messages = client.get(f"/api/v1/conversations/{answer['conversation_id']}/messages?limit=300").json()["items"]
    assert any(item["id"] == message["id"] and item["content"]["blocks"] == message["content"]["blocks"] for item in messages)

    with db.session() as session:
        from sqlalchemy import func, select

        from app.models import (
            Annotation,
            Claim,
            Evidence,
            EvidenceLink,
            MessageEvidenceLink,
            Note,
            NoteLink,
            Page,
            Revision,
        )

        def count(model):  # type: ignore[no-untyped-def]
            return session.execute(select(func.count()).select_from(model)).scalar_one()

        after = {name: (model if isinstance(model, int) else count(model)) for name, model in {
            "pages": Page,
            "evidence": Evidence,
            "claims": Claim,
            "links": EvidenceLink,
            "message_links": MessageEvidenceLink,
            "annotations": Annotation,
            "notes": Note,
            "note_links": NoteLink,
            "revisions": session.execute(
                select(func.count()).select_from(Revision).where(Revision.actor == "user")
            ).scalar_one(),
        }.items()}
    assert after["annotations"] == before["annotations"]
    assert after["notes"] == before["notes"]
    assert after["note_links"] == before["note_links"]
    assert after["revisions"] == before["revisions"]
    assert after["message_links"] == before["message_links"]
    assert after["evidence"] >= before["evidence"], "old evidence must not be deleted"
    assert after["pages"] > before["pages"], "a new parse run must add pages, not overwrite history"
    assert all(after[key] >= before[key] for key in ("claims", "links"))

    # Retrieval must only use the new active version.
    search = client.get(f"/api/v1/evidence?project_id={project_id}&query=反馈层级&limit=20").json()
    for item in search["results"]:
        detail = client.get(f"/api/v1/evidence/{item['evidence_id']}").json()
        assert detail["state"] == "active"

    # A full re-run after reparse must not violate foreign keys either.
    again = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    assert wait_task(client, again["task_id"])["state"] == "complete"


def test_reparse_preserves_current_summary_without_duplicate_claims(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "重解析摘要", 1)
    document_id = docs[0]
    first = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, first["task_id"])
    before = client.get(f"/api/v1/documents/{document_id}").json()["summary"]
    reprocess = client.post(f"/api/v1/documents/{document_id}/reprocess", json={"stage": "parse"}).json()
    wait_task(client, reprocess["task_id"])
    after = client.get(f"/api/v1/documents/{document_id}").json()["summary"]
    assert [sentence["text"] for sentence in after] == [sentence["text"] for sentence in before]
    assert len(after) == 5


# --------------------------------------------------------------------------
# 2. rotation reading order and highlight geometry
# --------------------------------------------------------------------------
def _two_line_rotated_pdf(tmp_path: pathlib.Path, rotation: int) -> pathlib.Path:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    base = tmp_path / f"body_{rotation}.pdf"
    width, height = A4
    c = canvas.Canvas(str(base), pagesize=A4, invariant=1)
    c.setFont("Helvetica", 16)
    c.drawString(50, height - 80, "First English line about feedback.")
    c.setFont("STSong-Light", 15)
    c.drawString(50, height - 120, "第二行中文文本用于阅读顺序。")
    c.showPage()
    c.save()

    reader = PdfReader(str(base))
    page = reader.pages[0]
    page[NameObject("/Rotate")] = NumberObject(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    target = tmp_path / f"rot_{rotation}.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_text_is_readable_with_correct_reading_order(tmp_path: pathlib.Path, rotation: int) -> None:
    from app.parsing.pdf import parse_pdf_file

    pdf = _two_line_rotated_pdf(tmp_path, rotation)
    parsed = parse_pdf_file(str(pdf))
    page = parsed["pages"][0]
    texts = [block["text"] for block in page["blocks"]]
    joined = " ".join(texts)
    assert "First English line about feedback." in joined, texts
    assert "第二行中文文本用于阅读顺序。" in joined, texts
    assert joined.find("First English") < joined.find("第二行中文"), texts
    assert "REKRAM" not in joined and "txet" not in joined, texts


def _render_ink_bbox(pdf_path: pathlib.Path, threshold: int = 90) -> tuple[float, float, float, float, int, int]:
    import pypdfium2 as pdfium

    image = pdfium.PdfDocument(str(pdf_path))[0].render(scale=1.0).to_pil().convert("L")
    width, height = image.size
    pixels = image.load()
    xs: list[int] = []
    ys: list[int] = []
    for y in range(height):
        for x in range(width):
            if pixels[x, y] < threshold:
                xs.append(x)
                ys.append(y)
    assert xs
    return min(xs) / width, min(ys) / height, max(xs) / width, max(ys) / height, width, height


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_block_bbox_matches_original_display_rendering(tmp_path: pathlib.Path, rotation: int) -> None:
    from app.parsing.pdf import parse_pdf_file

    pdf = _two_line_rotated_pdf(tmp_path, rotation)
    parsed = parse_pdf_file(str(pdf))
    blocks = [block for block in parsed["pages"][0]["blocks"] if "First English" in block["text"] or "第二行中文" in block["text"]]
    assert blocks
    block_union = (
        min(block["bbox"][0] for block in blocks),
        min(block["bbox"][1] for block in blocks),
        max(block["bbox"][2] for block in blocks),
        max(block["bbox"][3] for block in blocks),
    )
    ix0, iy0, ix1, iy1, _, _ = _render_ink_bbox(pdf)
    # The union of our evidence boxes must cover the rendered text area closely.
    assert abs(block_union[0] - ix0) < 0.08, (block_union, (ix0, iy0, ix1, iy1))
    assert abs(block_union[1] - iy0) < 0.08, (block_union, (ix0, iy0, ix1, iy1))
    assert abs(block_union[2] - ix1) < 0.08, (block_union, (ix0, iy0, ix1, iy1))
    assert abs(block_union[3] - iy1) < 0.08, (block_union, (ix0, iy0, ix1, iy1))


# --------------------------------------------------------------------------
# 3. acceptance gate: structure first, ≥2 genuine differences only when requested
# --------------------------------------------------------------------------
def test_consistency_only_package_can_complete_without_fake_conflicts(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "仅一致也可完成", 3)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {"matrix": "only_consistent"}},
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "complete", task
    matrix = client.get(f"/api/v1/projects/{project_id}").json()["matrix"]
    detail = client.get(f"/api/v1/matrices/{matrix['id']}").json()
    assert [g for g in detail["difference_groups"] if g["relation"] in ("genuine_difference", "conflict")] == []
    verify = next(step for step in task["steps"] if step["stage"] == "verify")
    assert verify["state"] == "succeeded", verify
    assert verify["detail"]["genuine_difference_groups"] == 0
    assert verify["detail"]["acceptance_requirement_met"] is True


def test_acceptance_option_requires_genuine_differences(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "示例包差异验收", 3)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={
            "document_ids": docs,
            "faults": {"matrix": "only_consistent"},
            "acceptance": {"require_genuine_differences": 2},
        },
    )
    task = wait_task(client, response.json()["task_id"])
    assert task["state"] == "partial", task
    verify = next(step for step in task["steps"] if step["stage"] == "verify")
    assert verify["error_code"] == "DIFFERENCE_ACCEPTANCE_UNMET", verify
    assert verify["detail"]["genuine_difference_groups"] == 0
    assert verify["detail"]["required_genuine_differences"] == 2


def test_cross_side_evidence_never_surfaces_as_real_difference(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "跨论文差异拒绝", 3)
    response = client.post(
        f"/api/v1/projects/{project_id}/analyze",
        json={"document_ids": docs, "faults": {"matrix": "cross_side_evidence"}},
    )
    task = wait_task(client, response.json()["task_id"])
    matrix_step = next(step for step in task["steps"] if step["stage"] == "matrix")
    assert matrix_step["state"] == "failed", task
    assert matrix_step["error_code"] == "MODEL_SCHEMA_VIOLATION", matrix_step
    # A cross-paper side is rejected at the group boundary, never published.
    assert client.get(f"/api/v1/projects/{project_id}").json()["matrix"] is None


# --------------------------------------------------------------------------
# 4. conversation branch, isolation, recovery of running turns
# --------------------------------------------------------------------------
def test_branch_inherits_project_and_copies_context(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "分支上下文", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])
    chat = _ask(client, project_id, "P1 的研究问题是什么？")
    message = chat["message"]

    branch = client.post(
        "/api/v1/conversations",
        json={"parent_id": chat["conversation_id"], "fork_from_message_id": message["id"]},
    )
    assert branch.status_code == 201, branch.text
    payload = branch.json()
    assert payload["project_id"] == project_id
    assert payload["parent_id"] == chat["conversation_id"]

    parent_messages = client.get(f"/api/v1/conversations/{chat['conversation_id']}/messages?limit=50").json()["items"]
    branch_messages = client.get(f"/api/v1/conversations/{payload['id']}/messages?limit=50").json()["items"]
    assert len(branch_messages) == len(parent_messages)
    assert {m["id"] for m in branch_messages}.isdisjoint({m["id"] for m in parent_messages})
    assert [m["content"].get("text") for m in branch_messages] == [m["content"].get("text") for m in parent_messages]

    # A branch keeps the inherited project when the client does not send one.
    follow = client.post(
        f"/api/v1/conversations/{payload['id']}/turns",
        json={"question": "继续问 P1 的方法。", "scope": {}},
    )
    assert follow.status_code == 202, follow.text
    time.sleep(0.5)
    branch_after = client.get(f"/api/v1/conversations/{payload['id']}/messages?limit=100").json()["items"]
    assert any("方法" in json.dumps(item["content"], ensure_ascii=False) for item in branch_after)


def test_branch_rejects_message_from_another_conversation(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "非法分支", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])
    first = _ask(client, project_id, "第一个问题")
    other_conversation = client.post(
        "/api/v1/conversations", json={"project_id": project_id, "title": "另一会话"}
    ).json()
    other_turn = client.post(
        f"/api/v1/conversations/{other_conversation['id']}/turns",
        json={"question": "另一个会话的问题", "project_id": project_id, "scope": {}},
    ).json()
    time.sleep(0.5)
    other_messages = client.get(
        f"/api/v1/conversations/{other_conversation['id']}/messages?limit=20"
    ).json()["items"]
    other_message = next(m for m in other_messages if m["run_id"] == other_turn["run_id"] and m["role"] == "assistant")
    response = client.post(
        "/api/v1/conversations",
        json={"parent_id": first["conversation_id"], "fork_from_message_id": other_message["id"]},
    )
    assert response.status_code in (404, 422), response.text


def test_global_conversation_does_not_rebind_project(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_a, _ = _project(client, corpus, "会话隔离 A", 1)
    project_b, _ = _project(client, corpus, "会话隔离 B", 1)
    first = client.post("/api/v1/conversations", json={"global": True, "project_id": project_a}).json()
    second = client.post("/api/v1/conversations", json={"global": True, "project_id": project_b}).json()
    assert first["id"] != second["id"]
    listed = {item["id"]: item for item in client.get("/api/v1/conversations").json()["items"]}
    assert listed[first["id"]]["project_id"] == project_a
    assert listed[second["id"]]["project_id"] == project_b


def test_turn_rejects_cross_project_scope(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_a, _ = _project(client, corpus, "跨项目问答 A", 1)
    project_b, _ = _project(client, corpus, "跨项目问答 B", 1)
    conversation = client.post("/api/v1/conversations", json={"global": True, "project_id": project_a}).json()
    response = client.post(
        f"/api/v1/conversations/{conversation['id']}/turns",
        json={"question": "越界问题", "project_id": project_b},
    )
    assert response.status_code in (403, 409, 422), response.text


def test_running_turn_can_be_recovered_after_reload(client: httpx.Client, corpus: list[pathlib.Path]) -> None:
    project_id, docs = _project(client, corpus, "刷新后恢复运行", 1)
    analyze = client.post(f"/api/v1/projects/{project_id}/analyze", json={"document_ids": docs}).json()
    wait_task(client, analyze["task_id"])
    chat = _ask(client, project_id, "P1 的结论？")
    asked = client.post(
        f"/api/v1/conversations/{chat['conversation_id']}/turns",
        json={"question": "再看一次 P1 的结论。", "project_id": project_id, "scope": {"fault": "timeout"}},
    )
    assert asked.status_code == 202
    active = client.get(f"/api/v1/conversations/{chat['conversation_id']}/turns?status=running").json()["items"]
    assert any(item["id"] == asked.json()["turn_id"] for item in active)
    cancel = client.post(f"/api/v1/turns/{asked.json()['turn_id']}/cancel")
    assert cancel.json()["status"] == "cancelled"


# --------------------------------------------------------------------------
# 5. runtime settings must not persist keys
# --------------------------------------------------------------------------
def test_settings_persist_non_sensitive_fields_and_never_return_key(client: httpx.Client, live_server) -> None:
    response = client.put(
        "/api/v1/settings",
        json={"mode": "mock", "llm_base_url": "http://127.0.0.1:9999/v1", "llm_model": "local-model"},
    )
    assert response.status_code == 200, response.text
    view = client.get("/api/v1/settings").json()
    assert view["llm_base_url"] == "http://127.0.0.1:9999/v1"
    assert view["model_id"] == "local-model"
    assert "api_key" not in json.dumps(view).lower()

    logs = pathlib.Path(live_server["settings"].log_dir)
    for path in logs.glob("*.jsonl"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "sk-" not in text and "secret-key" not in text


def test_migration_upgrades_old_database_without_losing_pages(tmp_path: pathlib.Path) -> None:
    import sqlite3

    from alembic.config import Config

    from alembic import command

    db_path = tmp_path / "old.sqlite3"
    config = Config(str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("script_location", str(pathlib.Path(__file__).resolve().parents[1] / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, "0002_fts_trigram")

    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO projects (id,name,research_direction,research_question,purpose,schema_version,status,created_at,updated_at) "
            "VALUES ('prj_old','old','d','q','p',1,'active','2026-01-01','2026-01-01')"
        )
        con.execute(
            "INSERT INTO documents (id,project_id,paper_no,title,authors_json,file_sha256,file_size,stored_path,page_count,status,quality,created_at,updated_at) "
            "VALUES ('doc_old','prj_old','P1','t','[]','" + "a" * 64 + "',1,'/tmp/x.pdf',1,'parsed','good','2026-01-01','2026-01-01')"
        )
        con.execute(
            "INSERT INTO parse_runs (id,document_id,parser_name,parser_version,quality,text_layer_ratio,status,started_at) "
            "VALUES ('pr_old','doc_old','pdfplumber','1.0','good',1.0,'succeeded','2026-01-01')"
        )
        con.execute(
            "INSERT INTO pages (id,document_id,parse_run_id,pdf_page_index,width,height,rotation,text,text_source) "
            "VALUES ('pg_old','doc_old','pr_old',0,100,200,0,'hello','text_layer')"
        )

    command.upgrade(config, "head")
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT text FROM pages WHERE id='pg_old'").fetchone()[0] == "hello"
        con.execute("INSERT INTO parse_runs (id,document_id,parser_name,parser_version,quality,text_layer_ratio,status,started_at) "
                    "VALUES ('pr_new','doc_old','pdfplumber','1.0','good',1.0,'succeeded','2026-01-02')")
        con.execute("INSERT INTO pages (id,document_id,parse_run_id,pdf_page_index,width,height,rotation,text,text_source) "
                    "VALUES ('pg_new','doc_old','pr_new',0,100,200,0,'hello again','text_layer')")
        assert con.execute("SELECT count(*) FROM pages WHERE document_id='doc_old' AND pdf_page_index=0").fetchone()[0] == 2


def test_runtime_settings_roundtrip_and_no_key_storage(tmp_path: pathlib.Path) -> None:
    from app.config import Settings
    from app.db import Database, ensure_fts
    from app.models import Setting
    from app.services.settings_store import load_runtime_settings, save_runtime_settings

    settings = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    db = Database(settings)
    db.migrate()
    ensure_fts(db.engine)
    with db.session() as session:
        session.add(Setting(key="llm_runtime", value_json={"api_key": "canary-secret-key", "mode": "mock"}))
        save_runtime_settings(session, settings, mode="mock", base_url="http://127.0.0.1:9999/v1", model="local-model")
    reloaded = Settings(mode="mock", data_dir=tmp_path, log_dir=tmp_path / "logs")
    with db.session() as session:
        load_runtime_settings(session, reloaded)
        stored = session.execute(__import__("sqlalchemy").text("SELECT value_json FROM settings WHERE key='llm_runtime'")).scalar_one()
    assert reloaded.llm_base_url == "http://127.0.0.1:9999/v1"
    assert reloaded.llm_model == "local-model"
    assert "canary-secret-key" not in stored
    assert "api_key" not in stored.lower()


def test_settings_reject_key_payload(client: httpx.Client) -> None:
    response = client.put("/api/v1/settings", json={"mode": "mock", "api_key": "sk-should-never-be-accepted"})
    assert response.status_code == 422, response.text
    assert "Key" in response.json()["message"]
