"""Logical paragraph layout: sections, headings and bounded paragraph groups."""

from __future__ import annotations

import re
from typing import Any

from .pdf_sources import _inside_zone

SECTION_PATTERNS = [
    (re.compile(r"^\s*(?:\d+\.?\s*)?(abstract|摘要)\b", re.I), "abstract"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(introduction|引言|前言|导论)\b", re.I), "introduction"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(related work|literature review|文献综述|相关工作)\b", re.I), "related_work"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(method|methods|methodology|研究方法|方法|研究设计)\b", re.I), "methods"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(results?|findings?|结果|研究发现)\b", re.I), "results"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(discussion|讨论)\b", re.I), "discussion"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(conclusions?|结论)\b", re.I), "conclusion"),
    (re.compile(r"^\s*(?:\d+\.?\s*)?(limitations?|局限)\b", re.I), "limitation"),
    (re.compile(r"^\s*(references|bibliography|参考文献)\b", re.I), "references"),
    (re.compile(r"^\s*(acknowledge?ments?|致谢)\b", re.I), "acknowledgements"),
]
EXCLUDED_SECTIONS = {"references", "acknowledgements"}


def _detect_section(text: str) -> str | None:
    head = text.strip()[:80]
    for pattern, name in SECTION_PATTERNS:
        if pattern.match(head):
            return name
    return None


def _looks_like_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 60:
        return False
    if _detect_section(stripped):
        return True
    if stripped.isupper() and len(stripped) > 4:
        return True
    return bool(re.match(r"^\d+(\.\d+)*\.?\s+[A-Z\u4e00-\u9fff]", stripped))


def _group_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive text lines into paragraph-like blocks."""
    paragraphs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in lines:
        text = (line.get("text") or "").strip()
        if not text:
            continue
        if current is None:
            current = {"text": text, "x0": line["x0"], "x1": line["x1"], "top": line["top"], "bottom": line["bottom"]}
            continue
        gap = line["top"] - current["bottom"]
        height = max(1.0, current["bottom"] - current["top"])
        heading = _looks_like_heading(text)
        if gap > height * 1.4 or heading:
            paragraphs.append(current)
            current = {"text": text, "x0": line["x0"], "x1": line["x1"], "top": line["top"], "bottom": line["bottom"]}
        else:
            current["text"] += " " + text
            current["x0"] = min(current["x0"], line["x0"])
            current["x1"] = max(current["x1"], line["x1"])
            current["bottom"] = max(current["bottom"], line["bottom"])
    if current:
        paragraphs.append(current)
    return paragraphs


def _group_column_lines(
    lines: list[dict[str, Any]],
    max_lines: int = 8,
    max_chars: int = 600,
    table_zones: list[tuple[float, float, float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Group column lines into bounded paragraphs with per-paragraph bbox.

    Justified two-column text often has no blank line between paragraphs, so we
    bound blocks by line count/characters and start a new block at headings.
    Lines inside a ruled table zone form their own paragraphs so table text
    never merges with surrounding body text.
    """
    zones = table_zones or []

    def zone_of(line: dict[str, Any]) -> int | None:
        for position, zone in enumerate(zones):
            if _inside_zone(
                zone,
                float(line.get("top") or 0),
                float(line.get("bottom") or 0),
                float(line.get("x0") or 0),
                float(line.get("x1") or 0),
            ):
                return position
        return None

    paragraphs: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for line in lines:
        text = line["text"].strip()
        if not text:
            continue
        heading = _looks_like_heading(text) or _detect_section(text) is not None
        gap_break = False
        if current:
            previous = current[-1]
            height = max(1.0, float(previous["bottom"]) - float(previous["top"]))
            gap_break = float(line["top"]) - float(previous["bottom"]) > max(18.0, height * 2.2)
        line_zone = zone_of(line)
        zone_break = current and (zone_of(current[-1]) != line_zone)
        if current and (heading or gap_break or zone_break or len(current) >= max_lines or size + len(text) > max_chars):
            paragraphs.append(_merge_lines(current))
            current = []
            size = 0
        current.append(line)
        size += len(text)
        if heading:
            paragraphs.append(_merge_lines(current))
            current = []
            size = 0
    if current:
        paragraphs.append(_merge_lines(current))
    return paragraphs


def _merge_lines(lines: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "text": " ".join(line["text"].strip() for line in lines if line["text"].strip()),
        "x0": min(line["x0"] for line in lines),
        "x1": max(line["x1"] for line in lines),
        "top": min(line["top"] for line in lines),
        "bottom": max(line["bottom"] for line in lines),
    }


def _chunk_paragraph(paragraph: dict[str, Any], limit: int = 700) -> list[dict[str, Any]]:
    text = paragraph["text"]
    if len(text) <= limit:
        return [paragraph]
    chunks: list[dict[str, Any]] = []
    sentences = re.split(r"(?<=[。！？!?\.])\s+", text)
    buffer = ""
    for sentence in sentences:
        if len(buffer) + len(sentence) > limit and buffer:
            chunks.append({**paragraph, "text": buffer.strip()})
            buffer = sentence
        else:
            buffer = f"{buffer} {sentence}".strip()
    if buffer:
        chunks.append({**paragraph, "text": buffer.strip()})
    return chunks
