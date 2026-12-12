"""Pure block semantics, section state, furniture and offsets (design §4/8)."""

from __future__ import annotations

from app.parsing.block_semantics import (
    assign_sections,
    clean_bbox,
    finalise_page_text,
    indexed_for,
    is_heading_like,
    reference_like,
    semantics_for,
    stabilise_furniture,
)
from app.parsing.mineru_adapter import AdapterRecord


def record(native_type: str, text: str, x0: float = 0.1, y0: float = 0.1) -> AdapterRecord:
    return AdapterRecord(native_type, text, [x0, y0, x0 + 0.3, y0 + 0.1])


def test_native_types_map_to_the_closed_block_type_set() -> None:
    assert semantics_for("doc_title", "Paper title").block_type == "title"
    assert semantics_for("doc_title", "Paper title").indexed_default is False
    assert semantics_for("paragraph_title", "Methods").block_type == "heading"
    assert semantics_for("paragraph_title", "Methods").indexed_default is True
    assert semantics_for("text", "Body").block_type == "body"
    assert semantics_for("ref_text", "1. Reference").block_type == "reference"
    assert semantics_for("ref_text", "1. Reference").indexed_default is False
    assert semantics_for("header", "Journal").block_type == "header"
    assert semantics_for("header", "Journal").indexed_default is False
    assert semantics_for("page_number", "42").block_type == "page_number"
    assert semantics_for("page_footnote", "Note").block_type == "footnote"
    assert semantics_for("aside_text", "Sidebar").block_type == "aside"
    assert semantics_for("table_body", "A B").kind == "table"
    assert semantics_for("image_caption", "Figure 1").kind == "figure_caption"
    assert semantics_for("equation", "x = 1").kind == "text"
    assert semantics_for("equation", "").indexed_default is False


def test_unknown_types_fall_back_to_body_and_are_flagged() -> None:
    semantics = semantics_for("mystery_block", "Text")

    assert semantics.block_type == "body"
    assert semantics.kind == "text"
    assert semantics.unknown is True


def test_indexed_rules_follow_design_order() -> None:
    assert indexed_for("body", "ordinary text", None) is True
    assert indexed_for("body", "   ", None) is False
    assert indexed_for("title", "Paper title", None) is False
    assert indexed_for("reference", "Smith 2020", None) is False
    assert indexed_for("header", "Running head", None) is False
    assert indexed_for("body", "Text", "references") is False
    assert indexed_for("body", "Text", "acknowledgements") is False
    assert indexed_for("body", "Text", "appendix") is True
    assert indexed_for("body", "AIGC: generated", None) is False


def test_furniture_stabilisation_only_moves_page_decorations() -> None:
    records = [
        record("text", "BODY ONE"),
        record("header", "HEADER"),
        record("text", "BODY TWO"),
        record("page_number", "7"),
        record("footer", "FOOTER"),
        record("aside_text", "ASIDE"),
    ]

    ordered, moved = stabilise_furniture(records)

    assert [item.text for item in ordered] == ["HEADER", "BODY ONE", "BODY TWO", "ASIDE", "7", "FOOTER"]
    assert moved > 0


def test_furniture_does_not_move_page_footnote_or_aside() -> None:
    records = [
        record("aside_text", "ASIDE"),
        record("page_footnote", "NOTE"),
        record("text", "BODY"),
        record("header", "HEADER"),
    ]

    ordered, _ = stabilise_furniture(records)

    assert [item.text for item in ordered] == ["HEADER", "ASIDE", "NOTE", "BODY"]


def test_references_continue_on_following_pages_until_appendix() -> None:
    page_zero = [
        record("paragraph_title", "References"),
        record("text", "[1] Smith J. (2018). Feedback in higher education."),
        record("text", "Brown K. (2019). Assessment and motivation et al."),
    ]
    page_one = [
        record("text", "[2] Jones L. (2020). Retrieval practice and transfer."),
        record("text", "Appendix A"),
        record("text", "Additional analyses remain indexable."),
    ]

    assign_sections([(0, page_zero), (1, page_one)])

    assert all(item.section == "references" for item in page_zero)
    assert page_one[0].section == "references"
    assert page_one[1].section == "appendix"
    assert page_one[2].section == "appendix"
    assert reference_like(page_zero[1].text) is True
    assert reference_like(page_one[0].text) is True
    assert reference_like("Additional analyses remain indexable.") is False


