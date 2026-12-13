"""Original-text fidelity gates for the tiered parser (FIDELITY37).

Only table captions and real table bodies are table-fidelity inputs; a normal
figure's pixels are the PDF viewer's responsibility. Formula blocks are removed
from the text comparison instead of disabling the whole page.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .pdf_probe import PageProbe
from .pdf_router import TABLE_CAPTION_TEXT
from .table_text import html_table_rows, html_table_text, looks_like_table_body

MIN_SOURCE_WORDS = 20
MIN_SOURCE_TOKENS = 30
MIN_WORD_BOUNDARY = 0.98
MIN_TEXT_RECALL = 0.97
MIN_TABLE_RECALL = 0.98
MIN_TABLE_SHAPE = 0.80
NOISE_RATIO = 0.01
MIN_NOISE_TOKENS = 3
MAX_METRIC_PAGES = 200
LINE_HYPHENS = "-\u2010\u2011\u2012\u2013\u2043"

_WORD = re.compile(r"[A-Za-z]{3,}")
_TOKEN = re.compile(r"[a-z0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_FUNCTION_WORDS = frozenset(
    "a an the is are was were be been being am of to in on at for with by from as and or not no but if then "
    "than so that this these those it its their they we you he she his her our your can may must should would "
    "could will has have had do does did".split()
)
_TAG = re.compile(r"<[^>]+>")
_SENTENCE_END = re.compile(r"[。！？!?]|\.(?:\s|$)")
_LATEX = re.compile(r"\\[A-Za-z]+|\\begin\{|\\frac|\\sum|\\int|\\sqrt")
_SPACE = re.compile(r"\s+")
_MATH_CHARS = set("=+-*/^_{}[]()<>≤≥∑∫√±×÷")
_INLINE_FORMULA = re.compile(r"\\[A-Za-z]+\s*\{[^{}]*\}|\\[A-Za-z]+|[_^]\s*\{[^{}]*\}")
_LINE_HYPHEN_SPLIT = re.compile(rf"(\w)[{re.escape(LINE_HYPHENS)}]\s*\r?\n\s*(\w)")


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _TAG.sub(" ", value)
    if isinstance(value, list):
        return "\n".join(part for part in (_plain(item) for item in value) if part)
    if isinstance(value, dict):
        return _plain(value.get("content"))
    return ""


def _normalise(text: str) -> str:
    out = unicodedata.normalize("NFKC", text or "")
    # PDFium marks a soft hyphen inside a split word with U+FFFE/U+FFFF.
    out = out.replace("\u00ad", "").replace("\ufffe", "").replace("\uffff", "")
    # Join hyphenated words only when the hyphen ends a line: ASCII hyphen plus
    # the Unicode hyphens seen in real Chinese/English PDFs.  Mid-line
    # compounds such as "state-of-the-art" are preserved.
    out = _LINE_HYPHEN_SPLIT.sub(r"\1\2", out)
    return _SPACE.sub(" ", out).strip()


def _words(text: str) -> list[str]:
    return [match.group(0).lower() for match in _WORD.finditer(_normalise(text))]


def _has_prose_outside_spans(text: str) -> bool:
    """Any CJK text, function word, or long word means prose remains."""
    if _CJK_CHAR.search(text):
        return True
    for match in re.finditer(r"[A-Za-z]+", text):
        if match.group(0).lower() in _FUNCTION_WORDS:
            return True
    return bool(_words(text))


def _line_tokens(text: str) -> list[str]:
    """Token list for line-level loss checks; CJK characters count individually."""
    return [*_tokens(text), *_CJK_CHAR.findall(text or "")]


def _tokens(text: str) -> list[str]:
    normalised = _normalise(text).lower()
    tokens = _TOKEN.findall(normalised)
    for run in _CJK.findall(normalised):
        tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _subtract(tokens: Sequence[str], remove: Sequence[str]) -> list[str]:
    remaining = Counter(tokens)
    remaining.subtract(Counter(remove))
    result: list[str] = []
    for token, count in remaining.items():
        if count > 0:
            result.extend([token] * count)
    return result


def _looks_like_formula(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if _SENTENCE_END.search(stripped) and len(_words(stripped)) >= 5:
        return False
    if _LATEX.search(stripped):
        return True
    symbols = sum(1 for char in stripped if char in _MATH_CHARS)
    return symbols / max(1, len(stripped)) > 0.12


def _is_formula_block(block: Mapping[str, Any]) -> bool:
    return block.get("block_type") == "equation" and _looks_like_formula(str(block.get("text") or ""))


def _formula_text(blocks: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(str(block.get("text") or "") for block in blocks if _is_formula_block(block))


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def word_boundary_ratio(source: str, parsed: str, formula: str = "") -> float | None:
    source_words = _subtract(_words(source), _words(formula))
    if len(source_words) < MIN_SOURCE_WORDS:
        return None
    parsed_words = set(_words(parsed))
    return sum(1 for word in source_words if word in parsed_words) / len(source_words)


def text_recall(source: str, parsed: str, formula: str = "") -> float | None:
    source_tokens = _subtract(_tokens(source), _tokens(formula))
    if len(source_tokens) < MIN_SOURCE_TOKENS:
        return None
    parsed_tokens = _tokens(parsed)
    if not parsed_tokens:
        return 0.0
    haystack = "".join(parsed_tokens)
    return sum(1 for token in source_tokens if token in haystack) / len(source_tokens)


_SUPERSCRIPT_TOKEN = re.compile(r"([a-z]{2,})(\d+)")


def _covered_by_parsed_run(token: str, parsed_lines: Sequence[Sequence[str]]) -> bool:
    """True when one parsed block splits a name/superscript token into its parts.

    PDF text often emits ``Surname1`` while the parser emits ``Surname 1``.
    Only the exact name token followed by its exact digit token inside one
    parsed block matches, so an unrelated number, a partial or letter-level
    concatenation, or a pair borrowed across blocks stays missing.
    """
    match = _SUPERSCRIPT_TOKEN.fullmatch(token)
    if match is None:
        return False
    name, digits = match.groups()
    for tokens in parsed_lines:
        for left, right in zip(tokens, tokens[1:], strict=False):
            if left == name and right == digits:
                return True
    return False


def _missing_examples(source: str, body_texts: Sequence[str], formula: str) -> tuple[list[str], int]:
    parsed_token_lines = [_line_tokens(text) for text in body_texts if text.strip()]
    parsed_lines = [set(tokens) for tokens in parsed_token_lines]
    all_parsed = set().union(*parsed_lines) if parsed_lines else set()
    formula_tokens = _line_tokens(formula)
    examples: list[str] = []
    total_missing = 0
    for line in (source or "").splitlines():
        line_tokens = _subtract(_line_tokens(line), formula_tokens)
        if len(line_tokens) < 2:
            continue
        unique = set(line_tokens)
        missing = [
            token
            for token in line_tokens
            if token not in all_parsed and not _covered_by_parsed_run(token, parsed_token_lines)
        ]
        if len(missing) / len(line_tokens) < 0.40:
            continue
        # A line that is mostly present in one parsed block is a reflow/OCR
        # boundary difference, not a lost sentence.
        best_overlap = max((len(unique & parsed) / len(unique) for parsed in parsed_lines), default=0.0)
        if best_overlap >= 0.60:
            continue
        total_missing += len(missing)
        examples.append(" ".join(missing[:8]))
    return examples[:5], total_missing


def _table_value(value: Any) -> tuple[str, tuple[tuple[str, ...], ...], bool]:
    """Return (text, cell rows, has_html_columns) for one raw table body."""
    if isinstance(value, str) and "<table" in value.lower():
        raw_rows = html_table_rows(value)
        rows = tuple(tuple(cell for cell in row) for row in raw_rows)
        text = "\n".join("\t".join(row) for row in raw_rows)
        return text, rows, bool(rows)
    text = _plain(value).strip()
    rows = tuple((line.strip(),) for line in text.splitlines() if line.strip())
    return text, rows, False


def _expected_tables(raw_page: Mapping[str, Any]) -> tuple[ExpectedTable, ...]:
    tables: list[ExpectedTable] = []
    for block in raw_page.get("blocks") or []:
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        parent_bbox = _valid_region(block.get("bbox"))
        if block_type == "table":
            content = block.get("content")
            if isinstance(content, str):
                text, rows, has_html = _table_value(content)
                if text.strip():
                    tables.append(ExpectedTable(text, rows, has_html, parent_bbox))
                continue
            for child in _raw_children(block):
                if child.get("type") != "table_body":
                    continue
                text, rows, has_html = _table_value(child.get("content"))
                if not text.strip():
                    continue
                anchor = _valid_region(child.get("bbox")) or parent_bbox
                tables.append(ExpectedTable(text, rows, has_html, anchor))
        elif block_type in {"image", "chart"}:
            if not _is_table_figure(block):
                continue
            for child in _raw_children(block):
                if child.get("type") not in {"image_body", "chart_body"}:
                    continue
                text, rows, has_html = _table_value(child.get("content"))
                if not text.strip():
                    continue
                anchor = _valid_region(child.get("bbox")) or parent_bbox
                tables.append(ExpectedTable(text, rows, has_html, anchor))
    return tuple(tables)


def _shape(text: str) -> tuple[int, int]:
    rows = [line for line in (text or "").splitlines() if line.strip()]
    if not rows:
        return 0, 0
    return len(rows), max(len(row.split("\t")) for row in rows)


def _page_table_shape(blocks: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    rows = 0
    columns = 0
    for block in blocks:
        if block.get("kind") != "table" or block.get("block_type") != "table":
            continue
        block_rows, block_columns = _shape(str(block.get("text") or ""))
        rows += block_rows
        columns = max(columns, block_columns)
    return rows, columns


def _region_overlap_ratio(
    left: tuple[float, float, float, float], right: tuple[float, float, float, float]
) -> float:
    width = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
    height = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
    overlap = width * height
    smaller = min((left[2] - left[0]) * (left[3] - left[1]), (right[2] - right[0]) * (right[3] - right[1]))
    return overlap / smaller if smaller > 0 else 0.0


def _table_blocks_in_anchor(
    blocks: Sequence[Mapping[str, Any]], anchor: tuple[float, float, float, float]
) -> list[Mapping[str, Any]] | None:
    group: list[Mapping[str, Any]] = []
    margin = 0.01
    for block in blocks:
        bbox = _valid_region(block.get("bbox"))
        if bbox is None:
            return None
        centre_x = (bbox[0] + bbox[2]) / 2
        centre_y = (bbox[1] + bbox[3]) / 2
        if (
            anchor[0] - margin <= centre_x <= anchor[2] + margin
            and anchor[1] - margin <= centre_y <= anchor[3] + margin
        ):
            group.append(block)
    return group or None


def _cell_norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _html_rows_present(rows: Sequence[Sequence[str]], lines: Sequence[str]) -> bool:
    cursor = 0
    for row in rows:
        wanted = [_cell_norm(cell) for cell in row]
        found = False
        for index in range(cursor, len(lines)):
            cells = [_cell_norm(cell) for cell in lines[index].split("\t")]
            if cells == wanted:
                cursor = index + 1
                found = True
                break
        if not found:
            return False
    return True


def _table_structure_reason(
    tables: Sequence[ExpectedTable], blocks: Sequence[Mapping[str, Any]]
) -> str | None:
    """Per-table column/row structure; never let tables compensate each other."""
    if not tables:
        return None
    anchors = [table.anchor for table in tables if table.anchor is not None]
    for index, left in enumerate(anchors):
        for right in anchors[index + 1 :]:
            if _region_overlap_ratio(left, right) > 0.5:
                return "geometry_unverified"
    final_blocks = [
        block
        for block in blocks
        if block.get("kind") == "table"
        and block.get("block_type") == "table"
        and str(block.get("text") or "").strip()
    ]
    if not final_blocks:
        # The expected table is present in the source but no table body block
        # survived; this is structure loss, not merely uncertain geometry.
        return "table_structure"
    for table in tables:
        if table.anchor is None:
            return "geometry_unverified"
        group = _table_blocks_in_anchor(final_blocks, table.anchor)
        if group is None:
            return "geometry_unverified"
        if table.has_html_columns:
            lines = [
                line
                for block in group
                for line in str(block.get("text") or "").splitlines()
                if line.strip()
            ]
            if not _html_rows_present(table.rows, lines):
                return "table_structure"
        else:
            found_rows = sum(
                len([line for line in str(block.get("text") or "").splitlines() if line.strip()])
                for block in group
            )
            if table.rows and found_rows < len(table.rows) * MIN_TABLE_SHAPE:
                return "table_structure"
    return None


def _raw_children(block: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    content = block.get("content")
    if not isinstance(content, list):
        return []
    return [child for child in content if isinstance(child, Mapping)]


def _image_caption_text(block: Mapping[str, Any]) -> str:
    return "\n".join(
        _plain(child.get("content"))
        for child in _raw_children(block)
        if child.get("type") in {"image_caption", "chart_caption", "table_caption"}
    )


def _image_body_text(block: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for child in _raw_children(block):
        if child.get("type") not in {"image_body", "chart_body"}:
            continue
        raw = child.get("content")
        if isinstance(raw, str) and "<table" in raw.lower():
            parts.append(html_table_text(raw))
        else:
            parts.append(_plain(raw))
    return "\n".join(part for part in parts if part)


def _is_table_figure(block: Mapping[str, Any]) -> bool:
    if TABLE_CAPTION_TEXT.match(_image_caption_text(block)):
        return True
    return looks_like_table_body(_image_body_text(block))


def _valid_region(value: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(part) for part in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(part) for part in (x0, y0, x1, y1)):
        return None
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    return (x0, y0, x1, y1)


def _source_masks(raw_page: Mapping[str, Any]) -> tuple[tuple[tuple[float, float, float, float], ...], bool]:
    """Regions whose source text is the viewer's figure/formula responsibility.

    Normal figure/chart bodies and equation regions are masked; table figures
    (Table caption or table-like body) stay in the body gate.  ``reliable`` is
    False when a candidate region has an unusable bbox, so callers can report
    unverified instead of silently passing.
    """
    regions: list[tuple[float, float, float, float]] = []
    reliable = True
    for block in raw_page.get("blocks") or []:
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if block_type in {"image", "chart"}:
            if _is_table_figure(block):
                continue
            body_bbox = None
            for child in _raw_children(block):
                if child.get("type") in {"image_body", "chart_body"}:
                    body_bbox = child.get("bbox") or body_bbox
            region = _valid_region(body_bbox if body_bbox is not None else block.get("bbox"))
            if region is None:
                reliable = False
                continue
            regions.append(region)
        elif block_type == "equation":
            region = _valid_region(block.get("bbox"))
            if region is None:
                reliable = False
                continue
            regions.append(region)
    return tuple(regions), reliable


def source_mask_regions(raw_page: Mapping[str, Any]) -> tuple[tuple[float, float, float, float], ...]:
    """Valid figure/equation regions used to mask source text (see _source_masks)."""
    return _source_masks(raw_page)[0]


def _valid_char_box(value: Any) -> tuple[float, float, float, float] | None:
    """A single character box may be zero-area (ligatures/invisible marks)."""
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(part) for part in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(part) for part in (x0, y0, x1, y1)):
        return None
    if not (0.0 <= x0 <= x1 <= 1.0 and 0.0 <= y0 <= y1 <= 1.0):
        return None
    return (x0, y0, x1, y1)


def _looks_like_formula_line(text: str) -> bool:
    """A whole source line that is a formula, not prose containing formula spans.

    Two LaTeX commands in a natural-language clause must not hide the clause:
    any prose word outside the explicit spans keeps the line as text and only
    the spans are blanked.
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    spans = list(_INLINE_FORMULA.finditer(stripped))
    if not spans:
        return False
    remainder = _INLINE_FORMULA.sub(" ", stripped)
    if _has_prose_outside_spans(remainder):
        return False
    covered = sum(match.end() - match.start() for match in spans) / len(stripped)
    symbols = sum(1 for char in stripped if char in _MATH_CHARS)
    ratio = symbols / max(1, len(stripped))
    return covered >= 0.5 or ratio >= 0.10 or symbols >= 2


