"""Query text recognition shared by retrieval, query expansion and chat scope.

Paper references are ASCII identifiers that may touch CJK text directly
(``P1的``, ``比较P2和P3``). Word boundaries are unreliable there because CJK
characters count as word characters in Python regex. ASCII-safe lookarounds
keep the existing identifier behaviour: ``P123`` and ``PDF1`` are not refs.
"""

from __future__ import annotations

import re
from typing import NamedTuple

PAPER_REF = re.compile(r"(?<![A-Za-z0-9_])P\d{1,2}(?![0-9A-Za-z_])")
PAPER_LABEL = re.compile(r"^P\d+$")
CJK = re.compile(r"[\u4e00-\u9fff]")

# Selection syntax is broader than the identifier-shaped PAPER_REF kept for
# query expansion: questions name papers with ranges, Chinese ordinals and
# exclusions, and a missing paper must still count as an explicit scope.
_DIGITS = "零一二三四五六七八九"
_ORDINAL = rf"(?:[0-9]{{1,3}}|[{_DIGITS}两]?十[{_DIGITS}]?|[{_DIGITS}两])"
_TO = r"\s*(?:到|至|[-–—~～])\s*"
_ORDINAL_RANGE = re.compile(rf"第\s*(?P<start>{_ORDINAL})\s*篇?{_TO}第?\s*(?P<end>{_ORDINAL})\s*篇")
_ORDINAL_REF = re.compile(rf"第\s*(?P<ordinal>{_ORDINAL})\s*篇")
_FIRST_N = re.compile(rf"(?<!目)(?<!当)前\s*(?P<count>{_ORDINAL})\s*篇")
_LABEL_RANGE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<first_prefix>[Pp])(?P<first>[0-9]{{1,3}}){_TO}"
    rf"(?:(?P<last_prefix>[Pp]))?(?P<last>[0-9]{{1,3}})(?![0-9A-Za-z_])"
)
_UPPER_LOOSE_LABEL_REF = re.compile(r"(?<![A-Za-z0-9_])P(?P<number>[0-9]{1,3})(?![0-9A-Za-z_])")
_LOWER_LABEL_REF = re.compile(r"(?<![A-Za-z0-9_])p[0-9]{1,2}(?![0-9A-Za-z_])")
_LOWER_LOOSE_LABEL_REF = re.compile(r"(?<![A-Za-z0-9_])p(?P<number>[0-9]{1,3})(?![0-9A-Za-z_])")
_ANY_LABEL_REF = re.compile(r"(?<![A-Za-z0-9_])[Pp][0-9]{1,3}(?![0-9A-Za-z_])")
_INCLUSION_START = (
    r"(?:比较|对比|对照|逐篇|概括|总结|其余|其他|剩下|剩余"
    r"|只(?:讲|谈|看|说|聊|讨论|比较|对比|分析|概括|总结|列出|介绍)"
    r"|仅(?:讲|谈|看|说|比较|对比|分析|列出|介绍))"
)
_EXCLUSION = re.compile(
    r"(?:除了|除去|不包括|不包含|排除|剔除|去掉|不要|除(?=[^，,。；;\n]{0,20}?外))"
    rf"\s*(?P<body>[^，,。；;\n]*?(?:外|(?=[，,。；;\n]|$)|(?={_INCLUSION_START})))"
)
# Lowercase labels p2/p53 are ordinary identifiers unless an explicit limiter
# or another unambiguous paper construct anchors them.
_EXPLICIT_SELECTION_CUE = re.compile(
    r"只(?:讲|谈|看|说|聊|讨论|比较|对比|分析|概括|总结|列出|介绍)"
    r"|仅(?:讲|谈|看|说|比较|对比|分析|列出|介绍)"
    r"|除了|除去|不包括|不包含|排除|剔除|去掉|不要"
)
# Uppercase P100/P123 are paper-shaped and may use broader selection wording.
_UPPER_LOOSE_CUE = re.compile(
    r"只(?:讲|谈|看|说|聊|讨论|比较|对比|要|用|分析|概括|总结|列出|介绍)"
    r"|仅(?:讲|谈|看|说|比较|对比|要|用|列出|介绍)"
    r"|比较|对比|对照|除了|除去|不包括|不包含|排除|剔除|去掉|不要"
)
_FULLWIDTH_LABELS = str.maketrans("Ｐｐ０１２３４５６７８９", "Pp0123456789")
STOP_PHRASES = [
    "是多少",
    "有多少",
    "是什么",
    "为什么",
    "怎么样",
    "如何",
    "请问",
    "是否",
    "哪些",
    "分别",
    "以及",
    "根据",
    "论文",
    "文献",
    "作者",
    "研究",
    "结果",
]
TOKEN_EDGE_CHARS = "的了和与及在"


def strip_paper_references(text: str, replacement: str = " ") -> str:
    return PAPER_REF.sub(replacement, text or "")


class PaperSelection(NamedTuple):
    """Paper numbers named by a question and how they bound the scope."""

    numbers: set[int]
    excluded: set[int]
    first: int | None
    explicit: bool


