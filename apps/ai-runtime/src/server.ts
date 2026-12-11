import { createHash, timingSafeEqual } from "node:crypto";
import type { EffectiveMode } from "./runtime.ts";
import {
  precheckGeneration,
  runGeneration,
} from "./runtime.ts";
import { resolveTimeouts } from "./generation.ts";
import type { RuntimeConfig, InstalledConfig } from "./config.ts";
import { ConfigError, ConfigStore } from "./config.ts";
import {
  AiRuntimeError,
  PayloadLimitError,
  redact,
  sanitizeDetailValue,
  TransportError,
} from "./errors.ts";
import {
  byteLength,
  MAX_SSE_EVENT_BYTES,
  RequestRegistry,
  RequestState,
  type RuntimeDeltaEvent,
  type TerminalEntry,
} from "./requests.ts";
import type {
  AiResult,
  CancelReason,
  DoneEventData,
  GenerateRequest,
  GenerateSuccessResponse,
  RuntimeLimits,
  ToolDefinition,
} from "./types.ts";
import { PROTOCOL_VERSION, RUNTIME_VERSION } from "./types.ts";
import { classifyThrown } from "./generation.ts";

const MAX_BODY_BYTES = 16 * 1024 * 1024;
const MAX_MESSAGE_BYTES = 4 * 1024 * 1024;
const MAX_SCHEMA_BYTES = 64 * 1024;
const MAX_CANCEL_BODY_BYTES = 64 * 1024;
const DEFAULT_MAX_CONCURRENCY = 8;
const SSE_KEEPALIVE_MS = 10_000;
const SHUTDOWN_GRACE_MS = 3_000;

const REQUEST_ID_PATTERN = /^[A-Za-z0-9_.:-]+$/;
const ALLOWED_REASONING = new Set([
  "",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
]);

export interface Logger {
  event(level: "info" | "error", fields: Record<string, unknown>): void;
}

export interface ServerOptions {
  port: number;
  token: string;
  adminToken: string;
  configStore?: ConfigStore;
  registry?: RequestRegistry;
  maxConcurrency?: number;
  version?: string;
  logger?: Logger;
  now?: () => number;
}

export interface RunningServer {
  server: ReturnType<typeof Bun.serve>;
  port: number;
  configStore: ConfigStore;
  registry: RequestRegistry;
  activeRequests(): number;
  stop(): Promise<void>;
}

interface RawBody {
  raw: string;
  json: Record<string, unknown>;
}

