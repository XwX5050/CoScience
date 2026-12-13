#!/usr/bin/env python3
"""Tiered PDF parsing benchmark and structural golden freeze (PDFBENCH30).

Two jobs, both run manually rather than as CI wall-clock assertions:

* ``--write-golden`` freezes route/reason, block type, reading order, indexing,
  character offsets and bbox summaries for P1-P6, a synthetic Chinese
  two-column page, a mixed text/scan document, a rotated page and the legacy
  pdfplumber baseline.  Block text is never written to the golden.
* the default benchmark measures the tiered parser against a whole-document
  ``standard`` baseline in the same process.  Cold runs use one fresh process
  per document/variant; warm runs reuse one process per variant and discard the
  first round so model loading is not charged to every document.  Medians,
  per-document speedups, route distribution, probe share and correctness
  assertions are written to ``artifacts/parsing-benchmark.json``.

The baseline forces ``initial_plan()`` to route every page to
``standard/auto``; everything else (metadata, gates, adaptation, quality) is
the current production code, so the comparison is same-code and same-process.

Run from the repository root (``MINERU_HOME`` must point at the local models
when the checkout has no ``server/runtime/models/mineru``)::

    server/.venv/bin/python scripts/parse_benchmark.py --write-golden
    server/.venv/bin/python scripts/parse_benchmark.py --output artifacts/parsing-benchmark.json
    server/.venv/bin/python scripts/parse_benchmark.py --cold --output artifacts/parsing-benchmark.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.metadata
import json
import os
import pathlib
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

OPEN_PAPERS = ROOT / "fixtures" / "open-papers"
SOURCES_PATH = OPEN_PAPERS / "sources.json"
GOLDEN_PATH = ROOT / "fixtures" / "expected" / "tiered_parsing_golden.json"
DEFAULT_OUTPUT = ROOT / "artifacts" / "parsing-benchmark.json"
LEGACY_GOLDEN_PATH = ROOT / "fixtures" / "expected" / "parsing_compat_golden.json"

TEXT_SOURCE_VALUES = frozenset(
    {
        "mineru_native",
        "mineru_basic",
        "mineru_ocr",
        "mineru_standard",
        "mineru_rotation",
        "unavailable",
    }
)
QUALITY_VALUES = frozenset({"good", "partial", "low", "no_text_layer"})
ROUTE_VALUES = ("native", "structured", "ocr", "standard", "rotated", "unavailable")
NATIVE_FOR_BLOCK_TYPE = {
    "title": "doc_title",
    "heading": "paragraph_title",
    "body": "text",
    "reference": "ref_text",
    "header": "header",
    "footer": "footer",
    "page_number": "page_number",
    "table": "table",
    "table_caption": "table_caption",
    "table_footnote": "table_footnote",
    "figure_caption": "image_caption",
    "figure_footnote": "image_footnote",
    "equation": "equation",
    "list": "list",
    "code": "code",
    "footnote": "page_footnote",
    "aside": "aside_text",
}


# ---------------------------------------------------------------------------
# Corpus and synthetic fixtures
# ---------------------------------------------------------------------------


def paper_sources() -> list[dict[str, Any]]:
    return json.loads(SOURCES_PATH.read_text(encoding="utf-8"))["papers"]


def source_for(paper_no: str) -> dict[str, Any]:
    return next(entry for entry in paper_sources() if entry["paper_no"] == paper_no)


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ensure_cjk_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    font = "STSong-Light"
    if font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    return font


def build_chinese_two_column_pdf(directory: pathlib.Path) -> pathlib.Path:
    """One A4 page with 16 left-column and 16 right-column CJK lines."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    font = _ensure_cjk_font()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "chinese_columns.pdf"
    pdf = canvas.Canvas(str(target), pagesize=A4, invariant=1)
    _, height = A4
    pdf.setFont(font, 10)
    left_lines = [f"左栏第{index + 1}行：本研究考察反馈对学习效果的影响。" for index in range(16)]
    right_lines = [f"右栏第{index + 1}行：参与者为九十六名儿童并完成延迟测验。" for index in range(16)]
    for index, line in enumerate(left_lines):
        pdf.drawString(50, height - 80 - index * 14, line)
    for index, line in enumerate(right_lines):
        pdf.drawString(320, height - 80 - index * 14, line)
    pdf.showPage()
    pdf.save()
    return target


