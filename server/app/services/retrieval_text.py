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
    rf"(?<![A-Za-z0-9_])P(?P<first>[0-9]{{1,3}}){_TO}P(?P<last>[0-9]{{1,3}})(?![0-9A-Za-z_])"
)
_UPPER_LOOSE_LABEL_REF = re.compile(r"(?<![A-Za-z0-9_])P(?P<number>[0-9]{1,3})(?![0-9A-Za-z_])")
_EXCLUSION_MARKER = re.compile(
    r"除了|除去|不包括|不包含|排除|剔除|去掉|不要"
    r"|(?<![A-Za-z0-9_\u4e00-\u9fff])除(?=[^，,。；;\n]{0,20}?外)"
)
_LIST_CONNECTOR = re.compile(r"\s*(?:以及|和|与|及|、)\s*")
_LIST_TERMINATOR = re.compile(r"\s*(?:之外|以外|外)")
_LIST_RANGE = re.compile(
    r"(?<![A-Za-z0-9_])P(?P<first>[0-9]{1,3})\s*(?:到|至|[-–—~～])\s*P(?P<last>[0-9]{1,3})(?![0-9A-Za-z_])"
)
_LIST_ORDINAL_RANGE = re.compile(rf"第\s*(?P<start>{_ORDINAL})\s*篇?\s*(?:到|至|[-–—~～])\s*第?\s*(?P<end>{_ORDINAL})\s*篇")
_LIST_ORDINAL = re.compile(rf"第\s*(?P<ordinal>{_ORDINAL})\s*篇")
_LIST_LABEL = re.compile(r"(?<![A-Za-z0-9_])P(?P<number>[0-9]{1,3})(?![0-9A-Za-z_])")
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


def _numbers_in_text(text: str, *, loose_labels: bool, include_first_n: bool = False) -> set[int]:
    numbers: set[int] = set()
    for match in _LABEL_RANGE.finditer(text):
        _add_range(numbers, int(match["first"]), int(match["last"]))
    for match in _ORDINAL_RANGE.finditer(text):
        _add_range(numbers, _ordinal_number(match["start"]), _ordinal_number(match["end"]))
    for match in _ORDINAL_REF.finditer(text):
        numbers.add(_ordinal_number(match["ordinal"]))
    label_ref = _UPPER_LOOSE_LABEL_REF if loose_labels else PAPER_REF
    for match in label_ref.finditer(text):
        numbers.add(int(match[0][1:]))
    if include_first_n:
        for match in _FIRST_N.finditer(text):
            count = _ordinal_number(match["count"])
            if count > 0:
                numbers.update(range(1, count + 1))
    return numbers


def _is_bare_label(text: str) -> bool:
    remainder = _UPPER_LOOSE_LABEL_REF.sub("", text)
    return not re.sub(r"[\s，,。.？?！!；;：:、~～\-–—]+", "", remainder)


def _skip_spaces(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _consume_paper_item(text: str, index: int) -> tuple[set[int], int] | None:
    """Consume one paper label, range or ordinal at *index*.

    Anything else ends the exclusion list; a following inclusive clause is
    therefore never read as another excluded item.
    """
    start = _skip_spaces(text, index)
    match = _LIST_RANGE.match(text, start)
    if match:
        numbers: set[int] = set()
        _add_range(numbers, int(match["first"]), int(match["last"]))
        return numbers, match.end()
    match = _LIST_ORDINAL_RANGE.match(text, start)
    if match:
        numbers = set()
        _add_range(numbers, _ordinal_number(match["start"]), _ordinal_number(match["end"]))
        return numbers, match.end()
    match = _LIST_ORDINAL.match(text, start)
    if match:
        return {_ordinal_number(match["ordinal"])}, match.end()
    match = _FIRST_N.match(text, start)
    if match:
        count = _ordinal_number(match["count"])
        return (set(range(1, count + 1)) if count > 0 else set()), match.end()
    match = _LIST_LABEL.match(text, start)
    if match:
        return {int(match["number"])}, match.end()
    return None


def _consume_paper_list(text: str, index: int) -> tuple[set[int], int]:
    numbers: set[int] = set()
    item = _consume_paper_item(text, index)
    if item is None:
        return numbers, index
    item_numbers, end = item
    numbers |= item_numbers
    while True:
        connector = _LIST_CONNECTOR.match(text, end)
        if connector is None:
            break
        item = _consume_paper_item(text, connector.end())
        if item is None:
            break
        item_numbers, end = item
        numbers |= item_numbers
    return numbers, end


def _exclusion_spans(text: str) -> list[tuple[int, int, set[int]]]:
    spans: list[tuple[int, int, set[int]]] = []
    position = 0
    while True:
        marker = _EXCLUSION_MARKER.search(text, position)
        if marker is None:
            break
        numbers, end = _consume_paper_list(text, marker.end())
        if not numbers:
            position = marker.end()
            continue
        terminator = _LIST_TERMINATOR.match(text, end)
        if terminator is not None:
            end = terminator.end()
        spans.append((marker.start(), end, numbers))
        position = end
    return spans


def paper_scope_in_question(question: str) -> PaperSelection:
    """Parse exclusion, first-N, range, ordinal and explicit-P paper scopes.

    Paper labels are uppercase ``P`` only; lowercase ``p53``/``p21`` stay
    scientific identifiers. An exclusion is a bounded list of labels, ranges
    or ordinals, so a following inclusive clause never enters ``excluded``.
    ``P123`` stays a long identifier; ``P100`` in ``只讲 P100`` is explicit and
    resolves to an empty scope when that paper does not exist.
    """
    text = (question or "").translate(_FULLWIDTH_LABELS)
    excluded: set[int] = set()
    masked = text
    for start, end, numbers in reversed(_exclusion_spans(text)):
        excluded |= numbers
        masked = masked[:start] + " " * (end - start) + masked[end:]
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
    loose_labels = has_construct or bool(_UPPER_LOOSE_CUE.search(masked)) or _is_bare_label(masked)
    numbers = _numbers_in_text(masked, loose_labels=loose_labels)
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
