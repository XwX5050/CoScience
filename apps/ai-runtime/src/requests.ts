import type { AssistantMessage, FetchFunction } from "@earendil-works/pi-ai";
import { AiRuntimeError, PayloadLimitError, redact, TransportError } from "./errors.ts";
import type {
  AiErrorPayload,
  AiResult,
  AiUsage,
  DoneEventData,
  ReconciliationState,
} from "./types.ts";
import { emptyUsage } from "./types.ts";

export const MAX_TEXT_BYTES = 8 * 1024 * 1024;
export const MAX_SSE_EVENT_BYTES = 1024 * 1024;
export const MAX_TOOL_ARGUMENT_BYTES = 4 * 1024 * 1024;
export const MAX_TERMINAL_ENTRIES = 100;
export const TERMINAL_TTL_MS = 10 * 60 * 1000;
export const MAX_TERMINAL_PAYLOAD_BYTES = 1024 * 1024;
export const MAX_TOTAL_PAYLOAD_BYTES = 64 * 1024 * 1024;

export type InternalAbortReason =
  | "user"
  | "deadline"
  | "shutdown"
  | "client_disconnect"
  | "timeout"
  | "idle_timeout";

export type RuntimeDeltaEvent =
  | { type: "text_delta"; delta: string; content_index: number }
  | { type: "thinking_delta"; delta: string; content_index: number }
  | {
      type: "tool_call_start";
      tool_call_id: string;
      tool_name: string;
      content_index: number;
    }
  | {
      type: "tool_call_delta";
      tool_call_id: string;
      tool_name: string;
      delta: string;
      content_index: number;
    }
  | {
      type: "tool_call_end";
      tool_call_id: string;
      tool_name: string;
      arguments: unknown;
      content_index: number;
    }
  | { type: "reset"; reason: "correction" | "retry" | "repair" };

export type DeltaEmitter = (event: RuntimeDeltaEvent) => void;

export class UsageAccumulator {
  input = 0;
  output = 0;
  cacheRead = 0;
  cacheWrite = 0;
  reasoning = 0;
  cost = 0;
  costKnown = true;
  messages = 0;

  add(message: AssistantMessage): void {
    const usage = message.usage;
    if (!usage) return;
    this.input += usage.input;
    this.output += usage.output;
    this.cacheRead += usage.cacheRead;
    this.cacheWrite += usage.cacheWrite;
    this.reasoning += usage.reasoning ?? 0;
    if (typeof usage.cost?.total === "number" && Number.isFinite(usage.cost.total)) {
      this.cost += usage.cost.total;
    } else {
      this.costKnown = false;
    }
    this.messages += 1;
  }

  snapshot(): AiUsage {
    if (this.messages === 0) {
      return emptyUsage();
    }
    return {
      input: this.input,
      output: this.output,
      cache_read: this.cacheRead,
      cache_write: this.cacheWrite,
      reasoning: this.reasoning,
      total_tokens: this.input + this.output,
      cost_usd: this.costKnown ? this.cost : null,
    };
  }
}

export interface RequestStateOptions {
  requestId: string;
  stage: string;
  mode: string;
  timeoutMs: number;
  idleTimeoutMs: number;
  emit?: DeltaEmitter;
  now?: () => number;
  clamped?: boolean;
  costConfigured?: boolean;
}

/**
 * One in-flight top-level generation request. `terminate()` is the single
 * idempotent terminal lock; cancel, deadline, provider error and disconnect
 * can race and only the first terminal wins.
 */
export class RequestState {
  readonly requestId: string;
  readonly stage: string;
  readonly mode: string;
  readonly timeoutMs: number;
  readonly idleTimeoutMs: number;
  readonly clamped: boolean;
  readonly costConfigured: boolean;
  readonly startedAt: number;
  readonly deadlineAt: number;
  readonly controller = new AbortController();
  readonly usage = new UsageAccumulator();

  terminal = false;
  terminalKind: "done" | "error" | null = null;
  terminalPayload: unknown = null;
  cancelReason: InternalAbortReason | null = null;
  requestAttempted = false;
  payloadAttempts = 0;
  dispatchCount = 0;
  responseCount = 0;
  fetchCount = 0;
  agentSteps = 0;
  providerStatus: number | null = null;
  providerRequestId: string | null = null;
  lastStopReason = "pending";
  visibleOutput = false;
  capturedToolArgs = false;
  partialText = "";
  lastAssistantText = "";

