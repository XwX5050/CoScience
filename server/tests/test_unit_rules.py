"""Unit tests for structural rules that must never depend on model goodwill."""

from __future__ import annotations

import pytest

from app.parsing.pdf import normalize_quote, quote_hash, transform_bbox
from app.services.analysis import SUMMARY_SLOTS, validate_summary_sentences
from app.services.validity import compute_validity_key, impact_preview


def _valid_summary() -> list[dict]:
    return [{"slot": slot, "text": f"第{i}句，包含 3.14 与 et al. 等内容。", "evidence_ids": [f"E{i+1}"]} for i, slot in enumerate(SUMMARY_SLOTS)]


def test_exactly_five_slots_pass() -> None:
    assert validate_summary_sentences(_valid_summary()) == []


def test_six_sentences_rejected_even_with_punctuation() -> None:
    sentences = _valid_summary() + [{"slot": "extra", "text": "多出来的一句。", "evidence_ids": ["E9"]}]
    errors = validate_summary_sentences(sentences)
    assert any("恰好 5 句" in e for e in errors)


def test_punctuation_inside_text_does_not_change_count() -> None:
    sentences = _valid_summary()
    sentences[0]["text"] = "第一句包含小数点 3.14、编号 1.2.3 与 et al. 引用。"
    assert validate_summary_sentences(sentences) == []


def test_missing_evidence_requires_not_reported() -> None:
    sentences = _valid_summary()
    sentences[2]["evidence_ids"] = []
    errors = validate_summary_sentences(sentences)
    assert any("缺少 evidence_ids" in e for e in errors)
    sentences[2]["statement_type"] = "not_reported"
    assert validate_summary_sentences(sentences) == []


def test_duplicate_slot_rejected() -> None:
    sentences = _valid_summary()
    sentences[4]["slot"] = "problem"
    errors = validate_summary_sentences(sentences)
    assert any("slot" in e for e in errors)


def test_normalize_quote_handles_ligature_hyphen_and_fullwidth() -> None:
    raw = "ＩＮＴＥＲ- national  ｅｆｆｅｃｔ\u00adiveness of ﬁne-grained feedback"
    normalized = normalize_quote(raw)
    assert "international" in normalized
    assert "fine-grained" in normalized
    assert "  " not in normalized
    assert quote_hash(raw) == quote_hash(normalize_quote(raw))


def test_transform_bbox_uses_top_origin_display_contract() -> None:
    # pdfplumber reports (x0, top, x1, bottom) with the origin at the page top.
    top_left = transform_bbox((0, 0, 50, 20), 200, 100)
    assert top_left == pytest.approx([0.0, 0.0, 0.25, 0.2])
    bottom_right = transform_bbox((150, 80, 200, 100), 200, 100)
    assert bottom_right == pytest.approx([0.75, 0.8, 1.0, 1.0])
    # Swapped corners are normalised, not mirrored.
    assert transform_bbox((50, 20, 0, 0), 200, 100) == pytest.approx([0.0, 0.0, 0.25, 0.2])


def test_transform_bbox_clamps_out_of_page_coordinates() -> None:
    box = transform_bbox((-10, -10, 260, 120), 200, 100)
    assert box == pytest.approx([0.0, 0.0, 1.0, 1.0])


def test_validity_key_changes_only_with_inputs() -> None:
    base = dict(
        file_hash="f",
        parser_version="1",
        prompt_hash="p",
        model_id="m",
        profile_hash="r",
        template_hash="t",
        stage_params={"stage": "card"},
    )
    key = compute_validity_key(**base)
    assert key == compute_validity_key(**base)
    assert key != compute_validity_key(**{**base, "prompt_hash": "p2"})
    assert key != compute_validity_key(**{**base, "template_hash": "t2"})
    # the key follows template CONTENT, so different content differs
    assert key != compute_validity_key(**{**base, "template_hash": "t3"})


def test_research_direction_change_does_not_invalidate_parse() -> None:
    impact = impact_preview({"profile_hash"})
    assert "parse" not in impact["invalidated"]
    assert "matrix" in impact["invalidated"]
    assert "materials" in impact["invalidated"]
    assert "annotations" in impact["user_data_preserved"]
