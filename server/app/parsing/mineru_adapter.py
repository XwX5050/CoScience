"""Tiered MinerU adapter producing the canonical Page -> Block contract.

Flow (design §5-8): PDFium page probes -> pure initial route plan -> per-page
quality gates -> whole-page arbitration -> one adaptation pass that fixes block
semantics, native reading order, cross-page sections, titles and real character
offsets.  No adapter code re-sorts body blocks.
"""

from __future__ import annotations

import importlib.metadata
import os
import pathlib
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mineru.errors import InvalidRequestError
from mineru.parser.mineru_parser import MinerUParser
from pypdf import PdfReader

from .block_semantics import (
    assign_sections,
    clean_bbox,
    finalise_page_text,
    indexed_for,
    reference_like,
    semantics_for,
    stabilise_furniture,
)
from .pdf import PARSER_NAME, PARSER_VERSION
from .pdf_geometry import _lines_from_chars, normalise_rotated_pdf, transform_bbox
from .pdf_layout import _chunk_paragraph
from .pdf_metadata import (
    _clean_authors,
    _extract_doi,
    _extract_layout_metadata,
    _looks_like_authors,
    select_title,
)
from .pdf_probe import PROBE_VERSION, PageProbe, ProbeFailed, probe_pdf
from .pdf_router import (
    PAGE_READABLE_ALNUM,
    ROUTE_VALUES,
    ROUTING_VERSION,
    TABLE_CAPTION_TEXT,
    TEXT_ALNUM_MIN,
    UNRESOLVED_REASONS,
    GateBlock,
    GateEvaluation,
    PageContext,
    PageScore,
    RouteGroup,
    RoutePlan,
    arbitrate,
    arbitrate_unreadable,
    arbitrate_visual_sample,
    escalation_pages,
    evaluate_page,
    finalise_document_route,
    initial_plan,
    page_range_for,
    quality_for,
    readable_page,
    reference_leaks,
    visual_sample_confirms_tables,
    visual_sample_plan,
)
from .table_text import html_table_text, looks_like_table_body

TEXT_SOURCE_BY_ROUTE = {
    "native": "mineru_native",
    "structured": "mineru_basic",
    "ocr": "mineru_ocr",
    "standard": "mineru_standard",
    "rotated": "mineru_rotation",
    "unavailable": "unavailable",
}
TABLE_SAMPLE_MIN_CHARS = 200


class _MinerUCorrupted(Exception):
    pass


class _ImplementationError(RuntimeError):
    """A parser-range/type error that retrying another tier cannot fix."""


@dataclass
class AdapterRecord:
    native_type: str
    text: str
    bbox: list[float]
    bbox_invalid: bool = False
    section: str | None = None

    def gate_block(self) -> GateBlock:
        return GateBlock(
            native_type=self.native_type,
            text=self.text,
            bbox=(self.bbox[0], self.bbox[1], self.bbox[2], self.bbox[3]),
            bbox_invalid=self.bbox_invalid,
        )


@dataclass
class _PageState:
    page_index: int
    raw: dict[str, Any] | None
    tier: str
    route: str
    score: PageScore | None
    evaluation: GateEvaluation | None
    reasons: list[str]
    arbitration: str | None = None
    escalated_to: str | None = None
    chunk_id: str | None = None


@dataclass
class _GroupResult:
    pages: dict[int, dict[str, Any]]
    chunk_id: str
    tier: str = ""
    parse_mode: str = ""
    requested_pages: tuple[int, ...] = ()
    whole_document: bool = False
    fallback: bool = False

    @classmethod
    def empty(
        cls,
        *,
        tier: str = "",
        parse_mode: str = "",
        pages: Sequence[int] = (),
    ) -> _GroupResult:
        return cls({}, "", tier=tier, parse_mode=parse_mode, requested_pages=tuple(pages))


def _configure_mineru_home() -> None:
    if "MINERU_HOME" not in os.environ:
        if getattr(sys, "frozen", False):
            root = pathlib.Path(getattr(sys, "_MEIPASS", pathlib.Path(__file__).resolve().parents[2]))
        else:
            root = pathlib.Path(__file__).resolve().parents[2]
        os.environ["MINERU_HOME"] = str(root / "runtime" / "models" / "mineru")
    os.environ.setdefault("MINERU_MODEL_SOURCE", "local")
    os.environ.setdefault("MINERU_TELEMETRY_DISABLED", "1")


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
            return html_table_text(content) if "<table" in content.lower() else content.strip()
        return _content_text(content)
    return ""


def _resolve_bbox(primary: Any, parent: Any = None) -> tuple[list[float], bool]:
    bbox, valid = clean_bbox(primary)
    if valid:
        return bbox, True
    if parent is not None:
        bbox, valid = clean_bbox(parent)
        if valid:
            return bbox, True
    return bbox, False


def _table_body_text(child: Mapping[str, Any]) -> str:
    content = child.get("content")
    if isinstance(content, str):
        return html_table_text(content) if "<table" in content.lower() else content.strip()
    return _content_text(content)


def _block_records(block: Mapping[str, Any]) -> list[AdapterRecord]:
    """Expand one native MinerU block into adapter records (design §4.4/8.3)."""
    parent_type = str(block.get("type") or "text")
    parent_bbox = block.get("bbox")
    content = block.get("content")

    if parent_type in {"image", "chart"}:
        if not isinstance(content, list):
            return []
        children = [child for child in content if isinstance(child, Mapping)]
        caption_is_table = any(
            str(child.get("type") or "") in {"image_caption", "chart_caption", "table_caption"}
            and bool(TABLE_CAPTION_TEXT.match(_content_text(child.get("content"))))
            for child in children
        )
        records: list[AdapterRecord] = []
        for child in children:
            child_type = str(child.get("type") or "")
            if child_type in {"image_caption", "chart_caption", "image_footnote", "chart_footnote"}:
                text = _content_text(child.get("content"))
                if text:
                    bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
                    records.append(AdapterRecord(child_type, text, bbox, not valid))
                continue
            if child_type not in {"image_body", "chart_body"}:
                continue
            raw = child.get("content")
            text = html_table_text(raw) if isinstance(raw, str) and "<table" in raw.lower() else _content_text(raw)
            if not text.strip():
                continue
            if not (caption_is_table or looks_like_table_body(text)):
                continue
            bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
            records.append(AdapterRecord("table_body", text, bbox, not valid))
        return records

    if parent_type == "table":
        records = []
        if isinstance(content, list):
            body_seen = False
            for child in content:
                child_type = str(child.get("type") or "")
                if child_type == "table_body":
                    body_seen = True
                    bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
                    records.append(AdapterRecord("table_body", _table_body_text(child), bbox, not valid))
                elif child_type in {"table_caption", "table_footnote"}:
                    text = _content_text(child.get("content"))
                    if not text:
                        continue
                    bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
                    records.append(AdapterRecord(child_type, text, bbox, not valid))
            if not body_seen:
                bbox, valid = _resolve_bbox(parent_bbox)
                records.append(AdapterRecord("table_body", "", bbox, not valid))
            return records
        bbox, valid = _resolve_bbox(parent_bbox)
        if isinstance(content, str) and "<table" in content.lower():
            text = html_table_text(content)
        else:
            text = _content_text(content)
        return [AdapterRecord("table_body", text, bbox, not valid)]

    text = _content_text(content)
    if not text and parent_type not in {"equation", "table_body"}:
        return []
    bbox, valid = _resolve_bbox(parent_bbox)
    return [AdapterRecord(parent_type, text, bbox, not valid)]