def _blank(text: str) -> str:
    return "".join(" " if not char.isspace() else char for char in text)


def _mask_formula_lines(text: str) -> str:
    """Blank formula lines and inline LaTeX spans, never surrounding prose.

    A whole line that is a formula is blanked.  On prose lines only explicit
    LaTeX constructs (commands with their braced argument, sub/superscripts)
    are blanked, so a body sentence with inline math is still checked and a
    partial formula line does not delete the rest of the line.
    """
    out: list[str] = []
    for line in (text or "").splitlines(keepends=True):
        content = line.rstrip("\r\n")
        if _looks_like_formula_line(content):
            out.append(_blank(line))
        else:
            out.append(_INLINE_FORMULA.sub(lambda match: _blank(match.group(0)), line))
    return "".join(out)


def _masked_source(probe: PageProbe, regions: Sequence[tuple[float, float, float, float]]) -> tuple[str, bool]:
    """Blank formula lines and characters inside masked figure regions.

    Only individual characters are replaced with spaces; newlines and the rest
    of an overlapping line survive, so a body sentence cannot be dropped just
    because part of it overlaps a figure or formula.  Returns (text, reliable).
    """
    masked = _mask_formula_lines(probe.text)
    if not regions:
        return masked, True
    if len(probe.char_boxes) != len(probe.text):
        return masked, False
    chars = list(masked)
    for index, box in enumerate(probe.char_boxes):
        if probe.text[index].isspace():
            continue
        region_box = _valid_char_box(box)
        if region_box is None:
            return masked, False
        x0, y0, x1, y1 = region_box
        centre_x = (x0 + x1) / 2
        centre_y = (y0 + y1) / 2
        if any(rx0 <= centre_x <= rx1 and ry0 <= centre_y <= ry1 for rx0, ry0, rx1, ry1 in regions):
            chars[index] = " "
    return "".join(chars), True


