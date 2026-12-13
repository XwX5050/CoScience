"""Adapter structural contract: block types, placeholders, offsets and titles."""

from __future__ import annotations

from app.parsing.mineru_adapter import adapt_pages, records_from_middle_page
from app.parsing.pdf_metadata import normalise_title, select_title


def span(text: str) -> list[dict]:
    return [{"type": "text", "content": text}]


def middle_page(blocks: list[dict], page_idx: int = 0) -> dict:
    return {"page_idx": page_idx, "blocks": blocks}


def adapt(blocks: list[dict], *, page_idx: int = 0) -> tuple[list[dict], dict[str, int]]:
    records = {page_idx: records_from_middle_page(middle_page(blocks, page_idx), page_idx, 612.0, 792.0)}
    return adapt_pages(records, page_sizes={page_idx: (612.0, 792.0)}, page_routes={page_idx: "native"})


def test_native_types_produce_the_structural_block_types() -> None:
    blocks = [
        {"type": "doc_title", "bbox": [0.1, 0.02, 0.9, 0.06], "content": span("A paper title")},
        {"type": "paragraph_title", "bbox": [0.1, 0.07, 0.3, 0.09], "content": span("Introduction")},
        {"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": span("Ordinary body text.")},
        {"type": "ref_text", "bbox": [0.1, 0.4, 0.9, 0.42], "content": span("1. Smith 2018")},
        {"type": "header", "bbox": [0.1, 0.01, 0.4, 0.02], "content": span("Journal header")},
        {"type": "footer", "bbox": [0.1, 0.97, 0.4, 0.98], "content": span("Journal footer")},
        {"type": "page_number", "bbox": [0.5, 0.97, 0.52, 0.98], "content": span("3")},
        {"type": "aside_text", "bbox": [0.8, 0.1, 0.9, 0.2], "content": span("Sidebar")},
        {"type": "page_footnote", "bbox": [0.1, 0.9, 0.5, 0.92], "content": span("Page note")},
        {
            "type": "image",
            "bbox": [0.55, 0.3, 0.9, 0.5],
            "content": [
                {"type": "image_body", "bbox": [0.55, 0.3, 0.9, 0.46], "content": ""},
                {"type": "image_caption", "bbox": [0.55, 0.46, 0.9, 0.48], "content": span("Figure 1: Setup")},
                {"type": "image_footnote", "bbox": [0.55, 0.48, 0.9, 0.5], "content": span("Note: n = 10")},
            ],
        },
        {
            "type": "table",
            "bbox": [0.1, 0.55, 0.5, 0.75],
            "content": [
                {
                    "type": "table_body",
                    "bbox": [0.1, 0.55, 0.5, 0.7],
                    "content": "<table><tr><td>Group</td><td>N</td></tr></table>",
                },
                {"type": "table_caption", "bbox": [0.1, 0.7, 0.5, 0.72], "content": span("Table 1: Counts")},
                {"type": "table_footnote", "bbox": [0.1, 0.73, 0.5, 0.75], "content": span("Note: counted once")},
            ],
        },
        {"type": "equation", "bbox": [0.1, 0.78, 0.4, 0.82], "content": "x = y + 1"},
        {"type": "list", "bbox": [0.1, 0.83, 0.5, 0.86], "content": ["first item", "second item"]},
    ]

    pages, _ = adapt(blocks)
    by_text = {block["text"]: block for block in pages[0]["blocks"]}

    assert by_text["A paper title"]["block_type"] == "title"
    assert by_text["A paper title"]["indexed"] is False
    assert by_text["Introduction"]["block_type"] == "heading"
    assert by_text["Ordinary body text."]["block_type"] == "body"
    assert by_text["1. Smith 2018"]["block_type"] == "reference"
    assert by_text["1. Smith 2018"]["indexed"] is False
    assert by_text["Journal header"]["block_type"] == "header"
    assert by_text["Journal header"]["indexed"] is False
    assert by_text["Journal footer"]["block_type"] == "footer"
    assert by_text["3"]["block_type"] == "page_number"
    assert by_text["Sidebar"]["block_type"] == "aside"
    assert by_text["Sidebar"]["indexed"] is True
    assert by_text["Page note"]["block_type"] == "footnote"
    assert by_text["Page note"]["indexed"] is False
    assert by_text["Figure 1: Setup"]["block_type"] == "figure_caption"
    assert by_text["Figure 1: Setup"]["kind"] == "figure_caption"
    assert by_text["Note: n = 10"]["block_type"] == "figure_footnote"
    assert by_text["Group\tN"]["block_type"] == "table"
    assert by_text["Group\tN"]["kind"] == "table"
    assert by_text["Table 1: Counts"]["block_type"] == "table_caption"
    assert by_text["Note: counted once"]["block_type"] == "table_footnote"
    assert by_text["x = y + 1"]["block_type"] == "equation"
    assert by_text["first item second item"]["block_type"] == "list"
    assert "not-text" not in by_text


