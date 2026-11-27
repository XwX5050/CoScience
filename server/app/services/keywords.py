"""Semantic keywords for negative checks (中文 + 英文)."""

from __future__ import annotations

DIMENSION_KEYWORDS: dict[str, list[str]] = {
    "research_question": ["研究问题", "研究目的", "research question", "aim of the study", "objective"],
    "core_claim": ["核心论点", "主要观点", "claim", "argument"],
    "theory_method": ["理论", "方法", "实验", "theory", "method", "experiment", "design"],
    "sample_data": ["样本", "被试", "参与者", "数据", "sample", "participants", "data"],
    "key_evidence": ["证据", "结果", "发现", "evidence", "results", "findings"],
    "main_conclusion": ["结论", "conclusion", "conclusions"],
    "applicability": ["适用", "边界", "外部效度", "推广", "applicab", "generaliz", "boundary"],
    "limitation": ["局限", "限制", "不足", "limitation", "limitations"],
    "problem": ["研究问题", "背景", "problem", "background"],
    "method": ["方法", "实验", "method", "experiment"],
    "data": ["样本", "数据", "sample", "data", "participants"],
    "result": ["结果", "发现", "result", "results", "finding"],
    "conclusion_limit": ["结论", "局限", "不足", "conclusion", "limitation"],
}


def keywords_for(key: str) -> list[str]:
    return DIMENSION_KEYWORDS.get(key, [key])
