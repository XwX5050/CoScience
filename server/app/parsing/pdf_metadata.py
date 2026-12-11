"""Quote normalisation and document metadata extraction (title/author/DOI)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

from .pdf_geometry import _line_from_chars
from .pdf_sources import _is_watermark

PLACEHOLDER_TITLES = {"", "untitled", "无标题", "microsoft word", "document"}
TITLE_SKIP = {"RESEARCH ARTICLE", "PLOS ONE", "OPEN ACCESS", "RESEARCHARTICLE", "PLOSONE"}
AFFILIATION_MARKERS = (
    "university",
    "department",
    "institute",
    "school of",
    "college",
    "abstract",
    "citation",
    "received",
    "accepted",
    "editor",
    "https://",
    "@",
)


def normalize_quote(text: str) -> str:
    """NFKC + ligature + hyphenation + whitespace normalisation for locating."""
    out = unicodedata.normalize("NFKC", text)
    out = out.replace("\u00ad", "")  # soft hyphen
    out = out.replace("\ufb01", "fi").replace("\ufb02", "fl").replace("\ufb00", "ff")
    out = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", out)  # line-break hyphenation
    out = re.sub(r"-\s+(?=[a-z])", "", out)  # "inter- national" -> "international"
    out = re.sub(r"\s+", " ", out)
    return out.strip().lower()


def quote_hash(text: str) -> str:
    return hashlib.sha256(normalize_quote(text).encode("utf-8")).hexdigest()


_TITLE_TERMINAL_PUNCTUATION = ":：;,，"
_CJK_TITLE = re.compile(r"[\u4e00-\u9fff]")


def normalise_title(text: str) -> str:
    """NFKC + whitespace + cross-line hyphen repair used for title comparison."""
    out = unicodedata.normalize("NFKC", str(text or ""))
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"(?<=[A-Za-z])-\s+(?=[A-Za-z])", "-", out)
    return out.strip()


def _strip_title_punctuation(text: str) -> str:
    return text.rstrip(_TITLE_TERMINAL_PUNCTUATION).strip()


def _valid_title(candidate: str, *, stem: str, layout: bool = False) -> bool:
    if not candidate or "\n" in candidate:
        return False
    if layout and "running head" in candidate.casefold():
        return False
    core = _strip_title_punctuation(candidate)
    if not core or len(core) > 300:
        return False
    cjk = bool(_CJK_TITLE.search(core))
    if len(core) < (4 if cjk else 8):
        return False
    if core.casefold() in PLACEHOLDER_TITLES or core.casefold() == stem.strip().casefold():
        return False
    if core.startswith("10.") or re.search(r"pone\.\d+", core, re.I):
        return False
    if core.upper() in TITLE_SKIP:
        return False
    return True


def select_title(doc_title: str, layout_title: str, metadata_title: str, stem: str) -> str:
    """Pick the full title per design §4.9 and strip trailing punctuation."""
    document = normalise_title(doc_title)
    layout = normalise_title(layout_title)
    metadata = normalise_title(metadata_title)
    document_core = _strip_title_punctuation(document)
    document_valid = _valid_title(document, stem=stem)
    layout_valid = _valid_title(layout, stem=stem, layout=True)
    metadata_valid = _valid_title(metadata, stem=stem)
    chosen = ""
    if layout_valid and (
        not document_valid
        or document.endswith(tuple(_TITLE_TERMINAL_PUNCTUATION))
        or (
            bool(document_core)
            and layout.startswith(document_core)
            and len(layout) >= len(document_core) + 4
        )
    ):
        chosen = layout
    elif document_valid:
        chosen = document
    elif metadata_valid:
        chosen = metadata
    else:
        chosen = stem
    return _strip_title_punctuation(normalise_title(chosen)) or stem


def _looks_like_authors(text: str) -> bool:
    compact = text.strip()
    if not compact or len(compact) > 200:
        return False
    if any(marker in compact.lower() for marker in AFFILIATION_MARKERS):
        return False
    uppercase = len(re.findall(r"[A-ZÀ-ÖØ-Þ]", compact))
    return uppercase >= 2 and ("," in compact or len(compact.split()) >= 2)


def _clean_authors(text: str) -> list[str]:
    value = re.sub(r"\bID\b", " ", text)
    value = re.sub(r"(?<=[A-Za-z])\d+", " ", value)
    value = re.sub(r"\b\d+\b", " ", value)
    value = value.replace("*", " ").replace("†", " ").replace("‡", " ")
    value = re.sub(r"\s+", " ", value)
    names: list[str] = []
    for part in re.split(r"[,;]|\band\b", value):
        part = part.strip(" .;")
        if not part or "@" in part:
            continue
        part = re.sub(r"([a-z])\.([A-Z])", r"\1. \2", part)
        part = re.sub(r"\s+", " ", part).strip()
        if len(re.findall(r"[A-ZÀ-ÖØ-Þ]", part)) >= 2:
            names.append(part)
    return names


def _extract_layout_metadata(first_page: Any, page_h: float, lines: list[dict[str, Any]] | None = None) -> tuple[str, list[str]]:
    raw_lines = []
    rotated_layout = lines is not None
    if rotated_layout:
        # Rotation-normalised character geometry already carries per-line text
        # and font size; reuse it instead of asking pdfplumber for interleaved
        # glyph runs on a baked-rotation page.  The lines are in reading order,
        # so synthetic vertical positions keep the title/author heuristics
        # usable even when the visual text flow runs sideways.
        usable = [
            line
            for line in (lines or [])
            if (line.get("text") or "").strip() and not _is_watermark(line.get("text") or "")
        ]
        for position, line in enumerate(usable):
            top = 0.06 * page_h + position * 30.0
            size = float(line.get("size") or 0)
            raw_lines.append(
                {
                    "text": (line.get("text") or "").strip(),
                    "size": size,
                    "top": top,
                    "bottom": top + max(size, 1.0),
                }
            )
    else:
        for line in first_page.extract_text_lines():
            if not line.get("chars") or not (line.get("text") or "").strip():
                continue
            text = _line_from_chars(line["chars"], "single")["text"].strip()
            if not text or _is_watermark(text):
                continue
            sizes = [float(char.get("size") or 0) for char in line["chars"]]
            size = sorted(sizes)[len(sizes) // 2] if sizes else 0.0
            raw_lines.append({"text": text, "size": size, "top": float(line["top"]), "bottom": float(line["bottom"])})

    body_sizes = [line["size"] for line in raw_lines if 0.1 * page_h < line["top"] < 0.9 * page_h and line["size"] > 0]
    body_size = sorted(body_sizes)[len(body_sizes) // 2] if body_sizes else 0.0
    title_floor = 6.0 if rotated_layout else 10.0
    candidates = [
        line
        for line in raw_lines
        if line["top"] < 0.45 * page_h
        and line["top"] > 0.05 * page_h
        and line["size"] > max(title_floor, body_size * 1.25)
        and line["text"].strip().upper() not in TITLE_SKIP
    ]
    if not candidates:
        return "", []
    max_size = max(line["size"] for line in candidates)
    start_index = next(index for index, line in enumerate(raw_lines) if line in candidates and line["size"] >= max_size * 0.95)
    title_lines = [raw_lines[start_index]]
    for line in raw_lines[start_index + 1 :]:
        if line["size"] < max_size * 0.85:
            break
        if line["top"] - title_lines[-1]["bottom"] > 35:
            break
        if line["text"].strip().upper() in TITLE_SKIP:
            continue
        title_lines.append(line)
    title = ""
    for line in title_lines:
        piece = line["text"].strip()
        if not piece:
            continue
        if title.endswith("-"):
            title += piece
        else:
            title = f"{title} {piece}".strip()
    title_bottom = title_lines[-1]["bottom"]

    author_min = 6.5 if not rotated_layout else max(3.0, body_size * 0.6)
    author_max = 13.0 if not rotated_layout else max(13.0, body_size * 2.4)
    authors: list[str] = []
    collecting = False
    for line in raw_lines:
        if line["top"] <= title_bottom + 2:
            continue
        if line["top"] > title_bottom + 120:
            break
        if not collecting:
            if author_min <= line["size"] <= author_max and _looks_like_authors(line["text"]):
                authors = _clean_authors(line["text"])
                collecting = True
            continue
        if author_min <= line["size"] <= author_max and _looks_like_authors(line["text"]):
            authors.extend(_clean_authors(line["text"]))
        else:
            break
    return title.strip(), authors


def _extract_doi(lines: list[str]) -> str | None:
    plos = re.compile(r"10\.\d{4,9}/journal\.(?:pone|pmed|pgen|pcbi|pntd|ppat)\.\d{6,7}")
    generic = re.compile(r"10\.\d{4,9}/[A-Za-z0-9._;()/:\-]{3,60}")
    candidates: list[str] = []
    for index, line in enumerate(lines):
        variants = [line]
        if index + 1 < len(lines):
            variants.append(line + lines[index + 1])
        for variant in variants:
            compact = re.sub(r"\s+", "", variant)
            for match in plos.findall(compact):
                candidates.append(match)
            if not candidates:
                for match in generic.findall(compact):
                    candidates.append(match.rstrip(".,;"))
    if not candidates:
        return None
    # Prefer publisher-style complete DOIs, then longer valid candidates.
    return max(candidates, key=lambda value: (bool(plos.fullmatch(value)), len(value)))