def _ordinal_number(value: str) -> int:
    if value.isdecimal():
        return int(value)
    value = value.replace("两", "二")
    if "十" in value:
        tens, units = value.split("十", 1)
        return (_DIGITS.index(tens) if tens else 1) * 10 + (_DIGITS.index(units) if units else 0)
    return _DIGITS.index(value)


def _add_range(numbers: set[int], first: int, last: int) -> None:
    low, high = sorted((first, last))
    numbers.update(range(low, high + 1))


def _numbers_in_text(
    text: str,
    *,
    uppercase_loose_labels: bool,
    lowercase_labels: bool,
    lowercase_loose_labels: bool = False,
    include_first_n: bool = False,
) -> set[int]:
    numbers: set[int] = set()
    for match in _LABEL_RANGE.finditer(text):
        if match["first_prefix"] == "P" or match["last_prefix"] == "P" or lowercase_labels:
            _add_range(numbers, int(match["first"]), int(match["last"]))
    for match in _ORDINAL_RANGE.finditer(text):
        _add_range(numbers, _ordinal_number(match["start"]), _ordinal_number(match["end"]))
    for match in _ORDINAL_REF.finditer(text):
        numbers.add(_ordinal_number(match["ordinal"]))
    upper_ref = _UPPER_LOOSE_LABEL_REF if uppercase_loose_labels else PAPER_REF
    for match in upper_ref.finditer(text):
        numbers.add(int(match[0][1:]))
    if lowercase_labels:
        lower_ref = _LOWER_LOOSE_LABEL_REF if lowercase_loose_labels else _LOWER_LABEL_REF
        for match in lower_ref.finditer(text):
            numbers.add(int(match[0][1:]))
    if include_first_n:
        for match in _FIRST_N.finditer(text):
            count = _ordinal_number(match["count"])
            if count > 0:
                numbers.update(range(1, count + 1))
    return numbers


def _is_bare_label(text: str) -> bool:
    remainder = _ANY_LABEL_REF.sub("", text)
    return not re.sub(r"[\s，,。.？?！!；;：:、~～\-–—]+", "", remainder)


def paper_scope_in_question(question: str) -> PaperSelection:
    """Parse exclusion, first-N, range, ordinal and explicit-P paper scopes.

    Lowercase ``p53``/``p21`` are scientific identifiers unless an explicit
    selection verb or another paper construct anchors them. ``P123`` stays a
    long identifier; ``P100`` in ``只讲 P100`` is explicit and resolves to an
    empty scope when that paper does not exist.
    """
    text = (question or "").translate(_FULLWIDTH_LABELS)
    excluded: set[int] = set()
    masked = text
    for match in reversed(list(_EXCLUSION.finditer(text))):
        excluded.update(
            _numbers_in_text(
                match["body"],
                uppercase_loose_labels=True,
                lowercase_labels=True,
                lowercase_loose_labels=True,
                include_first_n=True,
            )
        )
        masked = masked[: match.start()] + " " * (match.end() - match.start()) + masked[match.end():]
    first: int | None = None
    for match in _FIRST_N.finditer(masked):
        count = _ordinal_number(match["count"])
        if count > 0:
            first = count if first is None else min(first, count)
    has_construct = bool(
        _LABEL_RANGE.search(masked)
        or _ORDINAL_RANGE.search(masked)
        or _ORDINAL_REF.search(masked)
        or first is not None
    )
    bare = _is_bare_label(masked)
    uppercase_label_present = bool(PAPER_REF.search(masked))
    ordinal_present = bool(_ORDINAL_RANGE.search(masked) or _ORDINAL_REF.search(masked) or first is not None)
    explicit_selection = bool(_EXPLICIT_SELECTION_CUE.search(masked))
    uppercase_loose_labels = has_construct or bool(_UPPER_LOOSE_CUE.search(masked)) or bare
    lowercase_labels = explicit_selection or uppercase_label_present or ordinal_present
    numbers = _numbers_in_text(
        masked,
        uppercase_loose_labels=uppercase_loose_labels,
        lowercase_labels=lowercase_labels,
        lowercase_loose_labels=explicit_selection,
    )
    return PaperSelection(numbers, excluded, first, bool(numbers or excluded or first is not None))


def paper_numbers_in_question(question: str) -> set[int]:
    """Every paper number named by the question, including excluded ones."""
    selection = paper_scope_in_question(question)
    numbers = set(selection.numbers) | set(selection.excluded)
    if selection.first is not None:
        numbers.update(range(1, selection.first + 1))
    return numbers


def clean_question(question: str) -> str:
    text = strip_paper_references(question)
    return re.sub(r"[^\w\u4e00-\u9fff\-]+", " ", text).strip()


def question_digits(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def keywords_for_query(question: str) -> list[str]:
    """Turn a natural-language question into 2-6 local search terms.

    Chinese questions have no spaces, so we strip question phrases and paper
    references first; the remaining span is a usable FTS trigram phrase.
    """
    text = strip_paper_references(question)
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text)
    for phrase in STOP_PHRASES:
        text = text.replace(phrase, " ")
    tokens: list[str] = []
    for token in text.split():
        token = token.strip(TOKEN_EDGE_CHARS)
        if len(token) >= 2:
            tokens.append(token)
    return tokens[:6]