def test_empty_table_and_equation_emit_non_indexed_placeholders() -> None:
    blocks = [
        {"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": span("Body before.")},
        {
            "type": "table",
            "bbox": [0.1, 0.3, 0.5, 0.5],
            "content": [
                {"type": "table_body", "bbox": [0.1, 0.3, 0.5, 0.42], "content": ""},
                {"type": "table_caption", "bbox": [0.1, 0.43, 0.5, 0.45], "content": span("Table 2: Missing")},
            ],
        },
        {"type": "equation", "bbox": [0.1, 0.6, 0.4, 0.65], "content": ""},
        {"type": "text", "bbox": [0.1, 0.7, 0.9, 0.8], "content": span("Body after.")},
    ]

    pages, _ = adapt(blocks)
    page = pages[0]
    placeholders = [block for block in page["blocks"] if block["text"] == ""]

    assert [block["block_type"] for block in placeholders] == ["table", "equation"]
    assert all(block["indexed"] is False for block in placeholders)
    assert all(block["char_start"] == block["char_end"] for block in placeholders)
    assert page["text"] == "Body before.\nTable 2: Missing\nBody after."


def test_every_block_slice_matches_page_text_and_bbox_is_valid() -> None:
    blocks = [
        {"type": "header", "bbox": [0.1, 0.02, 0.4, 0.04], "content": span("Header")},
        {"type": "text", "bbox": [0.1, 0.1, 0.9, 0.2], "content": span("First paragraph.")},
        {"type": "equation", "bbox": [0.1, 0.3, 0.4, 0.35], "content": ""},
        {"type": "text", "bbox": [0.1, 0.4, 0.9, 0.5], "content": span("Second paragraph.")},
        {"type": "footer", "bbox": [0.1, 0.97, 0.4, 0.98], "content": span("Footer")},
    ]

    pages, _ = adapt(blocks)
    page = pages[0]

    assert [block["block_no"] for block in page["blocks"]] == list(range(len(page["blocks"])))
    assert [block["reading_order"] for block in page["blocks"]] == [0, 1, 2, 3, 4]
    for block in page["blocks"]:
        assert page["text"][block["char_start"] : block["char_end"]] == block["text"]
        x0, y0, x1, y1 = block["bbox"]
        assert 0.0 <= x0 < x1 <= 1.0
        assert 0.0 <= y0 < y1 <= 1.0


def test_unknown_block_type_is_reported_and_mapped_to_body() -> None:
    blocks = [{"type": "mystery_block", "bbox": [0.1, 0.1, 0.5, 0.2], "content": span("Unknown text")}]

    pages, warnings = adapt(blocks)

    assert pages[0]["blocks"][0]["block_type"] == "body"
    assert warnings["unknown_block_type"] == 1


def test_title_normalisation_and_selection() -> None:
    assert (
        normalise_title("Human and Machine Learning in Non- Markovian Decision Making")
        == "Human and Machine Learning in Non-Markovian Decision Making"
    )
    assert (
        select_title(
            "Human and Machine Learning in Non- Markovian Decision Making",
            "",
            "pone.0123105 1..15",
            "P1_delayed_sparse_feedback",
        )
        == "Human and Machine Learning in Non-Markovian Decision Making"
    )
    assert (
        select_title(
            "The impact of driving:",
            "The impact of driving: A randomized, cross-over trial",
            "",
            "P4_podcast_driving_retention",
        )
        == "The impact of driving: A randomized, cross-over trial"
    )
    assert select_title("", "Running head: submit your paper", "A valid metadata title", "stem") == (
        "A valid metadata title"
    )
    assert select_title("", "", "pone.0088989 1..6", "file_name") == "file_name"
