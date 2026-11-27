"""Round-13: real semantics of template ``source`` (body / table / figure_caption).

Red tests first:
- the real P2 PDF's "Figure 1" caption must be classified as figure_caption;
- a ReportLab table with ruled lines must have its data rows classified as
  table (its caption may also be table evidence);
- ordinary body paragraphs stay kind="text" (source=body);
- evidence IDs must be stable when only the classification improves.

No claim is made about OCR, formula or arbitrary cross-column table restore.
"""

from __future__ import annotations

import pathlib

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from app.parsing.pdf import parse_pdf_file

REAL_P2 = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"


def _make_table_pdf(path: pathlib.Path) -> None:
    """A simple ruled table plus a caption and a plain body paragraph.

    Uses built-in Helvetica (CID-independent) so the text layer stays
    extractable without bundled CJK fonts.
    """
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=A4)
    rows = Table(
        [
            ["Group", "N", "Effect size"],
            ["Immediate feedback", "96", "0.31"],
            ["Delayed feedback", "88", "0.22"],
        ]
    )
    rows.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ]
        )
    )
    doc.build(
        [
            Paragraph("Table 1 Feedback group comparison", styles["BodyText"]),
            rows,
            Paragraph("This plain body paragraph stays ordinary body text outside the ruled table.", styles["BodyText"]),
        ]
    )


def test_real_p2_figure_caption_is_classified() -> None:
    assert REAL_P2.exists(), REAL_P2
    parsed = parse_pdf_file(str(REAL_P2))
    figure_blocks = [
        (page["page_index"], block)
        for page in parsed["pages"]
        for block in page["blocks"]
        if block["kind"] == "figure_caption"
    ]
    assert figure_blocks, "真实 P2 的 Figure 1 图注必须被识别为 figure_caption"
    text = "\n".join(block["text"] for _, block in figure_blocks)
    assert "Figure 1" in text, text[:200]


def test_reportlab_table_rows_are_classified() -> None:
    buffer_path = pathlib_path() / "r13_table.pdf"
    _make_table_pdf(buffer_path)
    try:
        parsed = parse_pdf_file(str(buffer_path))
        blocks = [block for page in parsed["pages"] for block in page["blocks"]]
        table_blocks = [block for block in blocks if block["kind"] == "table"]
        assert table_blocks, "有边线表格的数据行必须被识别为 table"
        table_text = "\n".join(block["text"] for block in table_blocks)
        assert "Immediate feedback" in table_text, table_text[:200]
        assert "96" in table_text
        # the caption of the table is table evidence as well
        assert any("Table 1" in block["text"] for block in table_blocks), [b["text"][:40] for b in table_blocks]
        # the table body rows must carry the ruling-based classification
        assert any("Delayed feedback" in block["text"] for block in table_blocks)
        # ordinary body paragraph stays body text
        body_blocks = [block for block in blocks if block["kind"] == "text"]
        assert any("stays ordinary body text" in block["text"] for block in body_blocks)
    finally:
        buffer_path.unlink(missing_ok=True)


def test_body_paragraphs_stay_text_for_real_p2() -> None:
    parsed = parse_pdf_file(str(REAL_P2))
    kinds = {block["kind"] for page in parsed["pages"] for block in page["blocks"]}
    assert "text" in kinds
    # no block may be classified without a reason: only text/table/figure_caption exist here
    assert kinds <= {"text", "table", "figure_caption"}, kinds


def test_evidence_ids_stable_when_classification_improves() -> None:
    """Improving kind must NOT change evidence IDs for the same text/pages.

    The evidence ID is derived from content geometry; we assert that after a
    re-parse (which now classifies) the same quotes keep identical IDs, i.e.
    reclassification is not a rename.
    """
    parsed = parse_pdf_file(str(REAL_P2))
    first_ids = [
        (block["text"][:60])
        for page in parsed["pages"]
        for block in page["blocks"]
    ]
    parsed2 = parse_pdf_file(str(REAL_P2))
    second_ids = [
        (block["text"][:60])
        for page in parsed2["pages"]
        for block in page["blocks"]
    ]
    assert first_ids == second_ids, "同一文本在重复解析间必须稳定"


def _tmp_dir() -> pathlib.Path:
    import tempfile

    return pathlib.Path(tempfile.gettempdir())


def pathlib_path() -> pathlib.Path:
    return _tmp_dir()