def build_rotated_text_pdf(directory: pathlib.Path, rotation: int = 90) -> pathlib.Path:
    """One A4 page with two text lines, rotated via the PDF /Rotate entry."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    directory.mkdir(parents=True, exist_ok=True)
    base = directory / f"rotated_base_{rotation}.pdf"
    pdf = canvas.Canvas(str(base), pagesize=A4, invariant=1)
    _, height = A4
    pdf.setFont("Helvetica", 14)
    pdf.drawString(72, height - 120, "Rotated line one: feedback and practice.")
    pdf.drawString(72, height - 144, "Rotated line two: delayed transfer.")
    pdf.showPage()
    pdf.save()

    reader = PdfReader(str(base))
    page = reader.pages[0]
    page[NameObject("/Rotate")] = NumberObject(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    target = directory / f"rotated_{rotation}.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


def build_mixed_scan_pdf(directory: pathlib.Path) -> pathlib.Path:
    """P2 pages 0-1 plus page 2 rasterised to a full-page scan."""
    from tests.fixtures_pdf import build_mixed_scan_pdf as build

    return build(directory)


def synthetic_documents(directory: pathlib.Path) -> dict[str, pathlib.Path]:
    return {
        "mixed_scan": build_mixed_scan_pdf(directory),
        "chinese_two_column": build_chinese_two_column_pdf(directory),
        "rotated_90": build_rotated_text_pdf(directory, 90),
    }


SYNTHETIC_BUILDERS = {
    "mixed_scan": "tests.fixtures_pdf.build_mixed_scan_pdf",
    "chinese_two_column": "scripts.parse_benchmark.build_chinese_two_column_pdf",
    "rotated_90": "scripts.parse_benchmark.build_rotated_text_pdf",
}


# ---------------------------------------------------------------------------
# Golden summaries (no block text is recorded)
# ---------------------------------------------------------------------------


def _bbox(block: dict[str, Any]) -> list[float]:
    return [round(float(value), 3) for value in block["bbox"]]


def summarise_document(parsed: dict[str, Any]) -> dict[str, Any]:
    reasons_by_page = {
        int(entry["page_index"]): list(entry.get("reasons") or []) for entry in parsed["routing"].get("pages", [])
    }
    pages: list[dict[str, Any]] = []
    for page in parsed["pages"]:
        pages.append(
            {
                "page_index": int(page["page_index"]),
                "text_source": page["text_source"],
                "text_length": len(page["text"]),
                "reasons": reasons_by_page.get(int(page["page_index"]), []),
                "blocks": [
                    {
                        "block_no": int(block["block_no"]),
                        "reading_order": int(block["reading_order"]),
                        "block_type": block["block_type"],
                        "kind": block["kind"],
                        "section": block["section"],
                        "indexed": bool(block["indexed"]),
                        "char_start": int(block["char_start"]),
                        "char_end": int(block["char_end"]),
                        "bbox": _bbox(block),
                    }
                    for block in page["blocks"]
                ],
            }
        )
    return {
        "title": parsed["title"],
        "authors": list(parsed["authors"]),
        "doi": parsed["doi"],
        "year": parsed["year"],
        "quality": parsed["quality"],
        "page_count": int(parsed["page_count"]),
        "routing": {
            "document_route": parsed["routing"]["document_route"],
            "counts": dict(parsed["routing"]["counts"]),
            "page_routes": list(parsed["routing"]["page_routes"]),
        },
        "pages": pages,
    }


def summarise_legacy(parsed: dict[str, Any]) -> dict[str, Any]:
    return {
        "parser_name": parsed["parser_name"],
        "parser_version": parsed["parser_version"],
        "quality": parsed["quality"],
        "page_count": int(parsed["page_count"]),
        "pages": [
            {
                "page_index": int(page["page_index"]),
                "text_source": page["text_source"],
                "text_length": len(page["text"]),
                "blocks": [
                    {
                        "block_no": int(block["block_no"]),
                        "reading_order": int(block["reading_order"]),
                        "kind": block["kind"],
                        "section": block["section"],
                        "indexed": bool(block["indexed"]),
                        "bbox": _bbox(block),
                    }
                    for block in page["blocks"]
                ],
            }
            for page in parsed["pages"]
        ],
    }


# ---------------------------------------------------------------------------
# Correctness assertions shared by the golden test and the benchmark
# ---------------------------------------------------------------------------


def invariant_failures(parsed: dict[str, Any]) -> list[str]:
    from app.parsing.block_semantics import BLOCK_TYPES, EXCLUDED_BLOCK_TYPES, KINDS
    from app.parsing.pdf_layout import EXCLUDED_SECTIONS
    from app.parsing.pdf_router import REASON_CODES, reference_leaks
    from app.parsing.pdf_router import ROUTE_VALUES as ROUTES

    failures: list[str] = []
    page_count = int(parsed["page_count"])
    pages = parsed["pages"]
    if len(pages) != page_count:
        failures.append(f"page_count={page_count} but pages={len(pages)}")
    if [page["page_index"] for page in pages] != list(range(page_count)):
        failures.append("page indexes are not 0..page_count-1")
    if parsed["quality"] not in QUALITY_VALUES:
        failures.append(f"unknown quality {parsed['quality']!r}")

    routing = parsed["routing"]
    routes = list(routing.get("page_routes") or [])
    if len(routes) != page_count:
        failures.append(f"routing.page_routes length {len(routes)} != {page_count}")
    if any(route not in ROUTES for route in routes):
        failures.append(f"unknown route in {routes}")
    counts = routing.get("counts") or {}
    if sum(int(value) for value in counts.values()) != page_count:
        failures.append(f"routing.counts sum {sum(counts.values())} != {page_count}")
    if len(routing.get("chunks") or []) > 32:
        failures.append("routing.chunks exceeds 32")
    parsed_by_tier: dict[tuple[str, str], set[int]] = {}
    for chunk in routing.get("chunks") or []:
        tier_key = (str(chunk.get("tier")), str(chunk.get("parse_mode")))
        seen = parsed_by_tier.setdefault(tier_key, set())
        for page_index in chunk.get("pages") or []:
            if page_index in seen:
                failures.append(f"chunk repeats page {page_index} for {tier_key[0]}/{tier_key[1]}")
            seen.add(page_index)
    if len(routing.get("pages") or []) > 200:
        failures.append("routing.pages exceeds 200")
    for entry in routing.get("pages") or []:
        if "text" in entry or "bbox" in entry:
            failures.append(f"routing page {entry.get('page_index')} leaks text/bbox")
        for reason in entry.get("reasons") or []:
            if reason not in REASON_CODES:
                failures.append(f"unknown reason {reason!r} on page {entry.get('page_index')}")

    for page in pages:
        index = page["page_index"]
        if page["text_source"] not in TEXT_SOURCE_VALUES:
            failures.append(f"page {index}: unknown text_source {page['text_source']!r}")
        if [block["block_no"] for block in page["blocks"]] != list(range(len(page["blocks"]))):
            failures.append(f"page {index}: block_no is not 0..n-1")
        if [block["reading_order"] for block in page["blocks"]] != list(range(len(page["blocks"]))):
            failures.append(f"page {index}: reading_order is not 0..n-1")
        previous_start = -1
        for block in page["blocks"]:
            start, end = int(block["char_start"]), int(block["char_end"])
            text = block["text"]
            if not (0 <= start <= end <= len(page["text"])):
                failures.append(f"page {index} block {block['block_no']}: offsets out of range")
            if page["text"][start:end] != text:
                failures.append(f"page {index} block {block['block_no']}: page.text slice != block text")
            if end - start != len(text):
                failures.append(f"page {index} block {block['block_no']}: offset span != text length")
            if text and start <= previous_start:
                failures.append(f"page {index} block {block['block_no']}: offsets not monotonic")
            if text:
                previous_start = start
            if block["block_type"] not in BLOCK_TYPES:
                failures.append(f"page {index} block {block['block_no']}: unknown block_type")
            if block["kind"] not in KINDS:
                failures.append(f"page {index} block {block['block_no']}: unknown kind")
            bbox = block["bbox"]
            if len(bbox) != 4 or any(not isinstance(value, (int, float)) for value in bbox):
                failures.append(f"page {index} block {block['block_no']}: bbox is not four numbers")
            else:
                x0, y0, x1, y1 = (float(value) for value in bbox)
                if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
                    failures.append(f"page {index} block {block['block_no']}: bbox out of range")
            if block["indexed"]:
                if not text.strip():
                    failures.append(f"page {index} block {block['block_no']}: empty indexed block")
                if block["block_type"] in EXCLUDED_BLOCK_TYPES:
                    failures.append(f"page {index} block {block['block_no']}: indexed excluded type")
                if block["section"] in EXCLUDED_SECTIONS:
                    failures.append(f"page {index} block {block['block_no']}: indexed excluded section")
        if page["text_source"] != "unavailable" and not page["text"].strip():
            failures.append(f"page {index}: readable page has empty text")
        if reference_leaks(page["blocks"]):
            failures.append(f"page {index}: references leaked into the index")
    if parsed["quality"] == "good" and any(route == "unavailable" for route in routes):
        failures.append("quality=good with an unavailable page")
    return failures


def metadata_failures(parsed: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if parsed["title"] != expected["title"]:
        failures.append(f"title {parsed['title']!r} != {expected['title']!r}")
    if parsed["doi"] != expected["doi"]:
        failures.append(f"doi {parsed['doi']!r} != {expected['doi']!r}")
    if parsed["year"] != expected["year"]:
        failures.append(f"year {parsed['year']!r} != {expected['year']!r}")
    if parsed["page_count"] != expected["page_count"]:
        failures.append(f"page_count {parsed['page_count']} != {expected['page_count']}")
    compact = [author.replace(" ", "") for author in parsed["authors"]]
    expected_compact = [author.replace(" ", "") for author in expected["authors"]]
    if compact != expected_compact:
        failures.append(f"authors {parsed['authors']!r} != {expected['authors']!r}")
    return failures


def _gate_blocks(page: dict[str, Any]) -> list[Any]:
    from app.parsing.pdf_router import GateBlock

    return [
        GateBlock(
            native_type=NATIVE_FOR_BLOCK_TYPE.get(block["block_type"], block["block_type"]),
            text=block["text"],
            bbox=tuple(block["bbox"]),
        )
        for block in page["blocks"]
    ]


def _nonempty_tables(page: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        block
        for block in page["blocks"]
        if block["block_type"] in {"table", "table_body"} and block["text"].strip()
    ]


def _nonempty_equations(page: dict[str, Any]) -> list[dict[str, Any]]:
    return [block for block in page["blocks"] if block["block_type"] == "equation" and block["text"].strip()]


def structural_failures(parsed: dict[str, Any], paper_no: str) -> list[str]:
    """Manual acceptance checkpoints frozen by the golden (design §11.2)."""
    from app.parsing.pdf_router import count_order_violations

    failures: list[str] = []
    pages = parsed["pages"]

    if paper_no == "P1":
        page_nine = pages[9]
        if not _nonempty_tables(page_nine):
            failures.append("P1 page 10: Table 2 was not recovered")
        if "Table 2" not in page_nine["text"]:
            failures.append("P1 page 10: Table 2 caption text missing")
        if not _nonempty_equations(pages[10]):
            failures.append("P1 page 11: empty equation was not filled")
        reference_blocks = [
            block
            for page in pages
            for block in page["blocks"]
            if block["block_type"] == "reference"
        ]
        if not reference_blocks:
            failures.append("P1: no reference block was recognised")
        if any(block["indexed"] for page in pages for block in page["blocks"] if block["section"] == "references"):
            failures.append("P1: references section still indexed")
    elif paper_no == "P2":
        if any(page["text_source"] != "mineru_native" for page in pages):
            failures.append("P2: a text page was routed away from flash/native")
        for page_index in (0, 1):
            if count_order_violations(_gate_blocks(pages[page_index])) != 0:
                failures.append(f"P2 page {page_index + 1}: column order violations")
        page_one = pages[1]
        compact = "".join(page_one["text"].split()).lower()
        left_marker = "thoseparticipantswhoperformedthetask"
        right_marker = "pelotasapprovedallprocedures"
        left = next(
            (block for block in page_one["blocks"] if left_marker in "".join(block["text"].split()).lower()),
            None,
        )
        right = next(
            (block for block in page_one["blocks"] if right_marker in "".join(block["text"].split()).lower()),
            None,
        )
        if left is None or right is None:
            failures.append("P2 page 2: column marker blocks missing")
        elif page_one["blocks"].index(left) >= page_one["blocks"].index(right):
            failures.append("P2 page 2: right column block precedes the left column")
        if left_marker not in compact or right_marker not in compact:
            failures.append("P2 page 2: column text missing from page.text")
    elif paper_no == "P3":
        if sum(len(_nonempty_tables(page)) for page in pages) < 3:
            failures.append("P3: fewer than three non-empty table blocks")
        participant_sentence = (
            "participantswererandomlyassignedtoeachofthefourconditions:"
            "ud-immediate(n=20),ud-deferred(n=21),ii-immediate(n=20),andii-deferred(n=24)."
        )
        if not any(
            block["indexed"] and participant_sentence in "".join(block["text"].split()).lower()
            for block in pages[4]["blocks"]
        ):
            failures.append("P3 page 5: participant sentence is not inside one indexed block")
    elif paper_no == "P4":
        if parsed["title"] != source_for("P4")["title"]:
            failures.append("P4: title is not the full subtitle-bearing layout title")
    elif paper_no == "P5":
        if len(_nonempty_equations(pages[9])) < 4:
            failures.append("P5 page 10: fewer than four non-empty equations")
        if pages[9]["text_source"] != "mineru_basic":
            failures.append("P5 page 10: formula page did not keep the basic result")
    elif paper_no == "P6":
        for page_index in (3, 7, 8, 10):
            if not _nonempty_tables(pages[page_index]):
                failures.append(f"P6 page {page_index + 1}: image table missing")
        if sum(len(_nonempty_tables(page)) for page in pages) < 4:
            failures.append("P6: fewer than four non-empty table blocks")
    return failures


def correctness_failures(parsed: dict[str, Any], paper_no: str, *, structural: bool = True) -> list[str]:
    failures = invariant_failures(parsed)
    failures.extend(metadata_failures(parsed, source_for(paper_no)))
    if structural:
        failures.extend(structural_failures(parsed, paper_no))
    return failures


# ---------------------------------------------------------------------------
# Golden freeze
# ---------------------------------------------------------------------------


def _versions() -> dict[str, Any]:
    from app.parsing.pdf import PARSER_MAJOR, PARSER_NAME, PARSER_VERSION
    from app.parsing.pdf_probe import PROBE_VERSION
    from app.parsing.pdf_router import ROUTING_VERSION

    try:
        mineru_version = importlib.metadata.version("mineru")
    except importlib.metadata.PackageNotFoundError:
        mineru_version = ""
    return {
        "parser_name": PARSER_NAME,
        "parser_version": PARSER_VERSION,
        "parser_major": PARSER_MAJOR,
        "routing_version": ROUTING_VERSION,
        "probe_version": PROBE_VERSION,
        "mineru_version": mineru_version,
    }


def write_golden(path: pathlib.Path = GOLDEN_PATH) -> dict[str, Any]:
    from app.parsing.mineru_adapter import parse_pdf_file
    from app.parsing.pdf import _parse_pdf_file_legacy

    documents: dict[str, Any] = {}
    corpus: dict[str, Any] = {}
    for entry in paper_sources():
        pdf = OPEN_PAPERS / entry["file"]
        documents[entry["paper_no"]] = summarise_document(parse_pdf_file(str(pdf)))
        corpus[entry["paper_no"]] = {"path": str(pdf.relative_to(ROOT)), "sha256": _sha256(pdf)}

    with tempfile.TemporaryDirectory(prefix="coscience-tiered-golden-") as directory:
        for name, pdf in synthetic_documents(pathlib.Path(directory)).items():
            documents[name] = summarise_document(parse_pdf_file(str(pdf)))
            corpus[name] = {"builder": SYNTHETIC_BUILDERS[name], "sha256": _sha256(pdf)}

    legacy_entry = source_for("P2")
    legacy_pdf = OPEN_PAPERS / legacy_entry["file"]
    legacy = _parse_pdf_file_legacy(str(legacy_pdf))
    documents["legacy_P2"] = summarise_legacy(legacy)
    corpus["legacy_P2"] = {
        "path": str(legacy_pdf.relative_to(ROOT)),
        "sha256": _sha256(legacy_pdf),
        "parser": f"{legacy['parser_name']}/{legacy['parser_version']}",
    }

    payload = {
        "schema_version": 1,
        "provenance": {
            "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
            "generator": "scripts/parse_benchmark.py --write-golden",
            "command": "server/.venv/bin/python scripts/parse_benchmark.py --write-golden",
            "versions": _versions(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "manual_review": [
                "P2 page 1/2: left column before right column, no interleaving",
                "P1 page 10: Table 2 recovered; page 11: equation filled; references not indexed",
                "P4: full subtitle-bearing title",
                "P5 page 10: four non-empty equations",
                "P6 pages 4/8/9/11: image tables recovered",
                "chinese_two_column: left/right column order and bbox",
                "mixed_scan: native/native/ocr routing",
                "rotated_90: rotated route and readable text",
                "legacy_P2: pdfplumber baseline page/block structure",
            ],
            "note": "Structural golden only; block text is never recorded. Regenerate deliberately after a parser/version change.",
            "corpus": corpus,
        },
        "documents": documents,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


# ---------------------------------------------------------------------------
# Benchmark execution
# ---------------------------------------------------------------------------


def _force_standard_plan(probes: Any) -> Any:
    from app.parsing.pdf_router import RouteGroup, RoutePlan, classify_probe

    classes = tuple(classify_probe(probe) for probe in probes)
    pages = tuple(range(len(probes)))
    return RoutePlan(
        "standard",
        tuple("standard" for _ in pages),
        (RouteGroup(pages, "standard", "auto"),),
        {},
        classes,
    )


def parse_variant(path: pathlib.Path, variant: str) -> dict[str, Any]:
    import app.parsing.mineru_adapter as adapter

    if variant == "tiered":
        return adapter.parse_pdf_file(str(path))
    from unittest.mock import patch

    with patch.object(adapter, "initial_plan", _force_standard_plan):
        return adapter.parse_pdf_file(str(path))


def _max_rss_mb() -> float:
    value = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if sys.platform != "darwin":
        value /= 1024.0
    return round(value / (1024.0 * 1024.0), 1)


def _text_recall_min(parsed: dict[str, Any], probes: list[Any]) -> float | None:
    from app.parsing.pdf_router import PageContext, score_page

    values: list[float] = []
    for page, probe in zip(parsed["pages"], probes, strict=False):
        section = next((block["section"] for block in page["blocks"] if block["section"]), None)
        context = PageContext(page_index=page["page_index"], source_text=probe.text, section=section)
        score = score_page(_gate_blocks(page), context)
        if score.recall is not None:
            values.append(score.recall)
    return round(min(values), 4) if values else None


def _document_payload(
    parsed: dict[str, Any],
    *,
    paper_no: str,
    runs_ms: list[float],
    warmup_ms: float | None,
    probe_ms: float,
    probes: list[Any],
    variant: str,
) -> dict[str, Any]:
    failures = correctness_failures(parsed, paper_no, structural=(variant == "tiered"))
    return {
        "paper": paper_no,
        "pages": int(parsed["page_count"]),
        "runs_ms": [round(value, 1) for value in runs_ms],
        "warmup_ms": round(warmup_ms, 1) if warmup_ms is not None else None,
        "warm_ms": round(statistics.median(runs_ms), 1) if runs_ms else None,
        "p95_ms": round(_percentile(runs_ms, 0.95), 1) if runs_ms else None,
        "route_counts": dict(parsed["routing"]["counts"]),
        "document_route": parsed["routing"]["document_route"],
        "chunks": parsed["routing"]["chunks"],
        "quality": parsed["quality"],
        "probe_ms": round(probe_ms, 1),
        "text_recall_min": _text_recall_min(parsed, probes),
        "correctness": {"passed": not failures, "failures": failures},
        "metadata": {
            "title": parsed["title"],
            "doi": parsed["doi"],
            "year": parsed["year"],
        },
    }


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return ordered[index]


def _time_parse(path: pathlib.Path, variant: str) -> tuple[float, dict[str, Any]]:
    started = time.perf_counter()
    parsed = parse_variant(path, variant)
    return (time.perf_counter() - started) * 1000.0, parsed


def warm_worker(variant: str, runs: int, warmup: int) -> dict[str, Any]:
    from app.parsing.pdf_probe import probe_pdf

    documents: list[dict[str, Any]] = []
    for entry in paper_sources():
        path = OPEN_PAPERS / entry["file"]
        probe_started = time.perf_counter()
        probes = probe_pdf(path)
        probe_ms = (time.perf_counter() - probe_started) * 1000.0
        warmup_ms: float | None = None
        for _ in range(warmup):
            warmup_ms, _ = _time_parse(path, variant)
        measured: list[float] = []
        parsed: dict[str, Any] | None = None
        for _ in range(runs):
            elapsed, parsed = _time_parse(path, variant)
            measured.append(elapsed)
        assert parsed is not None
        documents.append(
            _document_payload(
                parsed,
                paper_no=entry["paper_no"],
                runs_ms=measured,
                warmup_ms=warmup_ms,
                probe_ms=probe_ms,
                probes=probes,
                variant=variant,
            )
        )
    return {"variant": variant, "documents": documents, "max_rss_mb": _max_rss_mb()}


def cold_worker(variant: str, paper_no: str) -> dict[str, Any]:
    from app.parsing.pdf_probe import probe_pdf

    entry = source_for(paper_no)
    path = OPEN_PAPERS / entry["file"]
    probe_started = time.perf_counter()
    probes = probe_pdf(path)
    probe_ms = (time.perf_counter() - probe_started) * 1000.0
    elapsed, parsed = _time_parse(path, variant)
    payload = _document_payload(
        parsed,
        paper_no=paper_no,
        runs_ms=[elapsed],
        warmup_ms=None,
        probe_ms=probe_ms,
        probes=probes,
        variant=variant,
    )
    payload["variant"] = variant
    payload["max_rss_mb"] = _max_rss_mb()
    return payload


def _worker_main(args: argparse.Namespace) -> int:
    if args.worker == "warm":
        payload = warm_worker(args.variant, args.runs, args.warmup)
    else:
        payload = cold_worker(args.variant, args.doc)
    output = pathlib.Path(args.worker_output)
    output.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0


def _run_worker(extra: list[str]) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(prefix="coscience-bench-worker-", suffix=".json", delete=False) as handle:
        output = pathlib.Path(handle.name)
    try:
        command = [sys.executable, str(pathlib.Path(__file__).resolve()), "--worker-output", str(output), *extra]
        completed = subprocess.run(
            command, check=False, cwd=ROOT, capture_output=True, text=True, env=os.environ.copy()
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"benchmark worker failed ({completed.returncode}): {' '.join(command)}\n"
                f"{completed.stderr[-4000:]}"
            )
        return json.loads(output.read_text(encoding="utf-8"))
    finally:
        output.unlink(missing_ok=True)


def _hardware() -> dict[str, Any]:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }


def _targets(documents: list[dict[str, Any]], summary: dict[str, Any]) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []

    native = [
        document
        for document in documents
        if document["tiered"]["route_counts"].get("native", 0) == document["pages"]
    ]
    native_failures = [
        document["paper"]
        for document in native
        if document["pages"] <= 20 and (document["tiered"]["warm_ms"] or 0) > 2000
    ]
    targets.append(
        {
            "name": "native 典型 <=20 页 <=2s",
            "status": "passed" if native and not native_failures else ("failed" if native_failures else "unverified"),
            "detail": {"documents": [document["paper"] for document in native], "failures": native_failures},
        }
    )

    slow = [document["paper"] for document in documents if (document["speedup"]["warm"] or 0) < 1.5]
    targets.append(
        {
            "name": "每篇 warm 加速 >=1.5x",
            "status": "passed" if not slow else "failed",
            "detail": {"failures": slow},
        }
    )

    median = summary.get("median_speedup")
    targets.append(
        {
            "name": "总体中位加速 >=3x",
            "status": "passed" if median is not None and median >= 3.0 else "failed",
            "detail": {"median_speedup": median},
        }
    )

    p2p3 = [document["paper"] for document in documents if document["paper"] in {"P2", "P3"}]
    p2p3_slow = [
        document["paper"]
        for document in documents
        if document["paper"] in {"P2", "P3"} and (document["speedup"]["warm"] or 0) < 5.0
    ]
    targets.append(
        {
            "name": "P2/P3 纯文本双栏 >=5x",
            "status": "passed" if p2p3 and not p2p3_slow else "failed",
            "detail": {"documents": p2p3, "failures": p2p3_slow},
        }
    )

    probe_max = summary.get("probe_share_max")
    targets.append(
        {
            "name": "探针开销 <=5%",
            "status": "passed" if probe_max is not None and probe_max <= 0.05 else "failed",
            "detail": {"probe_share_max": probe_max},
        }
    )

    p6 = next((document for document in documents if document["paper"] == "P6"), None)
    targets.append(
        {
            "name": "P6 <=15s",
            "status": "passed" if p6 and (p6["tiered"]["warm_ms"] or 0) <= 15000 else "failed",
            "detail": {"warm_ms": p6["tiered"]["warm_ms"] if p6 else None},
        }
    )
    return targets


def _unverified() -> list[dict[str, str]]:
    return [
        {
            "item": "真实中文期刊双栏",
            "status": "unverified",
            "reason": "仓库只有合成中文双栏 fixture；真实期刊需用户提供后人工抽检 1-2 篇",
        },
        {
            "item": "100+ 页书籍/报告",
            "status": "unverified",
            "reason": "仓库无 100+ 页 fixture；分块上限和诊断截断尚未在真实长文档上验证",
        },
        {
            "item": "旋转文档性能",
            "status": "unverified",
            "reason": "tiered 与 standard 共用 _parse_rotated 路径，基准不重复计时；正确性由 golden 的 rotated_90 覆盖",
        },
        {
            "item": "ACL BERT 参考语料",
            "status": "unverified",
            "reason": "不在仓库内，仅作 M13 参考证据",
        },
    ]


def run_benchmark(*, runs: int, warmup: int, cold: bool) -> dict[str, Any]:
    tiered = _run_worker(["--worker", "warm", "--variant", "tiered", "--runs", str(runs), "--warmup", str(warmup)])
    standard = _run_worker(
        ["--worker", "warm", "--variant", "standard", "--runs", str(runs), "--warmup", str(warmup)]
    )
    cold_runs: dict[tuple[str, str], dict[str, Any]] = {}
    if cold:
        for variant in ("tiered", "standard"):
            for entry in paper_sources():
                payload = _run_worker(
                    ["--worker", "cold", "--variant", variant, "--doc", entry["paper_no"]]
                )
                cold_runs[(variant, entry["paper_no"])] = payload

    standard_by_paper = {document["paper"]: document for document in standard["documents"]}
    documents: list[dict[str, Any]] = []
    for tiered_document in tiered["documents"]:
        paper_no = tiered_document["paper"]
        baseline = standard_by_paper[paper_no]
        warm_speedup = (
            baseline["warm_ms"] / tiered_document["warm_ms"]
            if baseline.get("warm_ms") and tiered_document.get("warm_ms")
            else None
        )
        cold_payload = cold_runs.get(("tiered", paper_no))
        cold_baseline = cold_runs.get(("standard", paper_no))
        cold_speedup = (
            cold_baseline["warm_ms"] / cold_payload["warm_ms"]
            if cold_payload and cold_baseline and cold_payload.get("warm_ms") and cold_baseline.get("warm_ms")
            else None
        )
        probe_share = (
            tiered_document["probe_ms"] / tiered_document["warm_ms"] if tiered_document.get("warm_ms") else None
        )
        documents.append(
            {
                "paper": paper_no,
                "file": source_for(paper_no)["file"],
                "pages": tiered_document["pages"],
                "tiered": {
                    **tiered_document,
                    "probe_share": round(probe_share, 4) if probe_share is not None else None,
                },
                "standard": baseline,
                "cold": (
                    {
                        "tiered_ms": cold_payload["warm_ms"],
                        "standard_ms": cold_baseline["warm_ms"],
                        "tiered_correctness": cold_payload["correctness"],
                        "standard_correctness": cold_baseline["correctness"],
                    }
                    if cold_payload and cold_baseline
                    else None
                ),
                "speedup": {
                    "warm": round(warm_speedup, 2) if warm_speedup is not None else None,
                    "cold": round(cold_speedup, 2) if cold_speedup is not None else None,
                },
            }
        )

    warm_speedups = [document["speedup"]["warm"] for document in documents if document["speedup"]["warm"] is not None]
    probe_shares = [
        document["tiered"]["probe_share"]
        for document in documents
        if document["tiered"]["probe_share"] is not None
    ]
    native_speedups = [
        document["speedup"]["warm"]
        for document in documents
        if document["tiered"]["route_counts"].get("native", 0) == document["pages"]
    ]
    correctness_failures_all = [
        f"{document['paper']}: {failure}"
        for document in documents
        for failure in document["tiered"]["correctness"]["failures"]
    ]
    summary = {
        "median_speedup": round(statistics.median(warm_speedups), 2) if warm_speedups else None,
        "min_speedup": round(min(warm_speedups), 2) if warm_speedups else None,
        "native_median_speedup": round(statistics.median(native_speedups), 2) if native_speedups else None,
        "probe_share_max": round(max(probe_shares), 4) if probe_shares else None,
        "tiered_max_rss_mb": tiered.get("max_rss_mb"),
        "standard_max_rss_mb": standard.get("max_rss_mb"),
        "correctness_passed": not correctness_failures_all,
        "correctness_failures": correctness_failures_all,
    }
    versions = _versions()
    payload = {
        "schema_version": 1,
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "hardware": _hardware(),
        "versions": versions,
        "protocol": {
            "same_process": True,
            "warm_runs": runs,
            "warmup_rounds": warmup,
            "cold_runs": 1 if cold else 0,
            "timing": "time.perf_counter() around parse_pdf_file; includes probe, routing, all tiers, adaptation and metadata",
            "baseline": "initial_plan forced to standard/auto for every page; metadata/gates/adaptation unchanged",
            "warm_definition": "one process per variant; the warmup round is discarded, warm_ms is the median of the measured rounds",
            "cold_definition": "one fresh process per document and variant",
        },
        "corpus": {
            "path": str(OPEN_PAPERS.relative_to(ROOT)),
            "documents": len(documents),
            "source": str(SOURCES_PATH.relative_to(ROOT)),
        },
        "documents": documents,
        "summary": summary,
        "targets": _targets(documents, summary),
        "unverified": _unverified(),
        "golden": {
            "path": str(GOLDEN_PATH.relative_to(ROOT)),
            "sha256": _sha256(GOLDEN_PATH) if GOLDEN_PATH.is_file() else None,
        },
    }
    return payload


def _print_summary(payload: dict[str, Any]) -> None:
    print("paper  pages  tiered_ms  standard_ms  speedup  routes / quality")
    for document in payload["documents"]:
        routes = ",".join(f"{key}={value}" for key, value in document["tiered"]["route_counts"].items() if value)
        print(
            f"{document['paper']:<6} {document['pages']:>5}  {document['tiered']['warm_ms']:>9}  "
            f"{document['standard']['warm_ms']:>11}  {document['speedup']['warm']:>6}x  "
            f"{routes} / {document['tiered']['quality']}"
        )
    summary = payload["summary"]
    print(
        f"median={summary['median_speedup']}x min={summary['min_speedup']}x "
        f"native_median={summary['native_median_speedup']}x probe_max={summary['probe_share_max']}"
    )
    for target in payload["targets"]:
        print(f"[{target['status']}] {target['name']} {json.dumps(target['detail'], ensure_ascii=False)}")
    if summary["correctness_failures"]:
        print("CORRECTNESS FAILURES:")
        for failure in summary["correctness_failures"]:
            print(f"  - {failure}")
    for item in payload["unverified"]:
        print(f"[unverified] {item['item']}: {item['reason']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-golden", action="store_true", help="freeze the structural golden")
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT, help="benchmark JSON output")
    parser.add_argument("--runs", type=int, default=3, help="measured warm rounds per document")
    parser.add_argument("--warmup", type=int, default=1, help="discarded warmup rounds per document")
    parser.add_argument("--cold", action="store_true", help="also measure one fresh process per document/variant")
    parser.add_argument("--fail-on-targets", action="store_true", help="exit 1 when a performance target fails")
    parser.add_argument("--worker", choices=("warm", "cold"), help=argparse.SUPPRESS)
    parser.add_argument("--variant", choices=("tiered", "standard"), help=argparse.SUPPRESS)
    parser.add_argument("--doc", help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        if not args.worker_output or not args.variant:
            parser.error("--worker requires --worker-output and --variant")
        if args.worker == "cold" and not args.doc:
            parser.error("cold worker requires --doc")
        return _worker_main(args)

    if args.write_golden:
        payload = write_golden()
        print(f"wrote {GOLDEN_PATH} ({GOLDEN_PATH.stat().st_size} bytes)")
        for name, document in payload["documents"].items():
            if "routing" in document:
                routes = ",".join(f"{key}={value}" for key, value in document["routing"]["counts"].items() if value)
                print(f"  {name}: pages={document['page_count']} quality={document['quality']} routes={routes}")
            else:
                print(f"  {name}: pages={document['page_count']} quality={document['quality']} (legacy)")
        return 0

    payload = run_benchmark(runs=args.runs, warmup=args.warmup, cold=args.cold)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_summary(payload)
    print(f"wrote {args.output}")
    if not payload["summary"]["correctness_passed"]:
        return 1
    if args.fail_on_targets and any(target["status"] == "failed" for target in payload["targets"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
