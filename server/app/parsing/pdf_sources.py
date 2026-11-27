"""Source classification for PDF blocks: ruled tables, captions and watermarks."""

from __future__ import annotations

import re
from typing import Any

WATERMARK_PATTERN = re.compile(r"(AIGC\s*[:：]|AI\s*生成|生成时间|第\s*\d+\s*页)", re.I)

# Deliberately conservative: we classify ruled tables by actual ruling lines,
# figure captions by an explicit caption label followed by caption-ish text.
# Anything ambiguous stays body text ("text" kind) instead of guessing.
CAPTION_LABEL = re.compile(r"^(figure|fig\.|图|table|tab\.|表)\s*\d+", re.IGNORECASE)
FIGURE_LABEL = re.compile(r"^(figure|fig\.|图)\s*\d+", re.IGNORECASE)
TABLE_AREA_MARGIN = 2.0  # pt tolerance when matching text into a ruled table area
GRID_CONNECT_TOLERANCE = 6.0  # pt tolerance when connecting rule strokes into one grid
TABLE_ZONE_TEXT_OVERLAP = 0.5  # share of a block's height inside a zone that marks it table
EXCLUDED_TEXT_PREFIXES = ("http://", "https://", "doi:")


def _is_watermark(text: str) -> bool:
    return bool(WATERMARK_PATTERN.search(text))