export function startServer(options: ServerOptions): RunningServer {
  const configStore = options.configStore ?? new ConfigStore();
  const registry =
    options.registry ?? new RequestRegistry({ now: options.now });
  const maxConcurrency = options.maxConcurrency ?? DEFAULT_MAX_CONCURRENCY;
  const version = options.version ?? RUNTIME_VERSION;
  const logger = options.logger ?? createStderrLogger("info");
  const now = options.now ?? Date.now;
  const startedAt = now();
  const activeStates = new Set<RequestState>();
  let shuttingDown = false;

  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: options.port,
    async fetch(request: Request): Promise<Response> {
      try {
        return await route(request);
      } catch (error) {
        if (error instanceof TransportError) {
          return jsonResponse(error.status, error.toBody(), requestIdOf(request.url));
        }
        if (error instanceof ConfigError) {
          return jsonResponse(
            error.status,
            {
              ok: false,
              error: {
                code: error.code,
                message: error.message,
                retryable: false,
                detail: sanitizeDetailValue(error.detail),
              },
            },
            requestIdOf(request.url),
          );
        }
        logger.event("error", {
          event: "unhandled_http_error",
          error_code: "INTERNAL",
        });
        return jsonResponse(
          500,
          {
            ok: false,
            error: {
              code: "INTERNAL",
              message: "AI runtime internal error",
              retryable: true,
            },
          },
          requestIdOf(request.url),
        );
      }
    },
    error(error: Error): Response {
      logger.event("error", { event: "server_error", error_code: "INTERNAL" });
      return jsonResponse(500, {
        ok: false,
        error: {
          code: "INTERNAL",
          message: "AI runtime internal error",
          retryable: true,
        },
      });
    },
  });

  async function route(request: Request): Promise<Response> {
    if (request.headers.get("origin") !== null) {
      throw new TransportError("FORBIDDEN", { reason: "origin_not_allowed" });
    }
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "GET" && path === "/health") {
      return healthResponse();
    }

    if (path === "/v1/config") {
      if (request.method === "PUT") {
        return await putConfig(request);
      }
      if (request.method === "GET") {
        return getConfig(request);
      }
    }

    if (request.method === "POST" && path === "/v1/generate") {
      return await generate(request);
    }

    const cancelMatch = /^\/v1\/requests\/([^/]+)\/cancel$/.exec(path);
    if (request.method === "POST" && cancelMatch) {
      return await cancel(request, decodeURIComponent(cancelMatch[1] ?? ""));
    }

    const requestMatch = /^\/v1\/requests\/([^/]+)$/.exec(path);
    if (request.method === "GET" && requestMatch) {
      return getRequest(request, decodeURIComponent(requestMatch[1] ?? ""));
    }

    throw new TransportError("REQUEST_NOT_FOUND", { path });
  }

  function healthResponse(): Response {
    const config = configStore.active;
    const publicConfig = configStore.publicConfig();
    const keyConfigured = Boolean(config?.apiKey);
    const limits: RuntimeLimits = publicConfig?.limits ?? {
      context_window: 0,
      max_output_tokens: 0,
    };
    return jsonResponse(200, {
      status: config && keyConfigured && !shuttingDown ? "ready" : "degraded",
      version,
      protocol_version: PROTOCOL_VERSION,
      revision: config?.revision ?? null,
      provider_profile_id: config?.providerProfileId ?? null,
      model: config?.modelId ?? null,
      key_configured: keyConfigured,
      capabilities: {
        ...(publicConfig?.capabilities ?? {
          tools: false,
          strict_json_schema: false,
          reasoning: false,
          streaming: false,
          agent: false,
        }),
        max_concurrency: maxConcurrency,
      },
      limits,
      active_requests: activeStates.size,
      uptime_ms: Math.max(0, now() - startedAt),
    });
  }

  async function putConfig(request: Request): Promise<Response> {
    requireAdminToken(request);
    const body = await readJsonBody(request, MAX_BODY_BYTES);
    requireProtocol(body.json);
    let installed: InstalledConfig;
    try {
      installed = configStore.install(body.json);
    } catch (error) {
      if (error instanceof ConfigError) {
        return jsonResponse(error.status, {
          ok: false,
          error: {
            code: error.code,
            message: error.message,
            retryable: false,
            detail: sanitizeDetailValue(error.detail),
          },
        });
      }
      throw error;
    }
    logger.event("info", {
      event: "config_installed",
      config_revision: installed.revision,
      provider_profile_id: installed.provider_profile_id,
      model: installed.model,
    });
    return jsonResponse(200, {
      ok: true,
      protocol_version: PROTOCOL_VERSION,
      ...installed,
    });
  }

  function getConfig(request: Request): Response {
    requireAdminToken(request);
    requireProtocolFromRequest(request);
    const publicConfig = configStore.publicConfig();
    if (!publicConfig) {
      return jsonResponse(200, {
        ok: true,
        protocol_version: PROTOCOL_VERSION,
        revision: null,
        provider_profile_id: null,
        protocol: null,
        base_url: null,
        model: null,
        models: [],
        key_configured: false,
        headers: {},
        reasoning_effort: "",
        timeouts: {
          request_ms: 90_000,
          idle_timeout_ms: 30_000,
          max_retries: 1,
          max_retry_delay_ms: 2_000,
        },
        capabilities: {
          tools: false,
          strict_json_schema: false,
          reasoning: false,
          streaming: false,
          agent: false,
        },
        limits: { context_window: 0, max_output_tokens: 0 },
        created_at: null,
        status: "degraded",
      });
    }
    return jsonResponse(200, { ok: true, ...publicConfig });
  }

  async function generate(request: Request): Promise<Response> {
    requireRequestToken(request);
    if (shuttingDown) throw new TransportError("NOT_READY", { reason: "shutdown" });
    const body = await readJsonBody(request, MAX_BODY_BYTES);
    const parsed = validateGenerateRequest(body.json);
    const requestHash = sha256(body.raw);

    const begun = registry.begin(parsed.request_id, requestHash);
    if (begun.replay) {
      return replayResponse(parsed, begun.replay);
    }

    try {
      if (activeStates.size >= maxConcurrency) {
        throw new TransportError("OVERLOADED", {
          reason: "max_concurrency",
          max_concurrency: maxConcurrency,
        });
      }
      if (!configStore.active) {
        throw new TransportError("NOT_READY", { reason: "no_active_config" });
      }
      const config = configStore.acquire(parsed.config_revision);
      if (!config) {
        throw new TransportError("CONFIG_STALE", {
          reason: "unknown_revision",
          revision: parsed.config_revision,
        });
      }
      if (
        config.providerProfileId !== parsed.provider_profile_id ||
        config.modelId !== parsed.model
      ) {
        configStore.release(config.revision);
        throw new TransportError("CONFIG_STALE", {
          reason: "provider_or_model_mismatch",
        });
      }

      const timeouts = resolveTimeouts(parsed, config);
      if (parsed.stream === true) {
        return streamResponse(request, parsed, config, timeouts);
      }
      return await jsonGenerate(request, parsed, config, timeouts);
    } catch (error) {
      registry.discard(parsed.request_id);
      throw error;
    }
  }

  async function jsonGenerate(
    request: Request,
    parsed: GenerateRequest,
    config: RuntimeConfig,
    timeouts: ReturnType<typeof resolveTimeouts>,
  ): Promise<Response> {
    const state = new RequestState({
      requestId: parsed.request_id,
      stage: parsed.stage,
      mode: parsed.mode,
      timeoutMs: timeouts.timeoutMs,
      idleTimeoutMs: timeouts.idleTimeoutMs,
      clamped: timeouts.clamped,
      costConfigured: modelCostConfigured(config),
      now,
    });
    registry.attach(parsed.request_id, state);
    activeStates.add(state);
    state.startTimers();
    const onClientAbort = () => state.abort("client_disconnect");
    request.signal.addEventListener("abort", onClientAbort, { once: true });

    try {
      const result = await raceWithAbort(runGeneration(parsed, config, state), state);
      const done = buildDone(parsed, config, state, result);
      registry.complete(state, done);
      logTerminal(logger, parsed, config, state, "done", result.stop_reason, null);
      return jsonResponse(
        200,
        { ...done },
        parsed.request_id,
      );
    } catch (error) {
      const runtimeError = toRuntimeError(error, config, state);
      registry.fail(state, runtimeError);
      logTerminal(
        logger,
        parsed,
        config,
        state,
        "error",
        state.lastStopReason,
        runtimeError.code,
      );
      return jsonResponse(
        200,
        {
          protocol_version: PROTOCOL_VERSION,
          request_id: parsed.request_id,
          ok: false,
          error: runtimeError.toPayload(),
        },
        parsed.request_id,
      );
    } finally {
      request.signal.removeEventListener("abort", onClientAbort);
      state.clearTimers();
      activeStates.delete(state);
      configStore.release(config.revision);
      registry.discard(parsed.request_id);
    }
  }

  function streamResponse(
    request: Request,
    parsed: GenerateRequest,
    config: RuntimeConfig,
    timeouts: ReturnType<typeof resolveTimeouts>,
  ): Response {
    let sink: SseSink | null = null;
    const state = new RequestState({
      requestId: parsed.request_id,
      stage: parsed.stage,
      mode: parsed.mode,
      timeoutMs: timeouts.timeoutMs,
      idleTimeoutMs: timeouts.idleTimeoutMs,
      clamped: timeouts.clamped,
      costConfigured: modelCostConfigured(config),
      emit: (event) => sink?.emitDelta(event),
      now,
    });
    registry.attach(parsed.request_id, state);
    activeStates.add(state);
    state.startTimers();
    const onClientAbort = () => state.abort("client_disconnect");
    request.signal.addEventListener("abort", onClientAbort, { once: true });

    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        sink = new SseSink(controller, state);
        sink.startKeepAlive();
        void runStream();
      },
      cancel() {
        state.abort("client_disconnect");
      },
    });

    async function runStream(): Promise<void> {
      let terminalEmitted = false;
      try {
        let effective: EffectiveMode;
        try {
          effective = precheckGeneration(parsed, config);
        } catch (error) {
          const runtimeError = toRuntimeError(error, config, state);
          terminalEmitted = registry.fail(state, runtimeError);
          sink?.emit("error", {
            protocol_version: PROTOCOL_VERSION,
            request_id: parsed.request_id,
            ok: false,
            error: runtimeError.toPayload(),
          });
          logTerminal(
            logger,
            parsed,
            config,
            state,
            "error",
            state.lastStopReason,
            runtimeError.code,
          );
          return;
        }

        sink?.emit("start", {
          request_id: parsed.request_id,
          stage: parsed.stage,
          mode: parsed.mode,
          effective_mode: effective.mode,
          degraded: effective.degraded,
          model: config.modelId,
          provider: config.providerProfileId,
          config_revision: config.revision,
          ts: now(),
        });

        const result = await raceWithAbort(runGeneration(parsed, config, state), state);
        const done = buildDone(parsed, config, state, result);
        registry.complete(state, done);
        sink?.emit("done", { ...done });
        terminalEmitted = true;
        logTerminal(logger, parsed, config, state, "done", result.stop_reason, null);
      } catch (error) {
        if (terminalEmitted) return;
        const runtimeError = toRuntimeError(error, config, state);
        registry.fail(state, runtimeError);
        sink?.emit("error", {
          protocol_version: PROTOCOL_VERSION,
          request_id: parsed.request_id,
          ok: false,
          error: runtimeError.toPayload(),
        });
        logTerminal(
          logger,
          parsed,
          config,
          state,
          "error",
          state.lastStopReason,
          runtimeError.code,
        );
      } finally {
        request.signal.removeEventListener("abort", onClientAbort);
        state.clearTimers();
        sink?.close();
        activeStates.delete(state);
        configStore.release(config.revision);
        registry.discard(parsed.request_id);
      }
    }

    return new Response(body, {
      status: 200,
      headers: {
        ...baseHeaders(parsed.request_id),
        "Content-Type": "text/event-stream; charset=utf-8",
      },
    });
  }

  function replayResponse(parsed: GenerateRequest, entry: TerminalEntry): Response {
    if (parsed.stream === true) {
      if (entry.state === "completed" && entry.done) {
        return sseSingle("done", { ...entry.done }, parsed.request_id);
      }
      const error = replayError(entry);
      return sseSingle(
        "error",
        {
          protocol_version: PROTOCOL_VERSION,
          request_id: parsed.request_id,
          ok: false,
          error,
        },
        parsed.request_id,
      );
    }
    if (entry.state === "completed" && entry.done) {
      return jsonResponse(
        200,
        { ...entry.done, replayed: true },
        parsed.request_id,
      );
    }
    return jsonResponse(
      200,
      {
        protocol_version: PROTOCOL_VERSION,
        request_id: parsed.request_id,
        ok: false,
        error: replayError(entry),
      },
      parsed.request_id,
    );
  }

  function replayError(entry: TerminalEntry): ReturnType<AiRuntimeError["toPayload"]> {
    if (entry.state === "failed" || entry.state === "cancelled") {
      if (entry.error) return entry.error;
    }
    if (entry.state === "completed_no_payload") {
      return new AiRuntimeError("INTERNAL", undefined, {
        detail: { reason: "completed_no_payload" },
        usage: entry.usage,
      }).toPayload();
    }
    return new AiRuntimeError("INTERNAL", undefined, {
      detail: { reason: "terminal_payload_unavailable" },
      usage: entry.usage,
    }).toPayload();
  }

  async function cancel(request: Request, requestId: string): Promise<Response> {
    requireRequestToken(request);
    const body = await readJsonBody(request, MAX_CANCEL_BODY_BYTES);
    requireProtocol(body.json);
    const reason = parseCancelReason(body.json.reason);
    const entry = registry.get(requestId);
    if (!entry) {
      return jsonResponse(200, {
        ok: true,
        request_id: requestId,
        state: "unknown",
        accepted: false,
      });
    }
    if (entry.state === "running") {
      entry.requestState?.abort(reason);
      return jsonResponse(200, {
        ok: true,
        request_id: requestId,
        state: "cancelling",
        accepted: true,
      });
    }
    return jsonResponse(200, {
      ok: true,
      request_id: requestId,
      state: entry.state,
      accepted: false,
    });
  }

  function getRequest(request: Request, requestId: string): Response {
    requireRequestToken(request);
    requireProtocolFromRequest(request);
    const entry = registry.get(requestId);
    if (!entry) throw new TransportError("REQUEST_NOT_FOUND", { request_id: requestId });
    return jsonResponse(200, registry.toReconciliation(entry), requestId);
  }

  function requireRequestToken(request: Request): void {
    if (!tokenMatches(request.headers.get("x-coscience-ai-token"), options.token)) {
      throw new TransportError("UNAUTHORIZED", { header: "X-CoScience-AI-Token" });
    }
  }

  function requireAdminToken(request: Request): void {
    if (tokenMatches(request.headers.get("x-coscience-ai-admin-token"), options.adminToken)) {
      return;
    }
    if (tokenMatches(request.headers.get("x-coscience-ai-token"), options.token)) {
      throw new TransportError("FORBIDDEN", { reason: "admin_token_required" });
    }
    throw new TransportError("UNAUTHORIZED", { header: "X-CoScience-AI-Admin-Token" });
  }

  async function stop(): Promise<void> {
    if (shuttingDown) return;
    shuttingDown = true;
    for (const state of activeStates) {
      state.abort("shutdown");
    }
    try {
      server.stop(true);
    } catch {
      // Server may already be stopped.
    }
    const started = Date.now();
    while (activeStates.size > 0 && Date.now() - started < SHUTDOWN_GRACE_MS) {
      await sleep(25);
    }
  }

  return {
    server,
    port: server.port ?? options.port,
    configStore,
    registry,
    activeRequests: () => activeStates.size,
    stop,
  };
}