def test_chinese_references_and_appendix_headings_reset_sections() -> None:
    records = [
        record("paragraph_title", "参考文献"),
        record("text", "[1] 张三. 2020. 反馈与学习."),
        record("paragraph_title", "附录"),
        record("text", "补充分析内容可继续检索。"),
    ]

    assign_sections([(0, records)])

    assert records[0].section == "references"
    assert records[1].section == "references"
    assert records[2].section == "appendix"
    assert records[3].section == "appendix"
    assert indexed_for("body", records[3].text, records[3].section) is True


def test_doc_title_on_later_pages_resets_the_section() -> None:
    page_zero = [
        record("paragraph_title", "References"),
        record("text", "[1] Smith 2018"),
    ]
    page_one = [
        record("doc_title", "A second article"),
        record("text", "[2] New article body"),
    ]

    assign_sections([(0, page_zero), (1, page_one)])

    assert page_zero[1].section == "references"
    assert page_one[0].section is None
    assert page_one[1].section is None


def test_heading_detection_rejects_body_sentences() -> None:
    assert is_heading_like("paragraph_title", "References") is True
    assert is_heading_like("text", "References") is True
    assert is_heading_like("text", "3. Results") is True
    assert is_heading_like("text", "Reference values are listed below.") is False
    assert is_heading_like("text", "This results are discussed in detail.") is False
    assert is_heading_like("text", "A sentence with a period.") is False


def test_character_offsets_match_page_text_including_empty_placeholders() -> None:
    blocks = [
        {"text": "FIRST"},
        {"text": ""},
        {"text": "SECOND"},
    ]

    page_text = finalise_page_text(blocks)

    assert page_text == "FIRST\nSECOND"
    assert [(block["char_start"], block["char_end"]) for block in blocks] == [(0, 5), (6, 6), (6, 12)]
    for block in blocks:
        assert page_text[block["char_start"] : block["char_end"]] == block["text"]


def test_clean_bbox_repairs_non_finite_and_out_of_range_values() -> None:
    bbox, valid = clean_bbox([-0.2, float("nan"), 1.2, 0.5])
    assert valid is True
    assert bbox == [0.0, 0.0, 1.0, 0.5]

    bbox, valid = clean_bbox([0.5, 0.5, 0.5, 0.5])
    assert valid is False
    assert bbox == [0.0, 0.0, 1.0, 1.0]


def test_reference_prefix_sentence_does_not_exclude_following_body() -> None:
    paragraph_records = [
        record("paragraph_title", "References are recommended for further reading"),
        record("text", "The following body text must remain searchable."),
    ]
    text_records = [
        record("text", "References are recommended for further reading"),
        record("text", "The following body text must remain searchable."),
    ]

    assign_sections([(0, paragraph_records), (1, text_records)])

    assert paragraph_records[0].section is None
    assert paragraph_records[1].section is None
    assert text_records[0].section is None
    assert text_records[1].section is None
    assert indexed_for("body", text_records[1].text, text_records[1].section) is True


def test_acknowledgement_prefix_sentence_does_not_exclude_following_body() -> None:
    records = [
        record("paragraph_title", "Acknowledgements are due to the reviewers"),
        record("text", "This body text must remain searchable."),
    ]

    assign_sections([(0, records)])

    assert records[0].section is None
    assert records[1].section is None
    assert indexed_for("body", records[1].text, records[1].section) is True


def test_exact_references_and_ordinary_section_prefixes_still_work() -> None:
    exact = [
        record("paragraph_title", "References"),
        record("text", "[1] Smith 2018"),
    ]
    ordinary = [
        record("paragraph_title", "Introduction"),
        record("text", "Ordinary introduction body."),
    ]

    assign_sections([(0, exact), (1, ordinary)])

    assert exact[0].section == "references"
    assert exact[1].section == "references"
    assert indexed_for("body", exact[1].text, exact[1].section) is False
    assert ordinary[0].section == "introduction"
    assert ordinary[1].section == "introduction"
    assert indexed_for("body", ordinary[1].text, ordinary[1].section) is True