def _ruled_table_zones(page: Any) -> list[tuple[float, float, float, float]]:
    """Bounding boxes of ruled table areas (>=2 h-rules + >=1 v-rule overlap).

    Only tables with real raster ruling lines are detected. Borders drawn as
    text characters, OCR-only scans or borderless layouts stay body text.
    Ruling strokes are split into connected grids first (6pt tolerance): a page
    may contain several framed tables and the prose between them must not
    inherit the table classification. When no connected grid qualifies but the
    legacy single band does (partially drawn or offset rules), that band is
    returned so table text never degrades to body text.
    """
    rects = list(getattr(page, "rects", []) or [])
    lines = list(getattr(page, "lines", []) or [])
    strokes = rects + lines
    if len(strokes) < 5:
        return []
    # STROKE-geometry table detection. pdfplumber reports rules as thin rects;
    # we normalise width/height and drop zero-area noise first.
    def _stroke_w(s: Any) -> float:
        return abs(float(s.get("x1") or 0) - float(s.get("x0") or 0))

    def _stroke_h(s: Any) -> float:
        return abs(float(s.get("y1") or 0) - float(s.get("y0") or 0))

    thin = [s for s in strokes if min(_stroke_w(s), _stroke_h(s)) <= 2.0 and max(_stroke_w(s), _stroke_h(s)) >= 3.0]
    horizontals = [s for s in thin if _stroke_h(s) <= 2.0 and _stroke_w(s) >= 12.0]
    verticals = [s for s in thin if _stroke_w(s) <= 2.0 and _stroke_h(s) >= 6.0]
    if len(horizontals) < 3 or len(verticals) < 3:
        return []

    # Union-find over h/v strokes that touch; each component is one table grid.
    parent = list(range(len(horizontals) + len(verticals)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for h_index, horizontal in enumerate(horizontals):
        h_x0, h_x1 = sorted((float(horizontal.get("x0") or 0), float(horizontal.get("x1") or 0)))
        h_y = float(horizontal.get("top") or 0)
        for v_index, vertical in enumerate(verticals):
            v_x = float(vertical.get("x0") or 0)
            v_top = float(vertical.get("top") or 0)
            v_bottom = float(vertical.get("bottom") or v_top + _stroke_h(vertical))
            if (
                h_x0 - GRID_CONNECT_TOLERANCE <= v_x <= h_x1 + GRID_CONNECT_TOLERANCE
                and v_top - GRID_CONNECT_TOLERANCE <= h_y <= v_bottom + GRID_CONNECT_TOLERANCE
            ):
                union(h_index, len(horizontals) + v_index)

    components: dict[int, tuple[list[Any], list[Any]]] = {}
    for h_index, horizontal in enumerate(horizontals):
        components.setdefault(find(h_index), ([], []))[0].append(horizontal)
    for v_index, vertical in enumerate(verticals):
        components.setdefault(find(len(horizontals) + v_index), ([], []))[1].append(vertical)

    zones: list[tuple[float, float, float, float]] = []
    tolerance = GRID_CONNECT_TOLERANCE
    for component_horizontals, component_verticals in components.values():
        # a ruled table is a GRID: >=3 distinct row rules (header separator,
        # inner rows, bottom) AND >=3 distinct column separators. Single
        # decorative rules (PLoS header/footer rules or page border boxes) do
        # not qualify: page borders give 2 verticals only, and header
        # underlines give 1 horizontal.
        h_tops = sorted({round(float(s.get("top") or 0), 1) for s in component_horizontals})
        v_xs = sorted({round(float(s.get("x0") or 0), 1) for s in component_verticals})
        if len(h_tops) < 3 or len(v_xs) < 3:
            continue
        top, bottom = min(h_tops), max(h_tops)
        x0, x1 = min(v_xs), max(v_xs)
        if (x1 - x0) < 60 or (bottom - top) < 24:
            continue
        # the rules must interleave inside one band: every vertical rule must
        # start at (or just above) the FIRST horizontal rule and end at (or just
        # below) the LAST one. A page border box surrounds the band (its
        # verticals reach far above/below), and a masthead strip sits well
        # above the text band.
        v_tops = [float(s.get("top") or 0) for s in component_verticals]
        v_bottoms = [float(s.get("bottom") or (s.get("top") or 0) + _stroke_h(s)) for s in component_verticals]
        if min(v_tops) < top - tolerance:
            continue
        if max(v_bottoms) > bottom + tolerance:
            continue
        zones.append((x0, top, x1, bottom))
    # Partially drawn or slightly offset grids may not form a connected
    # component at all; the legacy single band still describes the table area,
    # so classification must not fall back to plain body text.
    return zones or _legacy_table_band(page)


def _legacy_table_band(page: Any) -> list[tuple[float, float, float, float]]:
    """Single ruled-table band computed over every rule on the page.

    This is the pre-refactor rule-zone definition.  It deliberately ignores
    connectivity, so a page that used to be grouped/classified as one table
    keeps the same boundaries even when the same rules now split into several
    independent grids.
    """
    rects = list(getattr(page, "rects", []) or [])
    lines = list(getattr(page, "lines", []) or [])
    strokes = rects + lines
    if len(strokes) < 5:
        return []

    def width(stroke: Any) -> float:
        return abs(float(stroke.get("x1") or 0) - float(stroke.get("x0") or 0))

    def height(stroke: Any) -> float:
        return abs(float(stroke.get("y1") or 0) - float(stroke.get("y0") or 0))

    thin = [s for s in strokes if min(width(s), height(s)) <= 2.0 and max(width(s), height(s)) >= 3.0]
    horizontals = [s for s in thin if height(s) <= 2.0 and width(s) >= 12.0]
    verticals = [s for s in thin if width(s) <= 2.0 and height(s) >= 6.0]
    h_tops = sorted({round(float(s.get("top") or 0), 1) for s in horizontals})
    v_xs = sorted({round(float(s.get("x0") or 0), 1) for s in verticals})
    if len(h_tops) < 3 or len(v_xs) < 3:
        return []
    top, bottom = min(h_tops), max(h_tops)
    x0, x1 = min(v_xs), max(v_xs)
    if (x1 - x0) < 60 or (bottom - top) < 24:
        return []
    v_tops = [float(s.get("top") or 0) for s in verticals]
    v_bottoms = [float(s.get("bottom") or (s.get("top") or 0) + height(s)) for s in verticals]
    if min(v_tops) < top - GRID_CONNECT_TOLERANCE:
        return []
    if max(v_bottoms) > bottom + GRID_CONNECT_TOLERANCE:
        return []
    return [(x0, top, x1, bottom)]


def _grouping_table_zones(page: Any) -> list[tuple[float, float, float, float]]:
    """Rule bands used only for paragraph grouping (always the legacy band).

    Paragraph boundaries are part of the Evidence-ID contract: splitting the
    same ruling lines into independent classification zones must never move a
    block boundary.  Compact pages therefore keep one legacy band and prose
    between two close tables may ride along inside the merged block; the split
    zones are consumed only by source classification.
    """
    return _legacy_table_band(page)


def _inside_zone(zone: tuple[float, float, float, float], top: float, bottom: float, x0: float, x1: float) -> bool:
    zx0, ztop, zx1, zbottom = zone
    centre_top = (top + bottom) / 2
    centre_x = (x0 + x1) / 2
    return (ztop - TABLE_AREA_MARGIN) <= centre_top <= (zbottom + TABLE_AREA_MARGIN) and (
        zx0 - TABLE_AREA_MARGIN
    ) <= centre_x <= (zx1 + TABLE_AREA_MARGIN)


def _zone_overlap_fraction(
    zone: tuple[float, float, float, float], top: float, bottom: float, x0: float, x1: float
) -> float:
    """Share of a block's height that lies inside a table zone.

    A block may span a whole compact table plus the short prose line between
    two tables; its centre can land in the gap even though most of its text is
    table content.  Classification uses the overlap share to keep that merged
    block as table evidence.
    """
    zx0, ztop, zx1, zbottom = zone
    if x1 < zx0 or x0 > zx1:
        return 0.0
    overlap = min(bottom, zbottom) - max(top, ztop)
    if overlap <= 0:
        return 0.0
    return overlap / max(1e-6, bottom - top)


def _caption_kind_for(text: str, *, prev_was_figure: bool) -> str | None:
    """Classify an explicit caption paragraph.

    Returns 'figure_caption' for figure captions and 'table' for table
    captions (a table caption is table evidence). The label must start the
    paragraph; unlabelled text glued after a caption stays body — we never
    re-label a whole following paragraph as caption.
    """
    stripped = text.strip()
    if not stripped or len(stripped) > 600:
        return None
    if not CAPTION_LABEL.match(stripped):
        return None
    if FIGURE_LABEL.match(stripped):
        # figure caption: label + explanatory sentence(s)
        return "figure_caption"
    return "table"
