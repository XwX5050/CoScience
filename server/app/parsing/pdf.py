"""MinerU PDF parsing entry point producing Page -> Block -> Evidence data.

Coordinates are stored in "display space normalized" form: rotation is applied
first, then coordinates are divided by the displayed page width/height with the
origin at the top-left. PDF-native points never reach the frontend.

The legacy pdfplumber implementation remains available for golden comparisons.
Geometry/layout/metadata/source classification live in ``pdf_geometry``,
``pdf_layout``, ``pdf_metadata`` and ``pdf_sources``; this module keeps the
historical public import surface.
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pdf_geometry import (
    _clamp,
    _detect_gutter,
    _layout_lines,
    _line_from_chars,
    _lines_from_chars,
    _read_pdf_reader,
    normalise_rotated_pdf,
    transform_bbox,
)
from .pdf_layout import (
    EXCLUDED_SECTIONS,
    SECTION_PATTERNS,
    _chunk_paragraph,
    _detect_section,
    _group_column_lines,
    _group_lines,
    _looks_like_heading,
    _merge_lines,
)
from .pdf_metadata import (
    AFFILIATION_MARKERS,
    PLACEHOLDER_TITLES,
    TITLE_SKIP,
    _clean_authors,
    _extract_doi,
    _extract_layout_metadata,
    _looks_like_authors,
    normalize_quote,
    quote_hash,
)
from .pdf_sources import (
    CAPTION_LABEL,
    EXCLUDED_TEXT_PREFIXES,
    FIGURE_LABEL,
    TABLE_AREA_MARGIN,
    TABLE_ZONE_TEXT_OVERLAP,
    WATERMARK_PATTERN,
    _caption_kind_for,
    _grouping_table_zones,
    _inside_zone,
    _is_watermark,
    _ruled_table_zones,
    _zone_overlap_fraction,
)

PARSER_NAME = "mineru"
PARSER_MAJOR = 2
PARSER_VERSION = "4.2.3-adapter-3"
LEGACY_PARSER_NAME = "pdfplumber"
LEGACY_PARSER_VERSION = "1.2"

__all__ = [
    "AFFILIATION_MARKERS",
    "CAPTION_LABEL",
    "EXCLUDED_SECTIONS",
    "EXCLUDED_TEXT_PREFIXES",
    "FIGURE_LABEL",
    "PARSER_MAJOR",
    "PARSER_NAME",
    "PARSER_VERSION",
    "PLACEHOLDER_TITLES",
    "ParsedBlock",
    "ParsedDocument",
    "ParsedPage",
    "SECTION_PATTERNS",
    "TABLE_AREA_MARGIN",
    "TITLE_SKIP",
    "WATERMARK_PATTERN",
    "_caption_kind_for",
    "_chunk_paragraph",
    "_clamp",
    "_clean_authors",
    "_detect_gutter",
    "_detect_section",
    "_extract_doi",
    "_extract_layout_metadata",
    "_group_column_lines",
    "_group_lines",
    "_grouping_table_zones",
    "_inside_zone",
    "_is_watermark",
    "_layout_lines",
    "_line_from_chars",
    "_lines_from_chars",
    "_looks_like_authors",
    "_looks_like_heading",
    "_merge_lines",
    "_read_pdf_reader",
    "_ruled_table_zones",
    "normalise_rotated_pdf",
    "normalize_quote",
    "parse_pdf_file",
    "quote_hash",
    "transform_bbox",
]


@dataclass
class ParsedBlock:
    page_index: int
    block_no: int
    reading_order: int
    kind: str
    bbox: list[float]
    text: str
    section: str | None = None
    indexed: bool = True


@dataclass
class ParsedPage:
    page_index: int
    width: float
    height: float
    rotation: int
    text: str
    blocks: list[ParsedBlock] = field(default_factory=list)
    text_source: str = "text_layer"


@dataclass
class ParsedDocument:
    title: str
    authors: list[str]
    year: int | None
    doi: str | None
    page_count: int
    pages: list[ParsedPage]
    quality: str
    text_layer_ratio: float
    parser_name: str = PARSER_NAME
    parser_version: str = PARSER_VERSION


def _parse_pdf_file_legacy(path: str) -> dict[str, Any]:
    """Parse a PDF into JSON-serialisable page/block data (process-pool safe)."""
    import pdfplumber
    from pypdf import PdfReader

    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(path)

    try:
        reader = PdfReader(str(file_path))
        if reader.is_encrypted:
            raise PermissionError("encrypted")
        metadata = reader.metadata or {}
        pdf_page_count = len(reader.pages)
        source_rotations = {index: int(page.get("/Rotate", 0) or 0) % 360 for index, page in enumerate(reader.pages)}
    except PermissionError:
        raise
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many types
        raise ValueError(f"corrupted: {exc}") from exc

    parse_path = file_path
    temp_path: Path | None = None
    if any(rotation % 360 for rotation in source_rotations.values()):
        handle = tempfile.NamedTemporaryFile(prefix="coscience-rot-", suffix=".pdf", delete=False)
        handle.close()
        temp_path = Path(handle.name)
        try:
            normalise_rotated_pdf(file_path, temp_path)
            parse_path = temp_path
        except Exception as exc:  # noqa: BLE001
            temp_path.unlink(missing_ok=True)
            raise ValueError(f"rotated pages could not be normalised: {exc}") from exc

    title = str(metadata.get("/Title") or "").strip()
    author_field = str(metadata.get("/Author") or "").strip()
    authors = [a.strip() for a in re.split(r"[;,]", author_field) if a.strip()] if author_field else []
    year = None
    for key in ("/CreationDate", "/ModDate"):
        raw = str(metadata.get(key) or "")
        match = re.search(r"(19|20)\d{2}", raw)
        if match:
            year = int(match.group(0))
            break

    pages: list[ParsedPage] = []
    text_pages = 0
    current_section: str | None = None
    first_page_text = ""
    layout_title = ""
    layout_authors: list[str] = []
    metadata_lines: list[str] = []

    try:
        with pdfplumber.open(str(parse_path)) as pdf:
            for index, page in enumerate(pdf.pages):
                rotation = 0 if temp_path is not None else int(getattr(page, "rotation", 0) or 0)
                width = float(page.width or 0)
                height = float(page.height or 0)
                text = page.extract_text() or ""
                try:
                    raw_lines = page.extract_text_lines()
                except Exception:  # noqa: BLE001 - older pdfplumber fallback
                    raw_lines = []
                if not raw_lines and text:
                    raw_lines = [
                        {"text": line, "x0": 0.0, "x1": width, "top": 0.0, "bottom": height}
                        for line in text.splitlines()
                        if line.strip()
                    ]

                source_rotation = source_rotations.get(index, 0) % 360
                if source_rotation:
                    # Character-geometry reconstruction keeps text readable and
                    # bbox in display coordinates after /Rotate was baked in.
                    # page.text, metadata and blocks all consume this same line
                    # data; pdfplumber's own line extractor returns interleaved
                    # glyphs on baked-rotation pages.
                    raw_lines = _lines_from_chars(page)
                    if raw_lines:
                        text = "\n".join(line["text"] for line in raw_lines)
                if index < 3:
                    metadata_lines.extend(line.get("text", "") for line in raw_lines if line.get("text"))
                if index == 0:
                    first_page_text = text
                    layout_title, layout_authors = _extract_layout_metadata(
                        page,
                        height,
                        lines=raw_lines if source_rotation else None,
                    )
                if len(text.strip()) >= 50:
                    text_pages += 1

                lines = [line for line in raw_lines if not _is_watermark(line.get("text", ""))]
                if source_rotation:
                    paragraphs = lines
                    text_source_note = "text_layer_rotation_normalized"
                else:
                    layout = _layout_lines(page, width, height)
                    table_zones_page = _grouping_table_zones(page)
                    paragraphs = []
                    run: list[dict[str, Any]] = []
                    run_column: str | None = None
                    for line in layout:
                        if run_column is None or line["column"] == run_column:
                            run.append(line)
                            run_column = line["column"]
                        else:
                            paragraphs.extend(_group_column_lines(run, table_zones=table_zones_page))
                            run = [line]
                            run_column = line["column"]
                    if run:
                        paragraphs.extend(_group_column_lines(run, table_zones=table_zones_page))
                    if layout and any(line.get("column") != "single" for line in layout):
                        text_source_note = "text_layer_column_aware"
                    else:
                        text_source_note = "text_layer" if text.strip() else "none"

                blocks: list[ParsedBlock] = []
                block_no = 0
                reading_order = 0
                table_zones = _ruled_table_zones(page) if source_rotation == 0 else []
                for paragraph in paragraphs:
                    heading_section = _detect_section(paragraph["text"])
                    if heading_section and len(paragraph["text"].strip()) < 60:
                        current_section = heading_section
                    paragraph_kind_override = _caption_kind_for(paragraph["text"], prev_was_figure=False)
                    for chunk in _chunk_paragraph(paragraph):
                        bbox = transform_bbox(
                            (chunk["x0"], chunk["top"], chunk["x1"], chunk["bottom"]),
                            width,
                            height,
                        )
                        section = current_section
                        indexed = section not in EXCLUDED_SECTIONS
                        # source classification: explicit caption labels win,
                        # otherwise ruled-table zones mark table text; the rest
                        # stays ordinary body text.
                        kind = "text"
                        if paragraph_kind_override:
                            kind = paragraph_kind_override
                        elif table_zones:
                            centre_in_zone = any(
                                _inside_zone(
                                    zone,
                                    float(chunk["top"]),
                                    float(chunk["bottom"]),
                                    float(chunk["x0"]),
                                    float(chunk["x1"]),
                                )
                                for zone in table_zones
                            )
                            # A merged block can span several split zones with
                            # prose in between; the shares are disjoint, so
                            # summing keeps that block as table evidence.
                            zone_overlap = sum(
                                _zone_overlap_fraction(
                                    zone,
                                    float(chunk["top"]),
                                    float(chunk["bottom"]),
                                    float(chunk["x0"]),
                                    float(chunk["x1"]),
                                )
                                for zone in table_zones
                            )
                            if centre_in_zone or zone_overlap >= TABLE_ZONE_TEXT_OVERLAP:
                                kind = "table"
                        blocks.append(
                            ParsedBlock(
                                page_index=index,
                                block_no=block_no,
                                reading_order=reading_order,
                                kind=kind,
                                bbox=bbox,
                                text=chunk["text"],
                                section=section,
                                indexed=indexed,
                            )
                        )
                        block_no += 1
                        reading_order += 1

                pages.append(
                    ParsedPage(
                        page_index=index,
                        width=width,
                        height=height,
                        rotation=rotation,
                        text=text,
                        blocks=blocks,
                        text_source=text_source_note,
                    )
                )

    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)

    ratio = (text_pages / pdf_page_count) if pdf_page_count else 0.0
    if ratio >= 0.9:
        quality = "good"
    elif ratio >= 0.5:
        quality = "partial"
    elif ratio > 0:
        quality = "low"
    else:
        quality = "no_text_layer"

    raw_metadata = {
        "title": title,
        "authors": list(authors),
        "doi": None,
    }
    doi = _extract_doi(metadata_lines)
    raw_metadata["doi"] = doi
    placeholder = (
        title.strip().lower() in PLACEHOLDER_TITLES
        or bool(re.search(r"pone\.\d+|\b1\.\.6\b|^10\.\d{4,9}/", title.strip(), re.I))
        or title.strip() == file_path.stem
    )
    if layout_title and (placeholder or len(layout_title) > len(title) + 8):
        title = layout_title
    elif not title.strip():
        first_line = next((line.strip() for line in first_page_text.splitlines() if line.strip()), "")
        title = first_line[:200] or file_path.stem
    if layout_authors and (not authors or len(layout_authors) > len(authors)):
        authors = layout_authors

    return {
        "title": title,
        "authors": authors,
        "year": year,
        "doi": doi,
        "page_count": pdf_page_count,
        "quality": quality,
        "text_layer_ratio": round(ratio, 4),
        "parser_name": LEGACY_PARSER_NAME,
        "parser_version": LEGACY_PARSER_VERSION,
        "raw_metadata": raw_metadata,
        "source_rotations": {str(index): rotation for index, rotation in source_rotations.items() if rotation},
        "pages": [
            {
                "page_index": page.page_index,
                "width": page.width,
                "height": page.height,
                "rotation": page.rotation,
                "text": page.text,
                "text_source": page.text_source,
                "blocks": [
                    {
                        "block_no": b.block_no,
                        "reading_order": b.reading_order,
                        "kind": b.kind,
                        "bbox": b.bbox,
                        "text": b.text,
                        "section": b.section,
                        "indexed": b.indexed,
                    }
                    for b in page.blocks
                ],
            }
            for page in pages
        ],
    }


def parse_pdf_file(path: str) -> dict[str, Any]:
    from .mineru_adapter import parse_pdf_file as parse_with_mineru

    return parse_with_mineru(path)
