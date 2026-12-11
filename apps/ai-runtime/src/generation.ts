import type { AssistantMessage, ThinkingLevel, ToolCall, Usage, UserMessage } from "@earendil-works/pi-ai";
import { isContextOverflow } from "@earendil-works/pi-ai";
import type { RuntimeConfig } from "./config.ts";
import { AiRuntimeError, PayloadLimitError, redact } from "./errors.ts";
import type { RequestState } from "./requests.ts";
import { hasThinking } from "./requests.ts";
import type { GenerateRequest } from "./types.ts";

export type AgentThinkingLevel =
  | "off"
  | "minimal"
  | "low"
  | "medium"
  | "high"
  | "xhigh"
  | "max";

export function toAgentThinking(reasoning: string | undefined): AgentThinkingLevel {
  switch (reasoning) {
    case "minimal":
    case "low":
    case "medium":
    case "high":
    case "xhigh":
    case "max":
      return reasoning;
    default:
      return "off";
  }
}

export function toPiThinking(reasoning: string | undefined): ThinkingLevel | undefined {
  const level = toAgentThinking(reasoning);
  return level === "off" ? undefined : level;
}

export function downgradeReasoning(reasoning: string | undefined): string {
  switch (reasoning) {
    case "max":
    case "xhigh":
      return "high";
    case "high":
      return "low";
    case "medium":
      return "low";
    case "low":
    case "minimal":
      return "";
    default:
      return "";
  }
}

export function recoveredMaxTokens(requested: number): number {
  return Math.min(16_000, Math.max(requested * 2, requested + 2_000, 8_000));
}

export function canRecoverLength(req: GenerateRequest, state: RequestState): boolean {
  return Boolean(req.length_recovery?.enabled) &&
    state.attempts < 2 &&
    !state.visibleOutput &&
    !state.signal.aborted;
}

export interface ResolvedTimeouts {
  timeoutMs: number;
  idleTimeoutMs: number;
  maxRetries: number;
  maxRetryDelayMs: number;
  clamped: boolean;
}

export function resolveTimeouts(
  req: GenerateRequest,
  config: RuntimeConfig,
): ResolvedTimeouts {
  const requestedTimeout = req.timeout_ms ?? config.timeouts.requestMs;
  const timeoutMs = clampInt(
    Math.min(requestedTimeout, config.timeouts.requestMs),
    100,
    900_000,
  );
  const requestedIdle = req.idle_timeout_ms ?? config.timeouts.idleTimeoutMs;
  const idleTimeoutMs = clampInt(
    Math.min(requestedIdle, config.timeouts.idleTimeoutMs),
    1_000,
    300_000,
  );
  const maxRetries = clampInt(req.max_retries ?? config.timeouts.maxRetries, 0, 5);
  const maxRetryDelayMs = clampInt(
    req.max_retry_delay_ms ?? config.timeouts.maxRetryDelayMs,
    0,
    60_000,
  );
  return {
    timeoutMs,
    idleTimeoutMs,
    maxRetries,
    maxRetryDelayMs,
    clamped: requestedTimeout > config.timeouts.requestMs || requestedTimeout < 100,
  };
}

function clampInt(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.max(min, Math.min(max, Math.trunc(value)));
}

export function buildUserMessages(req: GenerateRequest): UserMessage[] {
  const now = Date.now();
  return req.messages.map((message) => ({
    role: "user" as const,
    content: message.content,
    timestamp: now,
  }));
}

export function toolCallsOf(message: AssistantMessage): ToolCall[] {
  return message.content.filter((block): block is ToolCall => block.type === "toolCall");
}

export function assistantTextOf(message: AssistantMessage): string {
  const parts: string[] = [];
  for (const block of message.content) {
    if (block.type === "text") parts.push(block.text);
  }
  return parts.join("");
}

