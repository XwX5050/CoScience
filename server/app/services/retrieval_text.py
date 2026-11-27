"""Query text recognition shared by retrieval and local query expansion.

Paper references are ASCII identifiers that may touch CJK text directly
(``P1的``, ``比较P2和P3``). Word boundaries are unreliable there because CJK
characters count as word characters in Python regex. ASCII-safe lookarounds
keep the existing identifier behaviour: ``P123`` and ``PDF1`` are not refs.
"""

from __future__ import annotations

import re

PAPER_REF = re.compile(r"(?<![A-Za-z0-9_])P\d{1,2}(?![0-9A-Za-z_])")
PAPER_LABEL = re.compile(r"^P\d+$")
CJK = re.compile(r"[\u4e00-\u9fff]")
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