  private emitFn: DeltaEmitter | undefined;
  private readonly now: () => number;
  private deadlineTimer: ReturnType<typeof setTimeout> | undefined;
  private idleTimer: ReturnType<typeof setTimeout> | undefined;
  private attachedAgent: { abort(): void } | null = null;
  private emittedTextBytes = 0;
  private emittedArgumentBytes = 0;

  constructor(options: RequestStateOptions) {
    this.requestId = options.requestId;
    this.stage = options.stage;
    this.mode = options.mode;
    this.timeoutMs = options.timeoutMs;
    this.idleTimeoutMs = options.idleTimeoutMs;
    this.clamped = options.clamped ?? false;
    this.costConfigured = options.costConfigured ?? true;
    this.now = options.now ?? Date.now;
    this.startedAt = this.now();
    this.deadlineAt = this.startedAt + this.timeoutMs;
    this.emitFn = options.emit;
  }

  get signal(): AbortSignal {
    return this.controller.signal;
  }

  /**
   * Provider request boundary. Passed to Pi as `options.fetch`; every real
   * HTTP attempt (including retries with no response) increments the count.
   */
  readonly fetch: FetchFunction = Object.assign(
    (input: Parameters<FetchFunction>[0], init?: Parameters<FetchFunction>[1]) => {
      this.fetchCount += 1;
      this.requestAttempted = true;
      return globalThis.fetch(input, init);
    },
    {
      preconnect: (...args: Parameters<typeof globalThis.fetch.preconnect>) => {
        globalThis.fetch.preconnect?.(...args);
      },
    },
  ) as FetchFunction;

  get attempts(): number {
    return Math.max(
      this.fetchCount,
      this.dispatchCount,
      this.payloadAttempts,
      this.responseCount,
    );
  }

  latencyMs(): number {
    return Math.max(0, this.now() - this.startedAt);
  }

  usageSnapshot(): AiUsage {
    const usage = this.usage.snapshot();
    if (!this.costConfigured && usage.cost_usd !== null) {
      usage.cost_usd = null;
    }
    return usage;
  }

  remainingMs(): number {
    return Math.max(0, this.deadlineAt - this.now());
  }

  attachAgent(agent: { abort(): void }): void {
    this.attachedAgent = agent;
  }

  startTimers(): void {
    if (this.terminal) return;
    this.clearTimers();
    this.deadlineTimer = setTimeout(() => {
      this.abort("deadline");
    }, this.remainingMs());
    this.resetIdleTimer();
  }

  touch(): void {
    if (this.terminal) return;
    this.resetIdleTimer();
  }

  clearTimers(): void {
    if (this.deadlineTimer !== undefined) clearTimeout(this.deadlineTimer);
    if (this.idleTimer !== undefined) clearTimeout(this.idleTimer);
    this.deadlineTimer = undefined;
    this.idleTimer = undefined;
  }

  private resetIdleTimer(): void {
    if (this.idleTimer !== undefined) clearTimeout(this.idleTimer);
    this.idleTimer = setTimeout(() => {
      this.abort("idle_timeout");
    }, this.idleTimeoutMs);
  }

  checkBudget(): void {
    if (this.signal.aborted) throw this.abortError();
    if (this.remainingMs() <= 0) {
      this.abort("deadline");
      throw this.abortError();
    }
  }

  /** Called immediately before every provider dispatch. */
  recordDispatch(): void {
    this.dispatchCount += 1;
    this.requestAttempted = true;
  }

  /** Called from Pi's onPayload for every provider HTTP attempt (including retries). */
  recordAttempt(): void {
    this.payloadAttempts += 1;
    this.requestAttempted = true;
  }

  recordStatus(status: number): void {
    if (!Number.isFinite(status)) return;
    this.responseCount += 1;
    this.providerStatus = status;
  }

  recordAssistant(message: AssistantMessage): void {
    this.usage.add(message);
    this.lastStopReason = message.stopReason;
    if (message.responseId) this.providerRequestId = message.responseId;
    const text = assistantText(message);
    if (text.length > 0) this.lastAssistantText = text;
  }

  emit(event: RuntimeDeltaEvent): void {
    if (this.terminal || this.signal.aborted) return;
    if (event.type !== "thinking_delta" && event.type !== "reset") {
      this.visibleOutput = true;
    }
    this.emitFn?.(event);
  }

