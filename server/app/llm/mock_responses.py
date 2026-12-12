"""Deterministic Mock model outputs.

The Mock stub is a real local OpenAI-compatible HTTP service. Its answers are
derived only from the evidence directory sent in the prompt, and it can emit
deliberately broken payloads (fault injection) so validators are exercised by
tests instead of being assumed correct.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

SLOTS = ["problem", "method", "data", "result", "conclusion_limit"]
DIMENSION_LABELS = {
    "research_question": "研究问题",
    "core_claim": "核心论点",
    "theory_method": "理论与方法",
    "sample_data": "样本与数据",
    "key_evidence": "关键证据",
    "main_conclusion": "主要结论",
    "applicability": "适用边界",
    "limitation": "局限",
}


def _seed(payload: dict[str, Any]) -> int:
    return int(hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8], 16)


def _ev(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in payload.get("evidence", []) if e.get("alias")]


def _alias(evidence: list[dict[str, Any]], index: int) -> list[str]:
    if not evidence:
        return []
    return [evidence[index % len(evidence)]["alias"]]


def _snippet(evidence: list[dict[str, Any]], index: int, limit: int = 70) -> str:
    if not evidence:
        return "当前证据目录为空"
    text = " ".join(evidence[index % len(evidence)].get("text", "").split())
    return text[:limit]


def _with_fault(payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
    """Apply a structural fault after the valid payload is built."""
    if fault == "bad_alias":
        return _replace_aliases(payload, "E999")
    if fault == "six_sentences" and "summary_sentences" in payload:
        extra = dict(payload["summary_sentences"][0])
        extra["slot"] = "extra"
        payload["summary_sentences"] = payload["summary_sentences"] + [extra]
    if fault == "empty_summary":
        payload["summary_sentences"] = []
    if fault == "fake_quote":
        payload["statements"] = [
            {**s, "quote": "模型编造的引文", "page": 99} for s in payload.get("statements", [])
        ] or [{"text": "模型编造的陈述", "evidence_ids": ["E1"], "quote": "模型编造的引文", "page": 99}]
    if fault == "wrong_page":
        for key in ("statements", "omissions", "strengths"):
            for item in payload.get(key, []):
                item["page"] = 999
    if fault == "cross_project":
        payload["_cross_project_probe"] = True
    return payload


def _replace_aliases(value: Any, alias: str) -> Any:
    if isinstance(value, dict):
        return {k: ([alias] if k == "evidence_ids" else _replace_aliases(v, alias)) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_aliases(v, alias) for v in value]
    return value


def _rewrite_digits(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (_rewrite_digits(item) if key == "text" else _rewrite_digits(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_digits(item) for item in value]
    if isinstance(value, str):
        import re

        return re.sub(r"\d+(?:\.\d+)?", "999", value)
    return value


def _template_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Fields this call asked for; a direct builder call means the default template."""
    template = payload.get("template")
    if isinstance(template, dict) and isinstance(template.get("fields"), list):
        return [field for field in template["fields"] if isinstance(field, dict)]
    from ..services.templates import DEFAULT_TEMPLATE_FIELDS

    return [dict(field) for field in DEFAULT_TEMPLATE_FIELDS]


def _field_aliases(field: dict[str, Any], evidence: list[dict[str, Any]]) -> list[str]:
    """Aliases the template permits; absent whitelist means source-matched evidence."""
    if "allowed_evidence_aliases" in field:
        allowed = field.get("allowed_evidence_aliases")
        return [alias for alias in allowed if isinstance(alias, str)] if isinstance(allowed, list) else []
    source = {"body": "text", "table": "table", "figure_caption": "figure_caption"}.get(
        str(field.get("source") or "body"), "text"
    )
    return [
        entry["alias"]
        for entry in evidence
        if isinstance(entry.get("alias"), str) and entry.get("source", "text") == source
    ]


def _field_text(field: dict[str, Any], evidence: list[dict[str, Any]], alias: str) -> str:
    label = str(field.get("label") or field.get("key") or "")
    entry = next((candidate for candidate in evidence if candidate.get("alias") == alias), None)
    snippet = " ".join(str((entry or {}).get("text", "")).split())[:80]
    if snippet:
        return f"{label}：{snippet}"
    return f"{label}：来自 {field.get('source', 'body')} 来源的证据。"


