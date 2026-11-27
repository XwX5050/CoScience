"""Bilingual query expansion with a small general academic lexicon.

This is a *fallback* when the model rewrite is unavailable. It only maps general
research vocabulary (participants/students/children/recruited/inclusion/...),
never paper-specific answers, page numbers, evidence IDs or expected values.
"""

from __future__ import annotations

import re

from .retrieval_text import CJK as CJK
from .retrieval_text import PAPER_LABEL as PAPER_LABEL
from .retrieval_text import PAPER_REF as PAPER_REF
from .retrieval_text import clean_question as _clean_question
from .retrieval_text import question_digits

LEXICON: dict[str, tuple[str, ...]] = {
    "学生": ("students",),
    "儿童": ("children",),
    "参与者": ("participants",),
    "参与": ("participated", "participants"),
    "招募": ("recruited",),
    "纳入": ("inclusion", "included"),
    "研究": ("studies", "study"),
    "实验": ("experiment",),
    "住院医师": ("residents",),
    "本科生": ("undergraduate students",),
    "学习阶段": ("students",),
    "样本": ("participants",),
    "人数": ("participants",),
    "组": ("group",),
    "第一": ("first",),
    "最终": ("final",),
}
GENERIC_TERMS = ("participants", "students", "children", "recruited", "inclusion criteria", "studies")
STOP_PHRASES = ("是多少", "有多少", "是什么", "为什么", "怎么样", "如何", "请问", "是否", "哪些", "分别", "以及", "根据", "论文", "文献", "作者")
MAX_KEYWORDS = 6


def clean_question(question: str) -> str:
    return _clean_question(question)


def expand_local(question: str) -> list[str]:
    text = clean_question(question)
    # Numbers written by the user are legitimate retrieval terms (sample sizes,
    # dosages, ...); only numbers invented by the model are forbidden.
    question_numbers = question_digits(text)
    keywords: list[str] = []
    # 1) General bilingual vocabulary.
    for key, translations in LEXICON.items():
        if key in text:
            keywords.extend(translations)
    # 2) Preserve Latin terms such as II-deferred / AI / VR. English words are
    #    kept whole: they must never be bigram split ("those" -> th/ho/os/se).
    for token in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,}", text):
        keywords.append(token)
    # 3) Short original Chinese content terms (never long question phrases).
    #    Bigram widening only applies to CJK tokens; Latin words stay intact.
    organic = text
    for phrase in STOP_PHRASES + ("多少", "他们", "属于", "哪个", "名", "的"):
        organic = organic.replace(phrase, " ")
    for token in organic.split():
        token = token.strip("的了和与及在")
        if 2 <= len(token) <= 8:
            keywords.append(token)
            if 3 <= len(token) <= 6 and CJK.search(token):
                for index in range(len(token) - 1):
                    keywords.append(token[index : index + 2])
    # 4) Generic research phrases only if there is room.
    keywords.extend(GENERIC_TERMS)
    result: list[str] = []
    for keyword in keywords:
        keyword = keyword.strip()
        if len(keyword) < 2 or len(keyword) > 60:
            continue
        # Only a genuine short paper reference (P1..P99) is a ref, not a
        # retrieval term. Longer identifiers such as P123 are search terms.
        if PAPER_REF.fullmatch(keyword):
            continue
        if re.search(r"EV-|page\s*\d|第\s*\d+\s*页", keyword, re.I):
            continue
        digit_runs = set(re.findall(r"\d+", keyword))
        if digit_runs and not digit_runs <= question_numbers:
            continue
        if keyword.lower() not in {item.lower() for item in result}:
            result.append(keyword)
        if len(result) >= MAX_KEYWORDS:
            break
    return result


def sanitize_model_keywords(raw: object, question: str) -> tuple[list[str], str | None]:
    if not isinstance(raw, list):
        return [], "query_rewrite returned non-list keywords"
    allowed_digits = question_digits(question)
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        keyword = " ".join(item.split())
        if not (2 <= len(keyword) <= 60):
            continue
        if re.search(r"EV-|\bpage\s*\d|第\s*\d+\s*页|\bE\d+\b", keyword, re.I):
            continue
        if set(re.findall(r"\d+", keyword)) - allowed_digits:
            continue
        if keyword.lower() not in {value.lower() for value in result}:
            result.append(keyword)
    if len(result) < 2:
        return [], "query_rewrite returned fewer than 2 usable keywords"
    return result[:MAX_KEYWORDS], None
