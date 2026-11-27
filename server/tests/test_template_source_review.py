"""Independent acceptance for the parser's real source classifications."""

from __future__ import annotations

from pathlib import Path

from app.llm.mock_responses import matrix as mock_matrix
from app.parsing.pdf import parse_pdf_file


def test_real_figure_caption_is_not_an_ordinary_body_block() -> None:
    fixture = Path(__file__).resolve().parents[2] / "fixtures/open-papers/P2_generic_feedback_children.pdf"
    parsed = parse_pdf_file(str(fixture))
    caption = next(
        block
        for page in parsed["pages"]
        for block in page["blocks"]
        if block["text"].startswith("Figure 1. Schematic")
    )
    assert caption["kind"] == "figure_caption"


def test_simple_bordered_table_is_distinct_from_body(tmp_path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Table, TableStyle

    pdf_path = tmp_path / "simple-table.pdf"
    document = canvas.Canvas(str(pdf_path), pagesize=letter)
    document.drawString(60, 735, "A small methods table")
    document.drawString(60, 700, "Table 1. Accuracy by feedback condition")
    table = Table(
        [["Condition", "N", "Accuracy"], ["Immediate", "48", "0.82"], ["Delayed", "48", "0.65"]],
        colWidths=[130, 60, 80],
    )
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black), ("FONTSIZE", (0, 0), (-1, -1), 10)]))
    table.wrapOn(document, 400, 300)
    table.drawOn(document, 60, 580)
    document.drawString(60, 510, "This ordinary paragraph explains the experiment without being a table.")
    document.save()

    parsed = parse_pdf_file(str(pdf_path))
    blocks = [block for page in parsed["pages"] for block in page["blocks"]]
    assert any("Immediate" in block["text"] and block["kind"] == "table" for block in blocks)
    body = next(block for block in blocks if "This ordinary paragraph" in block["text"])
    assert body["kind"] == "text"


def test_mock_matrix_uses_structured_field_evidence_not_the_first_generic_alias() -> None:
    result = mock_matrix(
        {
            "documents": [
                {
                    "document_id": "doc_1",
                    "paper_no": "P1",
                    "template_fields": {
                        "figure_takeaway": [
                            {"text": "图注提取要点", "evidence_ids": ["E_FIG"], "statement_type": "direct"}
                        ]
                    },
                    "evidence": [
                        {"alias": "E_BODY", "text": "普通正文", "page_index": 0},
                        {"alias": "E_FIG", "text": "Figure 1. Experiment", "page_index": 1},
                    ],
                }
            ],
            "dimensions": [{"key": "figure_takeaway", "label": "图注要点", "source": "figure_caption"}],
        }
    )
    assert result["cells"][0]["evidence_ids"] == ["E_FIG"]
    assert "图注提取要点" in result["cells"][0]["text"]