  /**
   * Emits a text delta, enforcing the 8 MiB accumulated text ceiling.
   * Throws PayloadLimitError after aborting the provider.
   */
  emitText(delta: string, contentIndex: number): void {
    if (this.terminal || this.signal.aborted) return;
    this.emittedTextBytes += byteLength(delta);
    if (this.emittedTextBytes > MAX_TEXT_BYTES) {
      this.forceAbort();
      throw new PayloadLimitError(
        "LENGTH",
        "streamed text exceeds 8 MiB",
        { reason: "text_limit", limit_bytes: MAX_TEXT_BYTES },
      );
    }
    if (delta.length > 0) this.partialText += delta;
    this.emit({ type: "text_delta", delta, content_index: contentIndex });
  }

  emitThinking(delta: string, contentIndex: number): void {
    if (this.terminal || this.signal.aborted) return;
    this.emit({ type: "thinking_delta", delta, content_index: contentIndex });
  }

  emitToolStart(toolCallId: string, toolName: string, contentIndex: number): void {
    this.emit({
      type: "tool_call_start",
      tool_call_id: toolCallId,
      tool_name: toolName,
      content_index: contentIndex,
    });
  }

  emitToolDelta(
    toolCallId: string,
    toolName: string,
    delta: string,
    contentIndex: number,
  ): void {
    if (this.terminal || this.signal.aborted) return;
    this.emittedArgumentBytes += byteLength(delta);
    if (this.emittedArgumentBytes > MAX_TOOL_ARGUMENT_BYTES) {
      this.forceAbort();
      throw new PayloadLimitError(
        "INTERNAL",
        "streamed tool arguments exceed 4 MiB",
        { reason: "tool_argument_limit", limit_bytes: MAX_TOOL_ARGUMENT_BYTES },
      );
    }
    this.emit({
      type: "tool_call_delta",
      tool_call_id: toolCallId,
      tool_name: toolName,
      delta,
      content_index: contentIndex,
    });
  }

  emitToolEnd(
    toolCallId: string,
    toolName: string,
    args: unknown,
    contentIndex: number,
  ): void {
    if (byteLength(JSON.stringify(args ?? {})) > MAX_TOOL_ARGUMENT_BYTES) {
      this.forceAbort();
      throw new PayloadLimitError(
        "INTERNAL",
        "tool arguments exceed 4 MiB",
        { reason: "tool_argument_limit", limit_bytes: MAX_TOOL_ARGUMENT_BYTES },
      );
    }
    this.emit({
      type: "tool_call_end",
      tool_call_id: toolCallId,
      tool_name: toolName,
      arguments: args,
      content_index: contentIndex,
    });
  }

  emitReset(reason: "correction" | "retry" | "repair"): void {
    if (this.terminal || this.signal.aborted || !this.visibleOutput) return;
    this.emit({ type: "reset", reason });
  }

  captureToolArgs(args: unknown): void {
    this.capturedToolArgs = true;
    if (byteLength(JSON.stringify(args ?? {})) > MAX_TOOL_ARGUMENT_BYTES) {
      this.forceAbort();
      throw new PayloadLimitError(
        "INTERNAL",
        "tool arguments exceed 4 MiB",
        { reason: "tool_argument_limit", limit_bytes: MAX_TOOL_ARGUMENT_BYTES },
      );
    }
  }

  abort(reason: InternalAbortReason): void {
    if (this.terminal) return;
    if (this.cancelReason === null) this.cancelReason = reason;
    this.forceAbort();
  }

  /** Aborts the provider without attributing a cancel reason (used on output limits). */
  forceAbort(): void {
    if (!this.controller.signal.aborted) {
      this.controller.abort();
    }
    if (this.attachedAgent) {
      try {
        this.attachedAgent.abort();
      } catch {
        // The agent may already be idle; abort is best-effort.
      }
    }
  }

  terminate(kind: "done" | "error", payload: unknown): boolean {
    if (this.terminal) return false;
    this.terminal = true;
    this.terminalKind = kind;
    this.terminalPayload = payload;
    this.clearTimers();
    return true;
  }

