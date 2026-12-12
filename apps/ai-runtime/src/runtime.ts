import type {
  AssistantMessage,
  Context,
  Message,
  SimpleStreamOptions,
  Tool,
} from "@earendil-works/pi-ai";
import { validateToolCall } from "@earendil-works/pi-ai";
import type { RuntimeConfig } from "./config.ts";
import { AiRuntimeError } from "./errors.ts";
import {
  assistantTextOf,
  buildUserMessages,
  canRecoverLength,
  classifyAssistant,
  classifyThrown,
  downgradeReasoning,
  emptyResponseError,
  hasThinking,
  lengthError,
  recoveredMaxTokens,
  resolveTimeouts,
  toPiThinking,
  toolCallsOf,
} from "./generation.ts";
import type { RequestState } from "./requests.ts";
import { byteLength, MAX_TEXT_BYTES } from "./requests.ts";
import type { AiResult, GenerateRequest, RuntimeMode } from "./types.ts";
import {
  correctionMessage,
  jsonTextCorrectionMessage,
  jsonTextPromptSuffix,
  MAX_TOOL_SCHEMA_BYTES,
  requestedStrict,
  toPiTool,
  toolFailureError,
  type ToolFailure,
} from "./tools.ts";
import { runAgent } from "./agent.ts";

export interface EffectiveMode {
  mode: RuntimeMode;
  degraded: "json_text" | null;
}

export function effectiveMode(req: GenerateRequest, config: RuntimeConfig): EffectiveMode {
  if ((req.mode === "structured" || req.mode === "agent") && !config.capabilities.tools) {
    return { mode: "json_text", degraded: "json_text" };
  }
  return { mode: req.mode, degraded: null };
}

/**
 * Validates everything that can be known before a provider request exists.
 * `require` strictness and missing keys fail with request_attempted=false.
 */
export function precheckGeneration(
  req: GenerateRequest,
  config: RuntimeConfig,
): EffectiveMode {
  if (!config.apiKey) {
    throw new AiRuntimeError("NOT_CONFIGURED", undefined, {
      requestAttempted: false,
      detail: { reason: "api_key_missing" },
    });
  }

  if (
    (req.mode === "structured" || req.mode === "agent") &&
    req.tools &&
    req.tools.length > 0
  ) {
    const tool = req.tools[0];
    if (tool && requestedStrict(tool) === "require" && !config.capabilities.strictJsonSchema) {
      throw new AiRuntimeError("STRICT_SCHEMA_UNSUPPORTED", undefined, {
        requestAttempted: false,
        detail: {
          reason: "strict_require_without_capability",
          tool: tool.name,
        },
      });
    }
  }

  const effective = effectiveMode(req, config);
  if (effective.mode === "json_text") {
    jsonSchemaFor(req);
  }
  return effective;
}

/** Dispatches one request according to its effective mode. */
export async function runGeneration(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
): Promise<AiResult> {
  try {
    const effective = precheckGeneration(req, config);
    switch (effective.mode) {
      case "structured":
        return await generateStructured(req, config, state);
      case "agent":
        return await runAgent(req, config, state);
      case "text":
        return await generateText(req, config, state);
      case "json_text": {
        const schema = jsonSchemaFor(req);
        return await generateJsonText(req, config, state, {
          schema,
          degraded: effective.degraded,
        });
      }
    }
  } catch (error) {
    throw classifyThrown(error, config, state);
  }
}

interface CallOnceOptions {
  req: GenerateRequest;
  config: RuntimeConfig;
  state: RequestState;
  messages: Message[];
  tools?: Tool[];
  maxTokens: number;
  reasoning: string;
  stream: boolean;
}

/**
 * One provider request. Uses `streamSimple` even for non-streaming modes so
 * idle timers, partial usage and abort behave identically everywhere.
 */