class SseSink {
  private readonly controller: ReadableStreamDefaultController<Uint8Array>;
  private readonly state: RequestState;
  private readonly encoder = new TextEncoder();
  private sequence = 0;
  private closed = false;
  private keepAliveTimer: ReturnType<typeof setInterval> | undefined;

  constructor(controller: ReadableStreamDefaultController<Uint8Array>, state: RequestState) {
    this.controller = controller;
    this.state = state;
  }

  startKeepAlive(): void {
    this.keepAliveTimer = setInterval(() => {
      if (this.closed) return;
      this.writeRaw(": keep-alive\n\n");
    }, SSE_KEEPALIVE_MS);
  }

  emit(event: string, data: unknown): void {
    if (this.closed) return;
    const frame = `event: ${event}\nid: ${this.sequence + 1}\ndata: ${JSON.stringify(data)}\n\n`;
    this.sequence += 1;
    if (byteLength(frame) > MAX_SSE_EVENT_BYTES) {
      this.state.forceAbort();
      throw new PayloadLimitError("INTERNAL", "SSE event exceeds 1 MiB", {
        reason: "sse_event_limit",
        limit_bytes: MAX_SSE_EVENT_BYTES,
      });
    }
    this.writeRaw(frame);
  }

  emitDelta(event: RuntimeDeltaEvent): void {
    const requestId = this.state.requestId;
    switch (event.type) {
      case "text_delta":
        this.emit("text_delta", {
          request_id: requestId,
          delta: event.delta,
          content_index: event.content_index,
        });
        break;
      case "thinking_delta":
        this.emit("thinking_delta", {
          request_id: requestId,
          delta: event.delta,
          content_index: event.content_index,
        });
        break;
      case "tool_call_start":
        this.emit("tool_call_start", {
          request_id: requestId,
          tool_call_id: event.tool_call_id,
          tool_name: event.tool_name,
          content_index: event.content_index,
        });
        break;
      case "tool_call_delta":
        this.emit("tool_call_delta", {
          request_id: requestId,
          tool_call_id: event.tool_call_id,
          tool_name: event.tool_name,
          delta: event.delta,
          content_index: event.content_index,
        });
        break;
      case "tool_call_end":
        this.emit("tool_call_end", {
          request_id: requestId,
          tool_call_id: event.tool_call_id,
          tool_name: event.tool_name,
          arguments: event.arguments,
          content_index: event.content_index,
        });
        break;
      case "reset":
        this.emit("reset", { request_id: requestId, reason: event.reason });
        break;
    }
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    if (this.keepAliveTimer !== undefined) clearInterval(this.keepAliveTimer);
    this.keepAliveTimer = undefined;
    try {
      this.controller.close();
    } catch {
      // The client may already have closed the stream.
    }
  }

