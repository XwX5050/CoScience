"""Geometry, character-line reconstruction and column layout for PDF parsing."""

from __future__ import annotations

import math
import re
import statistics
from pathlib import Path
from typing import Any

from .pdf_sources import _is_watermark


def _clamp(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        return 0.0
    return max(0.0, min(1.0, value))


def transform_bbox(bbox: tuple[float, float, float, float], page_w: float, page_h: float) -> list[float]:
    """Normalise a pdfplumber bbox into display space.

    Contract: pdfplumber reports ``(x0, top, x1, bottom)`` in points with the
    origin already at the **top-left** of the displayed page, and rotated pages
    have been baked into display orientation before parsing (see
    ``normalise_rotated_pdf``). Therefore no Y flip and no extra rotation maths
    are allowed here: doing either mirrors titles to the bottom of the page.
    """
    x0, y0, x1, y1 = bbox
    left, right = sorted((x0, x1))
    top, bottom = sorted((y0, y1))
    if page_w <= 0 or page_h <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        round(_clamp(left / page_w), 6),
        round(_clamp(top / page_h), 6),
        round(_clamp(right / page_w), 6),
        round(_clamp(bottom / page_h), 6),
    ]


def normalise_rotated_pdf(source: Path, destination: Path) -> dict[int, int]:
    """Bake /Rotate into page content so pdfplumber sees unrotated display space.

    pdfplumber 0.11 reports inconsistent coordinates for /Rotate pages (x can be
    negative or mirrored). pypdf's ``transfer_rotation_to_content`` rewrites the
    content stream and swaps the MediaBox, which we verified against pdfium
    rendering for 0/90/180 degrees.

    Returns the original rotations by page index (for audit only).
    """
    from pypdf import PdfWriter

    reader = _read_pdf_reader(source)
    rotations = {index: int(page.get("/Rotate", 0) or 0) % 360 for index, page in enumerate(reader.pages)}
    writer = PdfWriter(clone_from=str(source))
    for index, rotation in rotations.items():
        if rotation % 360 == 0:
            continue
        page = writer.pages[index]
        try:
            page.transfer_rotation_to_content()
        except Exception as exc:  # noqa: BLE001 - keep original page, record limitation
            raise ValueError(f"rotated page {index + 1} could not be normalised: {exc}") from exc
    with destination.open("wb") as handle:
        writer.write(handle)
    return rotations


def _read_pdf_reader(path: Path):
    from pypdf import PdfReader

    return PdfReader(str(path))


def _lines_from_chars(page: Any) -> list[dict[str, Any]]:
    """Rebuild logical text lines from character geometry.

    Needed when /Rotate was baked into the content: pdfplumber's line extractor
    then returns interleaved glyphs because the glyph baseline is rotated. We
    project each character onto its own baseline direction, cluster perpendicular
    coordinates into visual lines, and sort along the advance direction. This
    keeps readable text while bbox stays in display coordinates.
    """
    entries: list[dict[str, Any]] = []
    for char in page.chars:
        matrix = char.get("matrix") or (1, 0, 0, 1, 0, 0)
        a, b = float(matrix[0]), float(matrix[1])
        length = math.hypot(a, b) or 1.0
        dx, dy = a / length, -b / length  # display space (y grows downwards)
        x0, x1 = float(char["x0"]), float(char["x1"])
        top, bottom = float(char["top"]), float(char["bottom"])
        cx, cy = (x0 + x1) / 2, (top + bottom) / 2
        entries.append(
            {
                "text": char.get("text", ""),
                "x0": x0,
                "x1": x1,
                "top": top,
                "bottom": bottom,
                "size": float(char.get("size") or max(bottom - top, x1 - x0, 1.0)),
                "perp": -dy * cx + dx * cy,
                "advance": dx * cx + dy * cy,
            }
        )
    if not entries:
        return []
    tolerance = max(2.0, statistics.median(entry["size"] for entry in entries) * 0.6)
    entries.sort(key=lambda entry: entry["perp"])

    groups: list[list[dict[str, Any]]] = []
    for entry in entries:
        if not groups or abs(entry["perp"] - statistics.fmean(item["perp"] for item in groups[-1])) > tolerance:
            groups.append([entry])
        else:
            groups[-1].append(entry)

    lines: list[dict[str, Any]] = []
    for group in groups:
        group.sort(key=lambda entry: entry["advance"])
        text = "".join(entry["text"] for entry in group).strip()
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "x0": min(entry["x0"] for entry in group),
                "x1": max(entry["x1"] for entry in group),
                "top": min(entry["top"] for entry in group),
                "bottom": max(entry["bottom"] for entry in group),
                "size": statistics.median(entry["size"] for entry in group),
            }
        )
    return lines