  abortError(): AiRuntimeError {
    const reason = this.cancelReason;
    if (reason === "deadline" || reason === "timeout" || reason === "idle_timeout") {
      return this.decorateError(
        new AiRuntimeError("TIMEOUT", undefined, {
          detail: { reason, ...this.partialDetail() },
        }),
      );
    }
    if (reason === "user" || reason === "shutdown" || reason === "client_disconnect") {
      return this.decorateError(
        new AiRuntimeError("ABORTED", undefined, {
          detail: { cancel_reason: reason, ...this.partialDetail() },
        }),
      );
    }
    return this.decorateError(
      new AiRuntimeError("ABORTED", undefined, {
        detail: { reason: "provider_aborted", ...this.partialDetail() },
      }),
    );
  }

  partialDetail(): Record<string, unknown> {
    const text = this.partialText.length > 0 ? this.partialText : this.lastAssistantText;
    if (text.length === 0) return {};
    return { partial_text: redact(text) };
  }

  decorateError(error: AiRuntimeError): AiRuntimeError {
    error.requestAttempted = error.requestAttempted || this.requestAttempted;
    error.providerStatus = error.providerStatus ?? this.providerStatus;
    if (this.usage.messages > 0 || error.usage.total_tokens === 0) {
      error.usage = this.usageSnapshot();
    }
    if (this.clamped && error.detail.clamped === undefined) {
      error.detail.clamped = true;
    }
    error.attempts = Math.max(error.attempts, this.attempts);
    error.latencyMs = this.latencyMs();
    return error;
  }
}

export interface TerminalEntry {
  requestId: string;
  requestHash: string;
  state: ReconciliationState;
  createdAt: number;
  finishedAt: number | null;
  result?: AiResult;
  usage?: AiUsage;
  error?: AiErrorPayload;
  done?: DoneEventData;
  requestState?: RequestState;
  payloadBytes: number;
}

export interface BeginResult {
  entry: TerminalEntry;
  replay: TerminalEntry | null;
}

/**
 * In-memory request table: in-flight lookups, duplicate-request detection,
 * idempotent cancel, reconciliation, and bounded terminal payload retention.
 */
export class RequestRegistry {
  private readonly entries = new Map<string, TerminalEntry>();
  private totalPayloadBytes = 0;
  private readonly now: () => number;
  private readonly ttlMs: number;
  private readonly maxEntries: number;

  constructor(options: { now?: () => number; ttlMs?: number; maxEntries?: number } = {}) {
    this.now = options.now ?? Date.now;
    this.ttlMs = options.ttlMs ?? TERMINAL_TTL_MS;
    this.maxEntries = options.maxEntries ?? MAX_TERMINAL_ENTRIES;
  }

  begin(requestId: string, requestHash: string): BeginResult {
    this.prune();
    const existing = this.entries.get(requestId);
    if (existing) {
      if (existing.requestHash !== requestHash) {
        throw new TransportError("REQUEST_IN_FLIGHT", { reason: "request_id_reused" });
      }
      if (existing.state === "running") {
        throw new TransportError("REQUEST_IN_FLIGHT", { reason: "in_flight" });
      }
      return { entry: existing, replay: existing };
    }
    this.ensureEntryCapacity();
    const entry: TerminalEntry = {
      requestId,
      requestHash,
      state: "running",
      createdAt: this.now(),
      finishedAt: null,
      payloadBytes: 0,
    };
    this.entries.set(requestId, entry);
    return { entry, replay: null };
  }

  attach(requestId: string, requestState: RequestState): void {
    const entry = this.entries.get(requestId);
    if (!entry) return;
    entry.requestState = requestState;
  }

  discard(requestId: string): void {
    const entry = this.entries.get(requestId);
    if (!entry) return;
    if (entry.state === "running" && entry.requestState === undefined) {
      this.entries.delete(requestId);
    }
  }

  get(requestId: string): TerminalEntry | undefined {
    this.prune();
    return this.entries.get(requestId);
  }

  complete(requestState: RequestState, done: DoneEventData): boolean {
    const entry = this.entries.get(requestState.requestId);
    if (!entry) return false;
    if (!requestState.terminate("done", done)) return false;
    entry.finishedAt = this.now();
    entry.usage = done.usage;
    entry.requestState = undefined;
    const payload = JSON.stringify(done);
    if (byteLength(payload) > MAX_TERMINAL_PAYLOAD_BYTES) {
      entry.state = "completed_no_payload";
      entry.result = undefined;
      entry.done = undefined;
      entry.payloadBytes = 0;
    } else {
      entry.state = "completed";
      entry.result = done.result;
      entry.done = done;
      entry.payloadBytes = byteLength(payload);
      this.totalPayloadBytes += entry.payloadBytes;
    }
    this.trimPayloadBudget();
    this.prune();
    return true;
  }