  private writeRaw(frame: string): void {
    if (this.closed) return;
    try {
      this.controller.enqueue(this.encoder.encode(frame));
    } catch {
      this.state.abort("client_disconnect");
      this.close();
    }
  }
}

function validateGenerateRequest(body: Record<string, unknown>): GenerateRequest {
  requireProtocol(body);
  const requestId = requiredString(body.request_id, "request_id", 1, 64);
  if (!REQUEST_ID_PATTERN.test(requestId)) {
    invalidRequest("request_id must match [A-Za-z0-9_.:-]+", "request_id");
  }
  const stage = requiredString(body.stage, "stage", 1, 64);
  const contractVersion = requiredString(body.contract_version, "contract_version", 1, 80);
  const mode = requiredEnum(body.mode, "mode", ["structured", "agent", "text", "json_text"]);
  const configRevision = requiredString(body.config_revision, "config_revision", 1, 64);
  const providerProfileId = requiredString(body.provider_profile_id, "provider_profile_id", 1, 128);
  const model = requiredString(body.model, "model", 1, 120);
  const stream = body.stream === true;
  const systemPrompt = requireString(body.system_prompt, "system_prompt", 0, MAX_BODY_BYTES);
  const messages = parseMessages(body.messages);
  const tools = parseTools(body.tools);
  const jsonSchema = parseJsonSchema(body.json_schema);
  const maxTokens = requiredInt(body.max_tokens, "max_tokens", 1, 65_536);
  const temperature = optionalNumber(body.temperature, "temperature", 0, 2, 0);
  const reasoning = optionalReasoning(body.reasoning);
  const timeoutMs = optionalInteger(body.timeout_ms, "timeout_ms", 100, 900_000);
  const idleTimeoutMs = optionalInteger(
    body.idle_timeout_ms,
    "idle_timeout_ms",
    1_000,
    300_000,
  );
  const maxRetries = optionalInteger(body.max_retries, "max_retries", 0, 5);
  const maxRetryDelayMs = optionalInteger(
    body.max_retry_delay_ms,
    "max_retry_delay_ms",
    0,
    60_000,
  );
  const lengthRecovery = parseLengthRecovery(body.length_recovery);
  const repair = parseRepair(body.repair);
  const agent = parseAgent(body.agent);

  if (mode === "structured") {
    if (stream) invalidRequest("structured mode requires stream=false", "stream");
    if (tools.length !== 1) invalidRequest("structured mode requires exactly one tool", "tools");
    if (agent) invalidRequest("agent config is only valid for agent mode", "agent");
  } else if (mode === "agent") {
    if (tools.length !== 1) invalidRequest("agent mode requires exactly one finish tool", "tools");
    if (!agent) invalidRequest("agent mode requires agent.finish_tool", "agent");
    if (agent && tools[0] && agent.finish_tool !== tools[0].name) {
      invalidRequest("agent.finish_tool must match tools[0].name", "agent.finish_tool");
    }
  } else {
    if (tools.length !== 0) invalidRequest("tools must be empty for text/json_text", "tools");
    if (agent) invalidRequest("agent config is only valid for agent mode", "agent");
    if (mode === "json_text" && !jsonSchema) {
      invalidRequest("json_text mode requires json_schema", "json_schema");
    }
  }

  return {
    protocol_version: PROTOCOL_VERSION,
    request_id: requestId,
    stage,
    contract_version: contractVersion,
    mode,
    config_revision: configRevision,
    provider_profile_id: providerProfileId,
    model,
    ...(stream ? { stream: true } : {}),
    system_prompt: systemPrompt,
    messages,
    tools,
    json_schema: jsonSchema,
    max_tokens: maxTokens,
    temperature,
    reasoning,
    ...(timeoutMs !== undefined ? { timeout_ms: timeoutMs } : {}),
    ...(idleTimeoutMs !== undefined ? { idle_timeout_ms: idleTimeoutMs } : {}),
    ...(maxRetries !== undefined ? { max_retries: maxRetries } : {}),
    ...(maxRetryDelayMs !== undefined ? { max_retry_delay_ms: maxRetryDelayMs } : {}),
    length_recovery: lengthRecovery,
    repair,
    agent,
  };
}

