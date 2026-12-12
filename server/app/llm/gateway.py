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
import inspect
import json
import time
import traceback
import uuid
from collections.abc import Callable
from typing import Any

from ..ai.client import (
    AiRequest,
    FakeAiRuntimeClient,
    is_unknown_outcome,
    sqlite_safe_cost,
    sqlite_safe_int,
    sqlite_safe_status,
)
from ..ai.contracts import (
    REASONING_FROM_SETTINGS,
    ContractContext,
    GenerationContract,
    build_tool,
    get_contract,
    parse_json_object,
    tool_for_context,
)
from ..ai.errors import AiRuntimeError, ledger_state_for, map_runtime_error
from ..ai.schemas import canonical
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


class _RuntimeHandle:
    """One immutable runtime generation: client, settings and capabilities.

    A settings switch installs a new handle synchronously. A request captures
    its handle before any await and uses only that handle's client, settings
    snapshot and capability state, so a swap or a slow health probe can never
    mix an old configuration with a new client. The old client is closed once
    its last in-flight request returns.
    """

    def __init__(self, client: Any, settings: Settings) -> None:
        self.client = client
        self.settings = settings.model_copy(deep=True)
        self.in_flight = 0
        self.retired = False
        self.capabilities: dict[str, Any] = {}
        self.limits: dict[str, Any] = {}
        self.capabilities_loaded = False
        self.capabilities_revision = ""