  fail(requestState: RequestState, error: AiRuntimeError): boolean {
    const entry = this.entries.get(requestState.requestId);
    if (!entry) return false;
    const payload = error.toPayload();
    if (!requestState.terminate("error", payload)) return false;
    entry.finishedAt = this.now();
    entry.usage = payload.usage;
    entry.error = payload;
    entry.result = undefined;
    entry.done = undefined;
    entry.requestState = undefined;
    entry.state = isCancelled(requestState) ? "cancelled" : "failed";
    this.prune();
    return true;
  }

  /** Public reconciliation view; never includes prompts, arguments or secrets. */
  toReconciliation(entry: TerminalEntry): {
    state: ReconciliationState;
    result?: AiResult | null;
    usage?: AiUsage | null;
    error?: AiErrorPayload | null;
    created_at: number;
    finished_at: number | null;
  } {
    switch (entry.state) {
      case "completed":
        return {
          state: "completed",
          result: entry.result ?? null,
          usage: entry.usage ?? null,
          error: null,
          created_at: entry.createdAt,
          finished_at: entry.finishedAt,
        };
      case "completed_no_payload":
        return {
          state: "completed_no_payload",
          result: null,
          usage: entry.usage ?? null,
          error: null,
          created_at: entry.createdAt,
          finished_at: entry.finishedAt,
        };
      case "failed":
      case "cancelled":
        return {
          state: entry.state,
          result: null,
          usage: entry.usage ?? null,
          error: entry.error ?? null,
          created_at: entry.createdAt,
          finished_at: entry.finishedAt,
        };
      case "running":
        return {
          state: "running",
          created_at: entry.createdAt,
          finished_at: null,
        };
      default:
        return {
          state: "unknown",
          created_at: entry.createdAt,
          finished_at: entry.finishedAt,
        };
    }
  }

  private prune(): void {
    const cutoff = this.now() - this.ttlMs;
    for (const [id, entry] of this.entries) {
      if (entry.state !== "running" && entry.finishedAt !== null && entry.finishedAt < cutoff) {
        this.totalPayloadBytes -= entry.payloadBytes;
        this.entries.delete(id);
      }
    }
  }

  private ensureEntryCapacity(): void {
    if (this.entries.size < this.maxEntries) return;
    const terminal = [...this.entries.entries()]
      .filter(([, entry]) => entry.state !== "running")
      .sort((a, b) => (a[1].finishedAt ?? 0) - (b[1].finishedAt ?? 0));
    while (this.entries.size >= this.maxEntries && terminal.length > 0) {
      const candidate = terminal.shift();
      if (!candidate) break;
      this.totalPayloadBytes -= candidate[1].payloadBytes;
      this.entries.delete(candidate[0]);
    }
    if (this.entries.size >= this.maxEntries) {
      throw new TransportError("OVERLOADED", { reason: "request_table_full" });
    }
  }

  private trimPayloadBudget(): void {
    if (this.totalPayloadBytes <= MAX_TOTAL_PAYLOAD_BYTES) return;
    const terminal = [...this.entries.entries()]
      .filter(([, entry]) => entry.state === "completed" && entry.payloadBytes > 0)
      .sort((a, b) => (a[1].finishedAt ?? 0) - (b[1].finishedAt ?? 0));
    for (const [, entry] of terminal) {
      if (this.totalPayloadBytes <= MAX_TOTAL_PAYLOAD_BYTES) break;
      this.totalPayloadBytes -= entry.payloadBytes;
      entry.payloadBytes = 0;
      entry.result = undefined;
      entry.done = undefined;
      entry.state = "completed_no_payload";
    }
  }
}

function isCancelled(state: RequestState): boolean {
  return state.cancelReason === "user" ||
    state.cancelReason === "shutdown" ||
    state.cancelReason === "client_disconnect";
}

export function assistantText(message: AssistantMessage): string {
  const parts: string[] = [];
  for (const block of message.content) {
    if (block.type === "text") parts.push(block.text);
  }
  return parts.join("");
}

export function hasThinking(message: AssistantMessage): boolean {
  return message.content.some((block) => block.type === "thinking");
}

export function byteLength(value: string): number {
  return new TextEncoder().encode(value).byteLength;
}