def paper_card(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    evidence = _ev(payload)
    title = payload.get("title") or payload.get("paper_no") or "该论文"

    def item(index: int, prefix: str = "") -> dict[str, Any]:
        return {
            "text": f"{prefix}{_snippet(evidence, index, 90)}",
            "evidence_ids": _alias(evidence, index),
            "statement_type": "direct",
            "verification_note": "",
        }

    card = {
        "schema_version": "1.0",
        "document_id": payload.get("document_id"),
        "paper_no": payload.get("paper_no"),
        "title": title,
        "background_and_problem": [item(0, "研究背景：")],
        "research_question": f"{title} 试图回答：{_snippet(evidence, 0, 60)}",
        "core_contribution": [item(1, "核心贡献：")],
        "theoretical_framework": [item(2, "理论框架：")],
        "methods": [item(1, "研究方法：")],
        "sample_and_data": [item(2, "样本与数据：")],
        "main_results": [item(3, "主要结果：")],
        "claims": [
            {
                "topic": "核心论点",
                "text": _snippet(evidence, 0, 80),
                "evidence_ids": _alias(evidence, 0),
                "statement_type": "direct",
            },
            {
                "topic": "方法主张",
                "text": _snippet(evidence, 1, 80),
                "evidence_ids": _alias(evidence, 1),
                "statement_type": "direct",
            },
        ],
        "conclusions": [item(3, "结论：")],
        "limitations": [item(4, "局限：")],
        "applicability": [item(4, "适用边界：")],
        "summary_sentences": [
            {
                "slot": "problem",
                "text": f"{title} 关注：{_snippet(evidence, 0, 55)}",
                "evidence_ids": _alias(evidence, 0),
                "statement_type": "direct",
                "verification_note": "",
            },
            {
                "slot": "method",
                "text": f"方法上，{_snippet(evidence, 1, 55)}",
                "evidence_ids": _alias(evidence, 1),
                "statement_type": "direct",
                "verification_note": "",
            },
            {
                "slot": "data",
                "text": f"数据方面，{_snippet(evidence, 2, 55)}",
                "evidence_ids": _alias(evidence, 2),
                "statement_type": "direct",
                "verification_note": "",
            },
            {
                "slot": "result",
                "text": f"结果方面，{_snippet(evidence, 3, 55)}",
                "evidence_ids": _alias(evidence, 3),
                "statement_type": "direct",
                "verification_note": "",
            },
            {
                "slot": "conclusion_limit",
                "text": f"结论与局限：{_snippet(evidence, 4, 50)}",
                "evidence_ids": _alias(evidence, 4),
                "statement_type": "direct",
                "verification_note": "",
            },
        ],
    }
    if fault == "rewrite_numbers":
        for sentence in card["summary_sentences"]:
            sentence["text"] = _rewrite_digits(sentence["text"])
        for field in ("methods", "sample_and_data", "main_results"):
            for item in card.get(field, []):
                item["text"] = _rewrite_digits(item["text"])
    if fault == "not_reported_with_hit":
        card["summary_sentences"][-1] = {
            "slot": "conclusion_limit",
            "text": "未报告研究局限。",
            "evidence_ids": [],
            "statement_type": "not_reported",
            "verification_note": "",
        }
    # Template fields cover every field this request asked for (the default
    # template's eight fields included), each citing only its own source
    # whitelist. A source with no allowed evidence is explicitly not reported.
    template_rows = _template_rows(payload)
    card["template_fields"] = []
    for index, field in enumerate(template_rows):
        allowed = _field_aliases(field, evidence)
        if allowed:
            alias = allowed[index % len(allowed)]
            card["template_fields"].append(
                {
                    "key": field.get("key"),
                    "text": _field_text(field, evidence, alias),
                    "evidence_ids": [alias],
                    "statement_type": "direct",
                    "verification_note": "",
                }
            )
        else:
            card["template_fields"].append(
                {
                    "key": field.get("key"),
                    "text": "该来源在本文中没有可用证据。",
                    "evidence_ids": [],
                    "statement_type": "not_reported",
                    "verification_note": "",
                }
            )
    card = _with_fault(card, fault)
    group = payload.get("group") if isinstance(payload.get("group"), dict) else {}
    group_kind = str(group.get("kind") or payload.get("group_kind") or "")
    if group_kind == "fields":
        # A fields group asks only for the standard fields listed in group.keys;
        # the whole-card mock would otherwise leave the strict fields object empty.
        keys = group.get("keys") or payload.get("group_keys") or ()
        document_ids = group.get("document_ids") or payload.get("document_ids") or ()
        return {
            "schema_version": card.get("schema_version"),
            "document_id": card.get("document_id") or next(iter(document_ids), None),
            "fields": {str(key): card.get(str(key), []) for key in keys},
        }
    return card


def matrix(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    documents = payload.get("documents", [])
    dimension_rows = payload.get("dimensions", [])
    dimensions = [d["key"] for d in dimension_rows] or list(DIMENSION_LABELS)
    labels = {d["key"]: d.get("label", d["key"]) for d in dimension_rows}
    source_by_dimension = {
        d["key"]: {"body": "text", "table": "table", "figure_caption": "figure_caption"}.get(d.get("source", "body"), "text")
        for d in dimension_rows
    }
    cells: list[dict[str, Any]] = []
    for doc_index, doc in enumerate(documents):
        evidence = [e for e in doc.get("evidence", []) if e.get("alias")]
        structured_fields = doc.get("template_fields") or {}
        for dim_index, key in enumerate(dimensions):
            structured = structured_fields.get(key) if isinstance(structured_fields, dict) else None
            if isinstance(structured, list) and structured:
                # Structured extraction wins over the generic evidence list for
                # every dimension, including the eight default ones. An
                # explicit not_reported (or a value with no citable evidence)
                # is never flipped back to reported by falling through.
                item = structured[0] if isinstance(structured[0], dict) else None
                statement_type = str(item.get("statement_type") or "direct") if item else "not_reported"
                cited = [alias for alias in (item or {}).get("evidence_ids", []) if isinstance(alias, str)]
                selected = next((candidate for candidate in evidence if candidate.get("alias") in cited), None)
                text = str((item or {}).get("text") or "").strip()
                if item is None or statement_type == "not_reported" or not cited or selected is None or not text:
                    cells.append(
                        {
                            "document_id": doc["document_id"],
                            "dimension_key": key,
                            "text": "",
                            "stance": "not_reported",
                            "evidence_ids": [],
                            "negative_check": {"scope": "document", "keywords": [labels.get(key, key)], "hit_count": 0},
                        }
                    )
                else:
                    cells.append(
                        {
                            "document_id": doc["document_id"],
                            "dimension_key": key,
                            "text": f"{doc.get('paper_no', '')} 在「{labels.get(key, key)}」维度：{text}",
                            "stance": "reported" if statement_type == "direct" else statement_type,
                            "evidence_ids": cited,
                        }
                    )
                continue
            matching = [e for e in evidence if e.get("source", "text") == source_by_dimension.get(key, "text")]
            not_reported = not matching or (key == "applicability" and doc_index == len(documents) - 1)
            if not_reported:
                cells.append(
                    {
                        "document_id": doc["document_id"],
                        "dimension_key": key,
                        "text": "",
                        "stance": "not_reported",
                        "evidence_ids": [],
                        "negative_check": {"scope": "document", "keywords": [labels.get(key, key)], "hit_count": 0},
                    }
                )
                continue
            ev = matching[(doc_index + dim_index) % len(matching)]
            cells.append(
                {
                    "document_id": doc["document_id"],
                    "dimension_key": key,
                    "text": f"{doc.get('paper_no', '')} 在「{labels.get(key, key)}」维度：{_snippet(evidence, doc_index + dim_index, 80)}",
                    "stance": "reported",
                    "evidence_ids": [ev["alias"]],
                }
            )

    groups: list[dict[str, Any]] = []
    if len(documents) >= 2:
        for group_index, dimension in enumerate(("main_conclusion", "theory_method")):
            if dimension not in dimensions:
                continue
            left = documents[0]
            right = documents[min(group_index + 1, len(documents) - 1)]
            if right["document_id"] == left["document_id"]:
                continue
            left_ev = [e for e in left.get("evidence", []) if e.get("alias") and e.get("source", "text") == "text"]
            right_ev = [e for e in right.get("evidence", []) if e.get("alias") and e.get("source", "text") == "text"]
            if not left_ev or not right_ev:
                continue
            groups.append(
                {
                    "dimension_key": dimension,
                    "relation": "genuine_difference",
                    "comparability": "limited",
                    "rationale": f"两篇论文对「{DIMENSION_LABELS.get(dimension, dimension)}」的定义与测量方式不同，属于真实观点差异而非直接冲突。",
                    "sides": [
                        {
                            "document_id": left["document_id"],
                            "paper_no": left.get("paper_no"),
                            "position": f"{left.get('paper_no')} 认为：{left_ev[group_index % len(left_ev)]['text'][:70]}",
                            "evidence_ids": [left_ev[group_index % len(left_ev)]["alias"]],
                        },
                        {
                            "document_id": right["document_id"],
                            "paper_no": right.get("paper_no"),
                            "position": f"{right.get('paper_no')} 认为：{right_ev[(group_index + 1) % len(right_ev)]['text'][:70]}",
                            "evidence_ids": [right_ev[(group_index + 1) % len(right_ev)]["alias"]],
                        },
                    ],
                }
            )

    result = {
        "schema_version": "1.0",
        "dimensions": dimensions,
        "cells": cells,
        "groups": groups,
        "difference_groups": groups,
    }
    if fault == "one_sided_difference" and groups:
        groups[0]["sides"] = groups[0]["sides"][:1]
    if fault == "only_consistent":
        for group in groups:
            group["relation"] = "consistent"
            group["rationale"] = "结论一致。"
    if fault == "cross_side_evidence" and groups and len(documents) >= 2:
        # Deliberately attach the right paper's evidence to the left side; the
        # backend must drop it rather than render a cross-paper citation.
        left = documents[0]
        right = documents[1]
        right_alias = next((e["alias"] for e in right.get("evidence", []) if e.get("alias")), None)
        if right_alias:
            groups[0]["sides"][0]["document_id"] = left["document_id"]
            groups[0]["sides"][0]["evidence_ids"] = [right_alias]
    if fault == "bad_alias":
        result = _replace_aliases(result, "E999")
    return result


def chat(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    question = payload.get("question", "")
    evidence = _ev(payload)
    if not evidence:
        result = {
            "schema_version": "1.0",
            "answer_status": "not_reported",
            "statements": [],
            "used_document_ids": [],
            "uncertainties": ["当前文献包未检索到相关证据。"],
        }
        return _with_fault(result, fault)

    statements = []
    for index in range(min(2, len(evidence))):
        ev = evidence[index]
        statements.append(
            {
                "text": f"关于「{question[:30]}」，原文指出：{ev.get('text', '')[:120]}",
                "evidence_ids": [ev["alias"]],
                "statement_type": "direct",
            }
        )
    if fault == "rewrite_numbers":
        for statement in statements:
            statement["text"] = _rewrite_digits(statement["text"])
    result = {
        "schema_version": "1.0",
        "answer_status": "answered",
        "statements": statements,
        "used_document_ids": sorted({e.get("document_id") for e in evidence if e.get("document_id")}),
        "uncertainties": [],
    }
    return _with_fault(result, fault)


def chat_text(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    """Natural-language Mock answer for ordinary conversation (no evidence)."""
    question = str(payload.get("question") or "").strip()
    lowered = question.lower()
    project = payload.get("project") or {}
    has_documents = bool(project.get("has_documents")) if isinstance(project, dict) else False
    if any(token in lowered for token in ("谢谢", "感谢", "thanks", "thank you")):
        text = "不客气！需要阅读或比较本地文献时，随时在文献项目里提问。"
    elif any(token in lowered for token in ("你是谁", "你叫什么", "什么模型", "who are you", "what are you")):
        text = "我是 CoScience，一个本地优先的文献研究助手。我只会基于你本地的论文证据回答研究问题。"
    elif any(token in lowered for token in ("你能做什么", "你会什么", "能帮我做什么", "what can you do")):
        text = "我可以帮你阅读本地 PDF、总结单篇论文、比较多篇文献的观点，并在引用原文时标明证据。"
    elif any(token in lowered for token in ("测试", "test")) and len(question) <= 20:
        text = "测试收到：模型文本链路正常，可以显示自然语言回答。"
    elif lowered.startswith(("你好", "您好", "嗨", "哈喽", "hello", "hi")):
        suffix = (
            "你可以在具体文献项目中提出研究问题，我会基于本地证据回答。"
            if has_documents
            else "你可以先在首页添加 PDF，或打开一个文献项目后再提问。"
        )
        text = f"你好！我是 CoScience，可以帮你阅读和分析本地文献。{suffix}"
    else:
        text = "我在。你可以直接问我文献里的问题；涉及具体论文时，我会先检索本地证据再回答。"
    return {"text": text}


def understanding(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    answer = (payload.get("student_answer") or "").strip()
    evidence = _ev(payload)
    coverage = 1.0
    if evidence:
        covered = sum(1 for ev in evidence if ev.get("text", "")[:12] and ev["text"][:12] in answer)
        coverage = covered / len(evidence)
    omissions = []
    if evidence and coverage < 0.5:
        ev = evidence[0]
        omissions.append(
            {
                "text": f"你的理解没有覆盖这一处原文要点：{ev.get('text', '')[:100]}",
                "evidence_ids": [ev["alias"]],
            }
        )
    result = {
        "schema_version": "1.0",
        "strengths": [
            {"text": f"你抓住了问题的主要方向：{answer[:60]}", "evidence_ids": _alias(evidence, 0)}
        ]
        if answer
        else [],
        "omissions": omissions,
        "misconceptions": [],
        "follow_up": ["可以进一步核对上述原文段落与你的表述是否一致。"],
    }
    return _with_fault(result, fault)


def materials(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    direction = payload.get("research_direction", "")
    # Deterministic, inspectable ratings: every third card is medium, then low,
    # so mock-mode relevance filtering has real data to filter.
    levels = ("high", "medium", "low")
    cards = []
    for index, doc in enumerate(payload.get("documents", [])):
        evidence = [e for e in doc.get("evidence", []) if e.get("alias")]
        if not evidence:
            continue
        cards.append(
            {
                "document_id": doc["document_id"],
                "paper_no": doc.get("paper_no"),
                "relevance": f"与「{direction}」直接相关：{_snippet(evidence, 0, 50)}",
                "relevance_level": levels[index % len(levels)],
                "usable_content": [{"text": _snippet(evidence, 1, 80), "evidence_ids": _alias(evidence, 1)}],
                "purpose": "可用于研究现状梳理与变量定义。",
                "boundary": "结论仅适用于原文所述样本与情境。",
                "deep_read": "建议重点阅读方法部分与结果部分。",
            }
        )
    result = {
        "schema_version": "1.0",
        "cards": cards,
        "summary": {
            "text": f"围绕「{direction}」，当前文献包提供了 {len(cards)} 篇可用材料。",
            "evidence_ids": _alias([e for d in payload.get("documents", []) for e in d.get("evidence", [])], 0),
        },
        "challenges": [],
    }
    return _with_fault(result, fault)


def report(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    evidence = _ev(payload)
    result = {
        "schema_version": "1.0",
        "document_id": payload.get("document_id"),
        "sections": [
            {
                "key": "research_question",
                "title": "研究问题",
                "origin": "source_statement",
                "paragraphs": [{"text": _snippet(evidence, 0, 120), "evidence_ids": _alias(evidence, 0)}],
            },
            {
                "key": "argument_chain",
                "title": "论证链",
                "origin": "agent_summary",
                "paragraphs": [{"text": f"作者先提出问题，再以证据推进：{_snippet(evidence, 1, 100)}", "evidence_ids": _alias(evidence, 1)}],
            },
            {
                "key": "method_data",
                "title": "方法与数据",
                "origin": "source_statement",
                "paragraphs": [{"text": _snippet(evidence, 2, 120), "evidence_ids": _alias(evidence, 2)}],
            },
            {
                "key": "results",
                "title": "关键结果",
                "origin": "source_statement",
                "paragraphs": [{"text": _snippet(evidence, 3, 120), "evidence_ids": _alias(evidence, 3)}],
            },
            {
                "key": "limitations",
                "title": "局限与边界",
                "origin": "source_statement",
                "paragraphs": [{"text": _snippet(evidence, 4, 120), "evidence_ids": _alias(evidence, 4)}],
            },
        ],
        "key_quotes": [{"evidence_ids": _alias(evidence, 0)}],
    }
    return _with_fault(result, fault)


def query_rewrite(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    from ..services.query_expansion import expand_local

    return {"schema_version": "1.0", "keywords": expand_local(payload.get("question", ""))}


def verify(payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    statements = payload.get("statements", [])
    return {
        "schema_version": "1.0",
        "statements": [
            {"index": index, "support_level": "full" if s.get("evidence_ids") else "none"} for index, s in enumerate(statements)
        ],
    }


class UnknownMockStage(KeyError):
    """The request named a stage the Mock stub does not implement."""


BUILDERS = {
    "paper_card": paper_card,
    "matrix": matrix,
    "chat": chat,
    "chat_text": chat_text,
    "understanding": understanding,
    "materials": materials,
    "report": report,
    "verify": verify,
    "query_rewrite": query_rewrite,
}


def build(stage: str, payload: dict[str, Any], fault: str | None = None) -> dict[str, Any]:
    builder = BUILDERS.get(stage)
    if builder is None:
        raise UnknownMockStage(f"unknown mock stage: {stage}")
    return builder(payload, fault)
