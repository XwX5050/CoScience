"""PDFium probe tests: text/scan/blank separation, rotation and failures."""

from __future__ import annotations

import pathlib

import pytest

from app.parsing.pdf_probe import PROBE_VERSION, ProbeFailed, probe_pdf
from tests.fixtures_pdf import build_mixed_text_scan_blank_pdf, build_rotated_pdf


def test_probe_distinguishes_text_scan_blank_and_image_pages(tmp_path: pathlib.Path) -> None:
    pdf = build_mixed_text_scan_blank_pdf(tmp_path)

    pages = probe_pdf(pdf)

    assert [page.route_hint for page in pages] == ["text", "text", "scan", "blank"]
    assert pages[0].char_count >= 40
    assert pages[2].char_count == 0
    assert pages[2].max_image_area >= 0.5
    assert pages[2].image_count >= 1
    assert pages[3].max_image_area == 0.0
    assert all(page.width > 0 and page.height > 0 for page in pages)
    assert PROBE_VERSION == "probe-1"


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_probe_reports_non_zero_page_rotation(tmp_path: pathlib.Path, rotation: int) -> None:
    pdf = build_rotated_pdf(tmp_path, rotation)

    pages = probe_pdf(pdf)

    assert len(pages) == 1
    assert pages[0].rotation == rotation


def test_probe_failure_is_explicit(tmp_path: pathlib.Path) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"this is not a pdf")

    with pytest.raises(ProbeFailed):
        probe_pdf(broken)