def _chunk_table_text(text: str, limit: int = 700) -> list[str]:
    """Split table text at row boundaries so tabs/rows are never merged."""
    lines = text.splitlines()
    chunks: list[str] = []
    buffer: list[str] = []
    size = 0
    for line in lines:
        if buffer and size + len(line) + 1 > limit:
            chunks.append("\n".join(buffer))
            buffer = []
            size = 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        chunks.append("\n".join(buffer))
    return chunks


def _chunk_record(record: AdapterRecord) -> list[AdapterRecord]:
    if not record.text.strip():
        return [record]
    if record.native_type == "table_body":
        texts = _chunk_table_text(record.text)
    else:
        bbox = record.bbox
        paragraph = {"text": record.text, "x0": bbox[0], "top": bbox[1], "x1": bbox[2], "bottom": bbox[3]}
        texts = [chunk["text"] for chunk in _chunk_paragraph(paragraph)]
    if len(texts) <= 1:
        return [record]
    bbox = record.bbox
    total = sum(len(text) for text in texts) or 1
    result: list[AdapterRecord] = []
    offset = 0
    for text in texts:
        length = len(text)
        start = bbox[1] + (bbox[3] - bbox[1]) * offset / total
        offset += length
        end = bbox[1] + (bbox[3] - bbox[1]) * offset / total
        chunk_bbox, valid = clean_bbox([bbox[0], start, bbox[2], end])
        result.append(
            AdapterRecord(
                native_type=record.native_type,
                text=text,
                bbox=chunk_bbox,
                bbox_invalid=record.bbox_invalid or not valid,
                section=record.section,
            )
        )
    return result


def records_from_middle_page(
    raw_page: Mapping[str, Any] | None,
    page_index: int,
    width: float = 0.0,
    height: float = 0.0,
) -> list[AdapterRecord]:
    """Convert one raw MinerU page into ordered adapter records."""
    if not raw_page:
        return []
    records: list[AdapterRecord] = []
    for block in raw_page.get("blocks", []):
        for raw_record in _block_records(block):
            records.extend(_chunk_record(raw_record))
    return records