function parseMessages(value: unknown): GenerateRequest["messages"] {
  if (!Array.isArray(value) || value.length !== 1) {
    invalidRequest("messages must contain exactly one user message", "messages");
  }
  const message = value[0];
  if (!message || typeof message !== "object" || Array.isArray(message)) {
    invalidRequest("message must be an object", "messages");
  }
  const record = message as Record<string, unknown>;
  if (record.role !== "user") {
    invalidRequest("only user text messages are supported", "messages.role");
  }
  const content = record.content;
  if (typeof content !== "string") {
    invalidRequest("message content must be a string", "messages.content");
  }
  if (byteLength(content) > MAX_MESSAGE_BYTES) {
    throw new TransportError("PAYLOAD_TOO_LARGE", {
      reason: "message_too_large",
      limit_bytes: MAX_MESSAGE_BYTES,
    });
  }
  return [{ role: "user", content }];
}

function parseTools(value: unknown): ToolDefinition[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value) || value.length > 8) {
    invalidRequest("tools must be an array of at most 8 entries", "tools");
  }
  const tools: ToolDefinition[] = [];
  const names = new Set<string>();
  for (const [index, raw] of value.entries()) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      invalidRequest("tool must be an object", `tools[${index}]`);
    }
    const record = raw as Record<string, unknown>;
    const name = requiredString(record.name, `tools[${index}].name`, 1, 80);
    if (names.has(name)) invalidRequest("tool names must be unique", "tools");
    names.add(name);
    const description = requireString(record.description, `tools[${index}].description`, 0, 4_000);
    if (!record.parameters || typeof record.parameters !== "object" || Array.isArray(record.parameters)) {
      invalidRequest("tool parameters must be an object", `tools[${index}].parameters`);
    }
    const parameters = record.parameters as Record<string, unknown>;
    if (byteLength(JSON.stringify(parameters)) > MAX_SCHEMA_BYTES) {
      throw new TransportError("PAYLOAD_TOO_LARGE", {
        reason: "tool_schema_too_large",
        limit_bytes: MAX_SCHEMA_BYTES,
      });
    }
    let sampling: ToolDefinition["constrained_sampling"];
    const rawSampling = record.constrained_sampling;
    if (rawSampling === false) {
      sampling = false;
    } else if (rawSampling !== undefined && rawSampling !== null) {
      if (typeof rawSampling !== "object" || Array.isArray(rawSampling)) {
        invalidRequest("constrained_sampling must be an object or false", "tools");
      }
      const samplingRecord = rawSampling as Record<string, unknown>;
      if (samplingRecord.type !== "json_schema") {
        invalidRequest("constrained_sampling.type must be json_schema", "tools");
      }
      const strict = requiredEnum(
        samplingRecord.strict,
        "tools.constrained_sampling.strict",
        ["prefer", "require"],
      );
      sampling = { type: "json_schema", strict };
    }
    tools.push({
      name,
      description,
      parameters,
      ...(sampling !== undefined ? { constrained_sampling: sampling } : {}),
    });
  }
  return tools;
}

