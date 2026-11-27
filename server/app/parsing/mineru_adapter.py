"""MinerU adapter producing the canonical Page -> Block -> Evidence shape."""

from __future__ import annotations

import os
import pathlib
import re
import sys
import tempfile
from typing import Any

from mineru.parser.mineru_parser import MinerUParser
from pypdf import PdfReader

from .pdf_geometry import _lines_from_chars, normalise_rotated_pdf, transform_bbox
from .pdf_layout import EXCLUDED_SECTIONS, _chunk_paragraph, _detect_section
from .pdf_metadata import _clean_authors, _extract_doi, _extract_layout_metadata, _looks_like_authors
from .pdf_sources import _caption_kind_for, _is_watermark

PARSER_NAME = "mineru"
PARSER_MAJOR = 2
PARSER_VERSION = "4.2.3-adapter-3"


def _configure_mineru_home() -> None:
    if "MINERU_HOME" not in os.environ:
        if getattr(sys, "frozen", False):
            root = pathlib.Path(getattr(sys, "_MEIPASS", pathlib.Path(__file__).resolve().parents[2]))
        else:
            root = pathlib.Path(__file__).resolve().parents[2]
        os.environ["MINERU_HOME"] = str(root / "runtime" / "models" / "mineru")
    os.environ.setdefault("MINERU_MODEL_SOURCE", "local")
    os.environ.setdefault("MINERU_TELEMETRY_DISABLED", "1")


def _html_text(value: str) -> str:
    from bs4 import BeautifulSoup

    return BeautifulSoup(value, "html.parser").get_text(" ", strip=True)


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(part for part in (_content_text(item) for item in value) if part)
    if isinstance(value, dict):
        content = value.get("content")
        if value.get("type") == "table_body" and isinstance(content, str):
            return _html_text(content)
        if value.get("type") == "text" and isinstance(content, str):
            return content.strip()
        return _content_text(content)
    return ""


def _kind_for(block_type: str, text: str) -> str:
    if block_type in {"image_caption", "image_footnote", "chart_caption", "chart_footnote"}:
        return "figure_caption"
    if block_type in {"table", "table_body", "table_caption", "table_footnote"}:
        return "table"
    return _caption_kind_for(text, prev_was_figure=False) or "text"


def _block_records(block: dict[str, Any]) -> list[dict[str, Any]]:
    block_type = str(block.get("type") or "text")
    content = block.get("content")
    if block_type in {"image", "table", "chart"} and isinstance(content, list):
        children = content
    else:
        children = [block]
    records = []
    for child in children:
        child_type = str(child.get("type") or block_type)
        raw_content = child.get("content") if child is not block else content
        if child.get("type") == "table_body" and isinstance(raw_content, str):
            text = _html_text(raw_content)
        else:
            text = _content_text(raw_content)
        if not text:
            continue
        records.append(
            {
                "type": child_type,
                "text": text,
                "bbox": child.get("bbox") or block.get("bbox") or [0.0, 0.0, 1.0, 1.0],
            }
        )
    return records


