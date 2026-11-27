"""Deterministic numeric support checks for citations.

Model text may rewrite numbers (96 -> 96.0, 42% -> 0.42). We check each critical
numeric token against the cited evidence text, allowing equivalent values, and
return human-readable reasons instead of trusting relevance alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# A standalone m/M means "million" only when the token terminates at the end of
# the text, whitespace or sentence punctuation. A compound unit continuation
# (m⁻¹, m⁴, mµ, mμ, m², m³, mΩ, m2, m·s, m/s, m^2, mg, min, ...) keeps the
# plain number. This positive rule covers unknown future unit symbols without
# growing a blacklist.
_SCALE_TERMINATORS = r"(?=$|\s|[.,;:!?，。；：！？、…])"
_SCALE_UNIT = r"(?:million(?![A-Za-z0-9²³Ω·/])|k(?![A-Za-z0-9²³Ω·/])|m" + _SCALE_TERMINATORS + r")"
# Digits after a caret are exponents (m^2, 10^3), not standalone measurements.
NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.\[])(?<!\^)(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(%|％|名|人|岁|组|次|分钟|天|周|个月|月|年|万|千|" + _SCALE_UNIT + r"|participants?|children|students?|years?|points?)?",
    re.I,
)
CRITICAL_UNITS = {"%", "％", "名", "人", "岁", "组", "次", "分钟", "天", "周", "个月", "月", "participant", "participants", "child", "children", "student", "students", "year", "years", "point", "points"}

# Magnitude suffixes: "110万" and "1.1M" are the same quantity (1,100,000).
# Normalize them to absolute values so equivalent rewrites are not flagged.
SCALE = {"万": 1e4, "千": 1e3, "k": 1e3, "m": 1e6, "million": 1e6}

# Identifiers (UUIDs, hex file hashes) embed digit runs that are not measurements.
# A title parsed as "8e02236d-053f-4302-..." must not flag 053 / 4302 as facts.
IDENTIFIER = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\b[0-9a-fA-F]{7,}(?:-[0-9a-fA-F]{3,})+\b"
    r"|\b[0-9a-fA-F]{16,}\b"
)


def _identifier_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in IDENTIFIER.finditer(text):
        token = match.group(0)
        # Pure digit runs stay on the normal measurement path; only hex tokens
        # with at least one letter are treated as opaque identifiers.
        if not re.search(r"[a-fA-F]", token):
            continue
        spans.append(match.span())
    return spans


@dataclass
class NumericIssue:
    token: str
    reason: str


@dataclass
class NumericReport:
    ok: bool
    issues: list[NumericIssue] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "issues": [{"token": issue.token, "reason": issue.reason} for issue in self.issues]}


def _values(text: str, *, evidence_side: bool = False) -> list[tuple[float, str]]:
    values: list[tuple[float, str]] = []
    identifier_spans = _identifier_spans(text) if evidence_side else []
    for match in NUMBER.finditer(text):
        start, end = match.span()
        if evidence_side and any(
            span_start < end and start < span_end for span_start, span_end in identifier_spans
        ):
            continue
        raw, unit = match.group(1), (match.group(2) or "").lower()
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        # Normalize magnitude suffixes so "110万" and "1.1M" compare as equals.
        if unit in SCALE:
            value *= SCALE[unit]
            unit = ""
        # Years and section numbers are not factual measurements.
        if 1900 <= value <= 2100 and len(raw) == 4 and (not unit or (evidence_side and unit == "年")):
            continue
        if evidence_side and _is_metadata(text, start, end, value, unit, strict_page=True):
            continue
        values.append((value, unit))
    return values


MEASURE_CONTEXT = re.compile(
    r"(mean|average|proportion|percent|percentage|effect|sample|participant|children|child|student|"
    r"n\s*=|m\s*=|sd|样本|比例|百分比|效应|均值|标准差|参与者|被试|儿童|学生|人数|年龄|得分)",
    re.I,
)


def _critical(value: float, unit: str, context: str) -> bool:
    if unit in CRITICAL_UNITS:
        return True
    # Integers >=10 are factual candidates (sample sizes, counts, scores).
    if float(value).is_integer() and value >= 10:
        return True
    return bool(MEASURE_CONTEXT.search(context))


def _is_metadata(
    text: str,
    start: int,
    end: int,
    value: float,
    unit: str,
    *,
    strict_page: bool = False,
) -> bool:
    before = text[max(0, start - 16) : start]
    after = text[end : end + 16]
    window = text[max(0, start - 24) : end + 24].lower()
    # DOI/link only when this token is locally part of the identifier.
    if re.search(r"(doi\s*:\s*|doi\.org/|https?://\S*/)\s*$", before, re.I):
        return True
    if before.rstrip().endswith("/") or after.startswith("/"):
        return True
    # Page ranges need a page/pp context near the token.
    if ("page" in window or "pp." in window or re.search(r"\bp\.", window)) and (
        after.startswith(("-", "–", "—", "..")) or before.endswith(("-", "–", "—", ".."))
    ):
        return True
    # Evidence text often carries "page 42"/"第 42 页" without a range.
    if strict_page and (
        re.search(r"(pages?|p\.|pp\.|第)\s*$", before, re.I) or re.match(r"\s*页", after)
    ):
        return True
    # Figure/table/section numbers.
    if re.search(r"(figure|fig\.|table|第)\s*$", before, re.I) or after.startswith("页"):
        return True
    # A section-number period only applies to a bare number ("1. Introduction");
    # "96 participants." ends a sentence and is still a measurement.
    if (
        not unit
        and after.startswith(".")
        and value < 100
        and (start == 0 or text[start - 1].isspace() or text[start - 1] in "。；;")
    ):
        return True
    # Document version numbers.
    if re.search(r"version\s*$", before, re.I):
        return True
    if re.match(r"-?[dD](?![A-Za-z])", text[end:]):
        return True
    # Volume/issue in parentheses only when the surrounding text is citation metadata.
    if before.endswith("(") and after.startswith(")") and any(marker in window for marker in ("plos", "volume", "issue", "no.")):
        return True
    return False


def _supported(value: float, unit: str, evidence_values: list[tuple[float, str]]) -> bool:
    for other, other_unit in evidence_values:
        if abs(value - other) < 1e-9:
            return True
        # 0.42 vs 42% (or 42 vs 0.42) equivalence.
        if unit in ("%", "％") and other_unit not in ("%", "％") and abs(value - other * 100) < 1e-6:
            return True
        if other_unit in ("%", "％") and unit not in ("%", "％") and abs(other - value * 100) < 1e-6:
            return True
    return False


def verify_numbers(text: str, evidence_texts: list[str]) -> NumericReport:
    evidence_values = [item for quote in evidence_texts for item in _values(quote, evidence_side=True)]
    issues: list[NumericIssue] = []
    identifier_spans = _identifier_spans(text)
    for match in NUMBER.finditer(text):
        start, end = match.span()
        if any(span_start < end and start < span_end for span_start, span_end in identifier_spans):
            continue
        raw, unit = match.group(1), (match.group(2) or "").lower()
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        # Normalize magnitude suffixes on the model side too, so "110万" matches
        # an evidence value of "1.1M" (both 1,100,000).
        if unit in SCALE:
            value *= SCALE[unit]
            unit = ""
        before = text[max(0, start - 2) : start]
        after = text[end : end + 2]
        if "第" in before or after.startswith("页"):
            continue
        if unit == "年" and 1900 <= value <= 2100:
            continue
        if not unit and 1900 <= value <= 2100:
            continue
        if _is_metadata(text, start, end, value, unit):
            continue
        context = text[max(0, start - 30) : end + 30]
        if not _critical(value, unit, context):
            continue
        if _supported(value, unit, evidence_values):
            continue
        token = f"{raw}{unit}" if unit else raw
        issues.append(NumericIssue(token=token, reason=f"引用原文中未找到可对应的数值 {token}"))
    return NumericReport(ok=not issues, issues=issues)


def rationale(report: NumericReport) -> str:
    return "；".join(issue.reason for issue in report.issues)