function parseJsonSchema(value: unknown): Record<string, unknown> | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "object" || Array.isArray(value)) {
    invalidRequest("json_schema must be an object", "json_schema");
  }
  if (byteLength(JSON.stringify(value)) > MAX_SCHEMA_BYTES) {
    throw new TransportError("PAYLOAD_TOO_LARGE", {
      reason: "json_schema_too_large",
      limit_bytes: MAX_SCHEMA_BYTES,
    });
  }
  return value as Record<string, unknown>;
}

function parseLengthRecovery(value: unknown): GenerateRequest["length_recovery"] {
  if (value === undefined || value === null) return { enabled: false };
  if (typeof value !== "object" || Array.isArray(value)) {
    invalidRequest("length_recovery must be an object", "length_recovery");
  }
  const record = value as Record<string, unknown>;
  return { enabled: record.enabled === true };
}

function parseRepair(value: unknown): GenerateRequest["repair"] {
  if (value === undefined || value === null) return { enabled: false, max_attempts: 0 };
  if (typeof value !== "object" || Array.isArray(value)) {
    invalidRequest("repair must be an object", "repair");
  }
  const record = value as Record<string, unknown>;
  const maxAttempts = optionalInteger(record.max_attempts, "repair.max_attempts", 0, 1) ?? 0;
  return { enabled: record.enabled === true, max_attempts: maxAttempts as 0 | 1 };
}