export function zeroPiUsage(): Usage {
  return {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

export function syntheticErrorMessage(config: RuntimeConfig, errorText: string): AssistantMessage {
  return {
    role: "assistant",
    content: [],
    api: config.api,
    provider: config.providerProfileId,
    model: config.modelId,
    usage: zeroPiUsage(),
    stopReason: "error",
    errorMessage: errorText,
    timestamp: Date.now(),
  };
}

export function parseRetryAfterMs(text: string): number | null {
  const requested = /server requested\s+(\d+(?:\.\d+)?)\s*s\s+retry delay/i.exec(text);
  if (requested) return Math.round(Number(requested[1]) * 1000);
  const millis = /retry[-_ ]?after[-_ ]?ms["'\s:=]+(\d+)/i.exec(text);
  if (millis) return Number(millis[1]);
  const seconds = /retry[-_ ]?after["'\s:=]+(\d+(?:\.\d+)?)/i.exec(text);
  if (seconds) return Math.round(Number(seconds[1]) * 1000);
  return null;
}

function diagnosticText(message: AssistantMessage): string {
  if (!message.diagnostics || message.diagnostics.length === 0) return "";
  try {
    return JSON.stringify(message.diagnostics);
  } catch {
    return "";
  }
}

export function errorTextOf(message: AssistantMessage): string {
  return `${message.errorMessage ?? ""}\n${diagnosticText(message)}`.trim();
}

/**
 * Error classification order from design §6.8: cancel reason, aborted,
 * context overflow, length, HTTP status, text patterns, empty response,
 * internal.
 */
export function classifyAssistant(
  message: AssistantMessage,
  config: RuntimeConfig,
  state: RequestState,
): AiRuntimeError {
  if (state.cancelReason !== null) {
    return state.abortError();
  }
  if (message.stopReason === "aborted") {
    return state.decorateError(
      new AiRuntimeError("ABORTED", undefined, {
        detail: { reason: "provider_aborted", ...state.partialDetail() },
      }),
    );
  }
  if (isContextOverflow(message, config.model.contextWindow)) {
    return state.decorateError(
      new AiRuntimeError("CONTEXT_TOO_LARGE", undefined, {
        detail: { reason: "context_overflow", ...state.partialDetail() },
      }),
    );
  }
  if (message.stopReason === "length") {
    return state.decorateError(
      new AiRuntimeError("LENGTH", undefined, {
        detail: {
          finish_reason: "length",
          attempts: state.attempts,
          ...state.partialDetail(),
        },
      }),
    );
  }

  const text = errorTextOf(message);
  const status = state.providerStatus;
  if (status !== null) {
    const byStatus = classifyStatus(status, text, state);
    if (byStatus) return byStatus;
  }
  const byText = classifyErrorText(text, state);
  if (byText) return byText;

  if (
    assistantTextOf(message).length === 0 &&
    toolCallsOf(message).length === 0 &&
    hasThinking(message)
  ) {
    return state.decorateError(
      new AiRuntimeError("EMPTY_RESPONSE", undefined, {
        detail: { has_reasoning_content: true },
      }),
    );
  }

  return state.decorateError(
    new AiRuntimeError("INTERNAL", undefined, {
      detail: text.length > 0 ? { message: redact(text) } : {},
    }),
  );
}

function classifyStatus(
  status: number,
  text: string,
  state: RequestState,
): AiRuntimeError | null {
  if (status === 401 || status === 403) {
    return state.decorateError(
      new AiRuntimeError("AUTH_FAILED", undefined, {
        detail: { provider_status: status, provider_message: redact(text) },
      }),
    );
  }
  if (status === 408) {
    return state.decorateError(
      new AiRuntimeError("TIMEOUT", undefined, {
        detail: { provider_status: status, reason: "provider_timeout", ...state.partialDetail() },
      }),
    );
  }
  if (status === 429) {
    const retryAfter = parseRetryAfterMs(text);
    return state.decorateError(
      new AiRuntimeError("RATE_LIMITED", undefined, {
        detail: {
          provider_status: status,
          ...(retryAfter !== null ? { retry_after_ms: retryAfter } : {}),
        },
      }),
    );
  }
  if (status === 413) {
    return state.decorateError(
      new AiRuntimeError("CONTEXT_TOO_LARGE", undefined, {
        detail: { provider_status: status, reason: "payload_too_large" },
      }),
    );
  }
  if (status === 400 || status === 404 || status === 422) {
    if (looksLikeContextOverflow(text)) {
      return state.decorateError(
        new AiRuntimeError("CONTEXT_TOO_LARGE", undefined, {
          detail: { provider_status: status, reason: "context_overflow" },
        }),
      );
    }
    return state.decorateError(
      new AiRuntimeError("PROVIDER_REJECTED", undefined, {
        detail: { provider_status: status, provider_message: redact(text) },
      }),
    );
  }
  if (status >= 500) {
    return state.decorateError(
      new AiRuntimeError("PROVIDER_REJECTED", "模型服务暂时不可用", {
        detail: { provider_status: status, retryable: true },
        retryable: true,
      }),
    );
  }
  return null;
}

export function classifyErrorText(text: string, state: RequestState): AiRuntimeError | null {
  if (text.length === 0) return null;
  if (looksLikeContextOverflow(text)) {
    return state.decorateError(
      new AiRuntimeError("CONTEXT_TOO_LARGE", undefined, {
        detail: { reason: "context_overflow" },
      }),
    );
  }
  if (/unauthorized|invalid api[-_ ]?key|authentication|permission denied|forbidden|\b401\b|\b403\b/i.test(text)) {
    return state.decorateError(
      new AiRuntimeError("AUTH_FAILED", undefined, {
        detail: { provider_message: redact(text) },
      }),
    );
  }
  if (/rate limit|rate_limit|too many requests|quota|overloaded|\b429\b/i.test(text)) {
    const retryAfter = parseRetryAfterMs(text);
    return state.decorateError(
      new AiRuntimeError("RATE_LIMITED", undefined, {
        detail: {
          ...(retryAfter !== null ? { retry_after_ms: retryAfter } : {}),
          provider_message: redact(text),
        },
      }),
    );
  }
  if (/timeout|timed out|etimedout|econnreset|econnrefused|socket hang up|socket closed|other side closed|fetch failed|premature close|network error/i.test(text)) {
    return state.decorateError(
      new AiRuntimeError("TIMEOUT", undefined, {
        detail: { reason: "transport", provider_message: redact(text) },
      }),
    );
  }
  return null;
}

function looksLikeContextOverflow(text: string): boolean {
  return /context\s+(?:length|window)|maximum context|prompt is too long|too many tokens|exceeds.*context|context_length_exceeded/i.test(
    text,
  );
}

export function classifyThrown(
  error: unknown,
  config: RuntimeConfig,
  state: RequestState,
): AiRuntimeError {
  if (state.cancelReason !== null) {
    return state.abortError();
  }
  if (error instanceof AiRuntimeError) {
    return state.decorateError(error);
  }
  if (error instanceof PayloadLimitError) {
    state.forceAbort();
    return state.decorateError(
      new AiRuntimeError(error.code, error.message, { detail: error.detail }),
    );
  }
  const errorName =
    typeof error === "object" && error !== null && "name" in error
      ? String((error as { name: unknown }).name)
      : "";
  if (errorName === "AbortError" || errorName === "TimeoutError") {
    return state.decorateError(
      new AiRuntimeError("ABORTED", undefined, {
        detail: { reason: "provider_aborted", ...state.partialDetail() },
      }),
    );
  }
  const text = errorChainText(error);
  const mapped = classifyErrorText(text, state);
  if (mapped) return mapped;
  return state.decorateError(
    new AiRuntimeError("INTERNAL", undefined, {
      detail: { message: redact(text), ...state.partialDetail() },
      cause: error,
    }),
  );
}

/**
 * Flattens an error and its `cause` chain (for example undici's
 * `TypeError: fetch failed` -> `SocketError: other side closed`) so transport
 * classification does not depend on the outer wrapper message alone.
 */
function errorChainText(error: unknown): string {
  const parts: string[] = [];
  let current: unknown = error;
  for (let depth = 0; depth < 5 && current !== undefined && current !== null; depth += 1) {
    if (typeof current === "object") {
      const record = current as Record<string, unknown>;
      if (typeof record.message === "string" && record.message.length > 0) {
        parts.push(record.message);
      }
      if (typeof record.code === "string" || typeof record.code === "number") {
        parts.push(String(record.code));
      }
      current = record.cause;
    } else {
      parts.push(String(current));
      break;
    }
  }
  return parts.join(" | ");
}

export function lengthError(state: RequestState): AiRuntimeError {
  return state.decorateError(
    new AiRuntimeError("LENGTH", undefined, {
      detail: {
        finish_reason: "length",
        attempts: state.attempts,
        ...state.partialDetail(),
      },
    }),
  );
}

export function emptyResponseError(
  state: RequestState,
  hasReasoningContent: boolean,
): AiRuntimeError {
  return state.decorateError(
    new AiRuntimeError("EMPTY_RESPONSE", undefined, {
      detail: { has_reasoning_content: hasReasoningContent, ...state.partialDetail() },
    }),
  );
}

export { hasThinking };