def adapt_pages(
    records_by_page: Mapping[int, Sequence[AdapterRecord]],
    *,
    page_sizes: Mapping[int, tuple[float, float]],
    page_routes: Mapping[int, str],
    doc_title_page: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Final adaptation pass: sections, furniture, semantics, offsets."""
    pages_in_order = sorted(records_by_page)
    assign_sections([(page_index, list(records_by_page[page_index])) for page_index in pages_in_order], doc_title_page)
    warnings = {"furniture_moved": 0, "unknown_block_type": 0}
    pages: list[dict[str, Any]] = []
    for page_index in pages_in_order:
        ordered, moved = stabilise_furniture(records_by_page[page_index])
        warnings["furniture_moved"] += moved
        blocks: list[dict[str, Any]] = []
        for record in ordered:
            semantics = semantics_for(record.native_type, record.text)
            if semantics.unknown:
                warnings["unknown_block_type"] += 1
            block_type = semantics.block_type
            if (
                block_type == "body"
                and record.section == "references"
                and reference_like(record.text)
            ):
                block_type = "reference"
            indexed = indexed_for(block_type, record.text, record.section)
            blocks.append(
                {
                    "block_no": len(blocks),
                    "reading_order": len(blocks),
                    "kind": semantics.kind,
                    "block_type": block_type,
                    "bbox": list(record.bbox),
                    "text": record.text,
                    "section": record.section,
                    "indexed": indexed,
                    "char_start": 0,
                    "char_end": 0,
                }
            )
        page_text = finalise_page_text(blocks)
        width, height = page_sizes.get(page_index, (0.0, 0.0))
        route = page_routes.get(page_index, "native")
        pages.append(
            {
                "page_index": page_index,
                "width": float(width),
                "height": float(height),
                "rotation": 0,
                "text": page_text,
                "text_source": TEXT_SOURCE_BY_ROUTE.get(route, "mineru_native"),
                "blocks": blocks,
            }
        )
    return pages, warnings


def _rotation_records(path: pathlib.Path, page_index: int) -> list[AdapterRecord]:
    import pdfplumber

    with pdfplumber.open(str(path)) as pdf:
        page = pdf.pages[page_index]
        width = float(page.width)
        height = float(page.height)
        paragraphs = _lines_from_chars(page)
        return [
            AdapterRecord(
                "text",
                paragraph["text"],
                transform_bbox(
                    (paragraph["x0"], paragraph["top"], paragraph["x1"], paragraph["bottom"]),
                    width,
                    height,
                ),
            )
            for paragraph in paragraphs
        ]


def _page_rotation(page: Any) -> int:
    return int(page.get("/Rotate", 0) or 0) % 360


def _document_year(document: Mapping[str, Any], metadata: Mapping[str, Any]) -> int | None:
    # Original file metadata wins; MinerU's document timestamps only fill gaps
    # (design §4.1/§8.8).
    for value in (
        metadata.get("/CreationDate"),
        metadata.get("/ModDate"),
        document.get("created_at"),
        document.get("modified_at"),
    ):
        match = re.search(r"(19|20)\d{2}", str(value or ""))
        if match:
            return int(match.group(0))
    return None


def _sanitize_authors(values: Iterable[str]) -> list[str]:
    authors = []
    office_accounts = {"administrator", "admin", "user", "owner", "microsoft xymen", "microsoft office", "microsoft word"}
    for value in values:
        value = re.sub(r"\^.*$", "", value).strip(" {},;")
        if not value or len(value) > 120 or "。" in value or ":" in value or len(value.split()) > 8:
            continue
        if value.lower() in office_accounts:
            continue
        if re.search(
            r"\b(?:estimation|progress|study|research|method|analysis|model|surface|temperature|remote sensing|feedback)\b",
            value,
            re.I,
        ):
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


class _TierExecutor:
    """Reuse one MinerU parser per (tier, parse_mode); merge strictly by page_idx."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self._parsers: dict[tuple[str, str, bool], MinerUParser] = {}
        self.chunks: list[dict[str, Any]] = []
        self.document_metadata: dict[str, Any] = {}

    def _parser(self, tier: str, parse_mode: str, image_analysis: bool) -> MinerUParser:
        key = (tier, parse_mode, image_analysis)
        if key not in self._parsers:
            self._parsers[key] = MinerUParser(tier=tier, parse_mode=parse_mode, image_analysis=image_analysis)
        return self._parsers[key]

    def _call(
        self,
        tier: str,
        parse_mode: str,
        pages: Sequence[int],
        *,
        image_analysis: bool = False,
    ) -> _GroupResult:
        parser = self._parser(tier, parse_mode, image_analysis)
        started = time.perf_counter()
        try:
            result = parser.parse(self.path, page_range=page_range_for(pages))
        except InvalidRequestError as exc:
            code = str(getattr(exc, "code", ""))
            if code == "file_encrypted":
                raise PermissionError("encrypted") from exc
            if code == "file_corrupted":
                raise _MinerUCorrupted(str(exc)) from exc
            if code in {"page_range_invalid", "file_type_unsupported"}:
                raise _ImplementationError(str(exc)) from exc
            raise
        duration_ms = int((time.perf_counter() - started) * 1000)
        middle = result.to_dict()
        document = (middle.get("metadata") or {}).get("document") or {}
        if document and not self.document_metadata:
            self.document_metadata = dict(document)
        chunk_id = f"c{len(self.chunks)}"
        self.chunks.append(
            {
                "id": chunk_id,
                "pages": list(pages),
                "tier": tier,
                "parse_mode": parse_mode,
                "duration_ms": duration_ms,
            }
        )
        parsed: dict[int, dict[str, Any]] = {}
        for page in sorted(middle.get("pages", []), key=lambda item: int(item["page_idx"])):
            page_index = int(page["page_idx"])
            if page_index in parsed:
                raise RuntimeError(f"duplicate page_idx {page_index} in MinerU result")
            parsed[page_index] = page
        return _GroupResult(
            pages=parsed,
            chunk_id=chunk_id,
            tier=tier,
            parse_mode=parse_mode,
            requested_pages=tuple(pages),
        )

    def run_group(
        self,
        tier: str,
        parse_mode: str,
        pages: Sequence[int],
        all_pages: Sequence[int],
        *,
        image_analysis: bool = False,
    ) -> _GroupResult:
        ordered = sorted(set(int(page) for page in pages))
        try:
            return self._call(tier, parse_mode, ordered, image_analysis=image_analysis)
        except PermissionError:
            raise
        except _ImplementationError:
            raise
        except Exception:
            if (tier, parse_mode) == ("standard", "auto"):
                raise
            return self._retry_standard(ordered, all_pages)

    def _retry_standard(self, pages: Sequence[int], all_pages: Sequence[int]) -> _GroupResult:
        try:
            result = self._call("standard", "auto", pages)
            result.fallback = True
            return result
        except PermissionError:
            raise
        except _ImplementationError:
            raise
        except _MinerUCorrupted as exc:
            if set(pages) != set(all_pages):
                try:
                    result = self._call("standard", "auto", list(all_pages))
                except _MinerUCorrupted as retry_exc:
                    raise ValueError(f"corrupted: {retry_exc}") from retry_exc
                result.fallback = True
                result.whole_document = True
                return result
            raise ValueError(f"corrupted: {exc}") from exc
        except Exception:
            if set(pages) != set(all_pages):
                result = self._call("standard", "auto", list(all_pages))
                result.fallback = True
                result.whole_document = True
                return result
            raise

    def close(self) -> None:
        for parser in self._parsers.values():
            close = getattr(parser, "close", None)
            if callable(close):
                close()
        self._parsers.clear()


def _probe_pages(path: pathlib.Path, page_count: int) -> tuple[list[PageProbe], bool]:
    try:
        probes = probe_pdf(path)
    except ProbeFailed:
        return [], True
    if len(probes) != page_count:
        return [], True
    return probes, False


def _records_snapshot(
    raw_by_page: Mapping[int, dict[str, Any]],
    page_sizes: Mapping[int, tuple[float, float]],
    all_pages: Sequence[int],
) -> dict[int, list[AdapterRecord]]:
    records: dict[int, list[AdapterRecord]] = {}
    for page_index in all_pages:
        raw = raw_by_page.get(page_index)
        width, height = page_sizes[page_index]
        records[page_index] = records_from_middle_page(raw, page_index, width, height)
    assign_sections([(page_index, records[page_index]) for page_index in all_pages])
    return records


def _page_context(
    page_index: int,
    records: Mapping[int, list[AdapterRecord]],
    probes: Sequence[PageProbe],
    plan: RoutePlan | None,
) -> PageContext:
    page_records = records.get(page_index, [])
    section = page_records[0].section if page_records else None
    source_text = probes[page_index].text if page_index < len(probes) else ""
    classification = plan.page_classes[page_index] if plan and page_index < len(plan.page_classes) else None
    return PageContext(
        page_index=page_index,
        source_text=source_text,
        section=section,
        scan_like=bool(classification and classification.kind in {"scan", "sparse"}),
        sparse=bool(classification and classification.kind == "sparse"),
        large_visual=bool(classification and classification.large_visual),
    )


def _gate_blocks(records: Sequence[AdapterRecord]) -> list[GateBlock]:
    return [record.gate_block() for record in records]


def _evaluate_state(
    state: _PageState,
    records: Mapping[int, list[AdapterRecord]],
    probes: Sequence[PageProbe],
    plan: RoutePlan | None,
) -> None:
    if state.raw is None:
        return
    context = _page_context(state.page_index, records, probes, plan)
    evaluation = evaluate_page(_gate_blocks(records[state.page_index]), context)
    state.score = evaluation.score
    state.evaluation = evaluation
    for reason in evaluation.reasons:
        if reason not in state.reasons:
            state.reasons.append(reason)


def _merge_reasons(state: _PageState, reasons: Iterable[str]) -> None:
    for reason in reasons:
        if reason not in state.reasons:
            state.reasons.append(reason)


def _apply_candidate(
    state: _PageState,
    candidate: dict[str, Any],
    tier: str,
    route: str,
    trigger_reasons: Sequence[str],
    chunk_id: str,
    records: Mapping[int, list[AdapterRecord]],
    probes: Sequence[PageProbe],
    plan: RoutePlan | None,
    page_sizes: Mapping[int, tuple[float, float]],
    *,
    visual_batch: bool = False,
) -> bool:
    """Arbitrate one upgrade against the current best whole-page result."""
    candidate_records = records_from_middle_page(
        candidate, state.page_index, *page_sizes[state.page_index]
    )
    context = _page_context(state.page_index, records, probes, plan)
    evaluation = evaluate_page(_gate_blocks(candidate_records), context)
    current_score = state.score
    if current_score is None:
        state.raw = candidate
        state.tier = tier
        state.route = route
        state.score = evaluation.score
        state.evaluation = evaluation
        state.chunk_id = chunk_id
        return True
    decision = (
        arbitrate_visual_sample(current_score, evaluation.score, list(trigger_reasons))
        if visual_batch
        else arbitrate(current_score, evaluation.score, list(trigger_reasons))
    )
    if not decision.accepted:
        state.arbitration = decision.outcome
        if decision.outcome == "escalation_failed":
            _merge_reasons(state, ["escalation_failed"])
        return False
    state.raw = candidate
    state.tier = tier
    state.route = route
    state.score = evaluation.score
    state.evaluation = evaluation
    state.chunk_id = chunk_id
    state.arbitration = "kept_higher"
    return True


def _unverified_reasons(triggers: Iterable[str]) -> list[str]:
    reasons: list[str] = []
    trigger_set = set(triggers)
    if "empty_equation" in trigger_set:
        reasons.append("empty_equation_unverified")
    if trigger_set & {"table_caption_without_table", "empty_table", "visual_sample_table"}:
        reasons.append("table_unverified")
    if "order_violation" in trigger_set:
        reasons.append("order_unverified")
    if "bbox_invalid" in trigger_set:
        reasons.append("bbox_unverified")
    if "low_text_recall" in trigger_set or "escalation_failed" in trigger_set:
        reasons.append("escalation_failed")
    return reasons


_TRANSIENT_REASONS = frozenset(
    {
        "escalation_failed",
        "empty_equation_unverified",
        "table_unverified",
        "order_unverified",
        "bbox_unverified",
        "recall_warn",
    }
)


def _reconcile_final_reasons(state: _PageState) -> None:
    """Make reasons/quality match the finally accepted page, not an old candidate."""
    state.reasons = [reason for reason in state.reasons if reason not in _TRANSIENT_REASONS]
    if state.evaluation:
        _merge_reasons(state, state.evaluation.reasons)
        if state.evaluation.triggers:
            _merge_reasons(state, _unverified_reasons(state.evaluation.triggers))
            return
    if state.arbitration == "escalation_failed":
        state.arbitration = "kept_lower"


def _trim_chunks(chunks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(chunks) <= 32:
        return list(chunks)
    grouped: dict[tuple[str, str], list[int]] = {}
    for chunk in chunks:
        grouped.setdefault((str(chunk["tier"]), str(chunk["parse_mode"])), []).extend(chunk["pages"])
    return [
        {"id": f"c{index}", "pages": sorted(set(pages)), "tier": tier, "parse_mode": parse_mode}
        for index, ((tier, parse_mode), pages) in enumerate(grouped.items())
    ]


def _page_entry(state: _PageState) -> dict[str, Any]:
    reasons = [reason for reason in state.reasons if reason != "text_layer"]
    score = state.score
    return {
        "page_index": state.page_index,
        "route": state.route,
        "reasons": reasons[:6],
        "chunk_id": state.chunk_id,
        "recall": round(score.recall, 4) if score and score.recall is not None else None,
        "tables": score.tables if score else 0,
        "equations": score.equations if score else 0,
        "escalated_to": state.escalated_to,
        "arbitration": state.arbitration,
    }


def _parse_tiered(
    probes: list[PageProbe],
    probe_failed: bool,
    page_count: int,
    page_sizes: Mapping[int, tuple[float, float]],
    executor: _TierExecutor,
    *,
    force_standard: bool = False,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any], dict[str, int]]:
    all_pages = list(range(page_count))
    if force_standard:
        classes = initial_plan(probes).page_classes if probes and not probe_failed else ()
        plan = RoutePlan(
            "standard",
            tuple("standard" for _ in all_pages),
            (RouteGroup(tuple(all_pages), "standard", "auto"),),
            {},
            classes,
        )
        warnings: dict[str, int] = {"forced_standard": 1}
    elif probe_failed or not probes:
        plan = RoutePlan(
            "scan",
            tuple("ocr" for _ in all_pages),
            (RouteGroup(tuple(all_pages), "basic", "auto"),),
            {},
            (),
        )
        warnings = {"probe_failed": 1}
    else:
        plan = initial_plan(probes)
        warnings = {}
    raw_by_page: dict[int, dict[str, Any]] = {}
    chunk_ids: dict[int, str] = {}
    actual_tier: dict[int, str] = {}
    fallback_pages: set[int] = set()
    for group in plan.groups:
        result = executor.run_group(group.tier, group.parse_mode, list(group.pages), all_pages)
        if result.whole_document:
            # The engine already recovered the whole document with standard/auto.
            # Accept it atomically, keep any earlier per-group results, and stop
            # the remaining initial groups so no page is parsed or merged twice.
            for page_index, raw in result.pages.items():
                if page_index not in all_pages or page_index in raw_by_page:
                    continue
                raw_by_page[page_index] = raw
                chunk_ids[page_index] = result.chunk_id
                actual_tier[page_index] = result.tier
                fallback_pages.add(page_index)
            break
        for page_index, raw in result.pages.items():
            if page_index not in all_pages:
                continue
            if page_index in raw_by_page:
                raise RuntimeError(f"page {page_index} parsed twice in one document")
            raw_by_page[page_index] = raw
            chunk_ids[page_index] = result.chunk_id
            actual_tier[page_index] = result.tier
            if result.fallback:
                fallback_pages.add(page_index)

    routes = list(plan.page_routes) if plan.page_routes else ["native"] * page_count
    tier_by_page: dict[int, str] = {}
    for group in plan.groups:
        for page_index in group.pages:
            tier_by_page[page_index] = group.tier
            if group.tier == "basic" and routes[page_index] == "native":
                routes[page_index] = "structured"
    for page_index, tier in actual_tier.items():
        tier_by_page[page_index] = tier
        if tier == "standard":
            routes[page_index] = "standard"

    proceed = dict(raw_by_page)
    records = _records_snapshot(proceed, page_sizes, all_pages)
    states: dict[int, _PageState] = {}
    for page_index in all_pages:
        reason_list = list(plan.reasons.get(page_index, ()))
        if page_index in fallback_pages:
            reason_list.append("chunk_retry")
        if routes[page_index] == "unavailable":
            states[page_index] = _PageState(
                page_index, None, "", "unavailable", None, None, reason_list, None, None, None
            )
            continue
        raw = proceed.get(page_index)
        state = _PageState(
            page_index,
            raw,
            tier_by_page.get(page_index, "basic" if routes[page_index] == "ocr" else "flash"),
            routes[page_index],
            None,
            None,
            reason_list,
            None,
            None,
            chunk_ids.get(page_index),
        )
        states[page_index] = state
        if raw is not None:
            _evaluate_state(state, records, probes, plan if probes else None)

    # G4b: one or two cheap basic samples decide whether image tables exist.
    basic_cache: dict[int, dict[str, Any]] = {}
    basic_meta: dict[int, tuple[str, str, str, bool]] = {}
    whole_standard_cache: dict[int, dict[str, Any]] = {}
    whole_standard_chunk: str | None = None

    def remember_candidate_group(result: _GroupResult) -> None:
        nonlocal whole_standard_chunk
        for page_index, raw in result.pages.items():
            if page_index not in all_pages:
                continue
            basic_cache[page_index] = raw
            basic_meta[page_index] = (result.tier, result.parse_mode, result.chunk_id, result.fallback)
        if result.whole_document:
            whole_standard_cache.update(
                {page_index: raw for page_index, raw in result.pages.items() if page_index in all_pages}
            )
            whole_standard_chunk = result.chunk_id

    large_visual_areas = {
        page_index: probes[page_index].max_image_area
        for page_index in all_pages
        if probes
        and page_index < len(probes)
        and plan.page_classes[page_index].large_visual
        and plan.page_classes[page_index].kind == "text"
        and states[page_index].tier == "flash"
    }
    flash_tables = sum(state.score.nonempty_tables if state.score else 0 for state in states.values() if state.tier == "flash")
    g3_pages = [
        state.page_index
        for state in states.values()
        if state.evaluation
        and set(state.evaluation.reasons) & {"table_caption_without_table", "empty_table"}
    ]
    sample_pages = visual_sample_plan(
        large_visual_areas=large_visual_areas,
        flash_table_count=flash_tables,
        g3_trigger_pages=g3_pages,
    )
    visual_batch: list[int] = []
    sampled_pages: set[int] = set()
    sample_confirmed = False
    # Parse the sample pages in page order and stop at the first confirmation:
    # the remaining sample page (if any) is part of the escalated batch, so no
    # page is parsed twice and the batch stays one basic call.
    for sample_page in sample_pages:
        result = executor.run_group("basic", "txt", [sample_page], all_pages)
        remember_candidate_group(result)
        sampled_pages.add(sample_page)
        sample_raw = basic_cache.get(sample_page)
        sample_table_chars = (
            {
                sample_page: sum(
                    len(record.text)
                    for record in records_from_middle_page(
                        sample_raw, sample_page, *page_sizes[sample_page]
                    )
                    if record.native_type in {"table", "table_body"} and record.text.strip()
                )
            }
            if sample_raw is not None
            else {}
        )
        flash_by_page = {
            sample_page: states[sample_page].score.nonempty_tables if states[sample_page].score else 0
        }
        if visual_sample_confirms_tables(sample_table_chars, flash_by_page):
            sample_confirmed = True
            break
    if sample_confirmed:
        visual_batch = escalation_pages(large_visual_areas, page_count)
    else:
        for page_index in sampled_pages:
            state = states[page_index]
            if state.raw is not None and not (state.evaluation and state.evaluation.triggers):
                state.arbitration = "kept_lower"

    # Basic escalation for structural triggers and confirmed image tables.
    basic_pages = {
        state.page_index
        for state in states.values()
        if state.raw is not None
        and state.tier == "flash"
        and state.evaluation
        and state.evaluation.triggers
    }
    basic_pages.update(visual_batch)
    if basic_pages:
        widened = escalation_pages(basic_pages, page_count)
        flash_targets = [
            page_index
            for page_index in widened
            if page_index in states and states[page_index].tier == "flash" and states[page_index].raw is not None
        ]
        # A whole-document standard recovery already covers every page, so no
        # further basic group is needed; the candidate applies per target page.
        missing_targets = [
            page_index
            for page_index in flash_targets
            if page_index not in basic_cache and not whole_standard_cache
        ]
        if missing_targets:
            result = executor.run_group("basic", "txt", missing_targets, all_pages)
            remember_candidate_group(result)
        refreshed = _records_snapshot(
            {
                **proceed,
                **{page_index: basic_cache[page_index] for page_index in flash_targets if page_index in basic_cache},
            },
            page_sizes,
            all_pages,
        )
        for page_index in flash_targets:
            if page_index not in basic_cache:
                continue
            trigger_reasons = (
                list(states[page_index].evaluation.triggers) if states[page_index].evaluation else []
            )
            candidate_tier, _, candidate_chunk, candidate_fallback = basic_meta.get(
                page_index, ("basic", "txt", "", False)
            )
            candidate_route = "standard" if candidate_tier == "standard" else "structured"
            accepted = _apply_candidate(
                states[page_index],
                basic_cache[page_index],
                candidate_tier,
                candidate_route,
                trigger_reasons,
                candidate_chunk,
                refreshed,
                probes,
                plan if probes else None,
                page_sizes,
                visual_batch=page_index in visual_batch,
            )
            if accepted:
                proceed[page_index] = basic_cache[page_index]
                chunk_ids[page_index] = candidate_chunk
                if candidate_tier == "standard" and candidate_fallback:
                    _merge_reasons(states[page_index], ["chunk_retry"])
                    states[page_index].escalated_to = "standard"
                if page_index in visual_batch:
                    _merge_reasons(states[page_index], ["visual_sample_table"])

    # Re-evaluate every page against the current candidates before standard fallback.
    records = _records_snapshot(proceed, page_sizes, all_pages)
    for state in states.values():
        if state.raw is not None:
            _evaluate_state(state, records, probes, plan if probes else None)

    standard_pages: list[int] = []
    for state in states.values():
        if state.raw is None or state.tier == "standard":
            continue
        triggers = set(state.evaluation.triggers) if state.evaluation else set()
        if triggers:
            standard_pages.append(state.page_index)
        elif state.route == "ocr" and state.score and state.score.alnum_chars < PAGE_READABLE_ALNUM:
            standard_pages.append(state.page_index)
    standard_pages = sorted(set(standard_pages))
    if standard_pages:
        targets = list(range(page_count)) if len(standard_pages) > page_count * 0.5 else standard_pages
        targets = [page_index for page_index in targets if states[page_index].raw is not None]
        standard_cache: dict[int, dict[str, Any]] = {}
        standard_chunk: dict[int, str] = {}
        if whole_standard_cache:
            for page_index in standard_pages:
                if page_index in whole_standard_cache:
                    standard_cache[page_index] = whole_standard_cache[page_index]
                    standard_chunk[page_index] = whole_standard_chunk or ""
        elif targets:
            result: _GroupResult | None = None
            try:
                result = executor.run_group("standard", "auto", targets, all_pages)
            except (PermissionError, _ImplementationError):
                raise
            except Exception:
                # Keep the best lower-tier result; the final re-evaluation below
                # turns still-failing gates into *_unverified + partial.
                result = None
            if result is not None:
                standard_cache = {
                    page_index: raw
                    for page_index, raw in result.pages.items()
                    if page_index in all_pages
                }
                standard_chunk = {page_index: result.chunk_id for page_index in standard_cache}
        for page_index in standard_pages:
            state = states[page_index]
            candidate = standard_cache.get(page_index)
            if candidate is None:
                _merge_reasons(state, ["escalation_failed"])
                continue
            candidate_records = records_from_middle_page(candidate, page_index, *page_sizes[page_index])
            context = _page_context(page_index, records, probes, plan if probes else None)
            evaluation = evaluate_page(_gate_blocks(candidate_records), context)
            low_ocr = bool(
                state.route == "ocr"
                and state.score is not None
                and state.score.alnum_chars < PAGE_READABLE_ALNUM
            )
            decision = (
                arbitrate_unreadable(state.score, evaluation.score)
                if low_ocr and state.score is not None
                else arbitrate(state.score, evaluation.score, list(state.evaluation.triggers) if state.evaluation else [])
            )
            if decision.accepted:
                state.raw = candidate
                state.tier = "standard"
                state.route = "standard"
                state.score = evaluation.score
                state.evaluation = evaluation
                state.chunk_id = standard_chunk.get(page_index, "")
                state.arbitration = "kept_higher"
                state.escalated_to = "standard"
                proceed[page_index] = candidate
                chunk_ids[page_index] = state.chunk_id
            else:
                state.arbitration = decision.outcome
                if low_ocr:
                    state.raw = None
                    state.route = "unavailable"
                    _merge_reasons(state, ["ocr_low_text"])
                else:
                    triggers = set(state.evaluation.triggers) if state.evaluation else set()
                    _merge_reasons(state, _unverified_reasons(triggers) or ["escalation_failed"])

    # Missing non-blank pages get one last standard attempt; when a previous
    # basic group already recovered the whole document, reuse that result.
    missing = [
        page_index
        for page_index in all_pages
        if states[page_index].raw is None and states[page_index].route != "unavailable"
    ]
    if missing:
        missing_pages: dict[int, dict[str, Any]] = {}
        missing_chunk = ""
        if whole_standard_cache:
            missing_pages = {
                page_index: whole_standard_cache[page_index]
                for page_index in missing
                if page_index in whole_standard_cache
            }
            missing_chunk = whole_standard_chunk or ""
        else:
            result: _GroupResult | None = None
            try:
                result = executor.run_group("standard", "auto", missing, all_pages)
            except (PermissionError, _ImplementationError):
                raise
            except Exception:
                result = None
            if result is not None:
                missing_pages = {
                    page_index: raw
                    for page_index, raw in result.pages.items()
                    if page_index in all_pages
                }
                missing_chunk = result.chunk_id
        for page_index in missing:
            state = states[page_index]
            candidate = missing_pages.get(page_index)
            if candidate is None:
                state.route = "unavailable"
                _merge_reasons(state, ["page_unreadable"])
                continue
            state.raw = candidate
            state.tier = "standard"
            state.route = "standard"
            state.chunk_id = missing_chunk
            _merge_reasons(state, ["chunk_retry"])

    # Re-evaluate every accepted page from the final candidates and reconcile
    # transient reasons (a later tier that fully resolves a gate must not keep
    # escalation_failed; a gate that still fails must surface *_unverified).
    chosen_raw = {
        page_index: state.raw
        for page_index, state in states.items()
        if state.raw is not None
    }
    final_records = _records_snapshot(chosen_raw, page_sizes, all_pages)
    for state in states.values():
        if state.raw is None:
            continue
        _evaluate_state(state, final_records, probes, plan if probes else None)
        _reconcile_final_reasons(state)

    # Final adaptation and page-level readability adjustments.
    final_routes: dict[int, str] = {}
    for page_index in all_pages:
        state = states[page_index]
        final_routes[page_index] = state.route if state.raw is not None else "unavailable"

    pages, adapt_warnings = adapt_pages(
        final_records,
        page_sizes=page_sizes,
        page_routes=final_routes,
    )
    for page in pages:
        page_index = page["page_index"]
        if final_routes[page_index] != "unavailable" and not page["text"].strip():
            final_routes[page_index] = "unavailable"
            page["text_source"] = "unavailable"
            _merge_reasons(states[page_index], ["page_unreadable"])
    for page in pages:
        page["text_source"] = TEXT_SOURCE_BY_ROUTE.get(final_routes[page["page_index"]], "mineru_native")
        page_index = page["page_index"]
        if (
            final_routes[page_index] != "unavailable"
            and states[page_index].route == "ocr"
            and not readable_page(page["text_source"], page["blocks"])
        ):
            final_routes[page_index] = "unavailable"
            page["text_source"] = "unavailable"
            _merge_reasons(states[page_index], ["ocr_low_text"])

    final_route_list = [final_routes[page_index] for page_index in all_pages]
    final_pages = list(pages)

    from .fidelity import evaluate_fidelity

    fidelity = evaluate_fidelity(final_pages, probes, chosen_raw, final_route_list)

    counts = Counter(final_route_list)
    routing = {
        "version": ROUTING_VERSION,
        "probe_version": PROBE_VERSION,
        "mineru_version": _mineru_version(),
        "adapter_version": PARSER_VERSION,
        "document_route": finalise_document_route(final_route_list),
        "counts": {route: counts.get(route, 0) for route in ROUTE_VALUES},
        "page_routes": final_route_list,
        "chunks": _trim_chunks(executor.chunks),
        "pages": [],
        "warnings": {},
        "truncated": False,
        "fidelity": fidelity.as_dict(),
    }
    page_entries = []
    for page_index in all_pages:
        state = states[page_index]
        state.route = final_routes[page_index]
        entry = _page_entry(state)
        if entry["route"] == "native" and not entry["reasons"]:
            continue
        if entry["reasons"] == ["text_layer"]:
            continue
        page_entries.append(entry)
    if len(page_entries) > 200:
        page_entries = page_entries[:200]
        routing["truncated"] = True
    routing["pages"] = page_entries

    warning_counts = dict(warnings)
    for key, value in adapt_warnings.items():
        if value:
            warning_counts[key] = value
    visual_unverified = sum(
        1
        for page_index in large_visual_areas
        if page_index in final_records
        and not any(
            record.native_type in {"table", "table_body"} and record.text.strip()
            for record in final_records[page_index]
        )
    )
    if visual_unverified:
        warning_counts["visual_unverified"] = visual_unverified
    leaks = sum(reference_leaks(page["blocks"]) for page in final_pages)
    unresolved = {
        reason
        for state in states.values()
        for reason in state.reasons
        if reason in UNRESOLVED_REASONS
    }
    if leaks:
        unresolved.add("reference_leak")
        warning_counts["reference_leak"] = leaks
    if fidelity.status == "failed":
        unresolved.add("fidelity_failed")
    readable = sum(
        1
        for page in final_pages
        if readable_page(page["text_source"], page["blocks"])
    )
    readable_ratio = readable / page_count if page_count else 0.0
    routing["warnings"] = {key: value for key, value in sorted(warning_counts.items()) if value}
    quality = quality_for(readable_ratio, unresolved)
    return final_pages, final_route_list, routing, {"quality": quality, "text_layer_ratio": readable_ratio}


def _mineru_version() -> str:
    try:
        return importlib.metadata.version("mineru")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _parse_rotated(
    file_path: pathlib.Path,
    source_rotations: Mapping[int, int],
    page_count: int,
    page_sizes: Mapping[int, tuple[float, float]],
    executor: _TierExecutor,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any], dict[str, int]]:
    all_pages = list(range(page_count))
    records_by_page: dict[int, list[AdapterRecord]] = {}
    result = executor.run_group("standard", "ocr", all_pages, all_pages, image_analysis=True)
    raw_by_page = result.pages
    chunk_id = result.chunk_id
    for page_index in all_pages:
        raw = raw_by_page.get(page_index)
        records = records_from_middle_page(raw, page_index, *page_sizes[page_index]) if raw else []
        if not records and source_rotations.get(page_index, 0):
            records = _rotation_records(file_path, page_index)
        records_by_page[page_index] = records
    routes = {
        page_index: ("rotated" if records_by_page[page_index] else "unavailable")
        for page_index in all_pages
    }
    pages, adapt_warnings = adapt_pages(
        records_by_page,
        page_sizes=page_sizes,
        page_routes=routes,
    )
    for page in pages:
        if not page["text"].strip():
            page["text_source"] = "unavailable"
    final_routes = [
        routes[page["page_index"]] if page["text_source"] != "unavailable" else "unavailable"
        for page in pages
    ]
    counts = Counter(final_routes)
    routing = {
        "version": ROUTING_VERSION,
        "probe_version": PROBE_VERSION,
        "mineru_version": _mineru_version(),
        "adapter_version": PARSER_VERSION,
        "document_route": finalise_document_route(final_routes),
        "counts": {route: counts.get(route, 0) for route in ROUTE_VALUES},
        "page_routes": final_routes,
        "chunks": _trim_chunks(executor.chunks),
        "pages": [],
        "warnings": {key: value for key, value in adapt_warnings.items() if value},
        "truncated": False,
    }
    rotated_entries = [
        {
            "page_index": page["page_index"],
            "route": final_routes[page["page_index"]],
            "reasons": (
                (["rotated_document", "chunk_retry"] if result.fallback else ["rotated_document"])
                if final_routes[page["page_index"]] == "rotated"
                else ["page_unreadable"]
            ),
            "chunk_id": chunk_id,
            "recall": None,
            "tables": sum(1 for block in page["blocks"] if block["kind"] == "table"),
            "equations": sum(1 for block in page["blocks"] if block["block_type"] == "equation"),
            "escalated_to": None,
            "arbitration": None,
        }
        for page in pages
    ]
    if len(rotated_entries) > 200:
        rotated_entries = rotated_entries[:200]
        routing["truncated"] = True
    routing["pages"] = rotated_entries
    readable = sum(1 for page in pages if readable_page(page["text_source"], page["blocks"]))
    readable_ratio = readable / page_count if page_count else 0.0
    unresolved = {"page_unreadable"} if any(route == "unavailable" for route in final_routes) else set()
    quality = quality_for(readable_ratio, unresolved)
    return pages, final_routes, routing, {"quality": quality, "text_layer_ratio": readable_ratio}