function parseAgent(value: unknown): GenerateRequest["agent"] {
  if (value === undefined || value === null) return null;
  if (typeof value !== "object" || Array.isArray(value)) {
    invalidRequest("agent must be an object", "agent");
  }
  const record = value as Record<string, unknown>;
  const finishTool = requiredString(record.finish_tool, "agent.finish_tool", 1, 80);
  const maxSteps = optionalInteger(record.max_steps, "agent.max_steps", 1, 5);
  const nudge = record.nudge === undefined || record.nudge === null
    ? undefined
    : requireString(record.nudge, "agent.nudge", 0, 4_000);
  return {
    finish_tool: finishTool,
    ...(maxSteps !== undefined ? { max_steps: maxSteps } : {}),
    ...(nudge !== undefined ? { nudge } : {}),
  };
}

function modelCostConfigured(config: RuntimeConfig): boolean {
  const model = config.modelDefinitions.find((entry) => entry.id === config.modelId);
  return model?.cost !== undefined;
}

function buildDone(
  parsed: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
  result: AiResult,
): DoneEventData {
  const response: GenerateSuccessResponse = {
    protocol_version: PROTOCOL_VERSION,
    request_id: parsed.request_id,
    ok: true,
    result,
    usage: state.usageSnapshot(),
    model: config.modelId,
    provider: config.providerProfileId,
    provider_request_id: state.providerRequestId,
    provider_status: state.providerStatus,
    request_attempted: state.requestAttempted,
    attempts: state.attempts,
    agent_steps: state.agentSteps,
    latency_ms: state.latencyMs(),
    config_revision: config.revision,
    finish_reason: result.stop_reason,
  };
  return response;
}

async function readJsonBody(request: Request, limit: number): Promise<RawBody> {
  const contentLengthHeader = request.headers.get("content-length");
  if (contentLengthHeader) {
    const contentLength = Number(contentLengthHeader);
    if (Number.isFinite(contentLength) && contentLength > limit) {
      throw new TransportError("PAYLOAD_TOO_LARGE", {
        reason: "content_length",
        limit_bytes: limit,
      });
    }
  }
  const raw = await request.text();
  if (byteLength(raw) > limit) {
    throw new TransportError("PAYLOAD_TOO_LARGE", {
      reason: "body",
      limit_bytes: limit,
    });
  }
  let json: unknown;
  try {
    json = JSON.parse(raw);
  } catch {
    throw new TransportError("INVALID_REQUEST", { reason: "invalid_json" });
  }
  if (!json || typeof json !== "object" || Array.isArray(json)) {
    throw new TransportError("INVALID_REQUEST", { reason: "body_must_be_object" });
  }
  return { raw, json: json as Record<string, unknown> };
}

function requireProtocol(body: Record<string, unknown>): void {
  if (body.protocol_version !== PROTOCOL_VERSION) {
    throw new TransportError("PROTOCOL_MISMATCH", {
      expected: PROTOCOL_VERSION,
      received: body.protocol_version,
    });
  }
}

function requireProtocolFromRequest(request: Request): void {
  const header = request.headers.get("x-coscience-ai-protocol-version");
  const query = new URL(request.url).searchParams.get("protocol_version");
  const value = header ?? query;
  if (value !== null && value !== String(PROTOCOL_VERSION)) {
    throw new TransportError("PROTOCOL_MISMATCH", {
      expected: PROTOCOL_VERSION,
      received: value,
    });
  }
}

function parseCancelReason(value: unknown): CancelReason {
  if (value === undefined || value === null) return "user";
  if (value === "user" || value === "deadline" || value === "shutdown") return value;
  throw new TransportError("INVALID_REQUEST", { reason: "invalid_cancel_reason" });
}

function toRuntimeError(
  error: unknown,
  config: RuntimeConfig,
  state: RequestState,
): AiRuntimeError {
  if (error instanceof AiRuntimeError) {
    return state.decorateError(error);
  }
  return classifyThrown(error, config, state);
}

function raceWithAbort<T>(promise: Promise<T>, state: RequestState): Promise<T> {
  if (state.signal.aborted) return Promise.reject(state.abortError());
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(state.abortError());
    state.signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => {
        state.signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error: unknown) => {
        state.signal.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
  });
}

