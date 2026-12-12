"""Structural block semantics, section tracking and page-text offsets.

Native MinerU block types map to the closed ``block_type`` set in design §4.4;
``kind`` keeps its old vocabulary so card/matrix source filtering is unchanged.
Only furniture stabilisation may change block order (design §4.7).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from .pdf_layout import EXCLUDED_SECTIONS, _detect_section
from .pdf_sources import _caption_kind_for, _is_watermark

BLOCK_TYPES = frozenset(
    {
        "title",
        "heading",
        "body",
        "reference",
        "header",
        "footer",
        "page_number",
        "table",
        "table_caption",
        "table_footnote",
        "figure_caption",
        "figure_footnote",
        "equation",
        "list",
        "code",
        "footnote",
        "aside",
    }
)
KINDS = frozenset({"text", "table", "figure_caption"})
EXCLUDED_BLOCK_TYPES = frozenset({"title", "reference", "header", "footer", "page_number", "footnote"})

# native type -> (block_type, kind, indexed by default)
NATIVE_SEMANTICS: dict[str, tuple[str, str, bool]] = {
    "doc_title": ("title", "text", False),
    "paragraph_title": ("heading", "text", True),
    "text": ("body", "text", True),
    "ref_text": ("reference", "text", False),
    "header": ("header", "text", False),
    "footer": ("footer", "text", False),
    "page_number": ("page_number", "text", False),
    "aside_text": ("aside", "text", True),
    "page_footnote": ("footnote", "text", False),
    "table": ("table", "table", True),
    "table_body": ("table", "table", True),
    "table_caption": ("table_caption", "table", True),
    "table_footnote": ("table_footnote", "table", True),
    "image_caption": ("figure_caption", "figure_caption", True),
    "chart_caption": ("figure_caption", "figure_caption", True),
    "image_footnote": ("figure_footnote", "figure_caption", True),
    "chart_footnote": ("figure_footnote", "figure_caption", True),
    "equation": ("equation", "text", True),
    "list": ("list", "text", True),
    "index": ("list", "text", True),
    "code": ("code", "text", True),
    "code_body": ("code", "text", True),
}

_SENTENCE_END = re.compile(r"[。！？.!?]\s*$")
_NUMBERED_HEADING = re.compile(r"^\d+(?:\.\d+)*\.?\s+\S")
_REFERENCE_NUMBER = re.compile(r"^\s*(?:\[\d{1,4}\]|\(\d{1,4}\)|\d{1,4}\.)\s+")
_REFERENCE_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_REFERENCE_DOI = re.compile(r"10\.\d{4,9}/")
_REFERENCE_URL = re.compile(r"https?://|www\.", re.I)
_REFERENCE_PMID = re.compile(r"\bPMID:?\s*\d+", re.I)

RESET_SECTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^\s*(?:\d+\.?\s*)?(?:references?|bibliography|works cited|literature cited|参考文献|引用文献)"
            r"\s*[:：]?\s*$",
            re.I,
        ),
        "references",
    ),
    (
        re.compile(r"^\s*(?:\d+\.?\s*)?(?:acknowledge?ments?|致谢)\s*[:：]?\s*$", re.I),
        "acknowledgements",
    ),
    (
        re.compile(
            r"^\s*(?:\d+\.?\s*)?(?:appendix|appendices|附录)\s*[A-Za-z]?\s*[:：]?\s*$",
            re.I,
        ),
        "appendix",
    ),
    (
        re.compile(
            r"^\s*(?:\d+\.?\s*)?(?:supporting information|supplementary(?:\s+(?:materials?|information))?"
            r"|补充材料)\s*(?:[A-Za-z0-9]+)?\s*[:：]?\s*$",
            re.I,
        ),
        "supplementary",
    ),
)


@dataclass(frozen=True)
class BlockSemantics:
    block_type: str
    kind: str
    indexed_default: bool
    unknown: bool = False


def semantics_for(native_type: str, text: str = "") -> BlockSemantics:
    """Map one native block type onto the closed structural vocabulary."""
    if native_type == "text":
        caption = _caption_kind_for(text, prev_was_figure=False)
        if caption == "table":
            return BlockSemantics("table_caption", "table", True)
        if caption == "figure_caption":
            return BlockSemantics("figure_caption", "figure_caption", True)
    mapping = NATIVE_SEMANTICS.get(native_type)
    if mapping is None:
        return BlockSemantics("body", "text", True, unknown=True)
    block_type, kind, indexed_default = mapping
    if block_type == "equation" and not text.strip():
        indexed_default = False
    if kind not in KINDS:
        kind = "text"
    return BlockSemantics(block_type, kind, indexed_default)


def indexed_for(block_type: str, text: str, section: str | None) -> bool:
    """Design §4.5 ``indexed`` rule, evaluated in order."""
    if block_type in EXCLUDED_BLOCK_TYPES:
        return False
    if not text.strip():
        return False
    if section in EXCLUDED_SECTIONS:
        return False
    return not _is_watermark(text)


def is_heading_like(native_type: str, text: str) -> bool:
    """Whether a block may update the cross-page section state (§8.2)."""
    stripped = text.strip()
    if not stripped:
        return False
    if native_type == "paragraph_title":
        return True
    if native_type != "text":
        return False
    if len(stripped) > 80 or _SENTENCE_END.search(stripped):
        return False
    if reset_section_for(stripped) is not None:
        return True
    if _detect_section(stripped) is not None:
        return True
    if _NUMBERED_HEADING.match(stripped):
        return True
    return stripped.isupper() and len(stripped) > 4


def reset_section_for(text: str) -> str | None:
    """Exact references/acknowledgements/appendix/supplementary heading match."""
    for pattern, section in RESET_SECTIONS:
        if pattern.match(text.strip()):
            return section
    return None


def reference_like(text: str) -> bool:
    """Reference-entry heuristic used only when the page is in references."""
    stripped = text.strip()
    if not stripped:
        return False
    if _REFERENCE_NUMBER.match(stripped):
        return True
    if _REFERENCE_YEAR.search(stripped[:120]):
        return True
    if _REFERENCE_DOI.search(stripped) or _REFERENCE_PMID.search(stripped) or _REFERENCE_URL.search(stripped):
        return True
    return bool(re.search(r"\bet al\.", stripped, re.I) and _REFERENCE_YEAR.search(stripped))


def stabilise_furniture(records: Sequence[Any]) -> tuple[list[Any], int]:
    """Move only header blocks to the front and footer/page_number to the end.

    Every other block keeps its relative native order; the returned count is the
    number of blocks whose absolute position changed (diagnostics only).
    """
    headers = [record for record in records if _native_type(record) == "header"]
    tail = [record for record in records if _native_type(record) in {"footer", "page_number"}]
    middle = [record for record in records if _native_type(record) not in {"header", "footer", "page_number"}]
    ordered = headers + middle + tail
    moved = sum(1 for old_index, record in enumerate(records) if ordered[old_index] is not record)
    return ordered, moved


def _native_type(record: Any) -> str:
    if isinstance(record, dict):
        return str(record.get("native_type") or record.get("type") or "text")
    return str(getattr(record, "native_type", "text"))


def assign_sections(pages: Iterable[tuple[int, list[Any]]], doc_title_page: int = 0) -> None:
    """Assign cross-page sections in page order, driven by heading blocks only.

    Mutates each record's ``section`` attribute (or mapping key).
    """
    current: str | None = None
    for page_index, records in sorted(pages, key=lambda item: item[0]):
        for record in records:
            native_type = _native_type(record)
            text = _record_text(record)
            if native_type == "doc_title":
                if page_index != doc_title_page:
                    current = None
                _set_section(record, current)
                continue
            if is_heading_like(native_type, text):
                reset = reset_section_for(text)
                if reset is not None:
                    current = reset
                else:
                    detected = _detect_section(text)
                    # references/acknowledgements require the exact whole-block
                    # reset above; the legacy prefix helper must not turn
                    # "References are recommended..." into an excluded section.
                    if detected in {"references", "acknowledgements"}:
                        detected = None
                    if detected is not None:
                        current = detected
            _set_section(record, current)


def _record_text(record: Any) -> str:
    if isinstance(record, dict):
        return str(record.get("text") or "")
    return str(getattr(record, "text", ""))


def _set_section(record: Any, section: str | None) -> None:
    if isinstance(record, dict):
        record["section"] = section
    else:
        record.section = section


def clean_bbox(value: Any) -> tuple[list[float], bool]:
    """Normalise a bbox; return ``([0,0,1,1], False)`` when it cannot be repaired."""
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return [0.0, 0.0, 1.0, 1.0], False
    try:
        raw = [float(part) for part in value]
    except (TypeError, ValueError):
        return [0.0, 0.0, 1.0, 1.0], False
    clean = [0.0 if not math.isfinite(part) else max(0.0, min(1.0, part)) for part in raw]
    x0, x1 = sorted((clean[0], clean[2]))
    y0, y1 = sorted((clean[1], clean[3]))
    if x0 >= x1 or y0 >= y1:
        return [0.0, 0.0, 1.0, 1.0], False
    return [round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)], True


def finalise_page_text(blocks: Sequence[dict[str, Any]]) -> str:
    """Set real ``char_start``/``char_end`` and return the final page text."""
    texts = [str(block.get("text") or "") for block in blocks]
    suffix_nonempty = [False] * (len(texts) + 1)
    for index in range(len(texts) - 1, -1, -1):
        suffix_nonempty[index] = suffix_nonempty[index + 1] or bool(texts[index])
    offset = 0
    for index, block in enumerate(blocks):
        text = texts[index]
        block["char_start"] = offset
        block["char_end"] = offset + len(text)
        if text:
            offset = block["char_end"]
            if suffix_nonempty[index + 1]:
                offset += 1
    return "\n".join(text for text in texts if text)


__all__ = [
    "BLOCK_TYPES",
    "BlockSemantics",
    "EXCLUDED_BLOCK_TYPES",
    "KINDS",
    "NATIVE_SEMANTICS",
    "assign_sections",
    "clean_bbox",
    "finalise_page_text",
    "indexed_for",
    "is_heading_like",
    "reference_like",
    "reset_section_for",
    "semantics_for",
    "stabilise_furniture",
]