def parse_pdf_file(path: str) -> dict[str, Any]:
    _configure_mineru_home()
    file_path = pathlib.Path(path)
    try:
        reader = PdfReader(str(file_path))
    except Exception as exc:  # noqa: BLE001 - pypdf raises many types
        raise ValueError(f"corrupted: {exc}") from exc
    if reader.is_encrypted:
        raise PermissionError("encrypted")
    metadata = reader.metadata or {}
    page_count = len(reader.pages)
    source_rotations = {index: _page_rotation(page) for index, page in enumerate(reader.pages)}
    page_sizes: dict[int, tuple[float, float]] = {}
    for index, page in enumerate(reader.pages):
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        if source_rotations.get(index, 0) in {90, 270}:
            width, height = height, width
        page_sizes[index] = (width, height)

    probes, probe_failed = _probe_pages(file_path, page_count) if page_count else ([], False)
    text_layer_ratio = 0.0
    if probes:
        text_pages = sum(1 for probe in probes if probe.char_count >= TEXT_ALNUM_MIN)
        text_layer_ratio = round(text_pages / len(probes), 4)

    parse_path = file_path
    temp_path: pathlib.Path | None = None
    if any(source_rotations.values()):
        handle = tempfile.NamedTemporaryFile(prefix="coscience-mineru-rot-", suffix=".pdf", delete=False)
        handle.close()
        temp_path = pathlib.Path(handle.name)
        try:
            normalise_rotated_pdf(file_path, temp_path)
            parse_path = temp_path
        except Exception as exc:  # noqa: BLE001
            temp_path.unlink(missing_ok=True)
            raise ValueError(f"rotated pages could not be normalised: {exc}") from exc

    executor = _TierExecutor(parse_path)
    try:
        if any(source_rotations.values()):
            pages, _routes, routing, info = _parse_rotated(
                file_path, source_rotations, page_count, page_sizes, executor
            )
        else:
            pages, _routes, routing, info = _parse_tiered(
                probes, probe_failed, page_count, page_sizes, executor
            )
            fast_fidelity = routing.get("fidelity") or {}
            if fast_fidelity.get("status") == "failed":
                standard_pages, standard_routes, standard_routing, standard_info = _parse_tiered(
                    probes, probe_failed, page_count, page_sizes, executor, force_standard=True
                )
                from .fidelity import choose_fidelity_candidate

                if choose_fidelity_candidate(fast_fidelity, standard_routing.get("fidelity") or {}) == "standard":
                    standard_routing.setdefault("fidelity", {})["fallback"] = "standard"
                    pages, _routes, routing, info = standard_pages, standard_routes, standard_routing, standard_info
    finally:
        executor.close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    document = executor.document_metadata
    metadata_title = str(metadata.get("/Title") or "").strip()
    first_page_raw = pages[0] if pages else None
    first_page_lines = [block["text"] for block in first_page_raw["blocks"]] if first_page_raw else []
    doc_title = _raw_doc_title(pages)
    layout_title = ""
    layout_authors: list[str] = []
    cjk_layout_authors: list[str] = []
    source_lines: list[dict[str, Any]] = []
    if page_count:
        import pdfplumber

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
    title = select_title(doc_title, layout_title, metadata_title, file_path.stem)
    if not cjk_layout_authors:
        cjk_layout_authors = _cjk_layout_authors(source_lines, title)

    metadata_authors = document.get("authors") or []
    if isinstance(metadata_authors, str):
        metadata_authors = _clean_authors(metadata_authors)
    pdf_metadata_authors = _clean_authors(str(metadata.get("/Author") or ""))
    block_authors = _page0_block_authors(pages)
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
    quality = info.get("quality") or ("no_text_layer" if not pages else "partial")
    return {
        "title": title,
        "authors": authors,
        "year": _document_year(document, metadata),
        "doi": doi,
        "page_count": page_count,
        "quality": quality,
        "text_layer_ratio": text_layer_ratio,
        "parser_name": PARSER_NAME,
        "parser_version": PARSER_VERSION,
        "raw_metadata": {"title": metadata_title, "authors": metadata_authors, "doi": doi},
        "source_rotations": {str(index): rotation for index, rotation in source_rotations.items() if rotation},
        "routing": routing,
        "pages": pages,
    }


