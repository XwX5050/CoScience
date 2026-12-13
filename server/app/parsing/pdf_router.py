"""Pure per-page routing, quality gates and arbitration for tiered PDF parsing.

Thresholds, route names, reason codes and scoring rules follow
``docs/superpowers/specs/2026-12-11-tiered-pdf-parsing-design.md`` §5-7.
This module never parses a PDF and never touches a model.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .pdf_layout import EXCLUDED_SECTIONS
from .pdf_probe import PageProbe

ROUTING_VERSION = "tiered-1"

TEXT_ALNUM_MIN = 40
SCAN_IMAGE_AREA = 0.50
SCAN_EMPTY_IMAGE_AREA = 0.25
LARGE_VISUAL_AREA = 0.15
PAGE_READABLE_ALNUM = 50
SCAN_DOMINANT_RATIO = 0.50
TEXT_RECALL_MIN = 0.90
TEXT_RECALL_WARN = 0.95
TABLE_SAMPLE_MIN_CHARS = 200
VISUAL_ESCALATION_CAP = 8
MAX_CHUNKS_PER_DOC = 12

ROUTE_VALUES = ("native", "structured", "ocr", "standard", "rotated", "unavailable")
DOCUMENT_ROUTE_VALUES = ("native", "tiered", "scan", "rotated", "standard", "degraded")
REASON_CODES = frozenset(
    {
        "text_layer",
        "scan_page",
        "sparse_text",
        "blank_page",
        "rotated_document",
        "empty_equation",
        "table_caption_without_table",
        "empty_table",
        "uncaptioned_visual",
        "visual_sample_table",
        "low_text_recall",
        "recall_warn",
        "order_violation",
        "bbox_invalid",
        "chunk_retry",
        "escalation_failed",
        "ocr_low_text",
        "page_unreadable",
        "order_unverified",
        "bbox_unverified",
        "table_unverified",
        "empty_equation_unverified",
        "reference_leak",
        "unknown_block_type",
        "word_glue",
        "text_loss",
        "table_loss",
        "table_structure",
        "fidelity_failed",
        "geometry_unverified",
    }
)
UNRESOLVED_REASONS = frozenset(
    {
        "blank_page",
        "page_unreadable",
        "ocr_low_text",
        "order_unverified",
        "bbox_unverified",
        "empty_equation_unverified",
        "table_unverified",
        "reference_leak",
        "escalation_failed",
        "fidelity_failed",
    }
)

TABLE_NATIVE_TYPES = frozenset({"table", "table_body"})
EQUATION_NATIVE_TYPES = frozenset({"equation"})
REFERENCE_NATIVE_TYPES = frozenset({"ref_text"})
FURNITURE_NATIVE_TYPES = frozenset({"header", "footer", "page_number", "page_footnote"})
CAPTION_NATIVE_TYPES = frozenset(
    {"image_caption", "chart_caption", "table_caption", "image_footnote", "chart_footnote", "table_footnote"}
)
ORDER_BODY_NATIVE_TYPES = frozenset(
    {
        "text",
        "paragraph_title",
        "list",
        "index",
        "code",
        "code_body",
        "aside_text",
        "equation",
        "table",
        "table_body",
        "table_caption",
        "table_footnote",
        "image_caption",
        "image_footnote",
        "chart_caption",
        "chart_footnote",
    }
)
TABLE_CAPTION_TEXT = re.compile(r"^\s*(?:table|表)\s*\d+", re.I)
CAPTION_LABEL = re.compile(r"^(?:figure|fig\.?|chart|图|table|表)\s*\d+", re.I)
STRUCTURAL_TRIGGERS = frozenset(
    {
        "empty_equation",
        "table_caption_without_table",
        "empty_table",
        "uncaptioned_visual",
        "visual_sample_table",
        "order_violation",
        "bbox_invalid",
    }
)

CJK_RANGE = "\u4e00-\u9fff"


@dataclass(frozen=True)
class PageClassification:
    kind: Literal["text", "scan", "blank", "sparse"]
    large_visual: bool


def classify_probe(probe: PageProbe) -> PageClassification:
    """Classify one probe exactly as design §5.3 prescribes."""
    alnum = probe.char_count
    image_area = probe.max_image_area
    scan_like = alnum < TEXT_ALNUM_MIN and (
        image_area >= SCAN_IMAGE_AREA or (alnum == 0 and image_area >= SCAN_EMPTY_IMAGE_AREA)
    )
    if scan_like:
        kind: Literal["text", "scan", "blank", "sparse"] = "scan"
    elif alnum >= TEXT_ALNUM_MIN:
        kind = "text"
    elif image_area < SCAN_EMPTY_IMAGE_AREA:
        kind = "blank"
    else:
        kind = "sparse"
    return PageClassification(kind=kind, large_visual=image_area >= LARGE_VISUAL_AREA)


@dataclass(frozen=True)
class RouteGroup:
    pages: tuple[int, ...]
    tier: str
    parse_mode: str


@dataclass(frozen=True)
class RoutePlan:
    document_route: str
    page_routes: tuple[str, ...]
    groups: tuple[RouteGroup, ...]
    reasons: Mapping[int, tuple[str, ...]]
    page_classes: tuple[PageClassification, ...]
    scan_dominant: bool = False


def _groups_for(routes: Sequence[str]) -> list[RouteGroup]:
    groups: list[RouteGroup] = []
    current_route: str | None = None
    current_pages: list[int] = []
    for page_index, route in enumerate(routes):
        if route == "unavailable":
            if current_pages:
                groups.append(_group_for(current_pages, current_route or "native"))
                current_pages, current_route = [], None
            continue
        if route != current_route:
            if current_pages:
                groups.append(_group_for(current_pages, current_route or "native"))
            current_pages, current_route = [page_index], route
        else:
            current_pages.append(page_index)
    if current_pages:
        groups.append(_group_for(current_pages, current_route or "native"))
    return groups


def _group_for(pages: list[int], route: str) -> RouteGroup:
    if route == "native":
        return RouteGroup(tuple(pages), "flash", "txt")
    if route == "rotated":
        return RouteGroup(tuple(pages), "standard", "ocr")
    if route == "standard":
        return RouteGroup(tuple(pages), "standard", "auto")
    return RouteGroup(tuple(pages), "basic", "auto")


def initial_plan(probes: Sequence[PageProbe]) -> RoutePlan:
    """Build the pure initial route plan from per-page probes (design §6.2)."""
    page_count = len(probes)
    classes = tuple(classify_probe(probe) for probe in probes)
    if page_count == 0:
        return RoutePlan("native", (), (), {}, classes)
    if any(probe.rotation % 360 for probe in probes):
        routes = tuple("rotated" for _ in probes)
        return RoutePlan(
            "rotated",
            routes,
            (RouteGroup(tuple(range(page_count)), "standard", "ocr"),),
            {index: ("rotated_document",) for index in range(page_count)},
            classes,
        )

    scan_count = sum(1 for classification in classes if classification.kind == "scan")
    if scan_count / page_count > SCAN_DOMINANT_RATIO:
        routes = tuple("ocr" for _ in probes)
        return RoutePlan(
            "scan",
            routes,
            (RouteGroup(tuple(range(page_count)), "basic", "auto"),),
            {index: ("scan_page",) for index in range(page_count)},
            classes,
            scan_dominant=True,
        )

    routes: list[str] = []
    reasons: dict[int, tuple[str, ...]] = {}
    for probe, classification in zip(probes, classes, strict=True):
        if classification.kind == "scan":
            routes.append("ocr")
            reasons[probe.page_index] = ("scan_page",)
        elif classification.kind == "sparse":
            routes.append("ocr")
            reasons[probe.page_index] = ("sparse_text",)
        elif classification.kind == "blank":
            routes.append("unavailable")
            reasons[probe.page_index] = ("blank_page",)
        else:
            routes.append("native")
            reasons[probe.page_index] = ("text_layer",)

    groups = _groups_for(routes)
    if len(groups) > MAX_CHUNKS_PER_DOC:
        merged_pages = [index for index, route in enumerate(routes) if route != "unavailable"]
        if merged_pages:
            parse_mode = "auto" if any(routes[index] == "ocr" for index in merged_pages) else "txt"
            groups = [RouteGroup(tuple(merged_pages), "basic", parse_mode)]
    document_route = "native"
    if not any(route != "unavailable" for route in routes):
        document_route = "degraded"
    elif any(route != "native" for route in routes):
        document_route = "tiered"
    return RoutePlan(document_route, tuple(routes), tuple(groups), reasons, classes)


def finalise_document_route(routes: Sequence[str]) -> str:
    """Recompute the document route after arbitration (design §6.2 rule 6)."""
    if not routes:
        return "native"
    if any(route == "unavailable" for route in routes):
        return "degraded"
    if all(route == "native" for route in routes):
        return "native"
    if all(route == "standard" for route in routes):
        return "standard"
    if all(route == "rotated" for route in routes):
        return "rotated"
    if all(route in {"ocr", "standard"} for route in routes) and any(route == "ocr" for route in routes):
        return "scan"
    return "tiered"


def escalation_pages(pages: Iterable[int], page_count: int, cap: int = VISUAL_ESCALATION_CAP) -> list[int]:
    """Pages to re-parse with basic; an oversized set widens to the whole document."""
    unique = sorted({page for page in pages if 0 <= page < page_count})
    if not unique:
        return []
    if len(unique) > cap or len(unique) > page_count * 0.5:
        return list(range(page_count))
    return unique


def page_range_for(pages: Sequence[int]) -> str:
    """Format 0-based page indexes as the 1-based MinerU ``page_range``."""
    from docvortex.document.page_range import format_page_range

    return format_page_range(page + 1 for page in pages)


def visual_sample_plan(
    *,
    large_visual_areas: Mapping[int, float],
    flash_table_count: int,
    g3_trigger_pages: Sequence[int],
) -> tuple[int, ...]:
    """Choose the 1-2 basic samples used to decide image-table escalation (§7.4)."""
    if flash_table_count > 0 or g3_trigger_pages or len(large_visual_areas) < 2:
        return ()
    first_page = min(large_visual_areas)
    sample = [first_page]
    largest = max(large_visual_areas, key=lambda page: (large_visual_areas[page], -page))
    if largest != first_page:
        sample.append(largest)
    return tuple(sample)


def visual_sample_confirms_tables(
    sample_table_chars: Mapping[int, int],
    flash_tables_by_page: Mapping[int, int],
) -> bool:
    """True when a sample page gained a table that flash did not already have."""
    return any(
        chars >= TABLE_SAMPLE_MIN_CHARS and flash_tables_by_page.get(page, 0) == 0
        for page, chars in sample_table_chars.items()
    )


@dataclass(frozen=True)
class GateBlock:
    native_type: str
    text: str
    bbox: tuple[float, float, float, float] | None = None
    bbox_invalid: bool = False


@dataclass(frozen=True)
class PageContext:
    page_index: int
    source_text: str = ""
    section: str | None = None
    scan_like: bool = False
    sparse: bool = False
    rotated: bool = False
    large_visual: bool = False
    route: str = "native"


@dataclass(frozen=True)
class PageScore:
    recall: float | None
    body_chars: int
    table_chars: int
    equation_chars: int
    caption_chars: int
    content_chars: int
    order_violations: int
    bbox_invalid: int
    tables: int
    nonempty_tables: int
    equations: int
    nonempty_equations: int
    alnum_chars: int


@dataclass(frozen=True)
class GateEvaluation:
    reasons: tuple[str, ...]
    triggers: frozenset[str]
    recall: float | None
    score: PageScore
    next_route: str | None


def _alnum_count(text: str) -> int:
    return sum(1 for char in text if char.isalnum())


def _recall_tokens(text: str) -> set[str]:
    normalised = unicodedata.normalize("NFKC", text)
    tokens = {match.group(0).lower() for match in re.finditer(r"[A-Za-z]{3,}", normalised)}
    tokens.update(re.findall(r"\d{2,}", normalised))
    for run in re.findall(f"[{CJK_RANGE}]+", normalised):
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _recall_haystack(text: str) -> str:
    normalised = unicodedata.normalize("NFKC", text).lower()
    return "".join(char for char in normalised if char.isalnum())


def text_recall(source_text: str, page_text: str) -> float | None:
    """G1 token recall; ``None`` when the source page has fewer than 20 tokens."""
    tokens = _recall_tokens(source_text)
    if len(tokens) < 20:
        return None
    haystack = _recall_haystack(page_text)
    if not haystack:
        return 0.0
    return sum(1 for token in tokens if token in haystack) / len(tokens)


def _vertical_overlap(left: tuple[float, float, float, float], right: tuple[float, float, float, float]) -> float:
    overlap = min(left[3], right[3]) - max(left[1], right[1])
    height = min(left[3] - left[1], right[3] - right[1])
    if overlap <= 0 or height <= 0:
        return 0.0
    return overlap / height


def count_order_violations(blocks: Sequence[GateBlock], *, excluded: bool = False) -> int:
    """Count the three G6 order violations without ever re-sorting blocks."""
    if excluded:
        return 0
    body = [block for block in blocks if block.native_type in ORDER_BODY_NATIVE_TYPES and block.bbox]
    left = [block for block in body if block.bbox and block.bbox[2] < 0.55]
    right = [block for block in body if block.bbox and block.bbox[0] > 0.45]
    if len(left) < 2 or len(right) < 2:
        return 0

    def column(block: GateBlock) -> str | None:
        assert block.bbox is not None
        if block.bbox[2] < 0.55:
            return "left"
        if block.bbox[0] > 0.45:
            return "right"
        return None

    violations = 0
    bands: dict[int, list[str]] = {}
    for block in body:
        assert block.bbox is not None
        column_name = column(block)
        if column_name is None:
            continue
        band = round(((block.bbox[1] + block.bbox[3]) / 2) / 0.04)
        bands.setdefault(band, []).append(column_name)
    for entries in bands.values():
        first_left = next((index for index, entry in enumerate(entries) if entry == "left"), None)
        first_right = next((index for index, entry in enumerate(entries) if entry == "right"), None)
        if first_left is not None and first_right is not None and first_right < first_left:
            violations += 1

    for previous, current in zip(body, body[1:], strict=False):
        if previous.bbox is None or current.bbox is None:
            continue
        if column(previous) == "right" and column(current) == "left":
            if _vertical_overlap(previous.bbox, current.bbox) > 0.5:
                violations += 1

    for name in ("left", "right"):
        column_blocks = [block for block in body if column(block) == name]
        for previous, current in zip(column_blocks, column_blocks[1:], strict=False):
            assert previous.bbox is not None and current.bbox is not None
            if current.bbox[1] < previous.bbox[1] - 0.02:
                violations += 1
    return violations


def score_page(blocks: Sequence[GateBlock], context: PageContext) -> PageScore:
    body_chars = table_chars = equation_chars = caption_chars = alnum_chars = 0
    tables = nonempty_tables = equations = nonempty_equations = 0
    page_texts: list[str] = []
    for block in blocks:
        text = block.text
        if text.strip():
            page_texts.append(text)
            alnum_chars += _alnum_count(text)
        if block.native_type in TABLE_NATIVE_TYPES:
            tables += 1
            if text.strip():
                nonempty_tables += 1
                table_chars += len(text)
        elif block.native_type in EQUATION_NATIVE_TYPES:
            equations += 1
            if text.strip():
                nonempty_equations += 1
                equation_chars += len(text)
        elif block.native_type in REFERENCE_NATIVE_TYPES or block.native_type in FURNITURE_NATIVE_TYPES:
            continue
        elif block.native_type in CAPTION_NATIVE_TYPES:
            caption_chars += len(text)
            body_chars += len(text)
        else:
            body_chars += len(text)
    recall = None
    if _g1_applicable(blocks, context):
        recall = text_recall(context.source_text, "\n".join(page_texts))
    excluded = context.scan_like or context.sparse or context.rotated
    return PageScore(
        recall=recall,
        body_chars=body_chars,
        table_chars=table_chars,
        equation_chars=equation_chars,
        caption_chars=caption_chars,
        content_chars=body_chars + table_chars + equation_chars,
        order_violations=count_order_violations(blocks, excluded=excluded),
        bbox_invalid=sum(1 for block in blocks if block.bbox_invalid or not _valid_bbox(block.bbox)),
        tables=tables,
        nonempty_tables=nonempty_tables,
        equations=equations,
        nonempty_equations=nonempty_equations,
        alnum_chars=alnum_chars,
    )


def _valid_bbox(bbox: tuple[float, float, float, float] | None) -> bool:
    if bbox is None or len(bbox) != 4:
        return False
    x0, y0, x1, y1 = bbox
    values = (x0, y0, x1, y1)
    if any(not math.isfinite(value) for value in values):
        return False
    return 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0


def _g1_applicable(blocks: Sequence[GateBlock], context: PageContext) -> bool:
    if context.scan_like or context.sparse or context.rotated:
        return False
    if context.section in EXCLUDED_SECTIONS:
        return False
    if any(block.native_type in EQUATION_NATIVE_TYPES for block in blocks):
        return False
    if any(block.native_type in TABLE_NATIVE_TYPES or _is_table_caption(block) for block in blocks):
        return False
    return True


def _is_table_caption(block: GateBlock) -> bool:
    if block.native_type == "table_caption":
        return True
    if block.native_type in {"text", "image_caption", "chart_caption"}:
        return len(block.text) <= 300 and bool(TABLE_CAPTION_TEXT.match(block.text))
    return False


def _near(
    left: tuple[float, float, float, float] | None,
    right: tuple[float, float, float, float] | None,
    margin: float = 0.06,
) -> bool:
    if left is None or right is None:
        return False
    return (
        left[0] <= right[2] + margin
        and right[0] <= left[2] + margin
        and left[1] <= right[3] + margin
        and right[1] <= left[3] + margin
    )


def _table_gate_reason(blocks: Sequence[GateBlock]) -> str | None:
    tables = [block for block in blocks if block.native_type in TABLE_NATIVE_TYPES]
    captions = [block for block in blocks if _is_table_caption(block)]
    if any(not block.text.strip() for block in tables):
        return "empty_table"
    if captions and not tables:
        return "table_caption_without_table"
    if captions and len(tables) == 1 and not any(_near(caption.bbox, tables[0].bbox) for caption in captions):
        return "table_caption_without_table"
    return None


def evaluate_page(blocks: Sequence[GateBlock], context: PageContext) -> GateEvaluation:
    """Evaluate G1-G4, G6 and G7 for one page and return ordered reason codes."""
    score = score_page(blocks, context)
    reasons: list[str] = []

    if any(block.native_type in EQUATION_NATIVE_TYPES and not block.text.strip() for block in blocks):
        reasons.append("empty_equation")

    table_reason = _table_gate_reason(blocks)
    if table_reason:
        reasons.append(table_reason)

    if (
        context.large_visual
        and not context.scan_like
        and not context.sparse
        and not context.rotated
        and not any(block.native_type in TABLE_NATIVE_TYPES and block.text.strip() for block in blocks)
    ):
        labelled_caption = any(
            block.native_type in CAPTION_NATIVE_TYPES and CAPTION_LABEL.match(block.text.strip()) for block in blocks
        ) or any(CAPTION_LABEL.match(block.text.strip()) for block in blocks if block.native_type in {"text", "table_caption"})
        if not labelled_caption:
            reasons.append("uncaptioned_visual")

    if score.order_violations > 0:
        reasons.append("order_violation")
    if score.bbox_invalid > 0:
        reasons.append("bbox_invalid")

    if score.recall is not None:
        if score.recall < TEXT_RECALL_MIN:
            reasons.append("low_text_recall")
        elif score.recall < TEXT_RECALL_WARN:
            reasons.append("recall_warn")

    triggers = frozenset(reason for reason in reasons if reason in STRUCTURAL_TRIGGERS or reason == "low_text_recall")
    next_route = "structured" if triggers else None
    return GateEvaluation(tuple(reasons), triggers, score.recall, score, next_route)


@dataclass(frozen=True)
class Arbitration:
    accepted: bool
    outcome: Literal["kept_higher", "kept_lower", "escalation_failed"]


def _trigger_satisfied(triggers: frozenset[str], original: PageScore, upgraded: PageScore) -> bool:
    if "empty_equation" in triggers:
        # G2 can also be resolved by reclassification: flash sometimes swallows a
        # prose line into an empty equation, and basic correctly returns it as a
        # text block.  Accept that only when no empty equation remains and the
        # page gained content; otherwise the placeholder must stay for diagnostics.
        recovered = upgraded.equations == upgraded.nonempty_equations and upgraded.content_chars > original.content_chars
        improved = (
            upgraded.nonempty_equations > original.nonempty_equations
            or upgraded.equation_chars > original.equation_chars
        )
        if not (recovered or improved):
            return False
    if triggers & {"table_caption_without_table", "empty_table", "visual_sample_table"}:
        if upgraded.nonempty_tables <= original.nonempty_tables and upgraded.table_chars <= original.table_chars:
            return False
    if "uncaptioned_visual" in triggers:
        if upgraded.nonempty_tables <= 0 and upgraded.caption_chars <= original.caption_chars:
            return False
    if "order_violation" in triggers and upgraded.order_violations >= original.order_violations > 0:
        return False
    if "bbox_invalid" in triggers and upgraded.bbox_invalid >= original.bbox_invalid > 0:
        return False
    return True


def arbitrate(original: PageScore, upgraded: PageScore, reasons: Sequence[str]) -> Arbitration:
    """Choose one whole-page result per design §7.8 (never splice tiers)."""
    trigger_set = frozenset(reasons)
    structural = trigger_set & STRUCTURAL_TRIGGERS
    if structural:
        if not _trigger_satisfied(structural, original, upgraded):
            return Arbitration(False, "escalation_failed")
        if upgraded.recall is not None:
            floor = TEXT_RECALL_MIN
            if original.recall is not None:
                floor = max(floor, original.recall - 0.02)
            if upgraded.recall < floor:
                return Arbitration(False, "escalation_failed")
        if upgraded.content_chars < original.content_chars * 0.95:
            return Arbitration(False, "escalation_failed")
        if upgraded.order_violations > original.order_violations:
            return Arbitration(False, "escalation_failed")
        if upgraded.bbox_invalid > original.bbox_invalid:
            return Arbitration(False, "escalation_failed")
        return Arbitration(True, "kept_higher")

    if original.recall is None or upgraded.recall is None:
        table_gain = (
            upgraded.nonempty_tables > original.nonempty_tables
            or upgraded.table_chars > original.table_chars + 20
        )
        if (
            upgraded.recall is None
            and table_gain
            and upgraded.content_chars >= original.content_chars * 0.95
            and upgraded.order_violations <= original.order_violations
            and upgraded.bbox_invalid <= original.bbox_invalid
        ):
            return Arbitration(True, "kept_higher")
        return Arbitration(False, "kept_lower")
    improved = upgraded.recall >= original.recall + 0.01 or (
        original.recall < TEXT_RECALL_MIN and upgraded.recall >= TEXT_RECALL_MIN
    )
    if not improved:
        return Arbitration(False, "kept_lower")
    if upgraded.order_violations > original.order_violations or upgraded.bbox_invalid > original.bbox_invalid:
        return Arbitration(False, "kept_lower")
    if upgraded.content_chars < original.content_chars * 0.95:
        return Arbitration(False, "kept_lower")
    return Arbitration(True, "kept_higher")


def arbitrate_visual_sample(
    original: PageScore,
    upgraded: PageScore,
    page_triggers: Sequence[str],
) -> Arbitration:
    """Arbitrate a page basic parsed only because the visual sample escalated it.

    ``visual_sample_table`` is a document-level calibration marker, not a page
    gate: when the upgrade gained no table the page keeps the cheaper result
    with ``kept_lower`` instead of reporting ``escalation_failed`` and paying for
    an unnecessary standard retry (design §7.4/§7.8). A real table gain is
    still arbitrated as a structural upgrade.
    """
    triggers = list(page_triggers)
    if upgraded.nonempty_tables > original.nonempty_tables or upgraded.table_chars > original.table_chars:
        triggers.append("visual_sample_table")
    elif not triggers:
        return Arbitration(False, "kept_lower")
    return arbitrate(original, upgraded, triggers)


def arbitrate_unreadable(original: PageScore, upgraded: PageScore) -> Arbitration:
    """Standard replacement rule for an OCR page that stayed below the readable floor."""
    if upgraded.alnum_chars < PAGE_READABLE_ALNUM:
        return Arbitration(False, "kept_lower")
    if upgraded.content_chars < original.content_chars * 0.95:
        return Arbitration(False, "kept_lower")
    if upgraded.alnum_chars <= original.alnum_chars:
        return Arbitration(False, "kept_lower")
    return Arbitration(True, "kept_higher")


def readable_page(text_source: str, blocks: Sequence[Mapping[str, Any]]) -> bool:
    if text_source == "unavailable":
        return False
    alnum = sum(_alnum_count(str(block.get("text") or "")) for block in blocks)
    return alnum >= PAGE_READABLE_ALNUM


def quality_for(readable_ratio: float, unresolved: Iterable[str]) -> str:
    if readable_ratio >= 0.9:
        return "partial" if set(unresolved) else "good"
    if readable_ratio >= 0.5:
        return "partial"
    if readable_ratio > 0:
        return "low"
    return "no_text_layer"


def reference_leaks(blocks: Sequence[Mapping[str, Any]]) -> int:
    """Blocks that stayed indexed inside a references section (must be 0)."""
    return sum(
        1
        for block in blocks
        if block.get("section") == "references" and bool(block.get("indexed")) and str(block.get("text") or "").strip()
    )


__all__ = [
    "Arbitration",
    "GateBlock",
    "GateEvaluation",
    "PageClassification",
    "PageContext",
    "PageScore",
    "RouteGroup",
    "RoutePlan",
    "arbitrate",
    "arbitrate_unreadable",
    "arbitrate_visual_sample",
    "classify_probe",
    "count_order_violations",
    "escalation_pages",
    "evaluate_page",
    "finalise_document_route",
    "initial_plan",
    "page_range_for",
    "quality_for",
    "readable_page",
    "reference_leaks",
    "score_page",
    "text_recall",
    "visual_sample_confirms_tables",
    "visual_sample_plan",
]
