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
    r"(%|％|名|人|岁|组|次|分钟|天|周|个月|月|年|万|千|分|项|个|条|种|类|"
    + _SCALE_UNIT
    + r"|samples?|features?|participants?|subjects?|children|students?|years?|points?"
    r"|images?|classes?|groups?|conditions?|trials?|sites?|items?)?",
    re.I,
)
CRITICAL_UNITS = {
    "%",
    "％",
    "名",
    "人",
    "岁",
    "组",
    "次",
    "分钟",
    "天",
    "周",
    "个月",
    "月",
    "分",
    "项",
    "个",
    "条",
    "种",
    "类",
    "participant",
    "participants",
    "child",
    "children",
    "student",
    "students",
    "year",
    "years",
    "point",
    "points",
    "sample",
    "samples",
    "feature",
    "features",
    "subject",
    "subjects",
    "group",
    "groups",
    "image",
    "images",
    "class",
    "classes",
    "condition",
    "conditions",
    "trial",
    "trials",
    "site",
    "sites",
    "item",
    "items",
}

_GLUED_UNIT = (
    r"(?:samples?|features?|participants?|subjects?|children|students?|years?|points?|"
    r"images?|classes?|groups?|conditions?|trials?|sites?|items?)"
)
_CN_NUMERAL_CHARS = "零〇一二两三四五六七八九十百千万亿"
_CN_DIGIT_VALUES = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
CN_NUMBER = re.compile(
    rf"(?<![{_CN_NUMERAL_CHARS}])([{_CN_NUMERAL_CHARS}]+)\s*(组|名|人|项|条|种|类|分|个)"
)
_SCORE_CONTEXT = re.compile(r"(?:评分|得分|满分|打分|给分|总分|扣分|分数)\s*$")
_MODEL_NAME = re.compile(
    r"(catboost|xgboost|xgb|lgbm|lightgbm|resnet|bert|gpt|vit|roberta|deberta|llama|qwen|"
    r"mobilenet|efficientnet|yolo|t5|clip|sam|convnext|whisper|version|v)\s*[-–]?\s*$",
    re.I,
)
_PROTECTED_IDENTIFIER = re.compile(
    r"https?://\S+|www\.\S+|doi:\s*\S+|10\.\d{4,9}/[^\s，。；]+"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\b[0-9a-fA-F]{16,}\b",
    re.I,
)

_EN_NUMBER_VALUES = {
    "zero": 0.0,
    "one": 1.0,
    "two": 2.0,
    "three": 3.0,
    "four": 4.0,
    "five": 5.0,
    "six": 6.0,
    "seven": 7.0,
    "eight": 8.0,
    "nine": 9.0,
    "ten": 10.0,
    "eleven": 11.0,
    "twelve": 12.0,
    "thirteen": 13.0,
    "fourteen": 14.0,
    "fifteen": 15.0,
    "sixteen": 16.0,
    "seventeen": 17.0,
    "eighteen": 18.0,
    "nineteen": 19.0,
    "twenty": 20.0,
    "thirty": 30.0,
    "forty": 40.0,
    "fifty": 50.0,
    "sixty": 60.0,
    "seventy": 70.0,
    "eighty": 80.0,
    "ninety": 90.0,
    "hundred": 100.0,
}
EN_NUMBER = re.compile(r"\b(" + "|".join(_EN_NUMBER_VALUES) + r")\b", re.I)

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


def _deglue_plain(text: str) -> str:
    text = re.sub(rf"(?<=[A-Za-z])(?=\d+(?={_GLUED_UNIT}))", " ", text)
    text = re.sub(rf"(?<=\d)(?={_GLUED_UNIT})", " ", text)
    text = re.sub(r"(?<=[A-Za-z])(?=\d{1,3}(?:,\d{3})+(?![0-9]))", " ", text)
    return text


def _deglue_measurements(text: str) -> str:
    spans = [match.span() for match in _PROTECTED_IDENTIFIER.finditer(text)]
    if not spans:
        return _deglue_plain(text)
    chunks: list[str] = []
    last = 0
    for start, end in spans:
        chunks.append(_deglue_plain(text[last:start]))
        chunks.append(text[start:end])
        last = end
    chunks.append(_deglue_plain(text[last:]))
    return "".join(chunks)


def _cn_adverbial_shifen(text: str, match: re.Match[str]) -> bool:
    if match.group(1) != "十" or match.group(2) != "分":
        return False
    rest = text[match.end() :].lstrip()
    first = rest[0] if rest else ""
    if _SCORE_CONTEXT.search(text[: match.start()]) and not (
        first and "\u4e00" <= first <= "\u9fff"
    ):
        return False
    if not rest or first in "钟之制":
        return False
    return "\u4e00" <= first <= "\u9fff"


def _parse_cn_number(token: str) -> float | None:
    if token in _CN_DIGIT_VALUES:
        return float(_CN_DIGIT_VALUES[token])
    if "十" not in token or token.count("十") != 1:
        return None
    left, right = token.split("十")
    if left and left not in _CN_DIGIT_VALUES:
        return None
    if right and right not in _CN_DIGIT_VALUES:
        return None
    if left in ("零", "〇") or right in ("零", "〇"):
        return None
    tens = _CN_DIGIT_VALUES[left] if left else 1
    ones = _CN_DIGIT_VALUES[right] if right else 0
    return float(tens * 10 + ones)


