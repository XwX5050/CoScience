"""Controlled query expansion through the model gateway with local fallback."""

from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from ..errors import CoScienceError
from ..llm.gateway import ModelGateway
from .query_expansion import expand_local, sanitize_model_keywords


@dataclass
class RewriteResult:
    keywords: list[str]
    source: str
    degraded_reason: str | None = None
    model_call_id: str | None = None
    raw_keywords: list[str] = field(default_factory=list)


MAX_CONTEXT_CHARS = 8000


async def rewrite_question(
    gateway: ModelGateway,
    *,
    question: str,
    project_id: str,
    research_direction: str,
    documents: list[dict[str, str]],
    history: str = "",
    run_id: str | None = None,
    deadline_at: dt.datetime | None = None,
    cancel_event: asyncio.Event | None = None,
) -> RewriteResult:
    local = expand_local(question)
    payload: dict[str, Any] = {
        "question": question,
        "research_direction": research_direction,
        "documents": documents[:12],
    }
    # An earlier convention ("call feedback scaffolding") often only appears in
    # the bounded history, never in the latest question.  The history is
    # already bounded by the caller; slice again so no caller can grow the
    # rewrite prompt without limit.
    if history:
        payload["conversation_summary"] = history[:MAX_CONTEXT_CHARS]
    try:
        data = await gateway.complete_json(
            stage="query_rewrite",
            payload=payload,
            alias_map={},
            project_id=project_id,
            run_id=run_id,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            extra_system=(
                "只输出 JSON {\"keywords\": [...]}，2-6 个简短检索关键词或短语。"
                "不得包含答案、数字（用户问题中没有的数字）、页码、Evidence ID 或解释。"
                "可以把中文研究问题中的通用词翻译成英文检索词。"
            ),
        )
        meta = data.pop("_meta", {})
        raw = data.get("keywords")
        sanitized, problem = sanitize_model_keywords(raw, question)
        if problem:
            return RewriteResult(local, "local_fallback", problem, meta.get("model_call_id"), raw if isinstance(raw, list) else [])
        merged: list[str] = []
        for keyword in [*sanitized, *local]:
            if keyword.lower() not in {item.lower() for item in merged}:
                merged.append(keyword)
        return RewriteResult(merged[:6], "model+local", None, meta.get("model_call_id"), sanitized)
    except CoScienceError as exc:
        if exc.code == "CANCELLED":
            # A cancelled turn must stop here instead of degrading into a local
            # rewrite that keeps the turn alive.
            raise
        return RewriteResult(local, "local_fallback", f"{exc.code}: {exc.message}", None, [])
    except Exception as exc:  # noqa: BLE001 - retrieval must not fail
        return RewriteResult(local, "local_fallback", str(exc)[:160], None, [])