def _detect_gutter(page: Any, page_w: float, page_h: float) -> float | None:
    """Detect a vertical column gutter from character geometry.

    Word counting fails for Chinese (few space-delimited words). Instead we
    group characters into horizontal bands and look for x positions that are
    uncovered in most bands while having characters on both sides in those same
    bands. This handles dense CJK text, single columns, spanning titles and
    narrow sidebars without fixed page fractions.
    """
    chars = [
        char
        for char in page.chars
        if 0.07 * page_h < float(char["top"]) < 0.93 * page_h and (char.get("text") or "").strip()
    ]
    if len(chars) < 20:
        return None
    bands: dict[int, list[dict[str, Any]]] = {}
    for char in chars:
        bands.setdefault(round(float(char["top"]) / 4.0), []).append(char)
    band_list = list(bands.values())
    if len(band_list) < 6:
        return None

    def band_state(band: list[dict[str, Any]], x: float) -> tuple[bool, bool, bool]:
        left = any(float(char["x1"]) <= x for char in band)
        right = any(float(char["x0"]) >= x for char in band)
        covered = any(float(char["x0"]) <= x <= float(char["x1"]) for char in band)
        return left, right, covered

    low, high = int(0.22 * page_w), int(0.78 * page_w)
    scores: dict[int, float] = {}
    for x in range(low, high, 2):
        both = 0
        open_bands = 0
        for band in band_list:
            left, right, covered = band_state(band, x)
            if left and right:
                both += 1
                if not covered:
                    open_bands += 1
        if both >= 6:
            scores[x] = open_bands / both

    best: tuple[int, int] | None = None
    start: int | None = None
    for x in range(low, high, 2):
        if scores.get(x, 0.0) >= 0.65:
            if start is None:
                start = x
        elif start is not None:
            if x - start >= 10 and (best is None or x - start > best[1] - best[0]):
                best = (start, x)
            start = None
    if start is not None and high - start >= 10 and (best is None or high - start > best[1] - best[0]):
        best = (start, high)
    if best is None:
        return None

    gutter_start, gutter_end = best
    left_count = sum(1 for char in chars if float(char["x1"]) <= gutter_start)
    right_count = sum(1 for char in chars if float(char["x0"]) >= gutter_end)
    if left_count < max(8, int(len(chars) * 0.1)) or right_count < max(8, int(len(chars) * 0.1)):
        return None
    return (gutter_start + gutter_end) / 2


def _line_from_chars(chars: list[dict[str, Any]], column: str) -> dict[str, Any]:
    ordered = sorted(chars, key=lambda char: float(char["x0"]))
    parts: list[str] = []
    previous: dict[str, Any] | None = None
    for char in ordered:
        piece = char.get("text", "")
        if previous is not None and piece and not piece.isspace() and not previous.get("text", "").endswith(" "):
            gap = float(char["x0"]) - float(previous["x1"])
            size = max(1.0, float(previous["bottom"]) - float(previous["top"]))
            cjk = bool(re.match(r"[\u4e00-\u9fff]", piece) or re.match(r"[\u4e00-\u9fff]", previous.get("text", "")))
            if gap > max(1.2, size * 0.18) and not cjk:
                parts.append(" ")
        parts.append(piece)
        previous = char
    text = "".join(parts).strip()
    return {
        "text": text,
        "x0": min(float(char["x0"]) for char in ordered),
        "x1": max(float(char["x1"]) for char in ordered),
        "top": min(float(char["top"]) for char in ordered),
        "bottom": max(float(char["bottom"]) for char in ordered),
        "column": column,
    }