def _cn_values(text: str) -> list[tuple[float, str]]:
    values: list[tuple[float, str]] = []
    for match in CN_NUMBER.finditer(text):
        if _cn_adverbial_shifen(text, match):
            continue
        value = _parse_cn_number(match.group(1))
        if value is None:
            continue
        values.append((value, match.group(2)))
    return values


def _is_model_version(text: str, start: int) -> bool:
    return bool(_MODEL_NAME.search(text[max(0, start - 24) : start]))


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
    if evidence_side:
        text = _deglue_measurements(text)
    values: list[tuple[float, str]] = []
    identifier_spans = _identifier_spans(text) if evidence_side else []
    for match in NUMBER.finditer(text):
        start, end = match.span()
        if evidence_side and any(
            span_start < end and start < span_end for span_start, span_end in identifier_spans
        ):
            continue
        raw, unit = match.group(1), (match.group(2) or "").lower()
        source_unit = unit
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
        if evidence_side and _is_metadata(
            text, start, end, value, unit, strict_page=True, original_unit=source_unit
        ):
            continue
        values.append((value, unit))
    values.extend(_cn_values(text))
    if evidence_side:
        for match in EN_NUMBER.finditer(text):
            values.append((_EN_NUMBER_VALUES[match.group(1).lower()], ""))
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
    original_unit: str = "",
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
        and float(value).is_integer()
        and after.startswith(".")
        and value < 100
        and (start == 0 or text[start - 1].isspace() or text[start - 1] in "。；;")
    ):
        return True
    # Document version numbers only for a unitless token.
    if not original_unit and re.search(r"version\s*$", before, re.I):
        return True
    if re.match(r"-?[dD](?![A-Za-z])", text[end:]):
        return True
    # Volume/issue in parentheses only when the surrounding text is citation metadata.
    if before.endswith("(") and after.startswith(")") and any(marker in window for marker in ("plos", "volume", "issue", "no.")):
        return True
    return False


def _matches_rounding(value: float, other: float, *, precision_step: float | None) -> bool:
    if precision_step is None or precision_step <= 0:
        return False
    # Allow conservative rounding only when evidence carries extra precision
    # beyond the claimed step (e.g., 95.6% -> 96%, 0.874 -> 0.87).
    scaled = other / precision_step
    if abs(scaled - round(scaled)) <= 1e-6:
        return False
    return abs(other - value) <= 0.5 * precision_step + 1e-6


def _supported(
    value: float,
    unit: str,
    evidence_values: list[tuple[float, str]],
    *,
    precision_step: float | None = None,
) -> bool:
    for other, other_unit in evidence_values:
        if abs(value - other) < 1e-9:
            return True
        if _matches_rounding(value, other, precision_step=precision_step):
            return True
        # 0.42 vs 42% (or 42 vs 0.42) equivalence, plus rounded forms (0.956 -> 96%, 95.6% -> 0.96).
        if unit in ("%", "％") and other_unit not in ("%", "％"):
            pct = other * 100
            if abs(value - pct) < 1e-6 or _matches_rounding(value, pct, precision_step=precision_step):
                return True
        if other_unit in ("%", "％") and unit not in ("%", "％"):
            frac = other / 100
            if abs(other - value * 100) < 1e-6 or _matches_rounding(value, frac, precision_step=precision_step):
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
        source_unit = unit
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        # Normalize magnitude suffixes on the model side too, so "110万" matches
        # an evidence value of "1.1M" (both 1,100,000).
        raw_decimals = len(raw.split(".", 1)[1]) if "." in raw else 0
        scale_factor = SCALE.get(unit, 1.0)
        if unit in SCALE:
            value *= SCALE[unit]
            unit = ""
        precision_step = (10.0 ** (-raw_decimals)) * scale_factor
        before = text[max(0, start - 2) : start]
        after = text[end : end + 2]
        if "第" in before or after.startswith("页"):
            continue
        if unit == "年" and 1900 <= value <= 2100:
            continue
        if not unit and 1900 <= value <= 2100:
            continue
        if _is_metadata(text, start, end, value, unit, original_unit=source_unit):
            continue
        if not source_unit and _is_model_version(text, start):
            continue
        context = text[max(0, start - 30) : end + 30]
        if not _critical(value, unit, context):
            continue
        if _supported(value, unit, evidence_values, precision_step=precision_step):
            continue
        token = f"{raw}{unit}" if unit else raw
        issues.append(NumericIssue(token=token, reason=f"引用原文中未找到可对应的数值 {token}"))
    for match in CN_NUMBER.finditer(text):
        if _cn_adverbial_shifen(text, match):
            continue
        unit = match.group(2)
        value = _parse_cn_number(match.group(1))
        if value is None:
            issues.append(
                NumericIssue(
                    token=match.group(0),
                    reason=f"中文数字无法完整核验 {match.group(0)}",
                )
            )
            continue
        if _supported(value, unit, evidence_values, precision_step=1.0):
            continue
        issues.append(
            NumericIssue(token=match.group(0), reason=f"引用原文中未找到可对应的数值 {match.group(0)}")
        )
    return NumericReport(ok=not issues, issues=issues)


def rationale(report: NumericReport) -> str:
    return "；".join(issue.reason for issue in report.issues)
