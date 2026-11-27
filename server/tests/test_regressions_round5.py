"""Round-5 regressions: desktop PDF credentials, unparsed pages, CJK columns, numeric metadata."""

from __future__ import annotations

import pathlib

from app.parsing.pdf import parse_pdf_file
from tests.conftest import wait_task


def _chinese_two_column_pdf(tmp_path: pathlib.Path) -> pathlib.Path:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    target = tmp_path / "chinese_columns.pdf"
    c = canvas.Canvas(str(target), pagesize=A4, invariant=1)
    width, height = A4
    c.setFont("STSong-Light", 10)
    left_lines = [f"左栏第{i+1}行：本研究考察反馈对学习效果的影响。" for i in range(16)]
    right_lines = [f"右栏第{i+1}行：参与者为九十六名儿童并完成延迟测验。" for i in range(16)]
    for index, line in enumerate(left_lines):
        c.drawString(50, height - 80 - index * 14, line)
    for index, line in enumerate(right_lines):
        c.drawString(320, height - 80 - index * 14, line)
    c.showPage()
    c.save()
    return target


def test_chinese_two_column_reading_order_and_bbox(tmp_path: pathlib.Path) -> None:
    parsed = parse_pdf_file(str(_chinese_two_column_pdf(tmp_path)))
    blocks = parsed["pages"][0]["blocks"]
    left = [block for block in blocks if "左栏" in block["text"]]
    right = [block for block in blocks if "右栏" in block["text"]]
    assert left and right, [block["text"][:20] for block in blocks]
    # No block may concatenate a left line with a right line.
    for block in blocks:
        assert not ("左栏" in block["text"] and "右栏" in block["text"]), block["text"][:120]
    assert all(block["bbox"][2] < 0.55 for block in left), [block["bbox"] for block in left]
    assert all(block["bbox"][0] > 0.45 for block in right), [block["bbox"] for block in right]
    # Reading order: left column before right column, lines in order.
    assert blocks.index(left[0]) < blocks.index(right[0])
    left_numbers = [int(block["text"].split("行")[0].split("第")[-1]) for block in left if "第" in block["text"]]
    assert left_numbers == sorted(left_numbers)


def test_imported_but_unparsed_page_is_not_404(client, corpus) -> None:
    project = client.post("/api/v1/projects", json={"name": "未解析页面"}).json()
    imported = client.post(
        f"/api/v1/projects/{project['id']}/imports",
        files=[("files", (corpus[0].name, corpus[0].read_bytes(), "application/pdf"))],
    ).json()
    document_id = imported["files"][0]["document_id"]
    page = client.get(f"/api/v1/documents/{document_id}/pages/0")
    assert page.status_code == 409, page.text
    assert page.json()["code"] == "NOT_PARSED"
    assert "尚未解析" in page.json()["message"]
    # The PDF itself is still readable.
    assert client.get(f"/api/v1/documents/{document_id}/file").status_code == 200

    analyze = client.post(f"/api/v1/projects/{project['id']}/analyze", json={"document_ids": [document_id]})
    assert wait_task(client, analyze.json()["task_id"])["state"] == "complete"
    assert client.get(f"/api/v1/documents/{document_id}/pages/0").status_code == 200


def test_numeric_metadata_and_measurements() -> None:
    from app.services.numeric import verify_numbers

    # Publishing metadata must not be treated as factual measurements.
    for text in (
        "PLoS ONE 9(2): e88989. doi:10.1371/journal.pone.0088989",
        "pone.0088989 1..6",
        "Published 2014, pages 1-6, version 6.0",
        "Figure 1. Schematic overview",
        "第 2 页 2019 年",
    ):
        assert verify_numbers(text, []).ok, text

    # Real measurements still require evidence support.
    assert verify_numbers("样本为96名儿童", ["Participants were 96 children"]).ok
    assert verify_numbers("比例为42%", ["the proportion was 0.42"]).ok
    assert verify_numbers("效应量为0.42", ["effect size d = 0.42"]).ok
    assert not verify_numbers("样本为999名儿童", ["Participants were 96 children"]).ok
    assert not verify_numbers("效应量为0.99", ["effect size d = 0.42"]).ok
    report = verify_numbers("样本为999名儿童", ["Participants were 96 children"])
    assert report.issues and "999" in report.issues[0].token
