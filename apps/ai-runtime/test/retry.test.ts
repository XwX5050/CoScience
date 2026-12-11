import { describe, expect, test } from "bun:test";
import {
  createAssistantMessageEventStream,
  createModels,
  createProvider,
  type Api,
  type AssistantMessage,
  type AssistantMessageEventStream,
  type Model,
  type ProviderStreams,
  type SimpleStreamOptions,
} from "@earendil-works/pi-ai";
import { resolveTimeouts } from "../src/generation.ts";
import { ConfigStore } from "../src/config.ts";
import type { AiRuntimeError } from "../src/errors.ts";
import type { RequestState } from "../src/requests.ts";
import { runGeneration } from "../src/runtime.ts";
import type { GenerateRequest, GenerateErrorCode } from "../src/types.ts";
import { createTestStore, makeState, structuredRequest, validConfig } from "./helpers.ts";

interface StatusStore {
  store: ConfigStore;
  request: GenerateRequest;
  captured: SimpleStreamOptions[];
}

function errorStream(
  model: Model<Api>,
  status: number,
  errorText: string,
  options: SimpleStreamOptions | undefined,
  captured: SimpleStreamOptions[],
): AssistantMessageEventStream {
  if (options) captured.push(options);
  const stream = createAssistantMessageEventStream();
  queueMicrotask(async () => {
    try {
      await options?.onResponse?.({ status, headers: {} }, model);
    } catch {
      // onResponse is observational in this test.
    }
    const message: AssistantMessage = {
      role: "assistant",
      content: [],
      api: model.api,
      provider: model.provider,
      model: model.id,
      usage: {
        input: 0,
        output: 0,
        cacheRead: 0,
        cacheWrite: 0,
        totalTokens: 0,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
      },
      stopReason: "error",
      errorMessage: errorText,
      timestamp: Date.now(),
    };
    stream.push({ type: "error", reason: "error", error: message });
    stream.end(message);
  });
  return stream;
}

function createStatusStore(status: number, errorText: string): StatusStore {
  const captured: SimpleStreamOptions[] = [];
  const models = createModels();
  const api: ProviderStreams = {
    stream: (model, _context, options) =>
      errorStream(model, status, errorText, options, captured),
    streamSimple: (model, _context, options) =>
      errorStream(model, status, errorText, options, captured),
  };
  models.setProvider(
    createProvider({
      id: "p1",
      name: "p1",
      baseUrl: "https://provider.example/v1",
      auth: {
        apiKey: {
          name: "test key",
          resolve: async () => ({ auth: { apiKey: "test-key" } }),
        },
      },
      models: [
        {
          id: "m1",
          name: "M1",
          api: "openai-completions",
          provider: "p1",
          baseUrl: "https://provider.example/v1",
          input: ["text"],
          reasoning: false,
          contextWindow: 128_000,
          maxTokens: 4_096,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        } as Model<"openai-completions">,
      ],
      api,
    }),
  );
  const model = models.getModel("p1", "m1");
  if (!model) throw new Error("status model missing");
  const store = new ConfigStore({ buildModels: () => ({ models, model }) });
  const installed = store.install(
    validConfig({
      model: "m1",
      models: [
        {
          id: "m1",
          display_name: "M1",
          context_window: 128_000,
          max_output_tokens: 4_096,
          reasoning: false,
          supports_tools: true,
          supports_strict_schema: true,
          input: ["text"],
        },
      ],
    }),
  );
  const config = store.get(installed.revision);
  if (!config) throw new Error("status config missing");
  return {
    store,
    request: structuredRequest(config),
    captured,
  };
}

async function runStatus(
  status: number,
  errorText: string,
  requestOverrides: Partial<GenerateRequest> = {},
): Promise<{ error?: AiRuntimeError; state: RequestState; captured: SimpleStreamOptions[] }> {
  const setup = createStatusStore(status, errorText);
  const request = { ...setup.request, ...requestOverrides };
  const config = setup.store.get(request.config_revision);
  if (!config) throw new Error("missing config");
  const state = makeState(request);
  state.startTimers();
  try {
    await runGeneration(request, config, state);
    return { state, captured: setup.captured };
  } catch (error) {
    return { error: error as AiRuntimeError, state, captured: setup.captured };
  } finally {
    state.clearTimers();
  }
}