def _raw_doc_title(pages: Sequence[Mapping[str, Any]]) -> str:
    if not pages:
        return ""
    for block in pages[0].get("blocks", []):
        if block.get("block_type") == "title" and str(block.get("text") or "").strip():
            return str(block["text"])
    return ""


def _page0_block_authors(pages: Sequence[Mapping[str, Any]]) -> list[str]:
    if not pages:
        return []
    blocks = pages[0].get("blocks", [])
    title_index = next(
        (index for index, block in enumerate(blocks) if block.get("block_type") == "title"),
        None,
    )
    if title_index is None:
        return []
    for block in blocks[title_index + 1 : title_index + 4]:
        text = str(block.get("text") or "").strip()
        if not text or block.get("block_type") not in {"body", "heading"}:
            continue
        if not text.isupper() and len(text) <= 120 and "。" not in text and _looks_like_authors(text):
            return _clean_authors(text)
    return []


def _raw_doc_title(pages: Sequence[Mapping[str, Any]]) -> str:
    if not pages:
        return ""
    for block in pages[0].get("blocks", []):
        if block.get("block_type") == "title" and str(block.get("text") or "").strip():
            return str(block["text"])
    return ""


def _page0_block_authors(pages: Sequence[Mapping[str, Any]]) -> list[str]:
    if not pages:
        return []
    blocks = pages[0].get("blocks", [])
    title_index = next(
        (index for index, block in enumerate(blocks) if block.get("block_type") == "title"),
        None,
    )
    if title_index is None:
        return []
    for block in blocks[title_index + 1 : title_index + 4]:
        text = str(block.get("text") or "").strip()
        if not text or block.get("block_type") not in {"body", "heading"}:
            continue
        if not text.isupper() and len(text) <= 120 and "。" not in text and _looks_like_authors(text):
            return _clean_authors(text)
    return []


def _page_quality(
    pages: Sequence[Mapping[str, Any]],
    routes: Sequence[str],
    routing: Mapping[str, Any],
    probe_failed: bool,
    text_layer_ratio: float,
) -> str:
    # The tiered/rotated path already computed quality; recompute only for an
    # empty or all-unavailable document so the public value stays consistent.
    if not pages:
        return "no_text_layer"
    if all(route == "unavailable" for route in routes):
        return "no_text_layer"
    page_count = len(pages)
    readable = sum(1 for page in pages if readable_page(str(page.get("text_source")), page.get("blocks", [])))
    ratio = readable / page_count if page_count else 0.0
    unresolved = {
        str(reason)
        for entry in routing.get("pages", [])
        for reason in entry.get("reasons", [])
        if reason in UNRESOLVED_REASONS
    }
    return quality_for(ratio, unresolved)
