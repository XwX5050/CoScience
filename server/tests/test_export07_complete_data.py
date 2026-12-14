"""EXPORT07: complete project data in JSON, Markdown and CSV.

The project fixture deliberately contains one of every user-authored record the
export used to omit:

- a note (already exported, must not regress);
- an open/partial question with a document reference and a question link to a
  conversation, a message and an evidence row;
- a project conversation plus a forked conversation that preserves
  ``parent_id``/``fork_from_message_id`` and message ``seq``;
- message->evidence links;
- a body annotation with an evidence locator.

The JSON payload is the versioned contract RESTORE07 will consume, so the test
pins IDs, branch relations, ordering, links and timestamps, not just presence.
"""

from __future__ import annotations

import csv
import io
import json
import pathlib
from typing import Any

import httpx
from sqlalchemy import select

from app.ids import new_id
from app.models import (
    Block,
    Document,
    Evidence,
    Message,
    MessageEvidenceLink,
    Page,
    ParseRun,
    QuestionLink,
)


def _create_project(client: httpx.Client) -> dict[str, Any]:
    response = client.post(
        "/api/v1/projects",
        json={
            "name": "完整交接项目",
            "research_direction": "反馈与学习",
            "research_question": "反馈如何影响学习？",
            "purpose": "文献综述",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _download(
    client: httpx.Client, project_id: str, kind: str, scope: dict[str, Any] | None = None
) -> tuple[dict[str, Any], bytes]:
    payload: dict[str, Any] = {"project_id": project_id, "kind": kind}
    if scope:
        payload["scope"] = scope
    response = client.post("/api/v1/exports", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    downloaded = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert downloaded.status_code == 200, downloaded.text
    return body, downloaded.content


def _project_with_complete_data(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> dict[str, Any]:
    project = _create_project(client)
    project_id = project["id"]
    document_id = new_id("doc")
    evidence = {
        "evidence_id": new_id("ev"),
        "document_id": document_id,
        "page_index": 2,
        "quote": "反馈层级与学习效果之间的证据。",
    }
    evidence_id = evidence["evidence_id"]
    db = live_server["app"].state.db
    with db.session() as session:
        parse_run_id = new_id("prs")
        page_id = new_id("pg")
        block_id = new_id("blk")
        session.add(
            Document(
                id=document_id,
                project_id=project_id,
                paper_no="P1",
                title="反馈层级研究",
                authors_json=["研究者"],
                year=2024,
                file_sha256="0" * 64,
                stored_path=str(corpus[0]),
                page_count=3,
                status="parsed",
            )
        )
        session.flush()
        session.add(
            ParseRun(
                id=parse_run_id,
                document_id=document_id,
                parser_name="pdfplumber",
                parser_version="1",
                quality="high",
                text_layer_ratio=1.0,
                status="complete",
            )
        )
        session.flush()
        session.add(
            Page(
                id=page_id,
                document_id=document_id,
                parse_run_id=parse_run_id,
                pdf_page_index=evidence["page_index"],
                width=612,
                height=792,
                text=evidence["quote"],
            )
        )
        session.flush()
        session.add(
            Block(
                id=block_id,
                document_id=document_id,
                page_id=page_id,
                page_index=evidence["page_index"],
                block_no=0,
                reading_order=0,
                kind="text",
                bbox_json=[0.1, 0.2, 0.3, 0.4],
                char_start=0,
                char_end=len(evidence["quote"]),
                text=evidence["quote"],
            )
        )
        session.flush()
        session.add(
            Evidence(
                id=evidence_id,
                project_id=project_id,
                document_id=document_id,
                block_id=block_id,
                page_id=page_id,
                page_index=evidence["page_index"],
                quote_raw=evidence["quote"],
                quote_norm=evidence["quote"],
                quote_hash="1" * 64,
                bbox_json=[0.1, 0.2, 0.3, 0.4],
                char_start=0,
                char_end=len(evidence["quote"]),
                parser_version="1",
                state="active",
                confidence="high",
            )
        )

    note = client.post(
        f"/api/v1/projects/{project_id}/notes",
        json={
            "title": "交接笔记",
            "body": "比较两篇论文的反馈层级与证据边界。",
            "links": [{"type": "evidence", "id": evidence_id}],
        },
    )
    assert note.status_code == 201, note.text

    question = client.post(
        f"/api/v1/projects/{project_id}/questions",
        json={"body": "反馈层级越高是否一定越有效？", "document_id": document_id},
    )
    assert question.status_code == 201, question.text
    question_id = question.json()["id"]
    patched = client.patch(
        f"/api/v1/questions/{question_id}",
        json={"status": "partial", "answer_note": "现有证据只覆盖短期效果，仍需核验长期效果。"},
    )
    assert patched.status_code == 200, patched.text

    annotation = client.post(
        f"/api/v1/documents/{document_id}/annotations",
        json={
            "evidence_id": evidence_id,
            "kind": "support",
            "comment": "这条证据支持反馈层级假设。",
            "locator": {"page_index": evidence["page_index"]},
        },
    )
    assert annotation.status_code == 201, annotation.text

    conversation = client.post(
        "/api/v1/conversations",
        json={"project_id": project_id, "title": "反馈层级讨论"},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    user_message_id = new_id("msg")
    answer_message_id = new_id("msg")
    with db.session() as session:
        session.add(
            Message(
                id=user_message_id,
                conversation_id=conversation_id,
                project_id=project_id,
                seq=1,
                role="user",
                status="complete",
                content_json={"blocks": [{"type": "text", "text": "请比较这两篇论文的反馈层级。"}], "text": "请比较这两篇论文的反馈层级。"},
                used_document_ids_json=[document_id],
            )
        )
        session.add(
            Message(
                id=answer_message_id,
                conversation_id=conversation_id,
                project_id=project_id,
                seq=2,
                role="assistant",
                status="complete",
                content_json={
                    "kind": "answer",
                    "blocks": [
                        {"type": "text", "text": "两篇论文对反馈层级的界定不同。"},
                        {
                            "type": "citation",
                            "text": "反馈层级与学习效果相关。",
                            "evidence_ids": [evidence_id],
                            "citation_state": "verified",
                        },
                    ],
                    "text": "两篇论文对反馈层级的界定不同。",
                    "cited_evidence_ids": [evidence_id],
                    "unverified_evidence_ids": [],
                    "omissions": [{"text": "可能的遗漏。", "evidence_ids": [evidence_id]}],
                    "used_document_ids": [document_id],
                    "used_paper_nos": ["P1"],
                    "scope_document_ids": [document_id],
                    "scope": {
                        "used_document_ids": [document_id],
                        "retrieved_not_used_document_ids": [document_id],
                        "not_retrieved_document_ids": [document_id],
                    },
                    "violations": [
                        {
                            "code": "EVIDENCE_STALE",
                            "evidence_id": evidence_id,
                            "document_id": document_id,
                        }
                    ],
                },
                used_document_ids_json=[document_id],
                run_id="run_export07",
            )
        )
        session.flush()
        session.add(
            MessageEvidenceLink(
                id=new_id("mel"),
                message_id=answer_message_id,
                evidence_id=evidence_id,
                support_level="unverified",
                citation_state="verified",
            )
        )
        for target_type, target_id in (
            ("conversation", conversation_id),
            ("message", answer_message_id),
            ("evidence", evidence_id),
        ):
            session.add(
                QuestionLink(
                    id=new_id("ql"),
                    question_id=question_id,
                    target_type=target_type,
                    target_id=target_id,
                )
            )
        session.flush()

    branch = client.post(
        "/api/v1/conversations",
        json={
            "project_id": project_id,
            "parent_id": conversation_id,
            "fork_from_message_id": user_message_id,
            "title": "反馈层级分支",
        },
    )
    assert branch.status_code == 201, branch.text
    branch_id = branch.json()["id"]
    branch_answer_id = new_id("msg")
    with db.session() as session:
        session.add(
            Message(
                id=branch_answer_id,
                conversation_id=branch_id,
                project_id=project_id,
                seq=2,
                role="assistant",
                status="complete",
                content_json={
                    "kind": "answer",
                    "blocks": [
                        {"type": "text", "text": "分支回答：长期效果证据不足。"},
                        {
                            "type": "citation",
                            "text": "长期效果证据不足。",
                            "evidence_ids": [evidence_id],
                            "citation_state": "verified",
                        },
                    ],
                    "text": "分支回答：长期效果证据不足。",
                    "cited_evidence_ids": [evidence_id],
                    "unverified_evidence_ids": [evidence_id],
                    "omissions": [{"text": "长期效果的遗漏。", "evidence_ids": [evidence_id]}],
                    "used_document_ids": [document_id],
                    "used_paper_nos": ["P1"],
                    "scope_document_ids": [document_id],
                    "scope": {
                        "used_document_ids": [document_id],
                        "retrieved_not_used_document_ids": [],
                        "not_retrieved_document_ids": [],
                    },
                    "violations": [
                        {
                            "code": "EVIDENCE_STALE",
                            "evidence_id": evidence_id,
                            "document_id": document_id,
                        }
                    ],
                },
                used_document_ids_json=[document_id],
            )
        )
        session.flush()
        session.add(
            MessageEvidenceLink(
                id=new_id("mel"),
                message_id=branch_answer_id,
                evidence_id=evidence_id,
                support_level="verified",
                citation_state="verified",
            )
        )

    return {
        "project": project,
        "project_id": project_id,
        "document_id": document_id,
        "evidence": evidence,
        "evidence_id": evidence_id,
        "note": note.json(),
        "question_id": question_id,
        "annotation": annotation.json(),
        "conversation_id": conversation_id,
        "branch_id": branch_id,
        "user_message_id": user_message_id,
        "answer_message_id": answer_message_id,
        "branch_answer_id": branch_answer_id,
    }


def test_json_export_contains_questions_conversations_branches_and_annotations(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    body, content = _download(client, fixture["project_id"], "json")
    payload = json.loads(content)
    raw = content.decode("utf-8")

    assert body["checks"]["ok"] is True, body["checks"]["issues"]
    assert payload["schema_version"] == 2

    questions = {item["id"]: item for item in payload["questions"]}
    question = questions[fixture["question_id"]]
    assert question["document_id"] == fixture["document_id"]
    assert question["body"] == "反馈层级越高是否一定越有效？"
    assert question["status"] == "partial"
    assert question["answer_note"].startswith("现有证据只覆盖短期效果")
    assert question["created_at"] and question["updated_at"]

    question_links = {
        (link["question_id"], link["target_type"], link["target_id"]) for link in payload["question_links"]
    }
    assert (fixture["question_id"], "conversation", fixture["conversation_id"]) in question_links
    assert (fixture["question_id"], "message", fixture["answer_message_id"]) in question_links
    assert (fixture["question_id"], "evidence", fixture["evidence_id"]) in question_links
    assert all(link["id"] for link in payload["question_links"])

    conversations = {item["id"]: item for item in payload["conversations"]}
    parent = conversations[fixture["conversation_id"]]
    branch = conversations[fixture["branch_id"]]
    assert parent["parent_id"] is None
    assert parent["fork_from_message_id"] is None
    assert branch["parent_id"] == fixture["conversation_id"]
    assert branch["fork_from_message_id"] == fixture["user_message_id"]
    assert branch["title"] == "反馈层级分支"

    messages = [item for item in payload["messages"] if item["conversation_id"] == fixture["conversation_id"]]
    assert [item["seq"] for item in messages] == [1, 2]
    assert [item["role"] for item in messages] == ["user", "assistant"]
    assert messages[0]["id"] == fixture["user_message_id"]
    assert messages[1]["id"] == fixture["answer_message_id"]
    assert messages[1]["content"]["text"] == "两篇论文对反馈层级的界定不同。"
    assert messages[1]["content"]["cited_evidence_ids"] == [fixture["evidence_id"]]
    assert messages[1]["content"]["unverified_evidence_ids"] == []
    assert messages[1]["content"]["blocks"][1]["evidence_ids"] == [fixture["evidence_id"]]
    assert messages[1]["content"]["omissions"][0]["evidence_ids"] == [fixture["evidence_id"]]
    assert messages[1]["content"]["scope"]["used_document_ids"] == [fixture["document_id"]]
    assert messages[1]["content"]["scope_document_ids"] == [fixture["document_id"]]
    assert messages[1]["content"]["violations"][0]["evidence_id"] == fixture["evidence_id"]
    assert messages[1]["content"]["violations"][0]["document_id"] == fixture["document_id"]
    assert messages[1]["omitted_evidence"] == []
    assert messages[1]["unresolved_evidence"] == []
    assert messages[1]["omitted_document_ids"] == []
    assert messages[1]["used_document_ids"] == [fixture["document_id"]]
    assert messages[1]["run_id"] == "run_export07"
    assert messages[1]["created_at"]

    branch_messages = [item for item in payload["messages"] if item["conversation_id"] == fixture["branch_id"]]
    assert [item["seq"] for item in branch_messages] == [1, 2]
    assert branch_messages[0]["content"]["text"] == "请比较这两篇论文的反馈层级。"
    assert branch_messages[1]["id"] == fixture["branch_answer_id"]

    message_links = {
        (link["message_id"], link["evidence_id"]): link for link in payload["message_evidence_links"]
    }
    assert message_links[(fixture["answer_message_id"], fixture["evidence_id"])]["citation_state"] == "verified"
    assert message_links[(fixture["branch_answer_id"], fixture["evidence_id"])]["support_level"] == "verified"
    assert all(link["id"] for link in payload["message_evidence_links"])

    annotations = {item["id"]: item for item in payload["annotations"]}
    annotation = annotations[fixture["annotation"]["id"]]
    assert annotation["document_id"] == fixture["document_id"]
    assert annotation["evidence_id"] == fixture["evidence_id"]
    assert annotation["kind"] == "support"
    assert annotation["comment"] == "这条证据支持反馈层级假设。"
    assert annotation["locator"] == {"page_index": fixture["evidence"]["page_index"]}
    assert annotation["page_number"] == fixture["evidence"]["page_index"] + 1
    assert annotation["quote"] == ""
    assert annotation["created_at"]

    assert [note["title"] for note in payload["notes"]] == ["交接笔记"]
    assert fixture["evidence_id"] in {entry["id"] for entry in payload["evidence"]}
    assert "api_key" not in raw
    assert "llm_api_key" not in raw


def test_markdown_and_csv_include_questions_conversations_branches_and_annotations(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    _, markdown = _download(client, fixture["project_id"], "markdown")
    text = markdown.decode("utf-8")
    for heading in ("我的疑问", "项目对话", "正文批注", "研究笔记"):
        assert heading in text
    assert "反馈层级越高是否一定越有效？" in text
    assert "现有证据只覆盖短期效果" in text
    assert "反馈层级讨论" in text
    assert "请比较这两篇论文的反馈层级。" in text
    assert "两篇论文对反馈层级的界定不同。" in text
    assert "反馈层级分支" in text
    assert fixture["user_message_id"] in text
    assert "这条证据支持反馈层级假设。" in text
    assert fixture["evidence_id"] in text
    assert f"第 {fixture['evidence']['page_index'] + 1} 页" in text
    ann_section = text.split("## 正文批注", 1)[1].split("## 精读报告", 1)[0]
    assert f"原文：{fixture['evidence']['quote']}" not in ann_section

    _, csv_content = _download(client, fixture["project_id"], "csv")
    rows = list(csv.DictReader(io.StringIO(csv_content.decode("utf-8"))))
    record_types = {row["record_type"] for row in rows}
    assert {
        "note",
        "question",
        "question_link",
        "conversation",
        "message",
        "message_evidence_link",
        "annotation",
        "evidence",
    } <= record_types

    question_rows = {row["record_id"]: row for row in rows if row["record_type"] == "question"}
    question_row = question_rows[fixture["question_id"]]
    assert question_row["document_id"] == fixture["document_id"]
    assert question_row["text"] == "反馈层级越高是否一定越有效？"
    assert question_row["status"] == "partial"
    assert question_row["note"].startswith("现有证据只覆盖短期效果")

    link_rows = [row for row in rows if row["record_type"] == "question_link"]
    assert {row["question_id"] for row in link_rows} == {fixture["question_id"]}
    assert {
        (row["target_type"], row["target_id"]) for row in link_rows
    } == {
        ("conversation", fixture["conversation_id"]),
        ("message", fixture["answer_message_id"]),
        ("evidence", fixture["evidence_id"]),
    }

    conversation_rows = {row["record_id"]: row for row in rows if row["record_type"] == "conversation"}
    assert conversation_rows[fixture["branch_id"]]["parent_id"] == fixture["conversation_id"]
    assert conversation_rows[fixture["branch_id"]]["fork_from_message_id"] == fixture["user_message_id"]

    message_rows = {row["record_id"]: row for row in rows if row["record_type"] == "message"}
    assert message_rows[fixture["user_message_id"]]["conversation_id"] == fixture["conversation_id"]
    assert message_rows[fixture["user_message_id"]]["seq"] == "1"
    assert message_rows[fixture["user_message_id"]]["role"] == "user"
    assert message_rows[fixture["answer_message_id"]]["text"] == "两篇论文对反馈层级的界定不同。"
    assert message_rows[fixture["answer_message_id"]]["evidence_ids"] == fixture["evidence_id"]
    assert message_rows[fixture["branch_answer_id"]]["conversation_id"] == fixture["branch_id"]
    assert message_rows[fixture["branch_answer_id"]]["seq"] == "2"

    message_link_rows = [row for row in rows if row["record_type"] == "message_evidence_link"]
    assert {
        (row["message_id"], row["target_id"], row["evidence_ids"]) for row in message_link_rows
    } == {
        (fixture["answer_message_id"], fixture["evidence_id"], fixture["evidence_id"]),
        (fixture["branch_answer_id"], fixture["evidence_id"], fixture["evidence_id"]),
    }

    annotation_rows = {row["record_id"]: row for row in rows if row["record_type"] == "annotation"}
    annotation_row = annotation_rows[fixture["annotation"]["id"]]
    assert annotation_row["document_id"] == fixture["document_id"]
    assert annotation_row["text"] == "这条证据支持反馈层级假设。"
    assert annotation_row["page_number"] == str(fixture["evidence"]["page_index"] + 1)
    assert annotation_row["quote"] == ""
    assert annotation_row["evidence_ids"] == fixture["evidence_id"]


def test_archived_document_keeps_user_text_and_reports_link_omissions(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    # Make the branch answer a content-only citation: its archived evidence
    # must still be sanitised even without an independent MessageEvidenceLink.
    db = live_server["app"].state.db
    with db.session() as session:
        branch_link = session.execute(
            select(MessageEvidenceLink).where(
                MessageEvidenceLink.message_id == fixture["branch_answer_id"]
            )
        ).scalars().first()
        assert branch_link is not None
        session.delete(branch_link)
    deleted = client.delete(f"/api/v1/documents/{fixture['document_id']}")
    assert deleted.status_code == 200, deleted.text

    body, content = _download(client, fixture["project_id"], "json")
    payload = json.loads(content)
    assert body["checks"]["ok"] is True, body["checks"]["issues"]
    assert payload["documents"] == []
    assert payload["annotations"] == []
    assert payload["message_evidence_links"] == []
    assert {link["target_type"] for link in payload["question_links"]} == {"conversation", "message"}
    assert [question["id"] for question in payload["questions"]] == [fixture["question_id"]]
    assert payload["questions"][0]["body"] == "反馈层级越高是否一定越有效？"
    assert payload["questions"][0]["document_id"] == fixture["document_id"]
    assert len(payload["conversations"]) == 2
    assert len(payload["messages"]) == 4
    for message in payload["messages"]:
        content = message["content"]
        assert fixture["evidence_id"] not in (content.get("cited_evidence_ids") or [])
        assert fixture["evidence_id"] not in (content.get("unverified_evidence_ids") or [])
        assert all(
            fixture["evidence_id"] not in (block.get("evidence_ids") or [])
            for block in content.get("blocks") or []
        )
        assert all(
            fixture["evidence_id"] not in (omission.get("evidence_ids") or [])
            for omission in content.get("omissions") or []
        )
        assert fixture["document_id"] not in (content.get("used_document_ids") or [])
        assert content.get("scope_document_ids", []) == []
        assert content.get("used_paper_nos", []) == []
        assert (content.get("scope") or {}).get("used_document_ids", []) == []
        assert (content.get("scope") or {}).get("retrieved_not_used_document_ids", []) == []
        assert (content.get("scope") or {}).get("not_retrieved_document_ids", []) == []
        assert message["used_document_ids"] == []
        assert message["omitted_document_ids"] == [fixture["document_id"]]
        assert all(
            violation.get("evidence_id") is None and violation.get("document_id") is None
            for violation in content.get("violations") or []
        )
    assert any(
        reference["evidence_id"] == fixture["evidence_id"]
        and reference["document_id"] == fixture["document_id"]
        and reference["reason"] == "documents_archived"
        for message in payload["messages"]
        for reference in message["omitted_evidence"]
    )

    omitted_products = {
        entry["product"]
        for entry in body["checks"]["omissions"]
        if entry.get("reason") == "documents_archived"
    }
    assert {"question", "message", "annotation", "note"} <= omitted_products

    _, markdown = _download(client, fixture["project_id"], "markdown")
    text = markdown.decode("utf-8")
    assert "反馈层级越高是否一定越有效？" in text
    assert "两篇论文对反馈层级的界定不同。" in text
    assert "这条证据支持反馈层级假设。" not in text
    assert "已省略不可恢复引用" in text
    assert f"证据 `{fixture['evidence_id']}`" in text

    _, csv_content = _download(client, fixture["project_id"], "csv")
    rows = list(csv.DictReader(io.StringIO(csv_content.decode("utf-8"))))
    message_rows = {row["record_id"]: row for row in rows if row["record_type"] == "message"}
    for row in message_rows.values():
        assert fixture["evidence_id"] not in row["evidence_ids"]
        assert row["omitted_document_ids"] == fixture["document_id"]
    assert message_rows[fixture["answer_message_id"]]["omitted_evidence_ids"] == fixture["evidence_id"]
    assert message_rows[fixture["branch_answer_id"]]["omitted_evidence_ids"] == fixture["evidence_id"]


def test_cross_project_message_is_omitted_from_a_project_conversation(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    db = live_server["app"].state.db
    with db.session() as session:
        message = session.get(Message, fixture["user_message_id"])
        assert message is not None
        message.project_id = "prj_other"

    body, content = _download(client, fixture["project_id"], "json")
    payload = json.loads(content)
    assert fixture["user_message_id"] not in {item["id"] for item in payload["messages"]}
    assert any(
        entry.get("product") == "message"
        and entry.get("reason") == "cross_project"
        and entry.get("message_id") == fixture["user_message_id"]
        for entry in body["checks"]["omissions"]
    )


def test_content_only_missing_evidence_blocks_default_export(
    client: httpx.Client, live_server: dict[str, Any]
) -> None:
    project = _create_project(client)
    project_id = project["id"]
    conversation = client.post(
        "/api/v1/conversations",
        json={"project_id": project_id, "title": "内容引用对话"},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    message_id = new_id("msg")
    missing_evidence_id = "ev_missing_export07_content"
    db = live_server["app"].state.db
    with db.session() as session:
        session.add(
            Message(
                id=message_id,
                conversation_id=conversation_id,
                project_id=project_id,
                seq=1,
                role="assistant",
                status="complete",
                content_json={
                    "kind": "answer",
                    "text": "回答正文。",
                    "blocks": [
                        {"type": "text", "text": "回答正文。"},
                        {
                            "type": "citation",
                            "text": "引用句。",
                            "evidence_ids": [missing_evidence_id],
                            "citation_state": "verified",
                        },
                    ],
                    "cited_evidence_ids": [missing_evidence_id],
                    "unverified_evidence_ids": [],
                },
                used_document_ids_json=[],
            )
        )

    rejected = client.post("/api/v1/exports", json={"project_id": project_id, "kind": "json"})
    assert rejected.status_code == 409, rejected.text
    issues = rejected.json()["detail"]["issues"]
    assert any(
        issue.get("origin") == "message"
        and issue.get("ref") == message_id
        and issue.get("evidence_id") == missing_evidence_id
        and issue.get("missing") is True
        for issue in issues
    )

    allowed = client.post(
        "/api/v1/exports",
        json={"project_id": project_id, "kind": "json", "scope": {"allow_unverified": True}},
    )
    assert allowed.status_code == 201, allowed.text
    downloaded = client.get(f"/api/v1/exports/{allowed.json()['export_id']}/download")
    payload = json.loads(downloaded.content)
    message = payload["messages"][0]
    assert message["content"]["cited_evidence_ids"] == [missing_evidence_id]
    assert message["content"]["blocks"][1]["evidence_ids"] == [missing_evidence_id]
    assert message["unresolved_evidence"] == [
        {"evidence_id": missing_evidence_id, "missing": True, "state": "missing", "reason": "missing"}
    ]
    assert message["omitted_evidence"] == []
    locator = next(entry for entry in payload["evidence"] if entry["id"] == missing_evidence_id)
    assert locator["missing"] is True

    _, markdown = _download(client, project_id, "markdown", {"allow_unverified": True})
    text = markdown.decode("utf-8")
    assert "未解决引用" in text
    assert missing_evidence_id in text
    assert "（missing）" in text


def test_invalid_evidence_used_by_question_message_and_annotation_still_blocks(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    db = live_server["app"].state.db
    with db.session() as session:
        evidence = session.get(Evidence, fixture["evidence_id"])
        assert evidence is not None
        evidence.state = "invalid"

    rejected = client.post("/api/v1/exports", json={"project_id": fixture["project_id"], "kind": "json"})
    assert rejected.status_code == 409, rejected.text
    detail = rejected.json()["detail"]
    origins = {issue.get("origin") for issue in detail["issues"]}
    assert {"question", "message", "annotation", "note"} <= origins

    allowed = client.post(
        "/api/v1/exports",
        json={"project_id": fixture["project_id"], "kind": "json", "scope": {"allow_unverified": True}},
    )
    assert allowed.status_code == 201, allowed.text
    body = allowed.json()
    assert body["checks"]["ok"] is False
    downloaded = client.get(f"/api/v1/exports/{body['export_id']}/download")
    assert downloaded.status_code == 200
    payload = json.loads(downloaded.content)
    assert {item["id"] for item in payload["messages"]} >= {
        fixture["answer_message_id"],
        fixture["branch_answer_id"],
    }
    assert {item["id"] for item in payload["annotations"]} == {fixture["annotation"]["id"]}
    locators = {entry["id"]: entry for entry in payload["evidence"]}
    assert locators[fixture["evidence_id"]]["state"] == "invalid"


def test_export_counts_match_new_record_types(
    client: httpx.Client, live_server: dict[str, Any], corpus: list[pathlib.Path]
) -> None:
    fixture = _project_with_complete_data(client, live_server, corpus)
    counts = client.get(f"/api/v1/projects/{fixture['project_id']}/export-counts")
    assert counts.status_code == 200, counts.text
    body = counts.json()
    assert body["documents"] == 1
    assert body["notes"] == 1
    assert body["questions"] == 1
    assert body["question_links"] == 3
    assert body["conversations"] == 2
    assert body["messages"] == 4
    assert body["message_evidence_links"] == 2
    assert body["annotations"] == 1
    assert body["evidence"] >= 1

    _, content = _download(client, fixture["project_id"], "json")
    checks = json.loads(content)["checks"]
    for key, value in body.items():
        assert checks[key] == value, key