describe("HTTP error mapping", () => {
  const cases: Array<[number, string, GenerateErrorCode]> = [
    [401, "unauthorized", "AUTH_FAILED"],
    [403, "forbidden", "AUTH_FAILED"],
    [408, "request timeout", "TIMEOUT"],
    [413, "payload too large", "CONTEXT_TOO_LARGE"],
    [400, "invalid request", "PROVIDER_REJECTED"],
    [404, "model not found", "PROVIDER_REJECTED"],
    [422, "unprocessable", "PROVIDER_REJECTED"],
    [500, "internal error", "PROVIDER_REJECTED"],
    [502, "bad gateway", "PROVIDER_REJECTED"],
    [503, "service unavailable", "PROVIDER_REJECTED"],
  ];

  for (const [status, text, expected] of cases) {
    test(`maps status ${status} to ${expected}`, async () => {
      const outcome = await runStatus(status, text);
      expect(outcome.error?.code).toBe(expected);
      expect(outcome.error?.providerStatus).toBe(status);
      expect(outcome.state.requestAttempted).toBe(true);
    });
  }

  test("429 keeps retry_after_ms and is retryable", async () => {
    const outcome = await runStatus(429, "rate limited; retry-after-ms: 5000");
    expect(outcome.error?.code).toBe("RATE_LIMITED");
    expect(outcome.error?.retryable).toBe(true);
    expect(outcome.error?.detail.retry_after_ms).toBe(5000);
  });

  test("429 accepts retry-after in seconds", async () => {
    const outcome = await runStatus(429, "rate limited; retry-after: 3");
    expect(outcome.error?.detail.retry_after_ms).toBe(3000);
  });

  test("400 with a context message maps to CONTEXT_TOO_LARGE", async () => {
    const outcome = await runStatus(400, "maximum context length exceeded");
    expect(outcome.error?.code).toBe("CONTEXT_TOO_LARGE");
  });

  test("5xx message keeps the existing user-facing text and retryable semantics", async () => {
    const outcome = await runStatus(500, "internal error");
    expect(outcome.error?.code).toBe("PROVIDER_REJECTED");
    expect(outcome.error?.message).toBe("模型服务暂时不可用");
    expect(outcome.error?.retryable).toBe(true);
  });

  test("unknown statuses fall back to text classification", async () => {
    const rate = await runStatus(418, "rate limit reached");
    expect(rate.error?.code).toBe("RATE_LIMITED");

    const auth = await runStatus(418, "unauthorized: bad key");
    expect(auth.error?.code).toBe("AUTH_FAILED");

    const timeout = await runStatus(418, "socket hang up");
    expect(timeout.error?.code).toBe("TIMEOUT");
  });

  test("passes retry and timeout options to Pi", async () => {
    const outcome = await runStatus(500, "internal error", {
      max_retries: 2,
      max_retry_delay_ms: 750,
      timeout_ms: 3_000,
      max_tokens: 512,
    });
    const options = outcome.captured[0];
    expect(options?.maxRetries).toBe(2);
    expect(options?.maxRetryDelayMs).toBe(750);
    expect(options?.maxTokens).toBe(512);
    expect(options?.timeoutMs).toBeGreaterThan(0);
    expect(options?.timeoutMs).toBeLessThanOrEqual(3_000);
  });

  test("clamps timeouts above the configured request ceiling", async () => {
    const testStore = createTestStore({
      config: {
        timeouts: {
          request_ms: 1_000,
          idle_timeout_ms: 5_000,
          max_retries: 0,
          max_retry_delay_ms: 100,
        },
      },
    });
    const request = structuredRequest(testStore.config, { timeout_ms: 9_000 });
    const resolved = resolveTimeouts(request, testStore.config);
    expect(resolved.timeoutMs).toBe(1_000);
    expect(resolved.clamped).toBe(true);
  });
});