@dataclass(frozen=True)
class ExpectedTable:
    text: str
    rows: tuple[tuple[str, ...], ...]
    has_html_columns: bool
    anchor: tuple[float, float, float, float] | None


@dataclass(frozen=True)
class PageFidelity:
    page_index: int
    word_boundary: float | None
    text_recall: float | None
    table_recall: float | None
    table_rows: tuple[int, int]
    table_columns: tuple[int, int]
    missing_examples: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.reasons

    def metrics_dict(self) -> dict[str, Any]:
        """Numeric metrics only; never contains source/body text."""
        return {
            "page_index": self.page_index,
            "word_boundary": _round(self.word_boundary),
            "text_recall": _round(self.text_recall),
            "table_recall": _round(self.table_recall),
            "table_rows": list(self.table_rows),
            "table_columns": list(self.table_columns),
            "reasons": list(self.reasons),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.metrics_dict(),
            "missing_examples": list(self.missing_examples),
        }


@dataclass(frozen=True)
class DocumentFidelity:
    status: str
    pages: tuple[PageFidelity, ...]
    failed_pages: tuple[int, ...]
    source_pages: int
    reason_counts: Mapping[str, int]

    @property
    def score(self) -> float:
        if not self.pages:
            return 1.0
        return sum(1 for page in self.pages if page.ok) / len(self.pages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "score": round(self.score, 4),
            "source_pages": self.source_pages,
            "failed_pages": list(self.failed_pages),
            "reason_counts": dict(self.reason_counts),
            "metrics": [page.metrics_dict() for page in self.pages[:MAX_METRIC_PAGES]],
            "metrics_truncated": len(self.pages) > MAX_METRIC_PAGES,
            "pages": [page.as_dict() for page in self.pages if not page.ok][:20],
        }


