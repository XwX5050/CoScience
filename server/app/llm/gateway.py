"""Model gateway: routing, concurrency limits, ledger, JSON repair, cancellation.

Rules enforced here (design doc §6.4, §6.5):
* a `model_calls.intent` row is written before the network request so a crash
  can be detected as "possibly billed" instead of silently retried;
* concurrency is globally bounded (default 4), never unbounded per-paper fanout;
* invalid JSON gets exactly one repair attempt, then MODEL_SCHEMA_VIOLATION;
* the runtime mode decides the endpoint and auth: mock -> local stub + handshake
  token, live -> configured endpoint + ``Authorization: Bearer``;
* deadlines are re-checked after the semaphore and the HTTP timeout is capped by
  the remaining budget;
* cancellation races the in-flight request and raises CANCELLED;
* no API key ever touches SQLite, logs or artifacts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import time
import traceback
from collections.abc import Callable
from typing import Any

from ..config import Settings
from ..db import Database
from ..errors import CoScienceError
from ..ids import new_id
from ..models import ModelCall
from ..observability import log
from .adapters import AdapterResponse, AnthropicAdapter, OpenAICompatAdapter, OpenAIResponsesAdapter, ReplayAdapter
from .cancellation import acquire_with_cancel, run_with_cancel
from .smalltalk import SMALLTALK_SYSTEM_PROMPT
from .validation import normalized_reasoning_effort, validate_request_params

SYSTEM_PROMPT = """你是 CoScience 的文献分析引擎。你必须只依据提供的证据目录作答。
硬性规则：
1. 只能使用证据目录中的别名（如 E1、E2）引用证据；不得自行生成页码、引文或链接。
2. 不要输出 quote、page 或 url 字段；后端会用本地证据库补齐原文与页码。
3. 输出必须是单个 JSON 对象，不要 Markdown 代码块，不要解释性前后缀。
4. 证据不足时使用 statement_type=not_reported 或 answer_status=insufficient_evidence，不得编造。
"""

# One bounded recovery attempt: lower the reasoning effort and raise the output
# budget, capped so a provider cannot be asked for an unbounded response.
_TRUNCATION_RECOVERY_MAX_TOKENS = 16000
_EFFORT_LADDER = {"max": "high", "high": "low", "low": ""}


def _recovery_settings(settings: Settings) -> Settings | None:
    """Return a one-step recovery configuration, or None when nothing changes."""
    effort = normalized_reasoning_effort(settings)
    lowered = _EFFORT_LADDER.get(effort, effort)
    current = settings.llm_max_output_tokens
    target = max(current * 2, current + 2000, 8000)
    raised = min(target, max(current, _TRUNCATION_RECOVERY_MAX_TOKENS))
    if lowered == effort and raised == current:
        return None
    return settings.model_copy(update={"llm_reasoning_effort": lowered, "llm_max_output_tokens": raised})


def _plain_text(content: str) -> str:
    """Unwrap the local Mock/Replay text envelope.

    Only Mock/Replay use a JSON envelope (their builders return a dict and the
    stub serialises it).  Live answers are passed through without JSON parsing.
    """
    stripped = content.strip()
    if not stripped:
        return ""
    if stripped.startswith("{"):
        try:
            value = json.loads(stripped)
        except ValueError:
            return stripped
        if isinstance(value, dict) and set(value).issubset({"text"}) and isinstance(value.get("text"), str):
            return value["text"].strip()
    if stripped.startswith('"') and stripped.endswith('"'):
        try:
            value = json.loads(stripped)
        except ValueError:
            return stripped
        if isinstance(value, str):
            return value.strip()
    return stripped


def _has_missing_output(exc: CoScienceError) -> bool:
    """Truncation, or a reasoning-only response that never produced an answer."""
    if exc.code == "MODEL_OUTPUT_TRUNCATED":
        return True
    return exc.code == "MODEL_SCHEMA_VIOLATION" and bool(exc.detail.get("has_reasoning_content"))


def _terminal_missing_output(exc: CoScienceError, attempts: int, *, text_mode: bool = False) -> CoScienceError:
    """Build the explicit terminal error after the bounded recovery."""
    if exc.code == "MODEL_SCHEMA_VIOLATION":
        message = "模型只返回了思考过程，没有返回最终回答。"
        message += "已自动降低思考强度重试一次，仍未完成。" if attempts > 1 else "请重试或降低思考强度。"
        return CoScienceError(
            exc.code,
            message=message,
            retryable=True,
            scope=exc.scope,
            detail={**exc.detail, "attempts": attempts, "recovery_attempted": attempts > 1},
        )
    if exc.code == "MODEL_OUTPUT_TRUNCATED":
        if attempts > 1:
            message = "模型在输出最终回答前耗尽了输出预算。已自动降低思考强度并增大输出预算重试一次，仍未完成。"
        elif text_mode:
            message = "模型在输出最终回答前耗尽了输出预算。请降低思考强度或增大输出预算后重试。"
        else:
            return exc
        return CoScienceError(
            exc.code,
            message=message,
            retryable=True,
            scope=exc.scope,
            detail={**exc.detail, "attempts": attempts, "recovery_attempted": attempts > 1},
        )
    return exc


def _as_aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _failure_state(code: str, request_attempted: bool) -> str:
    if code == "CANCELLED":
        return "cancelled"
    if code == "DEADLINE_EXCEEDED":
        # A pre-flight deadline never sent a request, so it cannot be "possibly
        # billed"; only a dispatched request may leave an unknown outcome.
        return "unknown" if request_attempted else "failed"
    return "failed"


def _detail_token_count(detail: dict[str, Any], key: str) -> int:
    """Adapter-raised errors carry billed usage that was never returned."""
    value = detail.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class ModelGateway:
    def __init__(self, settings: Settings, db: Database, token: str) -> None:
        self.settings = settings
        self.db = db
        self.token = token
        self.semaphore = asyncio.Semaphore(max(1, settings.llm_max_concurrency))
        self.replay_adapter = ReplayAdapter(settings.data_dir / "replay")

    # -- routing ---------------------------------------------------------
    def resolve_target(self, settings: Settings | None = None) -> tuple[str, str]:
        """Return ``(mode, base_url)`` for the supplied runtime configuration.

        Mock mode always uses the loopback stub; it never reads a configured live
        endpoint. Live mode refuses a mock endpoint instead of pretending to be a
        real-model run.
        """
        settings = settings or self.settings
        mode = settings.mode
        if mode == "replay":
            return "replay", ""
        if mode == "mock":
            return "mock", f"http://127.0.0.1:{settings.port}/mock/v1"
        if settings.is_mock_endpoint:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式不能指向本地 Mock 端点。")
        if not settings.live_configured:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式缺少模型密钥或端点配置。")
        return "live", settings.llm_base_url

    # -- public API ------------------------------------------------------
    async def complete_json(
        self,
        *,
        stage: str,
        payload: dict[str, Any],
        alias_map: dict[str, str],
        project_id: str,
        run_id: str | None = None,
        task_step_id: str | None = None,
        fault: str | None = None,
        deadline_at: dt.datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        extra_system: str = "",
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        # A hot provider switch must not mix two configurations within one call.
        settings = self.settings.model_copy(deep=True)
        # Invalid protocol parameters are a configuration error: fail before a
        # ledger row exists or any supplier request is sent.
        validate_request_params(settings, settings.llm_max_output_tokens)
        mode, base_url = self.resolve_target(settings)
        user_content = json.dumps({"task": stage, "payload": payload}, ensure_ascii=False, sort_keys=True)
        system = SYSTEM_PROMPT + (("\n" + extra_system) if extra_system else "")
        prompt_hash = hashlib.sha256((system + user_content).encode()).hexdigest()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]
        request_hash = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()

        call_id = new_id("mc")
        self._write_call(
            call_id,
            settings=settings,
            project_id=project_id,
            task_step_id=task_step_id,
            run_id=run_id,
            stage=stage,
            request_hash=request_hash,
            prompt_hash=prompt_hash,
            alias_map_json=alias_map,
            provider="local-mock" if mode == "mock" else ("replay" if mode == "replay" else settings.llm_provider or ("openai-compatible" if settings.llm_protocol == "openai-chat" else settings.llm_protocol)),
            provider_mode=mode,
        )

        started = time.monotonic()
        tokens_in = 0
        tokens_out = 0
        request_attempted = False

        def record_usage(response: AdapterResponse) -> None:
            nonlocal tokens_in, tokens_out
            tokens_in += max(0, int(response.tokens_in or 0))
            tokens_out += max(0, int(response.tokens_out or 0))

        acquired = False
        attempt_settings = settings
        attempts = 0
        error_tokens_counted = False
        response: AdapterResponse | None = None
        data: dict[str, Any] | None = None
        streamed = False

        def emit_stream(fragment: str) -> None:
            nonlocal streamed
            visible: bool | None = None
            if on_text_delta is not None:
                result = on_text_delta(fragment)
                if isinstance(result, bool):
                    visible = result
            if visible is None:
                visible = bool(fragment.strip())
            if visible:
                streamed = True

        stream_callback = (
            emit_stream
            if mode == "live" and settings.llm_stream_enabled and on_text_delta is not None
            else None
        )
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
            self._enforce_deadline(stage, project_id, deadline_at)

            await acquire_with_cancel(self.semaphore, cancel_event)
            acquired = True
            # The task may have waited behind the semaphore: re-check both
            # cancellation and the remaining budget before the HTTP call.
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
            self._enforce_deadline(stage, project_id, deadline_at)

            while True:
                attempts += 1
                self._enforce_deadline(stage, project_id, deadline_at)
                timeout, deadline_limited = self._timeout_plan(deadline_at, settings=attempt_settings)
                request_attempted = True
                error_tokens_counted = False
                try:
                    response = await self._call_with_cancel(
                        messages,
                        mode=mode,
                        base_url=base_url,
                        stage=stage,
                        fault=fault,
                        timeout=timeout,
                        deadline_limited=deadline_limited,
                        cancel_event=cancel_event,
                        settings=attempt_settings,
                        on_delta=stream_callback,
                    )
                except CoScienceError as exc:
                    # Adapter-raised truncation can still be billed; count those
                    # tokens before deciding whether one recovery is possible.
                    tokens_in += _detail_token_count(exc.detail, "tokens_in")
                    tokens_out += _detail_token_count(exc.detail, "tokens_out")
                    error_tokens_counted = True
                    recovery = (
                        _recovery_settings(attempt_settings)
                        if _has_missing_output(exc)
                        and attempts == 1
                        and not streamed
                        and not (cancel_event is not None and cancel_event.is_set())
                        else None
                    )
                    if recovery is not None:
                        if on_text_reset is not None:
                            on_text_reset()
                        streamed = False
                        attempt_settings = recovery
                        log("model.truncation_recovery", stage=stage, call_id=call_id, attempt=attempts)
                        continue
                    if _has_missing_output(exc):
                        raise _terminal_missing_output(exc, attempts) from exc
                    raise
                record_usage(response)
                if response.meta.get("truncated"):
                    # A non-empty truncated JSON payload still has no visible
                    # answer when the extractor only saw JSON syntax. In live
                    # streaming, spend the same single bounded recovery that
                    # the adapter-raised path uses; once statement text was
                    # visible, retrying would duplicate it. Non-streaming
                    # callers keep the existing "do not repeat a truncated
                    # JSON prompt" contract.
                    recovery = (
                        _recovery_settings(attempt_settings)
                        if stream_callback is not None
                        and not streamed
                        and attempts == 1
                        and not (cancel_event is not None and cancel_event.is_set())
                        else None
                    )
                    if recovery is not None:
                        if on_text_reset is not None:
                            on_text_reset()
                        streamed = False
                        attempt_settings = recovery
                        log(
                            "model.truncation_recovery",
                            stage=stage,
                            call_id=call_id,
                            attempt=attempts,
                            had_visible_text=False,
                        )
                        continue
                    raise CoScienceError(
                        "MODEL_OUTPUT_TRUNCATED",
                        detail={
                            "stage": stage,
                            "finish_reason": response.meta.get("finish_reason"),
                            "attempts": attempts,
                        },
                    )
                data = _parse_json(response.content)
                if data is not None and on_text_delta is not None and not streamed:
                    on_text_delta(response.content)
                break
            if data is None:
                if on_text_reset is not None:
                    on_text_reset()
                streamed = False
                repair_messages = messages + [
                    {"role": "assistant", "content": response.content[:2000]},
                    {
                        "role": "user",
                        "content": "上面的输出不是合法 JSON 对象。请只输出一个合法 JSON 对象，不要任何其他文字。",
                    },
                ]
                log("model.json_repair", stage=stage, call_id=call_id)
                if cancel_event is not None and cancel_event.is_set():
                    raise CoScienceError("CANCELLED")
                self._enforce_deadline(stage, project_id, deadline_at)
                request_attempted = True
                error_tokens_counted = False
                repair_timeout, repair_deadline_limited = self._timeout_plan(deadline_at, settings=attempt_settings)
                try:
                    response = await self._call_with_cancel(
                        repair_messages,
                        mode=mode,
                        base_url=base_url,
                        stage=stage,
                        fault=fault,
                        timeout=repair_timeout,
                        deadline_limited=repair_deadline_limited,
                        cancel_event=cancel_event,
                        settings=attempt_settings,
                        on_delta=stream_callback,
                    )
                except CoScienceError as exc:
                    tokens_in += _detail_token_count(exc.detail, "tokens_in")
                    tokens_out += _detail_token_count(exc.detail, "tokens_out")
                    error_tokens_counted = True
                    raise
                record_usage(response)
                if response.meta.get("truncated"):
                    raise CoScienceError(
                        "MODEL_OUTPUT_TRUNCATED",
                        detail={"stage": stage, "finish_reason": response.meta.get("finish_reason")},
                    )
                data = _parse_json(response.content)
                if data is not None and on_text_delta is not None and not streamed:
                    on_text_delta(response.content)
            if data is None:
                raise CoScienceError("MODEL_SCHEMA_VIOLATION", detail={"stage": stage, "call_id": call_id})
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
        except CoScienceError as exc:
            # A returned, non-empty response was already counted by
            # record_usage(); only adapter-raised errors carry detail tokens.
            if not error_tokens_counted:
                tokens_in += _detail_token_count(exc.detail, "tokens_in")
                tokens_out += _detail_token_count(exc.detail, "tokens_out")
            self._finish_call(
                call_id,
                state=_failure_state(exc.code, request_attempted),
                error_code=exc.code,
                latency_ms=int((time.monotonic() - started) * 1000),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            log("model.call_failed", level="warning", stage=stage, call_id=call_id, error_code=exc.code, provider_mode=mode)
            raise
        except asyncio.CancelledError:
            self._finish_call(
                call_id,
                state="unknown" if request_attempted else "cancelled",
                error_code="CANCELLED",
                latency_ms=int((time.monotonic() - started) * 1000),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            raise
        except Exception as exc:  # pragma: no cover - defensive
            self._finish_call(
                call_id,
                state="unknown" if request_attempted else "failed",
                error_code="INTERNAL_ERROR",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            # Keep the stack server-side; the client only gets the catalog
            # message and the stage, never exception text or a traceback.
            log(
                "model.unexpected_error",
                level="error",
                stage=stage,
                call_id=call_id,
                error=f"{type(exc).__name__}: {exc}"[:500],
                stack="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:],
            )
            raise CoScienceError("INTERNAL_ERROR", detail={"stage": stage}) from exc
        finally:
            if acquired:
                self.semaphore.release()

        latency_ms = int((time.monotonic() - started) * 1000)
        self._finish_call(
            call_id,
            state="succeeded",
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=response.provider_request_id,
            model_id=response.model_id,
        )
        log(
            "model.call_succeeded",
            stage=stage,
            call_id=call_id,
            provider_mode=mode,
            model=response.model_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            prompt_hash=prompt_hash,
        )
        data["_meta"] = {
            "model_call_id": call_id,
            "model_id": response.model_id,
            "provider_mode": mode,
            "endpoint_mock": bool(response.meta.get("mock_mode")),
            "prompt_hash": prompt_hash,
            "request_hash": request_hash,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "latency_ms": latency_ms,
            "attempts": attempts,
        }
        return data

    async def complete_text(
        self,
        *,
        stage: str,
        payload: dict[str, Any],
        project_id: str,
        run_id: str | None = None,
        task_step_id: str | None = None,
        fault: str | None = None,
        deadline_at: dt.datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        extra_system: str = "",
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_text_reset: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Return a natural-language answer with at most one recovery attempt.

        The answer is never JSON-parsed: ordinary conversation must reach the
        user as the model wrote it.  A truncated reasoning-only response is
        retried once with a lower effort and a larger budget; a second
        truncation is terminal (partial text, when present, is returned with
        ``truncated=True`` so the caller can show an explicit notice).
        """
        settings = self.settings.model_copy(deep=True)
        validate_request_params(settings, settings.llm_max_output_tokens)
        mode, base_url = self.resolve_target(settings)
        if mode == "live":
            # A real provider gets the natural sentence, not a JSON envelope:
            # the point of this path is ordinary conversation.
            question = str(payload.get("question") or "").strip()
            summary = str(payload.get("conversation_summary") or "").strip()
            if question:
                user_content = question
                if summary:
                    user_content = f"最近对话：\n{summary}\n\n用户刚刚说：{question}"
            else:
                user_content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        else:
            # The local Mock/Replay stubs locate their task from this envelope.
            user_content = json.dumps({"task": stage, "payload": payload}, ensure_ascii=False, sort_keys=True)
        system = SMALLTALK_SYSTEM_PROMPT + (("\n" + extra_system) if extra_system else "")
        prompt_hash = hashlib.sha256((system + user_content).encode()).hexdigest()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]
        request_hash = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()

        call_id = new_id("mc")
        self._write_call(
            call_id,
            settings=settings,
            project_id=project_id,
            task_step_id=task_step_id,
            run_id=run_id,
            stage=stage,
            request_hash=request_hash,
            prompt_hash=prompt_hash,
            alias_map_json={},
            provider="local-mock" if mode == "mock" else ("replay" if mode == "replay" else settings.llm_provider or ("openai-compatible" if settings.llm_protocol == "openai-chat" else settings.llm_protocol)),
            provider_mode=mode,
        )

        started = time.monotonic()
        tokens_in = 0
        tokens_out = 0
        request_attempted = False

        def record_usage(response: AdapterResponse) -> None:
            nonlocal tokens_in, tokens_out
            tokens_in += max(0, int(response.tokens_in or 0))
            tokens_out += max(0, int(response.tokens_out or 0))

        acquired = False
        attempt_settings = settings
        attempts = 0
        error_tokens_counted = False
        response: AdapterResponse | None = None
        text = ""
        streamed = False

        def emit_stream(fragment: str) -> None:
            nonlocal streamed
            visible: bool | None = None
            if on_text_delta is not None:
                result = on_text_delta(fragment)
                if isinstance(result, bool):
                    visible = result
            if visible is None:
                visible = bool(fragment.strip())
            if visible:
                streamed = True

        stream_callback = (
            emit_stream
            if mode == "live" and settings.llm_stream_enabled and on_text_delta is not None
            else None
        )
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
            self._enforce_deadline(stage, project_id, deadline_at)

            await acquire_with_cancel(self.semaphore, cancel_event)
            acquired = True
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
            self._enforce_deadline(stage, project_id, deadline_at)

            while True:
                attempts += 1
                self._enforce_deadline(stage, project_id, deadline_at)
                timeout, deadline_limited = self._timeout_plan(deadline_at, settings=attempt_settings)
                request_attempted = True
                error_tokens_counted = False
                try:
                    response = await self._call_with_cancel(
                        messages,
                        mode=mode,
                        base_url=base_url,
                        stage=stage,
                        fault=fault,
                        timeout=timeout,
                        deadline_limited=deadline_limited,
                        cancel_event=cancel_event,
                        settings=attempt_settings,
                        plain_text=True,
                        on_delta=stream_callback,
                    )
                except CoScienceError as exc:
                    tokens_in += _detail_token_count(exc.detail, "tokens_in")
                    tokens_out += _detail_token_count(exc.detail, "tokens_out")
                    error_tokens_counted = True
                    recovery = (
                        _recovery_settings(attempt_settings)
                        if _has_missing_output(exc)
                        and attempts == 1
                        and not streamed
                        and not (cancel_event is not None and cancel_event.is_set())
                        else None
                    )
                    if recovery is not None:
                        if on_text_reset is not None:
                            on_text_reset()
                        streamed = False
                        attempt_settings = recovery
                        log("model.text_truncation_recovery", stage=stage, call_id=call_id, attempt=attempts)
                        continue
                    if _has_missing_output(exc):
                        raise _terminal_missing_output(exc, attempts, text_mode=True) from exc
                    raise
                record_usage(response)
                text = (
                    _plain_text(response.content)
                    if mode in {"mock", "replay"}
                    else response.content.strip()
                )
                if text and not response.meta.get("truncated"):
                    if on_text_delta is not None and not streamed and not response.meta.get("streamed"):
                        on_text_delta(text)
                    break
                if attempts == 1 and not streamed:
                    recovery = _recovery_settings(attempt_settings)
                    if recovery is not None and not (
                        cancel_event is not None and cancel_event.is_set()
                    ):
                        if on_text_reset is not None:
                            on_text_reset()
                        streamed = False
                        attempt_settings = recovery
                        log(
                            "model.text_truncation_recovery",
                            stage=stage,
                            call_id=call_id,
                            attempt=attempts,
                            had_partial_text=bool(text),
                        )
                        continue
                if text:
                    # The second attempt was still truncated: return the
                    # partial answer with an explicit truncation flag.
                    break
                if response.meta.get("truncated"):
                    raise CoScienceError(
                        "MODEL_OUTPUT_TRUNCATED",
                        message="模型在输出最终回答前耗尽了输出预算。已自动降低思考强度并增大输出预算重试一次，仍未完成。",
                        retryable=True,
                        detail={
                            "stage": stage,
                            "finish_reason": response.meta.get("finish_reason"),
                            "attempts": attempts,
                        },
                    )
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    message="模型没有返回可显示的正文。",
                    retryable=True,
                    detail={"stage": stage, "attempts": attempts},
                )
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
        except CoScienceError as exc:
            if not error_tokens_counted:
                tokens_in += _detail_token_count(exc.detail, "tokens_in")
                tokens_out += _detail_token_count(exc.detail, "tokens_out")
            self._finish_call(
                call_id,
                state=_failure_state(exc.code, request_attempted),
                error_code=exc.code,
                latency_ms=int((time.monotonic() - started) * 1000),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            log("model.call_failed", level="warning", stage=stage, call_id=call_id, error_code=exc.code, provider_mode=mode)
            raise
        except asyncio.CancelledError:
            self._finish_call(
                call_id,
                state="unknown" if request_attempted else "cancelled",
                error_code="CANCELLED",
                latency_ms=int((time.monotonic() - started) * 1000),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            raise
        except Exception as exc:  # pragma: no cover - defensive
            self._finish_call(
                call_id,
                state="unknown" if request_attempted else "failed",
                error_code="INTERNAL_ERROR",
                latency_ms=int((time.monotonic() - started) * 1000),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            log(
                "model.unexpected_error",
                level="error",
                stage=stage,
                call_id=call_id,
                error=f"{type(exc).__name__}: {exc}"[:500],
                stack="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:],
            )
            raise CoScienceError("INTERNAL_ERROR", detail={"stage": stage}) from exc
        finally:
            if acquired:
                self.semaphore.release()

        latency_ms = int((time.monotonic() - started) * 1000)
        self._finish_call(
            call_id,
            state="succeeded",
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider_request_id=response.provider_request_id,
            model_id=response.model_id,
        )
        log(
            "model.call_succeeded",
            stage=stage,
            call_id=call_id,
            provider_mode=mode,
            model=response.model_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            attempts=attempts,
            prompt_hash=prompt_hash,
        )
        return {
            "text": text,
            "truncated": bool(response.meta.get("truncated")),
            "attempts": attempts,
            "_meta": {
                "model_call_id": call_id,
                "model_id": response.model_id,
                "provider_mode": mode,
                "endpoint_mock": bool(response.meta.get("mock_mode")),
                "prompt_hash": prompt_hash,
                "request_hash": request_hash,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "latency_ms": latency_ms,
                "attempts": attempts,
            },
        }

    # -- internals -------------------------------------------------------
    def _enforce_deadline(self, stage: str, project_id: str, deadline_at: dt.datetime | None) -> None:
        if deadline_at is None:
            return
        if dt.datetime.now(dt.UTC) >= _as_aware(deadline_at):
            raise CoScienceError("DEADLINE_EXCEEDED", scope={"stage": stage, "project_id": project_id})

    def _timeout_plan(self, deadline_at: dt.datetime | None, settings: Settings | None = None) -> tuple[float, bool]:
        """Return ``(http_timeout, deadline_limited)``.

        ``deadline_limited`` is true only when the task's remaining budget is
        shorter than the configured timeout, so a resulting supplier timeout is
        reported as a deadline rather than a generic model timeout.
        """
        settings = settings or self.settings
        configured = max(0.1, float(settings.llm_timeout_seconds))
        if deadline_at is None:
            return configured, False
        remaining = (_as_aware(deadline_at) - dt.datetime.now(dt.UTC)).total_seconds()
        if remaining <= 0:
            raise CoScienceError("DEADLINE_EXCEEDED")
        return max(0.1, min(configured, remaining)), remaining < configured

    def _timeout_for(self, deadline_at: dt.datetime | None) -> float:
        return self._timeout_plan(deadline_at)[0]

    async def _call_with_cancel(
        self,
        messages: list[dict[str, str]],
        *,
        mode: str,
        base_url: str,
        stage: str,
        fault: str | None,
        timeout: float,
        deadline_limited: bool = False,
        cancel_event: asyncio.Event | None,
        settings: Settings | None = None,
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ) -> AdapterResponse:
        return await run_with_cancel(
            self._request(
                messages,
                mode=mode,
                base_url=base_url,
                stage=stage,
                fault=fault,
                timeout=timeout,
                deadline_limited=deadline_limited,
                settings=settings,
                plain_text=plain_text,
                on_delta=on_delta,
            ),
            cancel_event=cancel_event,
        )

    async def _request(
        self,
        messages: list[dict[str, str]],
        *,
        mode: str,
        base_url: str,
        stage: str,
        fault: str | None,
        timeout: float,
        deadline_limited: bool = False,
        settings: Settings | None = None,
        plain_text: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ):
        settings = settings or self.settings
        if mode == "replay":
            return await self.replay_adapter.complete(
                messages,
                settings.llm_model,
                temperature=settings.llm_temperature,
                max_tokens=settings.llm_max_output_tokens,
                timeout=timeout,
                fault=fault,
                mock_context={"stage": stage, "mode": mode},
                deadline_limited=deadline_limited,
                plain_text=plain_text,
            )
        settings = settings.model_copy(update={"llm_reasoning_effort": "low"}) if stage in {"paper_card", "matrix"} else settings
        if mode == "live" and settings.llm_protocol == "openai-responses":
            adapter = OpenAIResponsesAdapter(settings, self.token, mode=mode, base_url=base_url)
        elif mode == "live" and settings.llm_protocol == "anthropic":
            adapter = AnthropicAdapter(settings, self.token, mode=mode, base_url=base_url)
        else:
            adapter = OpenAICompatAdapter(settings, self.token, mode=mode, base_url=base_url)
        return await adapter.complete(
            messages,
            settings.llm_model,
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_output_tokens,
            timeout=timeout,
            fault=fault,
            mock_context={"stage": stage, "mode": mode},
            deadline_limited=deadline_limited,
            plain_text=plain_text,
            on_delta=on_delta if mode == "live" else None,
        )

    # -- ledger -----------------------------------------------------------
    def _write_call(self, call_id: str, settings: Settings | None = None, **fields: Any) -> None:
        settings = settings or self.settings
        with self.db.session() as session:
            session.add(ModelCall(id=call_id, model_id=settings.llm_model, state="intent", **fields))

    def _finish_call(self, call_id: str, **fields: Any) -> None:
        # Ledger bookkeeping is observability, not part of the model result.
        # A locked/closed SQLite handle must never replace the original error
        # or turn an already-produced response into a failure.
        try:
            with self.db.session() as session:
                row = session.get(ModelCall, call_id)
                if row is None:
                    return
                for key, value in fields.items():
                    setattr(row, key, value)
                row.finished_at = dt.datetime.now(dt.UTC)
        except Exception as exc:
            try:
                log(
                    "model.ledger_update_failed",
                    level="error",
                    call_id=call_id,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
            except Exception:
                # Logging is also best-effort; it must not resurrect the
                # failure this method exists to swallow.
                pass


def _parse_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.startswith("json"):
            stripped = stripped[4:]
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
