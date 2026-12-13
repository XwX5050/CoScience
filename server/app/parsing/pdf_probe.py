"""Per-page PDF probe using pypdfium2.

The probe reads only the original PDF text layer and page objects: no
pdfplumber, no ONNX/OCR/VLM model is loaded.  Its output feeds the pure router
in :mod:`app.parsing.pdf_router`; the adapter runs it exactly once per document.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2 as pdfium

PROBE_VERSION = "probe-1"


class ProbeFailed(RuntimeError):
    """PDFium could not provide reliable page metrics.

    Routing then degrades to whole-document ``basic + auto`` instead of
    guessing page types (design §5.1).
    """


@dataclass(frozen=True)
class PageProbe:
    """Page metrics measured without loading any model.

    ``text`` keeps the PDFium text layer for the G1 recall gate; it is never
    persisted and never leaves the parse worker.  ``char_boxes`` keeps the
    matching normalized character boxes (top-left origin) so fidelity can mask
    figure/formula regions without dropping whole lines.  Both default to
    empty so existing positional PageProbe construction stays compatible.
    """

    page_index: int
    width: float
    height: float
    rotation: int
    char_count: int
    max_image_area: float
    image_count: int
    text: str = field(default="", repr=False)
    char_boxes: tuple[tuple[float, float, float, float], ...] = field(default=(), repr=False)

    @property
    def route_hint(self) -> str:
        """Text/scan/blank/sparse hint derived from the design thresholds."""
        from .pdf_router import classify_probe

        return classify_probe(self).kind


def _page_char_boxes(textpage: pdfium.PdfTextPage, text: str, width: float, height: float) -> tuple[tuple[float, float, float, float], ...]:
    """Normalized top-left character boxes aligned with ``text`` characters.

    PDFium returns boxes in page points with a bottom-left origin; the adapter
    and reader use normalized top-left coordinates.  Any missing/invalid box
    makes the whole page geometry unreliable (callers report unverified rather
    than guessing which character belongs to a figure).
    """
    if not text or width <= 0 or height <= 0:
        return ()
    boxes: list[tuple[float, float, float, float]] = []
    try:
        for index in range(len(text)):
            left, bottom, right, top = (float(value) for value in textpage.get_charbox(index))
            values = (left, bottom, right, top)
            if not all(math.isfinite(value) for value in values):
                return ()
            boxes.append(
                (
                    max(0.0, min(1.0, left / width)),
                    max(0.0, min(1.0, 1.0 - top / height)),
                    max(0.0, min(1.0, right / width)),
                    max(0.0, min(1.0, 1.0 - bottom / height)),
                )
            )
    except Exception:  # noqa: BLE001 - a single broken char box invalidates geometry
        return ()
    return tuple(boxes)


def _probe_page(page: pdfium.PdfPage, page_index: int) -> PageProbe:
    width, height = (float(value) for value in page.get_size())
    rotation = int(page.get_rotation()) % 360
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range()
        char_boxes = _page_char_boxes(textpage, text, width, height)
    finally:
        close = getattr(textpage, "close", None)
        if callable(close):
            close()
    alnum = sum(1 for char in text if char.isalnum())

    page_area = width * height
    max_image_area = 0.0
    image_count = 0
    for page_object in page.get_objects():
        if page_object.type != pdfium.raw.FPDF_PAGEOBJ_IMAGE:
            continue
        image_count += 1
        left, bottom, right, top = (float(value) for value in page_object.get_bounds())
        area = abs(right - left) * abs(top - bottom)
        if page_area > 0:
            max_image_area = max(max_image_area, area / page_area)
    if not math.isfinite(max_image_area):
        max_image_area = 0.0
    return PageProbe(
        page_index=page_index,
        width=width,
        height=height,
        rotation=rotation,
        char_count=alnum,
        max_image_area=max(0.0, min(1.0, max_image_area)),
        image_count=image_count,
        text=text,
        char_boxes=char_boxes,
    )


def probe_pdf(path: str | Path) -> list[PageProbe]:
    """Return one probe per physical page of the original PDF.

    Raises :class:`ProbeFailed` when PDFium cannot open the document or a page
    object raises; callers must not guess page classes in that case.
    """
    try:
        document = pdfium.PdfDocument(str(path))
    except Exception as exc:  # noqa: BLE001 - PDFium raises several native errors
        raise ProbeFailed(str(exc)) from exc
    try:
        return [_probe_page(document[index], index) for index in range(len(document))]
    except Exception as exc:  # noqa: BLE001 - one broken page fails the probe
        raise ProbeFailed(str(exc)) from exc
    finally:
        close = getattr(document, "close", None)
        if callable(close):
            close()