def evaluate_fidelity(
    pages: Sequence[Mapping[str, Any]],
    probes: Sequence[PageProbe],
    raw_by_page: Mapping[int, Mapping[str, Any]],
    routes: Sequence[str],
) -> DocumentFidelity:
    by_index = {int(page["page_index"]): page for page in pages}
    results: list[PageFidelity] = []
    for probe in probes:
        page = by_index.get(probe.page_index)
        route = routes[probe.page_index] if probe.page_index < len(routes) else "native"
        if page is None or route in {"unavailable", "ocr", "rotated"}:
            continue
        blocks = [block for block in (page.get("blocks") or []) if isinstance(block, Mapping)]
        formula = _formula_text(blocks)
        body_blocks = [block for block in blocks if not _is_formula_block(block)]
        body_texts = [str(block.get("text") or "") for block in body_blocks if str(block.get("text") or "").strip()]
        body_text = "\n".join(body_texts)
        raw = raw_by_page.get(probe.page_index) or {}
        regions, mask_reliable = _source_masks(raw)
        source_text, masked_ok = _masked_source(probe, regions)
        expected_tables = _expected_tables(raw)
        table_text = "\n".join(table.text for table in expected_tables)
        expected_rows = sum(len(table.rows) for table in expected_tables)
        expected_columns = max(
            (max((len(row) for row in table.rows), default=0) for table in expected_tables if table.has_html_columns),
            default=0,
        )
        found_rows, found_columns = _page_table_shape(blocks)
        reasons: list[str] = []
        geometry_unverified = (not mask_reliable) or (bool(regions) and not masked_ok)
        if geometry_unverified:
            reasons.append("geometry_unverified")

        boundary = word_boundary_ratio(source_text, body_text, formula)
        recall = text_recall(source_text, body_text, formula)
        examples, missing_total = _missing_examples(source_text, body_texts, formula)
        if not geometry_unverified:
            if boundary is not None and boundary < MIN_WORD_BOUNDARY:
                reasons.append("word_glue")
            if recall is not None and recall < MIN_TEXT_RECALL:
                reasons.append("text_loss")
            noise_budget = max(MIN_NOISE_TOKENS, int(len(_tokens(source_text)) * NOISE_RATIO))
            if examples and missing_total > noise_budget:
                reasons.append("text_loss")

        table_recall = None
        if table_text:
            table_tokens = _tokens(table_text)
            body_tokens = "".join(_tokens(body_text))
            if len(table_tokens) >= 5:
                table_recall = sum(1 for token in table_tokens if token in body_tokens) / len(table_tokens)
                if table_recall < MIN_TABLE_RECALL:
                    reasons.append("table_loss")
        structure_reason = _table_structure_reason(expected_tables, blocks)
        if structure_reason == "table_structure":
            reasons.append("table_structure")
        elif structure_reason == "geometry_unverified" and "geometry_unverified" not in reasons:
            reasons.append("geometry_unverified")

        if boundary is None and recall is None and table_recall is None and not table_text and not reasons:
            continue
        results.append(
            PageFidelity(
                page_index=probe.page_index,
                word_boundary=boundary,
                text_recall=recall,
                table_recall=table_recall,
                table_rows=(expected_rows, found_rows),
                table_columns=(expected_columns, found_columns),
                missing_examples=tuple(examples),
                reasons=tuple(reasons),
            )
        )

    failed = tuple(page.page_index for page in results if page.reasons)
    counts = Counter(reason for page in results for reason in page.reasons)
    hard_failed = any(set(page.reasons) - {"geometry_unverified"} for page in results)
    unverified = any("geometry_unverified" in page.reasons for page in results)
    if not results:
        status = "not_applicable"
    elif hard_failed:
        status = "failed"
    elif unverified:
        status = "unverified"
    else:
        status = "passed"
    return DocumentFidelity(status, tuple(results), failed, len(results), dict(counts))


