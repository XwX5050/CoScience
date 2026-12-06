"""EXPORT07 P1: message content references must use the same rules as links.

The chat content schema stores user-visible citations inside the message:
``cited_evidence_ids``/``unverified_evidence_ids``, ``blocks[].evidence_ids``
and ``omissions[].evidence_ids``. These refs are what ``Thread`` renders, so
they cannot bypass the export check just because there is no separate
``MessageEvidenceLink`` row.
"""

from __future__ import annotations

import types
from typing import Any

from app.services.export_checks import evidence_check_data
from app.services.export_format import evidence_entries, json_payload, used_evidence_ids


def _message(content: dict[str, Any]) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id="msg_content",
        conversation_id="cnv_content",
        seq=1,
        role="assistant",
        status="complete",
        content_json=content,
        used_document_ids_json=[],
        run_id=None,
        created_at=None,
    )


def _data(content: dict[str, Any], all_evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "project": types.SimpleNamespace(id="prj_content", name="内容引用项目", research_direction=""),
        "documents": [],
        "cards": {},
        "claims": [],
        "links": [],
        "evidence": {},
        "all_evidence": all_evidence or {},
        "matrix": None,
        "cells": [],
        "cell_links": {},
        "difference_groups": [],
        "difference_sides": [],
        "materials": [],
        "reports": [],
        "notes": [],
        "note_links": [],
        "questions": [],
        "question_links": [],
        "conversations": [],
        "messages": [_message(content)],
        "message_evidence_links": [],
        "annotations": [],
        "dimensions": [],
        "omissions": [],
    }


def _content(*, cited: list[str], block_ids: list[str] | None = None, omission_ids: list[str] | None = None) -> dict[str, Any]:
    return {
        "kind": "answer",
        "text": "回答正文。",
        "blocks": [
            {"type": "text", "text": "回答正文。"},
            {
                "type": "citation",
                "text": "引用句。",
                "evidence_ids": block_ids if block_ids is not None else cited,
                "citation_state": "verified",
            },
        ],
        "cited_evidence_ids": cited,
        "unverified_evidence_ids": [],
        "omissions": [{"text": "可能的遗漏。", "evidence_ids": omission_ids or []}],
        "used_document_ids": [],
        "scope": {
            "used_document_ids": [],
            "retrieved_not_used_document_ids": [],
            "not_retrieved_document_ids": [],
        },
    }


def test_content_only_missing_evidence_blocks_and_gets_a_missing_locator() -> None:
    content = _content(cited=["ev_missing"], block_ids=["ev_missing"])
    data = _data(content)

    assert used_evidence_ids(data) == ["ev_missing"]
    check = evidence_check_data(data)
    assert check["ok"] is False
    issue = next(issue for issue in check["issues"] if issue.get("origin") == "message")
    assert issue["evidence_id"] == "ev_missing"
    assert issue["ref"] == "msg_content"
    assert issue["missing"] is True

    payload = json_payload(data, check)
    locator = next(entry for entry in payload["evidence"] if entry["id"] == "ev_missing")
    assert locator["missing"] is True
    assert locator["page_number"] is None
    message = payload["messages"][0]
    assert message["content"]["cited_evidence_ids"] == ["ev_missing"]
    assert message["unresolved_evidence"] == [
        {"evidence_id": "ev_missing", "missing": True, "state": "missing", "reason": "missing"}
    ]
    assert message["omitted_evidence"] == []


def test_content_only_stale_evidence_blocks_and_keeps_its_state() -> None:
    stale = types.SimpleNamespace(
        id="ev_stale",
        project_id="prj_content",
        document_id="doc_stale",
        state="invalid",
        page_index=2,
        quote_raw="失效引用。",
        bbox_json=[0.1, 0.2, 0.3, 0.4],
    )
    content = _content(cited=["ev_stale"], block_ids=[], omission_ids=["ev_stale"])
    data = _data(content, {"ev_stale": stale})

    assert used_evidence_ids(data) == ["ev_stale"]
    check = evidence_check_data(data)
    assert check["ok"] is False
    issue = next(issue for issue in check["issues"] if issue.get("origin") == "message")
    assert issue["evidence_id"] == "ev_stale"
    assert issue["state"] == "invalid"

    payload = json_payload(data, check)
    locator = next(entry for entry in payload["evidence"] if entry["id"] == "ev_stale")
    assert locator["state"] == "invalid"
    assert locator["quote"] == "失效引用。"
    message = payload["messages"][0]
    assert message["unresolved_evidence"] == [
        {
            "evidence_id": "ev_stale",
            "document_id": "doc_stale",
            "missing": False,
            "state": "invalid",
            "reason": "stale",
        }
    ]
    assert message["content"]["omissions"][0]["evidence_ids"] == ["ev_stale"]


def test_content_only_active_evidence_passes() -> None:
    active = types.SimpleNamespace(
        id="ev_active",
        project_id="prj_content",
        document_id="doc_active",
        state="active",
        page_index=0,
        quote_raw="有效引用。",
        bbox_json=[0.1, 0.2, 0.3, 0.4],
    )
    # The active evidence row is in the exportable evidence set, not only the
    # historical lookup table.
    data = _data(_content(cited=["ev_active"]))
    data["documents"] = [
        types.SimpleNamespace(
            id="doc_active",
            paper_no="P1",
            title="有效论文",
            authors_json=[],
            year=2024,
            doi=None,
        )
    ]
    data["all_evidence"] = {"ev_active": active}
    data["evidence"] = {"ev_active": active}

    check = evidence_check_data(data)
    assert check["ok"] is True, check["issues"]
    payload = json_payload(data, check)
    assert payload["messages"][0]["unresolved_evidence"] == []
    locator = next(entry for entry in evidence_entries(data) if entry["id"] == "ev_active")
    assert locator["quote"] == "有效引用。"