function logTerminal(
  logger: Logger,
  parsed: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
  event: "done" | "error",
  stopReason: string,
  errorCode: string | null,
): void {
  const usage = state.usageSnapshot();
  logger.event(event === "done" ? "info" : "error", {
    request_id: parsed.request_id,
    stage: parsed.stage,
    mode: parsed.mode,
    contract_version: parsed.contract_version,
    config_revision: config.revision,
    provider_profile_id: config.providerProfileId,
    model: config.modelId,
    event,
    stop_reason: stopReason,
    status: state.providerStatus,
    attempts: state.attempts,
    agent_steps: state.agentSteps,
    tokens_in: usage.input,
    tokens_out: usage.output,
    cost_usd: usage.cost_usd,
    latency_ms: state.latencyMs(),
    error_code: errorCode,
  });
}

export function createStderrLogger(
  level: "info" | "error" | "silent",
  write: (line: string) => void = (line) => {
    process.stderr.write(line);
  },
): Logger {
  const allowedKeys = new Set([
    "request_id",
    "stage",
    "mode",
    "contract_version",
    "config_revision",
    "provider_profile_id",
    "model",
    "event",
    "stop_reason",
    "status",
    "attempts",
    "agent_steps",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "latency_ms",
    "error_code",
  ]);
  return {
    event(eventLevel, fields) {
      if (level === "silent") return;
      if (level === "error" && eventLevel === "info") return;
      const output: Record<string, unknown> = {
        ts: new Date().toISOString(),
        level: eventLevel,
      };
      for (const [key, value] of Object.entries(fields)) {
        if (allowedKeys.has(key)) {
          output[key] = typeof value === "string" ? redact(value) : value;
        }
      }
      write(`${JSON.stringify(output)}\n`);
    },
  };
}

function jsonResponse(
  status: number,
  body: unknown,
  requestId?: string,
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      ...baseHeaders(requestId),
      "Content-Type": "application/json; charset=utf-8",
    },
  });
}

function sseSingle(event: string, data: unknown, requestId: string): Response {
  return new Response(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`, {
    status: 200,
    headers: {
      ...baseHeaders(requestId),
      "Content-Type": "text/event-stream; charset=utf-8",
    },
  });
}

function baseHeaders(requestId?: string): Record<string, string> {
  return {
    "Cache-Control": "no-store",
    "X-CoScience-AI-Protocol-Version": String(PROTOCOL_VERSION),
    ...(requestId ? { "X-CoScience-AI-Request-Id": requestId } : {}),
  };
}

function tokenMatches(provided: string | null, expected: string): boolean {
  if (!provided || !expected) return false;
  const providedDigest = createHash("sha256").update(provided).digest();
  const expectedDigest = createHash("sha256").update(expected).digest();
  return timingSafeEqual(providedDigest, expectedDigest);
}

function sha256(value: string): string {
  return createHash("sha256").update(value).digest("hex");
}

function requestIdOf(url: string): string | undefined {
  try {
    const match = /\/v1\/requests\/([^/]+)/.exec(new URL(url).pathname);
    return match?.[1] ? decodeURIComponent(match[1]) : undefined;
  } catch {
    return undefined;
  }
}

function invalidRequest(message: string, field: string): never {
  throw new TransportError("INVALID_REQUEST", { reason: message, field });
}

function requiredString(
  value: unknown,
  field: string,
  min: number,
  max: number,
): string {
  if (typeof value !== "string" || value.length < min || value.length > max) {
    invalidRequest(`${field} must be a string`, field);
  }
  return value;
}

function requireString(value: unknown, field: string, min: number, max: number): string {
  return requiredString(value, field, min, max);
}

function requiredInt(value: unknown, field: string, min: number, max: number): number {
  if (!Number.isInteger(value) || (value as number) < min || (value as number) > max) {
    invalidRequest(`${field} must be an integer`, field);
  }
  return value as number;
}

function optionalInteger(
  value: unknown,
  field: string,
  min: number,
  max: number,
): number | undefined {
  if (value === undefined || value === null) return undefined;
  return requiredInt(value, field, min, max);
}

function optionalNumber(
  value: unknown,
  field: string,
  min: number,
  max: number,
  fallback: number,
): number {
  if (value === undefined || value === null) return fallback;
  if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
    invalidRequest(`${field} must be a number`, field);
  }
  return value;
}

function optionalReasoning(value: unknown): string {
  if (value === undefined || value === null) return "";
  if (typeof value !== "string" || !ALLOWED_REASONING.has(value)) {
    invalidRequest("unsupported reasoning level", "reasoning");
  }
  return value;
}

function requiredEnum<T extends string>(
  value: unknown,
  field: string,
  allowed: readonly T[],
): T {
  if (typeof value !== "string" || !allowed.includes(value as T)) {
    invalidRequest(`${field} must be one of ${allowed.join(", ")}`, field);
  }
  return value as T;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