async function callOnce(options: CallOnceOptions): Promise<AssistantMessage> {
  const { req, config, state } = options;
  state.checkBudget();
  const timeouts = resolveTimeouts(req, config);
  const context: Context = {
    systemPrompt: req.system_prompt,
    messages: options.messages,
    ...(options.tools ? { tools: options.tools } : {}),
  };
  const streamOptions: SimpleStreamOptions = {
    maxTokens: Math.max(1, Math.min(options.maxTokens, config.model.maxTokens)),
    temperature: typeof req.temperature === "number" ? req.temperature : 0,
    reasoning: toPiThinking(options.reasoning),
    // pi-ai merges model, auth and per-request headers only; provider-level
    // headers never reach the wire, so the sanitized custom headers ride here.
    headers: config.headers,
    signal: state.signal,
    fetch: state.fetch,
    maxRetries: timeouts.maxRetries,
    maxRetryDelayMs: timeouts.maxRetryDelayMs,
    timeoutMs: Math.max(1, state.remainingMs()),
    onPayload: () => {
      state.recordAttempt();
    },
    onResponse: (response) => {
      state.recordStatus(response.status);
    },
  };

  state.recordDispatch();
  const stream = config.models.streamSimple(config.model, context, streamOptions);
  let final: AssistantMessage | undefined;
  try {
    for await (const event of stream) {
      state.touch();
      switch (event.type) {
        case "text_delta":
          if (options.stream) {
            state.emitText(event.delta, event.contentIndex);
          }
          break;
        case "thinking_delta":
          if (options.stream) {
            state.emitThinking(event.delta, event.contentIndex);
          }
          break;
        case "done":
          final = event.message;
          break;
        case "error":
          final = event.error;
          break;
        default:
          break;
      }
    }
  } catch (error) {
    throw classifyThrown(error, config, state);
  }

  if (!final) {
    final = await stream.result();
  }
  state.recordAssistant(final);
  if (final.stopReason === "aborted") {
    if (state.cancelReason !== null) throw state.abortError();
    throw state.decorateError(
      new AiRuntimeError("ABORTED", undefined, {
        detail: { reason: "provider_aborted", ...state.partialDetail() },
      }),
    );
  }
  if (final.stopReason === "error") {
    throw classifyAssistant(final, config, state);
  }
  return final;
}

async function generateStructured(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
): Promise<AiResult> {
  const toolDefinition = req.tools?.[0];
  if (!req.tools || req.tools.length !== 1 || !toolDefinition) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: { reason: "structured_requires_exactly_one_tool" },
    });
  }

  const tools = [toPiTool(toolDefinition, config)];
  const maxAttempts = repairAttempts(req);
  let messages: Message[] = buildUserMessages(req);
  let lastFailure: ToolFailure | null = null;
  let lastResponse: AssistantMessage | null = null;

  for (let attempt = 0; attempt <= maxAttempts; attempt += 1) {
    state.checkBudget();
    let response = await callOnce({
      req,
      config,
      state,
      messages,
      tools,
      maxTokens: req.max_tokens,
      reasoning: req.reasoning ?? "",
      stream: false,
    });
    lastResponse = response;

    if (response.stopReason === "length") {
      if (
        canRecoverLength(req, state) &&
        !state.capturedToolArgs &&
        toolCallsOf(response).length === 0
      ) {
        response = await callOnce({
          req,
          config,
          state,
          messages,
          tools,
          maxTokens: recoveredMaxTokens(req.max_tokens),
          reasoning: downgradeReasoning(req.reasoning),
          stream: false,
        });
        lastResponse = response;
      }
      if (response.stopReason === "length") {
        throw lengthError(state);
      }
    }

    const calls = toolCallsOf(response);
    if (calls.length === 1 && calls[0]?.name === toolDefinition.name) {
      const call = calls[0];
      state.captureToolArgs(call.arguments);
      try {
        const args = validateToolCall(tools, call) as Record<string, unknown>;
        return {
          kind: "structured",
          arguments: args,
          text: null,
          degraded: null,
          json_valid: null,
          stop_reason: "toolUse",
          tool_name: call.name,
          tool_calls: 1,
          agent_steps: 0,
        };
      } catch (error) {
        lastFailure = {
          kind: "arguments",
          message: error instanceof Error ? error.message : String(error),
        };
      }
    } else if (calls.length === 0) {
      lastFailure = { kind: "not_called", message: "model returned no tool call" };
    } else {
      lastFailure = {
        kind: "protocol",
        message: `unexpected tool calls: ${calls.map((call) => call.name).join(", ")}`,
      };
    }

    if (attempt >= maxAttempts) break;
    state.emitReset("correction");
    messages = [
      ...messages,
      response,
      {
        role: "user",
        content: correctionMessage(toolDefinition.name, lastFailure.message),
        timestamp: Date.now(),
      },
    ];
  }

  if (
    lastFailure?.kind === "not_called" &&
    lastResponse !== null &&
    hasThinking(lastResponse) &&
    assistantTextOf(lastResponse).length === 0 &&
    toolCallsOf(lastResponse).length === 0
  ) {
    throw emptyResponseError(state, true);
  }
  throw state.decorateError(
    toolFailureError(lastFailure ?? { kind: "not_called", message: "no response" }),
  );
}

