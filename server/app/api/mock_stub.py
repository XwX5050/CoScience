"""Local OpenAI-compatible Mock stub.

This is a real HTTP endpoint served by the sidecar. The Mock adapter goes
through the same gateway/ledger path as the live provider, so tests exercise
the production request/validate pipeline rather than bypassing it.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..llm import mock_responses
from ..observability import log

router = APIRouter(prefix="/mock/v1", tags=["mock"])


def _extract_request(messages: Any) -> tuple[str, dict[str, Any]] | None:
    """Find the original task/payload in the conversation.

    A JSON repair retry keeps the original user turn and appends a natural
    language repair instruction; only the original message carries the stage.
    """
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        task = parsed.get("task")
        if not isinstance(task, str) or not task.strip():
            continue
        payload = parsed.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return None
        return task, payload
    return None


@router.get("/models")
async def models() -> dict:
    return {"object": "list", "data": [{"id": "coscience-mock-1", "object": "model"}]}


@router.post("/chat/completions")
async def chat_completions(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"error": {"code": "invalid_request", "message": "请求体不是合法 JSON。"}})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": {"code": "invalid_request", "message": "请求体必须是 JSON 对象。"}})
    messages = body.get("messages")
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_request", "message": "messages 必须是消息对象数组。"}},
        )
    extracted = _extract_request(messages)
    if extracted is None:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_request", "message": "无法识别的 Mock 请求：缺少 task/payload。"}},
        )
    task, payload = extracted
    fault = request.headers.get("x-mock-fault")
    user_content = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
    if not isinstance(user_content, str):
        user_content = ""

    if fault == "timeout":
        await asyncio.sleep(3.0)
    elif fault == "delay2x":
        await asyncio.sleep(0.5)
    elif fault == "429":
        return JSONResponse(
            status_code=429,
            content={"error": {"code": "rate_limited", "message": "mock rate limit"}},
            headers={"retry-after": "1"},
        )
    elif fault == "auth":
        return JSONResponse(status_code=401, content={"error": {"code": "invalid_api_key"}})

    started = time.monotonic()
    try:
        data = mock_responses.build(task, payload, fault)
    except mock_responses.UnknownMockStage:
        # The client asked for a stage that does not exist: a request fault.
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_request", "message": "未知的 Mock 任务类型。"}},
        )
    except Exception as exc:
        # A KeyError raised inside a builder is a server-side Mock defect, not
        # proof that the client sent a bad request. Never echo internals.
        log("mock.builder_failed", level="error", task=task, error=f"{type(exc).__name__}: {exc}"[:300])
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "mock_internal_error", "message": "Mock 生成器内部错误。"}},
        )

    content = json.dumps(data, ensure_ascii=False)
    if fault == "invalid_json":
        content = "这里是模型输出但不是 JSON {{{"
    elif fault == "truncated":
        content = content[: max(10, len(content) // 2)]

    envelope = {
        "id": f"chatcmpl-mock-{int(started * 1000)}",
        "object": "chat.completion",
        "created": int(started),
        "model": body.get("model", "coscience-mock-1"),
        "x_mock_mode": "mock",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "length" if fault == "truncated" else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": max(1, len(user_content) // 4),
            "completion_tokens": max(1, len(content) // 4),
            "total_tokens": max(2, (len(user_content) + len(content)) // 4),
        },
    }
    return JSONResponse(content=envelope)
