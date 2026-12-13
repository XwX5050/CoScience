"""Citation verification is structured, not prefixed into the answer text.

The model's own verification note and the deterministic numeric/direction
checks stay separate per citation, while the message-level summary is the UI
aggregation source. ``citation_state`` and ``verification_note`` remain for
exports.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.chat import _build_answer_content, _citation_block
from app.services.evidence import ValidationReport


def _rows(**quotes: str) -> dict[str, SimpleNamespace]:
    return {
        evidence_id: SimpleNamespace(document_id="doc1", quote_raw=quote)
        for evidence_id, quote in quotes.items()
    }


def test_model_note_and_numeric_check_are_separate() -> None:
    block = _citation_block(
        "样本为 999 名儿童。",
        ["ev_1"],
        _rows(ev_1="Participants were 96 children."),
        "模型不确定样本量",
    )

    assert block["verification"]["model_note"] == "模型不确定样本量"
    assert [check["kind"] for check in block["verification"]["checks"]] == ["numeric"]
    assert "999" in block["verification"]["checks"][0]["detail"]
    assert block["citation_state"] == "unverified"
    assert block["text"] == "样本为 999 名儿童。"
    assert "待核验" not in block["text"]
    assert block["verification_note"] == "模型不确定样本量；引用原文中未找到可对应的数值 999名"


def test_clean_citation_has_no_note_or_checks() -> None:
    block = _citation_block(
        "样本为 96 名儿童。",
        ["ev_1"],
        _rows(ev_1="Participants were 96 children."),
    )

    assert block["verification"] == {"model_note": None, "checks": [], "needs_review": False}
    assert block["citation_state"] == "verified"
    assert block["verification_note"] is None
    assert block["text"] == "样本为 96 名儿童。"


def test_direction_conflict_is_a_structured_check() -> None:
    block = _citation_block(
        "延迟反馈提高准确率。",
        ["ev_1"],
        _rows(ev_1="延迟反馈降低准确率。"),
    )

    assert block["verification"]["model_note"] is None
    assert [check["kind"] for check in block["verification"]["checks"]] == ["direction"]
    assert "方向相反" in block["verification"]["checks"][0]["detail"]
    assert block["citation_state"] == "unverified"
    assert block["text"] == "延迟反馈提高准确率。"


def test_uncited_statement_is_plain_text_without_a_fake_citation() -> None:
    content = _build_answer_content(
        {"statements": [{"text": "这是一个无证据句。", "evidence_ids": []}]},
        {},
        {},
        ValidationReport(),
        {},
        ["doc1"],
    )

    assert content["blocks"][0] == {"type": "text", "text": "这是一个无证据句。", "uncited": True}
    assert "待核验" not in content["text"]
    assert content["verification_summary"] == {
        "needs_review_count": 1,
        "model_notes": [],
        "deterministic_checks": [],
    }


def test_message_summary_deduplicates_notes_and_checks() -> None:
    rows = _rows(
        ev_1="Participants were 96 children.",
        ev_2="The control group had 97 children.",
    )
    content = _build_answer_content(
        {
            "statements": [
                {
                    "text": "样本为 999 名儿童。",
                    "evidence_ids": ["ev_1"],
                    "verification_note": "模型不确定样本量",
                },
                {
                    "text": "样本为 999 名儿童。",
                    "evidence_ids": ["ev_2"],
                    "verification_note": "模型不确定样本量",
                },
            ]
        },
        rows,
        {"doc1": "P1"},
        ValidationReport(),
        {},
        ["doc1"],
    )

    assert content["verification_notes"] == ["模型不确定样本量；引用原文中未找到可对应的数值 999名"]
    summary = content["verification_summary"]
    assert summary["needs_review_count"] == 2
    assert summary["model_notes"] == ["模型不确定样本量"]
    assert summary["deterministic_checks"] == [
        {"kind": "numeric", "detail": "引用原文中未找到可对应的数值 999名"}
    ]
    citation_blocks = [block for block in content["blocks"] if block["type"] == "citation"]
    assert all(block["text"] == "样本为 999 名儿童。" for block in citation_blocks)
    assert all(block["citation_state"] == "unverified" for block in citation_blocks)
