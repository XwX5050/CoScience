"""Page- and block-level evidence filters (FIDELITY37)."""

from __future__ import annotations

import re
from dataclasses import dataclass

COVER_MARKERS = (
    "引用本文",
    "在线阅读",
    "您可能感兴趣",
    "related articles",
    "download citation",
    "journal homepage",
)
NON_EVIDENCE_BLOCK_TYPES = frozenset(
    {
        "title",
        "heading",
        "header",
        "footer",
        "page_number",
        "reference",
        "figure_caption",
        "figure_footnote",
        "table_caption",
        "table_footnote",
        "footnote",
    }
)
LEGACY_NON_EVIDENCE_KINDS = frozenset({"figure_caption"})
CAPTION_BLOCK_TYPES = frozenset({"table_caption", "figure_caption"})
EXCLUDED_SECTIONS = frozenset({"references", "acknowledgements", "appendix", "supplementary"})

_SECTION_HEADING_WORDS = frozenset(
    {
        "abstract",
        "introduction",
        "background",
        "related work",
        "literature review",
        "methods",
        "method",
        "methodology",
        "materials and methods",
        "materials & methods",
        "experimental setup",
        "study design",
        "participants",
        "procedure",
        "measures",
        "data collection",
        "data analysis",
        "results",
        "result",
        "discussion",
        "conclusion",
        "conclusions",
        "limitations",
        "limitations and future work",
        "future work",
        "acknowledgements",
        "acknowledgments",
        "references",
        "appendix",
        "supplementary materials",
        "keywords",
        "summary",
    }
)
_SECTION_HEADING_ZH = frozenset(
    {
        "摘要",
        "引言",
        "前言",
        "绪论",
        "相关工作",
        "文献综述",
        "方法",
        "研究方法",
        "实验",
        "实验设计",
        "结果",
        "结果与分析",
        "分析",
        "讨论",
        "结论",
        "结语",
        "局限",
        "局限与展望",
        "不足",
        "展望",
        "致谢",
        "参考文献",
        "附录",
    }
)
_NUMBER_PREFIX = re.compile(
    r"^(?:\d+(?:\.\d+)*(?:[.)]\s*|\s+)|[IVXLC]+[.)]\s*|[A-Za-z]\)\s*|[（(][一二三四五六七八九十]+[)）]\s*)",
    re.I,
)
_TRAILING = re.compile(r"[.。:：—-]+\s*$")
_EXPLICIT_HEADER = re.compile(
    r"^(?:PLOS ONE|PLOS One|RESEARCH ARTICLE|OPEN ACCESS|https?://doi|doi:\s*10\.|第\s*\d+\s*页|\d+\s*/\s*\d+$)",
    re.I,
)


@dataclass(frozen=True)
class PagePosition:
    page_index: int
    text: str
    bbox: tuple[float, float, float, float] | None
    page_height: float | None
    page_text: str
    document_id: str | None = None


def _normalise(text: str) -> str:
    return " ".join((text or "").split())


def cover_page(text: str) -> bool:
    lowered = _normalise(text).lower()
    if not lowered:
        return False
    if "摘要" in lowered or "abstract" in lowered:
        return False
    return sum(1 for marker in COVER_MARKERS if marker in lowered) >= 2


def title_like(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    remainder = _TRAILING.sub("", stripped)
    if not remainder:
        return False
    remainder = _NUMBER_PREFIX.sub("", remainder).strip()
    if not remainder:
        return False
    return remainder.lower() in _SECTION_HEADING_WORDS or remainder in _SECTION_HEADING_ZH


def usable_evidence(
    block_kind: str | None,
    block_type: str | None,
    section: str | None,
    text: str,
    *,
    allow_caption: bool = False,
) -> bool:
    if block_type in NON_EVIDENCE_BLOCK_TYPES and not (
        allow_caption and block_type in CAPTION_BLOCK_TYPES
    ):
        return False
    if block_kind in LEGACY_NON_EVIDENCE_KINDS and not allow_caption:
        return False
    if section in EXCLUDED_SECTIONS:
        return False
    if title_like(text):
        return False
    return bool(_normalise(text))


def running_furniture(
    text: str,
    positions: list[PagePosition],
    document_id: str | None = None,
) -> bool:
    normalised = _normalise(text)
    if not normalised:
        return False
    hits = [
        position
        for position in positions
        if _normalise(position.text) == normalised
        and (document_id is None or position.document_id == document_id)
    ]
    pages = {position.page_index for position in hits}
    if len(pages) < 2:
        return False
    bbox_hits = [position for position in hits if position.bbox is not None and position.page_height]
    if bbox_hits:
        for position in bbox_hits:
            center = (position.bbox[1] + position.bbox[3]) / 2
            if not (center < 0.12 or center > 0.88):
                return False
        return True
    return bool(_EXPLICIT_HEADER.search(normalised))


def evidence_allowed(
    *,
    block_kind: str | None,
    block_type: str | None,
    section: str | None,
    text: str,
    position: PagePosition | None,
    positions: list[PagePosition],
    document_id: str | None = None,
    allow_caption: bool = False,
) -> bool:
    if not usable_evidence(block_kind, block_type, section, text, allow_caption=allow_caption):
        return False
    if position is not None and position.page_index == 0 and cover_page(position.page_text):
        return False
    if position is not None and running_furniture(text, positions, document_id=document_id):
        return False
    return True