def _layout_lines(page: Any, page_w: float, page_h: float) -> list[dict[str, Any]]:
    """Split merged visual lines into column-aware logical lines.

    pdfplumber merges left and right column text that shares a baseline. We split
    each raw line at the detected gutter unless characters truly cross it (e.g. a
    spanning title), then emit reading order as: spanning anchor, left column,
    right column for each horizontal band.
    """
    gutter = _detect_gutter(page, page_w, page_h)
    raw_lines = [line for line in page.extract_text_lines() if not _is_watermark(line.get("text", ""))]
    if not gutter:
        return [
            {
                "text": line["text"],
                "x0": line["x0"],
                "x1": line["x1"],
                "top": line["top"],
                "bottom": line["bottom"],
                "column": "single",
            }
            for line in raw_lines
            if line.get("text", "").strip()
        ]

    logical: list[dict[str, Any]] = []
    for line in raw_lines:
        text = (line.get("text") or "").strip()
        if not text:
            continue
        top, bottom = float(line["top"]), float(line["bottom"])
        # Running headers/footers never become evidence.
        if top < 0.055 * page_h and len(text) < 90:
            continue
        if bottom > 0.965 * page_h and (len(text) < 90 or text.strip().isdigit()):
            continue
        chars = line.get("chars") or []
        if not chars:
            logical.append({**line, "column": "span"})
            continue
        left = [char for char in chars if float(char["x1"]) <= gutter]
        right = [char for char in chars if float(char["x0"]) >= gutter]
        crossing = [char for char in chars if float(char["x0"]) < gutter - 2 and float(char["x1"]) > gutter + 2]
        if crossing:
            logical.append(_line_from_chars(chars, "span"))
            continue
        if left and right:
            left_edge = max(float(char["x1"]) for char in left)
            right_edge = min(float(char["x0"]) for char in right)
            if right_edge - left_edge < 4:
                logical.append(_line_from_chars(chars, "span"))
            else:
                logical.append(_line_from_chars(left, "left"))
                logical.append(_line_from_chars(right, "right"))
        elif left:
            logical.append(_line_from_chars(left, "left"))
        elif right:
            logical.append(_line_from_chars(right, "right"))
        else:
            logical.append(_line_from_chars(chars, "span"))

    ordered: list[dict[str, Any]] = []
    anchors = sorted([line for line in logical if line["column"] == "span"], key=lambda line: line["top"])
    boundaries = [-1.0] + [line["top"] for line in anchors] + [page_h + 1.0]
    anchor_by_top = {line["top"]: line for line in anchors}

    for index in range(len(boundaries) - 1):
        low, high = boundaries[index], boundaries[index + 1]
        if index == 0:
            low = -1.0
        region = [line for line in logical if line["column"] != "span" and low < line["top"] < high]
        for column in ("left", "right"):
            ordered.extend(sorted([line for line in region if line["column"] == column], key=lambda line: line["top"]))
        if index < len(anchors):
            ordered.append(anchor_by_top[boundaries[index + 1]])
    cleaned: list[dict[str, Any]] = []
    for line in ordered:
        text = line["text"].strip()
        if not text:
            continue
        compact = text.replace(" ", "")
        if line["top"] < 0.06 * page_h:
            continue
        if line["top"] > 0.93 * page_h and (
            len(text) < 60 or "PLOS" in compact or "doi.org" in text or text.isdigit()
        ):
            continue
        cleaned.append(line)
    return cleaned