def _reading_order(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    column_run: list[dict[str, Any]] = []

    def flush_columns() -> None:
        left_indexes = [index for index, record in enumerate(column_run) if record["bbox"][2] < 0.55]
        right_indexes = [index for index, record in enumerate(column_run) if record["bbox"][0] > 0.45]
        if left_indexes and right_indexes and right_indexes[0] < left_indexes[0]:
            column_run.sort(key=lambda record: (0 if record["bbox"][2] < 0.55 else 1, record["bbox"][1], record["bbox"][0]))
        result.extend(column_run)
        column_run.clear()

    for record in records:
        if record["bbox"][2] < 0.55 or record["bbox"][0] > 0.45:
            column_run.append(record)
        else:
            flush_columns()
            result.append(record)
    flush_columns()
    return result


def _chunk_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    bbox = record["bbox"]
    paragraph = {"text": record["text"], "x0": bbox[0], "top": bbox[1], "x1": bbox[2], "bottom": bbox[3]}
    chunks = _chunk_paragraph(paragraph)
    if len(chunks) <= 1:
        return [record]
    total = sum(len(chunk["text"]) for chunk in chunks) or 1
    result = []
    offset = 0
    for chunk in chunks:
        length = len(chunk["text"])
        start = bbox[1] + (bbox[3] - bbox[1]) * offset / total
        offset += length
        end = bbox[1] + (bbox[3] - bbox[1]) * offset / total
        result.append({**record, **chunk, "bbox": [bbox[0], start, bbox[2], end]})
    return result


def _rotation_records(path: pathlib.Path, page_index: int) -> list[dict[str, Any]]:
    import pdfplumber

    with pdfplumber.open(str(path)) as pdf:
        page = pdf.pages[page_index]
        width = float(page.width)
        height = float(page.height)
        paragraphs = _lines_from_chars(page)
        return [
            {
                "type": "text",
                "text": paragraph["text"],
                "bbox": transform_bbox((paragraph["x0"], paragraph["top"], paragraph["x1"], paragraph["bottom"]), width, height),
                "section": None,
            }
            for paragraph in paragraphs
        ]


def _page_rotation(page: Any) -> int:
    return int(page.get("/Rotate", 0) or 0) % 360


def _document_year(document: dict[str, Any], metadata: dict[str, Any]) -> int | None:
    for value in (document.get("created_at"), document.get("modified_at"), metadata.get("/CreationDate"), metadata.get("/ModDate")):
        match = re.search(r"(19|20)\d{2}", str(value or ""))
        if match:
            return int(match.group(0))
    return None


def _sanitize_authors(values: list[str]) -> list[str]:
    authors = []
    office_accounts = {"administrator", "admin", "user", "owner", "microsoft xymen", "microsoft office", "microsoft word"}
    for value in values:
        value = re.sub(r"\^.*$", "", value).strip(" {},;")
        if not value or len(value) > 120 or "。" in value or ":" in value or len(value.split()) > 8:
            continue
        if value.lower() in office_accounts:
            continue
        if re.search(r"\b(?:estimation|progress|study|research|method|analysis|model|surface|temperature|remote sensing|feedback)\b", value, re.I):
            continue
        authors.append(value)
    return authors


def _cjk_author_line(text: str) -> list[str]:
    authors = []
    for value in re.split(r"[,，、;；]\s*(?=[\u4e00-\u9fff])", text):
        name = re.sub(r"[0-9０-９\s*†‡^_{}\[\]（）()]+", "", value).strip(" ,，、;；:：.．")
        if not re.fullmatch(r"[\u4e00-\u9fff]{2,4}(?:[·•][\u4e00-\u9fff]{1,4})?", name):
            return []
        authors.append(name)
    return authors


def _cjk_layout_authors(lines: list[dict[str, Any]], title: str) -> list[str]:
    title_key = re.sub(r"\s+", "", title)
    title_prefix = title_key[:12]
    if not title_prefix:
        return []
    for index, line in enumerate(lines):
        if title_prefix not in re.sub(r"\s+", "", line["text"]):
            continue
        for candidate in lines[index + 1 : index + 4]:
            authors = _cjk_author_line(candidate["text"])
            if authors:
                return authors
    return []


def parse_pdf_file(path: str) -> dict[str, Any]:
    _configure_mineru_home()
    from mineru.errors import InvalidRequestError

    file_path = pathlib.Path(path)
    try:
        reader = PdfReader(str(file_path))
    except Exception as exc:
        raise ValueError(f"corrupted: {exc}") from exc
    if reader.is_encrypted:
        raise PermissionError("encrypted")
    metadata = reader.metadata or {}
    source_rotations = {index: _page_rotation(page) for index, page in enumerate(reader.pages)}

    parse_path = file_path
    temp_path: pathlib.Path | None = None
    if any(source_rotations.values()):
        handle = tempfile.NamedTemporaryFile(prefix="coscience-mineru-rot-", suffix=".pdf", delete=False)
        handle.close()
        temp_path = pathlib.Path(handle.name)
        try:
            normalise_rotated_pdf(file_path, temp_path)
            parse_path = temp_path
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            raise ValueError(f"rotated pages could not be normalised: {exc}") from exc

    parser = MinerUParser(tier="standard", parse_mode="ocr" if any(source_rotations.values()) else "auto", image_analysis=True)
    try:
        try:
            result = parser.parse(parse_path, page_range="all")
        except InvalidRequestError as exc:
            if getattr(exc, "code", "") == "file_encrypted":
                raise PermissionError("encrypted") from exc
            if getattr(exc, "code", "") in {"file_corrupted", "file_type_unsupported", "page_range_invalid"}:
                raise ValueError(f"corrupted: {exc}") from exc
            raise
    finally:
        close = getattr(parser, "close", None)
        if callable(close):
            close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    middle = result.to_dict()
    document = middle["metadata"].get("document") or {}
    import pdfplumber

    source_lines: list[dict[str, Any]] = []
    try:
        with pdfplumber.open(str(file_path)) as source_pdf:
            first_source_page = source_pdf.pages[0]
            rotation = source_rotations.get(0, 0)
            source_lines = _lines_from_chars(first_source_page)
            layout_title, layout_authors = _extract_layout_metadata(
                first_source_page,
                float(first_source_page.height),
                lines=source_lines if rotation else None,
            )
            cjk_layout_authors = _cjk_layout_authors(source_lines, layout_title)
    except Exception:
        layout_title, layout_authors, cjk_layout_authors = "", [], []
        source_lines = []
    pages: list[dict[str, Any]] = []
    first_page_lines: list[dict[str, Any]] = []
    document_title = ""
    block_authors: list[str] = []
    output_text_pages = 0
    raw_text_pages = 0

    for page_index, page in enumerate(middle["pages"]):
        source_page = reader.pages[page_index]
        width = float(source_page.mediabox.width)
        height = float(source_page.mediabox.height)
        if source_rotations.get(page_index, 0) in {90, 270}:
            width, height = height, width
        records: list[dict[str, Any]] = []
        current_section: str | None = None
        title_remaining = -1
        for source_block in page.get("blocks", []):
            for raw_record in _block_records(source_block):
                for record in _chunk_record(raw_record):
                    text = record["text"].strip()
                    if not text:
                        continue
                    block_type = record["type"]
                    if block_type == "doc_title" and not document_title:
                        document_title = text
                        title_remaining = 3
                    elif title_remaining >= 0:
                        title_remaining -= 1
                    if (
                        block_type == "text"
                        and title_remaining >= 0
                        and not block_authors
                        and not text.isupper()
                        and len(text) <= 120
                        and "。" not in text
                        and _looks_like_authors(text)
                    ):
                        block_authors = _clean_authors(text)
                    if block_type == "paragraph_title":
                        current_section = _detect_section(text) or current_section
                    records.append({**record, "section": current_section})
        rotation_fallback = False
        if not records and source_rotations.get(page_index, 0):
            records = _rotation_records(file_path, page_index)
            rotation_fallback = True
        records = _reading_order(records)
        if page_index == 0:
            first_page_lines = [record["text"] for record in records]
        if sum(len(record["text"]) for record in records) >= 50:
            output_text_pages += 1
        raw_text = source_page.extract_text() or ""
        if len(raw_text.strip()) >= 50:
            raw_text_pages += 1
        text_source = "mineru_rotation_normalized" if rotation_fallback else ("mineru_hybrid" if raw_text.strip() else "mineru_ocr")
        blocks = []
        for block_no, record in enumerate(records):
            section = record["section"]
            blocks.append(
                {
                    "block_no": block_no,
                    "reading_order": block_no,
                    "kind": _kind_for(record["type"], record["text"]),
                    "bbox": list(record["bbox"]),
                    "text": record["text"],
                    "section": section,
                    "indexed": record["type"] not in {"header", "footer", "page_number", "ref_text"}
                    and section not in EXCLUDED_SECTIONS
                    and not _is_watermark(record["text"]),
                }
            )
        pages.append(
            {
                "page_index": page_index,
                "width": width,
                "height": height,
                "rotation": 0,
                "text": "\n".join(record["text"] for record in records),
                "text_source": text_source,
                "blocks": blocks,
            }
        )

    metadata_title = str(document.get("title") or metadata.get("/Title") or "").strip()
    title = re.sub(r"\s+", " ", document_title or layout_title or metadata_title or file_path.stem).strip()
    if not cjk_layout_authors:
        cjk_layout_authors = _cjk_layout_authors(source_lines, title)
    metadata_authors = document.get("authors") or []
    if isinstance(metadata_authors, str):
        metadata_authors = _clean_authors(metadata_authors)
    pdf_metadata_authors = _clean_authors(str(metadata.get("/Author") or ""))
    authors = max(
        (
            cleaned
            for cleaned in (
                _sanitize_authors(pdf_metadata_authors),
                _sanitize_authors(layout_authors),
                cjk_layout_authors,
                _sanitize_authors(block_authors),
                _sanitize_authors(metadata_authors),
            )
            if cleaned
        ),
        key=len,
        default=[],
    )
    doi = _extract_doi(first_page_lines)
    page_count = len(middle["pages"])
    output_ratio = output_text_pages / page_count if page_count else 0.0
    if output_ratio >= 0.9:
        quality = "good"
    elif output_ratio >= 0.5:
        quality = "partial"
    elif output_ratio > 0:
        quality = "low"
    else:
        quality = "no_text_layer"
    return {
        "title": title,
        "authors": authors,
        "year": _document_year(document, metadata),
        "doi": doi,
        "page_count": page_count,
        "quality": quality,
        "text_layer_ratio": round(raw_text_pages / len(reader.pages), 4) if reader.pages else 0.0,
        "parser_name": PARSER_NAME,
        "parser_version": PARSER_VERSION,
        "raw_metadata": {"title": metadata_title, "authors": metadata_authors, "doi": doi},
        "source_rotations": {str(index): rotation for index, rotation in source_rotations.items() if rotation},
        "pages": pages,
    }