def fidelity_rank(payload: Mapping[str, Any]) -> tuple[int, int, float]:
    status = payload.get("status")
    # A standard parse with zero applicable pages must never outrank a failed
    # fast parse: not_applicable is less informative than failed, not a pass.
    status_rank = {"passed": 0, "unverified": 2, "failed": 3, "not_applicable": 4}.get(str(status), 5)
    failed = len(payload.get("failed_pages") or [])
    score = float(payload.get("score") or 0.0)
    return (status_rank, failed, -score)


def _standard_covers_failed_pages(fast: Mapping[str, Any], standard: Mapping[str, Any]) -> bool:
    """Every fast-failed page must be evaluated and pass in the standard result.

    A page that the standard parse skips as unavailable/ocr/rotated has no
    metric; that is not an improvement and must never let the fallback replace
    the failed fast result.
    """
    failed_pages = [
        page
        for page in (fast.get("failed_pages") or [])
        if isinstance(page, int) and not isinstance(page, bool)
    ]
    if not failed_pages:
        return True
    metrics = {
        metric.get("page_index"): metric
        for metric in (standard.get("metrics") or [])
        if isinstance(metric, Mapping)
    }
    for page in failed_pages:
        metric = metrics.get(page)
        if not isinstance(metric, Mapping):
            return False
        reasons = metric.get("reasons")
        if not isinstance(reasons, list) or reasons:
            return False
    return True


def choose_fidelity_candidate(fast: Mapping[str, Any], standard: Mapping[str, Any]) -> str:
    if fidelity_rank(standard) >= fidelity_rank(fast):
        return "fast"
    if not _standard_covers_failed_pages(fast, standard):
        return "fast"
    return "standard"


__all__ = [
    "DocumentFidelity",
    "MAX_METRIC_PAGES",
    "MIN_TABLE_RECALL",
    "MIN_TEXT_RECALL",
    "MIN_WORD_BOUNDARY",
    "PageFidelity",
    "choose_fidelity_candidate",
    "evaluate_fidelity",
    "fidelity_rank",
    "source_mask_regions",
    "text_recall",
    "word_boundary_ratio",
]