async function generateText(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
): Promise<AiResult> {
  const messages = buildUserMessages(req);
  let response = await callOnce({
    req,
    config,
    state,
    messages,
    maxTokens: req.max_tokens,
    reasoning: req.reasoning ?? "",
    stream: req.stream === true,
  });

  if (response.stopReason === "length") {
    if (canRecoverLength(req, state)) {
      response = await callOnce({
        req,
        config,
        state,
        messages,
        maxTokens: recoveredMaxTokens(req.max_tokens),
        reasoning: downgradeReasoning(req.reasoning),
        stream: req.stream === true,
      });
    }
    if (response.stopReason === "length") {
      throw lengthError(state);
    }
  }

  const text = assistantTextOf(response);
  if (text.length === 0) {
    throw emptyResponseError(state, hasThinking(response));
  }
  assertTextSize(text);
  return {
    kind: "text",
    arguments: null,
    text,
    degraded: null,
    json_valid: null,
    stop_reason: response.stopReason,
    tool_name: null,
    tool_calls: 0,
    agent_steps: 0,
  };
}

async function generateJsonText(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
  options: { schema: Record<string, unknown>; degraded: "json_text" | null },
): Promise<AiResult> {
  const messages = buildUserMessages(req);
  const systemPrompt = `${req.system_prompt}\n\n${jsonTextPromptSuffix(options.schema)}`;
  const reqWithPrompt: GenerateRequest = { ...req, system_prompt: systemPrompt };
  const streaming = req.stream === true;

  let response = await callOnce({
    req: reqWithPrompt,
    config,
    state,
    messages,
    maxTokens: req.max_tokens,
    reasoning: req.reasoning ?? "",
    stream: streaming,
  });

  if (response.stopReason === "length") {
    if (canRecoverLength(req, state)) {
      response = await callOnce({
        req: reqWithPrompt,
        config,
        state,
        messages,
        maxTokens: recoveredMaxTokens(req.max_tokens),
        reasoning: downgradeReasoning(req.reasoning),
        stream: streaming,
      });
    }
    if (response.stopReason === "length") {
      throw lengthError(state);
    }
  }

  let text = assistantTextOf(response);
  if (text.length === 0) {
    throw emptyResponseError(state, hasThinking(response));
  }
  assertTextSize(text);

  let jsonValid: boolean | null = null;
  if (!streaming) {
    const initial = parseJsonObject(text);
    jsonValid = initial.ok;
    if (!initial.ok && repairAttempts(req) > 0 && !state.signal.aborted) {
      state.checkBudget();
      const repaired = await callOnce({
        req: reqWithPrompt,
        config,
        state,
        messages: [
          ...messages,
          response,
          {
            role: "user",
            content: jsonTextCorrectionMessage(initial.error),
            timestamp: Date.now(),
          },
        ],
        maxTokens: req.max_tokens,
        reasoning: req.reasoning ?? "",
        stream: false,
      });
      if (repaired.stopReason === "length") {
        throw lengthError(state);
      }
      text = assistantTextOf(repaired);
      if (text.length === 0) {
        throw emptyResponseError(state, hasThinking(repaired));
      }
      assertTextSize(text);
      jsonValid = parseJsonObject(text).ok;
      response = repaired;
    }
  }

  return {
    kind: "text",
    arguments: null,
    text,
    degraded: options.degraded,
    json_valid: jsonValid,
    stop_reason: response.stopReason,
    tool_name: null,
    tool_calls: 0,
    agent_steps: 0,
  };
}

export function jsonSchemaFor(req: GenerateRequest): Record<string, unknown> {
  const schema = req.json_schema ?? req.tools?.[0]?.parameters;
  if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: { reason: "json_schema_required" },
    });
  }
  const bytes = new TextEncoder().encode(JSON.stringify(schema)).byteLength;
  if (bytes > MAX_TOOL_SCHEMA_BYTES) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: {
        reason: "json_schema_too_large",
        limit_bytes: MAX_TOOL_SCHEMA_BYTES,
        bytes,
      },
    });
  }
  return schema as Record<string, unknown>;
}

export function parseJsonObject(
  text: string,
): { ok: true; value: Record<string, unknown> } | { ok: false; error: string } {
  try {
    const value = JSON.parse(text.trim()) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return { ok: false, error: "top-level JSON value must be an object" };
    }
    return { ok: true, value: value as Record<string, unknown> };
  } catch (error) {
    return {
      ok: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

function repairAttempts(req: GenerateRequest): number {
  if (!req.repair?.enabled) return 0;
  return req.repair.max_attempts === 0 ? 0 : 1;
}

function assertTextSize(text: string): void {
  if (byteLength(text) > MAX_TEXT_BYTES) {
    throw new AiRuntimeError("LENGTH", "模型输出超过 8 MiB 上限", {
      detail: { reason: "text_limit", limit_bytes: MAX_TEXT_BYTES },
    });
  }
}