async def _close_runtime(client: Any) -> None:
    close = getattr(client, "close", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except BaseException:  # noqa: BLE001 - retiring a client must never fail a request
        return


class _ProvisionalChannels:
    """Bind exactly one provisional channel for a streaming answer.

    ``start.effective_mode`` is authoritative: the runtime decides it before
    the first delta, and the gateway switches the channel when ``start``
    arrives. The cached runtime capability only pre-selects the channel until
    then, so neither path depends on a stale health snapshot. ``text_delta``
    and ``tool_call_delta`` can never both feed the provisional answer: a
    tool-path preamble stays invisible, and the degraded JSON path keeps
    streaming even though it has no tool call to extract.
    """

    def __init__(
        self,
        mode: str,
        *,
        on_text: Callable[[str], bool | None] | None,
        on_tool: Callable[[str], None] | None,
        on_reset: Callable[[], None] | None,
    ) -> None:
        self.mode = mode
        self._on_text = on_text
        self._on_tool = on_tool
        self._on_reset = on_reset
        self.fed: str | None = None

    def begin(self, start: dict[str, Any]) -> None:
        """Adopt the runtime's effective mode; it precedes every delta."""
        mode = start.get("effective_mode") if isinstance(start, dict) else None
        if mode in {"agent", "json_text", "text"}:
            self.mode = str(mode)
        self.fed = None

    def text(self, delta: str) -> bool | None:
        if self.mode not in {"json_text", "text"} or self._on_text is None:
            return None
        self.fed = "text"
        return self._on_text(delta)

    def tool(self, delta: str) -> None:
        if self.mode != "agent" or self._on_tool is None:
            return
        self.fed = "tool"
        self._on_tool(delta)

    def reset(self) -> None:
        self.fed = None
        if self._on_reset is not None:
            self._on_reset()


def runtime_snapshot(
    settings: Settings,
    health: dict[str, Any] | None = None,
    *,
    status: str | None = None,
) -> dict[str, Any]:
    """The public, secret-free runtime view returned by settings/readiness."""
    capabilities = health.get("capabilities") if isinstance(health, dict) else None
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    if status is None:
        status = "ready" if isinstance(health, dict) and health.get("status") == "ready" else "degraded"
    return {
        "status": status,
        "revision": str((health or {}).get("revision") or settings.ai_runtime_config_revision or ""),
        "model": str((health or {}).get("model") or settings.llm_model or ""),
        "key_configured": bool((health or {}).get("key_configured")),
        "tools": bool(capabilities.get("tools")),
        "strict_json_schema": bool(capabilities.get("strict_json_schema")),
    }


def _user_content(stage: str, payload: dict[str, Any]) -> str:
    """The model-facing user turn for one contract request.

    Ordinary conversation is written as natural text; every evidence stage
    keeps the canonical ``{task, payload}`` envelope so aliases, document ids
    and group keys stay machine-readable.
    """
    if stage != "chat_text":
        return canonical({"task": stage, "payload": payload})
    question = str(payload.get("question") or "").strip()
    summary = str(payload.get("conversation_summary") or "").strip()
    project = payload.get("project") if isinstance(payload.get("project"), dict) else {}
    parts: list[str] = []
    if summary:
        parts.append(f"最近对话：\n{summary}")
    if project:
        state = "已有本地文献" if project.get("has_documents") else "还没有本地文献"
        direction = str(project.get("research_direction") or "").strip()
        line = f"当前项目状态：{state}"
        if direction:
            line += f"；研究方向：{direction}"
        parts.append(line)
    if question:
        parts.append(f"用户刚刚说：{question}")
    return "\n\n".join(parts) or canonical({"task": stage, "payload": payload})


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
    def __init__(
        self,
        settings: Settings,
        db: Database,
        token: str,
        *,
        ai_client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.token = token
        self._handle: _RuntimeHandle | None = (
            _RuntimeHandle(ai_client, settings) if ai_client is not None else None
        )
        self.semaphore = asyncio.Semaphore(max(1, settings.llm_max_concurrency))
        self.replay_adapter = ReplayAdapter(settings.data_dir / "replay")

    @property
    def ai_client(self) -> Any | None:
        return self._handle.client if self._handle is not None else None

    @property
    def capabilities(self) -> dict[str, Any]:
        return dict(self._handle.capabilities) if self._handle is not None else {}

    @property
    def limits(self) -> dict[str, Any]:
        return dict(self._handle.limits) if self._handle is not None else {}

    async def sync_runtime(self, client: Any, settings: Settings) -> dict[str, Any]:
        """Bind the installed runtime to one settings generation.

        A changed client (mode/runtime address switch) installs a new handle;
        the same client only takes a fresh settings snapshot, so a provider
        update is visible to the next request without closing the client.
        """
        previous = self._handle
        if previous is not None and previous.client is client:
            previous.settings = settings.model_copy(deep=True)
            previous.capabilities_loaded = False
            return await self.refresh_runtime()
        return await self.replace_runtime(client, settings)

    async def replace_runtime(self, client: Any, settings: Settings | None = None) -> dict[str, Any]:
        """Install a runtime generation atomically and retire the previous one.

        The assignment is synchronous, so no request can observe a half-swapped
        gateway. In-flight calls keep the handle (client, settings, capability
        probe) they captured; the old client is closed only after its last
        in-flight request returns.
        """
        previous = self._handle
        snapshot = settings if settings is not None else self.settings
        self._handle = _RuntimeHandle(client, snapshot)
        if previous is not None and previous.client is not client:
            previous.retired = True
            if previous.in_flight == 0:
                await _close_runtime(previous.client)
        if client is None:
            return runtime_snapshot(snapshot, status="unavailable")
        return await self.refresh_runtime()

    def apply_runtime_health(self, health: dict[str, Any] | None) -> None:
        handle = self._handle
        if handle is not None:
            self._apply_handle_health(handle, health)

    @staticmethod
    def _apply_handle_health(handle: _RuntimeHandle, health: dict[str, Any] | None) -> None:
        capabilities = (health or {}).get("capabilities")
        handle.capabilities = dict(capabilities) if isinstance(capabilities, dict) else {}
        limits = (health or {}).get("limits")
        handle.limits = dict(limits) if isinstance(limits, dict) else {}
        handle.capabilities_loaded = True
        handle.capabilities_revision = str((health or {}).get("revision") or "")

    async def refresh_runtime(self) -> dict[str, Any]:
        """Probe the current runtime and return the public settings snapshot.

        A health answer is only applied to the handle it was probed from; if a
        swap wins the race the probe is retried against the new generation, so
        a stale answer can never describe a newer client.
        """
        for _attempt in range(2):
            handle = self._handle
            if handle is None or handle.client is None:
                return runtime_snapshot(self.settings, status="unavailable")
            # The probe itself is in-flight use: a concurrent switch must not
            # close this client before its health answer returns.
            handle.in_flight += 1
            try:
                try:
                    health: dict[str, Any] | None = await handle.client.health()
                except Exception:  # noqa: BLE001 - a probe must never raise
                    health = None
            finally:
                handle.in_flight -= 1
                if handle.retired and handle.in_flight == 0:
                    await _close_runtime(handle.client)
            if self._handle is not handle:
                # A settings/client switch completed while health was pending:
                # discard the old answer and ask the new generation once.
                continue
            if health is None:
                handle.capabilities = {}
                handle.limits = {}
                handle.capabilities_loaded = True
                handle.capabilities_revision = ""
                return runtime_snapshot(handle.settings, status="degraded")
            self._apply_handle_health(handle, health)
            return runtime_snapshot(handle.settings, health)
        handle = self._handle
        return runtime_snapshot(handle.settings if handle is not None else self.settings, status="degraded")

    async def _ensure_capabilities(self, handle: _RuntimeHandle) -> None:
        """Load capabilities on this request's own handle generation."""
        revision = handle.settings.ai_runtime_config_revision
        if handle.capabilities_loaded and handle.capabilities_revision == revision:
            return
        try:
            health = await handle.client.health()
        except Exception:  # noqa: BLE001 - a probe must never fail a generation
            handle.capabilities_loaded = True
            handle.capabilities = {}
            handle.limits = {}
            handle.capabilities_revision = revision
            return
        self._apply_handle_health(handle, health)
        if not handle.capabilities_revision:
            # Health may not name a revision (mock/replay); keep the loaded
            # flag but re-probe when the settings revision changes.
            handle.capabilities_revision = revision

    @staticmethod
    def _provisional_mode(handle: _RuntimeHandle, contract: GenerationContract) -> str:
        if contract.mode != "agent":
            return contract.mode
        return "json_text" if handle.capabilities.get("tools") is False else "agent"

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

    # -- AI runtime contract facade --------------------------------------
    async def complete_structured(
        self,
        contract: GenerationContract | str,
        payload: dict[str, Any],
        *,
        alias_map: dict[str, str],
        project_id: str,
        run_id: str | None = None,
        task_step_id: str | None = None,
        group_key: str = "",
        deadline_at: dt.datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        fault: str | None = None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        context: ContractContext | None = None,
        extra_system: str = "",
        length_recovery: bool | None = None,
    ) -> dict[str, Any]:
        """One ``structured`` contract request (non-streaming by design)."""
        resolved = self._resolve_contract(contract, "structured")
        return await self._run_contract(
            resolved,
            payload,
            alias_map=alias_map,
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            group_key=group_key,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            fault=fault,
            on_text_delta=on_text_delta,
            on_tool_delta=on_tool_delta,
            on_reset=on_reset,
            context=context,
            extra_system=extra_system,
            stream=False,
            length_recovery=length_recovery,
        )

    async def run_agent(
        self,
        contract: GenerationContract | str,
        payload: dict[str, Any],
        *,
        alias_map: dict[str, str],
        project_id: str,
        stream: bool,
        run_id: str | None = None,
        task_step_id: str | None = None,
        group_key: str = "",
        deadline_at: dt.datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        fault: str | None = None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        context: ContractContext | None = None,
        extra_system: str = "",
        length_recovery: bool | None = None,
    ) -> dict[str, Any]:
        """One ``agent`` contract request; one ledger row for the whole agent run."""
        resolved = self._resolve_contract(contract, "agent")
        return await self._run_contract(
            resolved,
            payload,
            alias_map=alias_map,
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            group_key=group_key,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            fault=fault,
            on_text_delta=on_text_delta,
            on_tool_delta=on_tool_delta,
            on_reset=on_reset,
            context=context,
            extra_system=extra_system,
            stream=stream,
            length_recovery=length_recovery,
        )

    async def complete_text_contract(
        self,
        contract: GenerationContract | str,
        payload: dict[str, Any],
        *,
        project_id: str,
        alias_map: dict[str, str] | None = None,
        run_id: str | None = None,
        task_step_id: str | None = None,
        group_key: str = "",
        deadline_at: dt.datetime | None = None,
        cancel_event: asyncio.Event | None = None,
        fault: str | None = None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        context: ContractContext | None = None,
        extra_system: str = "",
        length_recovery: bool | None = None,
    ) -> dict[str, Any]:
        """One ``text``/``json_text`` contract request (smalltalk and degraded)."""
        resolved = contract if isinstance(contract, GenerationContract) else get_contract(str(contract))
        if resolved.mode not in {"text", "json_text"}:
            raise ValueError(f"contract {resolved.stage} is {resolved.mode}, not text/json_text")
        return await self._run_contract(
            resolved,
            payload,
            alias_map=alias_map or {},
            project_id=project_id,
            run_id=run_id,
            task_step_id=task_step_id,
            group_key=group_key,
            deadline_at=deadline_at,
            cancel_event=cancel_event,
            fault=fault,
            on_text_delta=on_text_delta,
            on_tool_delta=on_tool_delta,
            on_reset=on_reset,
            context=context,
            extra_system=extra_system,
            stream=resolved.stream,
            length_recovery=length_recovery,
        )

    @staticmethod
    def _resolve_contract(contract: GenerationContract | str, mode: str) -> GenerationContract:
        resolved = contract if isinstance(contract, GenerationContract) else get_contract(str(contract))
        if resolved.mode != mode:
            raise ValueError(f"contract {resolved.stage} is {resolved.mode}, expected {mode}")
        return resolved

    def _contract_context(
        self,
        contract: GenerationContract,
        payload: dict[str, Any],
        *,
        alias_map: dict[str, str],
        project_id: str,
        group_key: str,
    ) -> ContractContext:
        group = payload.get("group") if isinstance(payload.get("group"), dict) else {}
        raw_documents = group.get("document_ids") or payload.get("document_ids") or ()
        document_ids = tuple(str(value) for value in raw_documents)
        if not document_ids and isinstance(payload.get("document_id"), str) and payload["document_id"]:
            document_ids = (str(payload["document_id"]),)
        raw_allowed = payload.get("allowed_document_ids")
        allowed_document_ids = (
            tuple(str(value) for value in raw_allowed) if isinstance(raw_allowed, (list, tuple)) else document_ids
        )
        raw_keys = group.get("keys") or payload.get("group_keys") or ()
        keys = tuple(str(value) for value in raw_keys)
        template = payload.get("template") if isinstance(payload.get("template"), dict) else None
        return ContractContext(
            stage=contract.stage,
            project_id=project_id,
            document_ids=document_ids,
            alias_map=dict(alias_map),
            allowed_document_ids=allowed_document_ids,
            payload=payload,
            group_key=group_key or str(group.get("group_key") or ""),
            template=template,
            group_kind=str(group.get("kind") or payload.get("group_kind") or ""),
            group_keys=keys,
        )

    def _contract_timeout(self, deadline_at: dt.datetime | None, stage_seconds: float) -> tuple[int, bool]:
        configured = max(0.1, stage_seconds)
        if deadline_at is None:
            return int(configured * 1000), False
        remaining = (_as_aware(deadline_at) - dt.datetime.now(dt.UTC)).total_seconds()
        if remaining <= 0.1:
            # Design §9.3: a task closer than 100 ms never sends a request.
            raise CoScienceError("DEADLINE_EXCEEDED")
        return max(100, min(int(configured * 1000), int(remaining * 1000))), remaining < configured

    async def _run_contract(
        self,
        contract: GenerationContract,
        payload: dict[str, Any],
        *,
        alias_map: dict[str, str],
        project_id: str,
        run_id: str | None,
        task_step_id: str | None,
        group_key: str,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        fault: str | None,
        on_text_delta: Callable[[str], bool | None] | None,
        on_tool_delta: Callable[[str], None] | None,
        on_reset: Callable[[], None] | None,
        context: ContractContext | None,
        extra_system: str,
        stream: bool,
        length_recovery: bool | None,
    ) -> dict[str, Any]:
        """Pin one runtime generation for the whole request.

        The handle is captured and its in-flight count raised before the first
        await, so the client, the settings snapshot and the capability probe
        all belong to the same generation. A settings switch during the probe
        installs a new handle and retires this one only after the request
        returns; the new handle is never described by this probe's health.
        """
        handle = self._handle
        if handle is None or handle.client is None:
            raise CoScienceError("SIDECAR_UNAVAILABLE", message="本地 AI runtime 尚未配置。", retryable=True)
        handle.in_flight += 1
        try:
            return await self._run_contract_generation(
                handle,
                contract,
                payload,
                alias_map=alias_map,
                project_id=project_id,
                run_id=run_id,
                task_step_id=task_step_id,
                group_key=group_key,
                deadline_at=deadline_at,
                cancel_event=cancel_event,
                fault=fault,
                on_text_delta=on_text_delta,
                on_tool_delta=on_tool_delta,
                on_reset=on_reset,
                context=context,
                extra_system=extra_system,
                stream=stream,
                length_recovery=length_recovery,
            )
        finally:
            handle.in_flight -= 1
            if handle.retired and handle.in_flight == 0:
                await _close_runtime(handle.client)

    async def _run_contract_generation(
        self,
        handle: _RuntimeHandle,
        contract: GenerationContract,
        payload: dict[str, Any],
        *,
        alias_map: dict[str, str],
        project_id: str,
        run_id: str | None,
        task_step_id: str | None,
        group_key: str,
        deadline_at: dt.datetime | None,
        cancel_event: asyncio.Event | None,
        fault: str | None,
        on_text_delta: Callable[[str], bool | None] | None,
        on_tool_delta: Callable[[str], None] | None,
        on_reset: Callable[[], None] | None,
        context: ContractContext | None,
        extra_system: str,
        stream: bool,
        length_recovery: bool | None,
    ) -> dict[str, Any]:
        settings = handle.settings
        client = handle.client
        contract_context = context or self._contract_context(
            contract,
            payload,
            alias_map=alias_map,
            project_id=project_id,
            group_key=group_key,
        )
        if contract.stage in {"paper_card", "matrix", "materials", "report"} and not contract_context.document_ids:
            raise CoScienceError(
                "INTERNAL_ERROR",
                message="AI 契约缺少 document_id，已拒绝发送请求。",
                detail={"reason": "contract_missing_document_ids", "stage": contract.stage},
                retryable=False,
            )
        schema = contract.build_schema(contract_context)
        schema_hash = hashlib.sha256(canonical(schema).encode("utf-8")).hexdigest() if schema else ""
        if schema and len(canonical(schema).encode("utf-8")) > 64 * 1024:
            raise CoScienceError(
                "INTERNAL_ERROR",
                message="AI 契约 schema 超过 64 KiB，必须先拆组。",
                detail={"reason": "contract_schema_too_large", "stage": contract.stage},
                retryable=False,
            )
        system_prompt = contract.system_prompt(contract_context) + (("\n" + extra_system) if extra_system else "")
        messages = [{"role": "user", "content": _user_content(contract.stage, payload)}]
        prompt_hash = hashlib.sha256((system_prompt + canonical(messages)).encode("utf-8")).hexdigest()
        request_hash = hashlib.sha256(canonical(messages).encode("utf-8")).hexdigest()

        tool_name = tool_for_context(contract.stage, contract_context)
        tools: list[dict[str, Any]] = []
        if contract.mode in {"structured", "agent"}:
            if tool_name is None:
                raise CoScienceError("INTERNAL_ERROR", detail={"reason": "contract_without_tool"})
            tools = [build_tool(contract, contract_context)]
        json_schema = schema if contract.mode == "json_text" else None

        reasoning = (
            settings.llm_reasoning_effort
            if contract.reasoning == REASONING_FROM_SETTINGS
            else contract.reasoning
        )
        max_tokens = max(1, min(contract.max_tokens, settings.llm_max_output_tokens))
        provider = str(settings.ai_runtime_provider_profile_id or settings.llm_provider or "ai-runtime")
        config_revision = str(getattr(settings, "ai_runtime_config_revision", "") or "")
        request_id = f"air_{uuid.uuid4().hex}"

        # Pre-flight happens before a ledger intent exists: a cancelled turn or
        # an already-expired deadline must not leave a "possibly billed" row.
        if cancel_event is not None and cancel_event.is_set():
            raise CoScienceError("CANCELLED")
        timeout_ms, deadline_limited = self._contract_timeout(deadline_at, contract.timeout_seconds)
        self._enforce_deadline(contract.stage, project_id, deadline_at)

        channels: _ProvisionalChannels | None = None
        if contract.mode in {"agent", "text", "json_text"} and (on_text_delta or on_tool_delta or on_reset):
            await self._ensure_capabilities(handle)
            channels = _ProvisionalChannels(
                self._provisional_mode(handle, contract),
                on_text=on_text_delta,
                on_tool=on_tool_delta,
                on_reset=on_reset,
            )

        metadata: dict[str, Any] = {"group_key": contract_context.group_key, "trace_id": run_id or ""}
        if fault:
            # Mock/replay fault injection only; the live runtime ignores it.
            metadata["fault"] = fault
        if contract.stage == "chat_text":
            # The user turn is natural text, so the mock/replay runtime gets the
            # structured payload it needs through metadata instead.
            metadata["chat_text_payload"] = payload

        provider_mode = "mock" if isinstance(client, FakeAiRuntimeClient) else "live"
        if isinstance(client, FakeAiRuntimeClient):
            provider_mode = client.mode if client.mode in {"mock", "replay"} else "live"

        acquired = False
        try:
            await acquire_with_cancel(self.semaphore, cancel_event)
            acquired = True
            if cancel_event is not None and cancel_event.is_set():
                raise CoScienceError("CANCELLED")
            self._enforce_deadline(contract.stage, project_id, deadline_at)
            timeout_ms, deadline_limited = self._contract_timeout(deadline_at, contract.timeout_seconds)

            ai_request = AiRequest(
                request_id=request_id,
                stage=contract.stage,
                contract_version=contract.version,
                mode=contract.mode,
                config_revision=config_revision,
                provider_profile_id=provider,
                model=settings.llm_model,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                json_schema=json_schema,
                max_tokens=max_tokens,
                temperature=contract.temperature,
                reasoning=reasoning,
                timeout_ms=timeout_ms,
                idle_timeout_ms=30000,
                max_retries=1,
                max_retry_delay_ms=2000,
                length_recovery=contract.length_recovery if length_recovery is None else length_recovery,
                repair_max_attempts=contract.repair_max_attempts,
                agent=(
                    {"max_steps": 3, "finish_tool": tool_name, "nudge": "请调用提交工具给出最终结果。"}
                    if contract.mode == "agent"
                    else None
                ),
                metadata=metadata,
                stream=bool(stream) if contract.mode in {"agent", "text", "json_text"} else False,
            )

            call_id = new_id("mc")
            self._write_call(
                call_id,
                settings=settings,
                project_id=project_id,
                task_step_id=task_step_id,
                run_id=run_id,
                stage=contract.stage,
                provider=provider,
                provider_mode=provider_mode,
                request_hash=request_hash,
                prompt_hash=prompt_hash,
                alias_map_json=dict(alias_map),
                contract_version=contract.version,
                group_key=contract_context.group_key,
                config_revision=config_revision,
                ai_request_id=request_id,
                requested_model=settings.llm_model,
                request_attempted=False,
                attempt_count=0,
            )
            started = time.monotonic()
            try:
                result = await client.generate(
                    ai_request,
                    deadline_at=deadline_at,
                    cancel_event=cancel_event,
                    on_text_delta=channels.text if channels is not None else None,
                    on_tool_delta=channels.tool if channels is not None else None,
                    on_reset=channels.reset if channels is not None else None,
                    on_start=channels.begin if channels is not None else None,
                )
            except AiRuntimeError as exc:
                mapped = map_runtime_error(exc, deadline_limited=deadline_limited)
                latency_ms = exc.latency_ms or int((time.monotonic() - started) * 1000)
                self._finish_call(
                    call_id,
                    state=ledger_state_for(
                        mapped.code,
                        request_attempted=exc.request_attempted,
                        outcome_unknown=is_unknown_outcome(exc),
                    ),
                    error_code=mapped.code,
                    latency_ms=latency_ms,
                    tokens_in=exc.usage.input if exc.usage else 0,
                    tokens_out=exc.usage.output if exc.usage else 0,
                    cache_read_tokens=exc.usage.cache_read if exc.usage else 0,
                    cache_write_tokens=exc.usage.cache_write if exc.usage else 0,
                    reasoning_tokens=exc.usage.reasoning if exc.usage else 0,
                    cost_usd=exc.usage.cost_usd if exc.usage else None,
                    attempt_count=exc.attempts,
                    agent_steps=0,
                    stop_reason="error" if exc.code != "ABORTED" else "aborted",
                    provider_status=exc.provider_status,
                    request_attempted=bool(exc.request_attempted),
                    degraded="",
                )
                log(
                    "model.contract_failed",
                    level="warning",
                    stage=contract.stage,
                    call_id=call_id,
                    error_code=mapped.code,
                    runtime_code=mapped.detail.get("runtime_code", "INTERNAL"),
                    provider_mode=provider_mode,
                )
                raise mapped from exc
            except asyncio.CancelledError:
                self._finish_call(
                    call_id,
                    state="unknown",
                    error_code="CANCELLED",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    attempt_count=1,
                    request_attempted=True,
                )
                raise
            except CoScienceError:
                self._finish_call(
                    call_id,
                    state="failed",
                    error_code="INTERNAL_ERROR",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    attempt_count=1,
                    request_attempted=True,
                )
                raise
            except Exception as exc:
                self._finish_call(
                    call_id,
                    state="unknown",
                    error_code="INTERNAL_ERROR",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    attempt_count=1,
                    request_attempted=True,
                )
                log(
                    "model.contract_unexpected_error",
                    level="error",
                    stage=contract.stage,
                    call_id=call_id,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )
                raise CoScienceError("INTERNAL_ERROR", detail={"stage": contract.stage}) from exc

            try:
                data = self._validated_result(contract, contract_context, result)
            except CoScienceError as exc:
                self._finish_call(
                    call_id,
                    state="failed",
                    error_code=exc.code,
                    latency_ms=result.latency_ms,
                    tokens_in=result.usage.input,
                    tokens_out=result.usage.output,
                    cache_read_tokens=result.usage.cache_read,
                    cache_write_tokens=result.usage.cache_write,
                    reasoning_tokens=result.usage.reasoning,
                    cost_usd=result.usage.cost_usd,
                    attempt_count=result.attempts,
                    agent_steps=result.agent_steps,
                    stop_reason=result.stop_reason or "error",
                    provider_status=result.provider_status,
                    request_attempted=result.request_attempted,
                    degraded=result.degraded or "",
                )
                raise

            self._finish_call(
                call_id,
                state="succeeded",
                latency_ms=result.latency_ms,
                tokens_in=result.usage.input,
                tokens_out=result.usage.output,
                cache_read_tokens=result.usage.cache_read,
                cache_write_tokens=result.usage.cache_write,
                reasoning_tokens=result.usage.reasoning,
                cost_usd=result.usage.cost_usd,
                attempt_count=result.attempts,
                agent_steps=result.agent_steps,
                stop_reason=result.stop_reason,
                provider_status=result.provider_status,
                request_attempted=result.request_attempted,
                provider_request_id=result.provider_request_id,
                model_id=result.model,
                degraded=result.degraded or "",
            )
            log(
                "model.contract_succeeded",
                stage=contract.stage,
                call_id=call_id,
                provider_mode=provider_mode,
                model=result.model,
                tokens_in=result.usage.input,
                tokens_out=result.usage.output,
                latency_ms=result.latency_ms,
                attempts=result.attempts,
                prompt_hash=prompt_hash,
            )
            data["_meta"] = {
                "model_call_id": call_id,
                "model_id": result.model,
                "provider_mode": provider_mode,
                "endpoint_mock": provider_mode != "live",
                "prompt_hash": prompt_hash,
                "request_hash": request_hash,
                "tokens_in": result.usage.input,
                "tokens_out": result.usage.output,
                "cache_read_tokens": result.usage.cache_read,
                "cache_write_tokens": result.usage.cache_write,
                "reasoning_tokens": result.usage.reasoning,
                "cost_usd": result.usage.cost_usd,
                "latency_ms": result.latency_ms,
                "attempts": result.attempts,
                "agent_steps": result.agent_steps,
                "contract_version": contract.version,
                "config_revision": config_revision,
                "degraded": result.degraded,
                "ai_request_id": request_id,
                "schema_hash": schema_hash,
            }
            return data
        finally:
            if acquired:
                self.semaphore.release()

    def _validated_result(
        self,
        contract: GenerationContract,
        context: ContractContext,
        result: Any,
    ) -> dict[str, Any]:
        expected_tool = tool_for_context(contract.stage, context)
        if contract.mode in {"structured", "agent"}:
            arguments = result.arguments
            if (result.kind == "text" or arguments is None) and result.degraded == "json_text" and result.text:
                arguments = parse_json_object(result.text)
            if not isinstance(arguments, dict):
                reason = "tool_not_called" if result.tool_name is None else "tool_arguments_invalid"
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    detail={"reason": reason, "stage": contract.stage, "runtime_stop_reason": result.stop_reason},
                )
            if result.tool_name is not None and expected_tool is not None and result.tool_name != expected_tool:
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    detail={
                        "reason": "tool_protocol_violation",
                        "stage": contract.stage,
                        "expected_tool": expected_tool,
                        "actual_tool": result.tool_name,
                    },
                )
            return contract.validate(arguments, context)
        if contract.mode == "json_text":
            if not result.text or not result.text.strip():
                raise CoScienceError(
                    "MODEL_SCHEMA_VIOLATION",
                    detail={"reason": "empty_response", "stage": contract.stage},
                )
            return contract.validate(parse_json_object(result.text), context)
        text = (result.text or "").strip()
        if not text:
            if result.stop_reason == "length":
                raise CoScienceError(
                    "MODEL_OUTPUT_TRUNCATED",
                    detail={"stage": contract.stage, "finish_reason": result.stop_reason},
                )
            raise CoScienceError(
                "MODEL_SCHEMA_VIOLATION",
                detail={"reason": "empty_response", "stage": contract.stage},
            )
        return {"text": text, "truncated": result.stop_reason == "length", "attempts": result.attempts}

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

    _LEDGER_INT_FIELDS = (
        "tokens_in",
        "tokens_out",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "attempt_count",
        "agent_steps",
        "latency_ms",
    )
    _TERMINAL_CALL_STATES = frozenset({"succeeded", "failed", "cancelled", "unknown"})

    def _normalized_ledger_fields(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Keep every ledger numeric finite and SQLite signed-64 safe.

        A malformed runtime envelope must never make a completed generation
        look like it is still ``intent`` (SQLite raises on out-of-range ints
        and the whole row update is rolled back).
        """
        normalized = dict(fields)
        for key in self._LEDGER_INT_FIELDS:
            if key in normalized:
                normalized[key] = sqlite_safe_int(normalized[key])
        if "cost_usd" in normalized:
            normalized["cost_usd"] = sqlite_safe_cost(normalized["cost_usd"])
        if "provider_status" in normalized:
            normalized["provider_status"] = sqlite_safe_status(normalized["provider_status"])
        if "request_attempted" in normalized:
            normalized["request_attempted"] = bool(normalized["request_attempted"])
        if normalized.get("state") == "intent":
            # Finishing a call must always be terminal.
            normalized["state"] = "unknown"
        return normalized

    def _update_call_once(self, call_id: str, fields: dict[str, Any]) -> bool | None:
        """Apply one ledger update.

        ``True`` = updated, ``False`` = the session opened but the write
        failed (a terminal fallback is worth trying), ``None`` = no ledger
        session could be created at all (a fallback cannot succeed).
        """
        try:
            sessions = self.db.session()
        except Exception as exc:
            try:
                log(
                    "model.ledger_update_failed",
                    level="error",
                    call_id=call_id,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
            except Exception:
                pass
            return None
        try:
            with sessions as session:
                row = session.get(ModelCall, call_id)
                if row is None:
                    return True
                for key, value in fields.items():
                    setattr(row, key, value)
                row.finished_at = fields.get("finished_at") or dt.datetime.now(dt.UTC)
            return True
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
            return False

    def _finish_call(self, call_id: str, **fields: Any) -> None:
        # Ledger bookkeeping is observability, not part of the model result.
        # A locked/closed SQLite handle or a malformed numeric must never
        # replace the original error or turn an already-produced response into
        # a failure. If the full update fails, retry a minimal terminal state
        # so a completed/failed generation cannot be left as ``intent``.
        normalized = self._normalized_ledger_fields(dict(fields))
        outcome = self._update_call_once(call_id, normalized)
        if outcome is not False:
            return
        state = normalized.get("state")
        fallback: dict[str, Any] = {
            "state": state if state in self._TERMINAL_CALL_STATES else "unknown",
        }
        if normalized.get("error_code"):
            fallback["error_code"] = normalized["error_code"]
        if self._update_call_once(call_id, fallback):
            try:
                log(
                    "model.ledger_terminal_fallback",
                    level="warning",
                    call_id=call_id,
                    state=fallback["state"],
                )
            except Exception:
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
