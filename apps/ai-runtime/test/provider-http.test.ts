import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { ConfigStore } from "../src/config.ts";
import type { AiRuntimeError } from "../src/errors.ts";
import { runGeneration } from "../src/runtime.ts";
import type { GenerateRequest, PutConfigRequest } from "../src/types.ts";
import { makeState, structuredRequest } from "./helpers.ts";

interface MockServer {
  server: ReturnType<typeof Bun.serve>;
  baseUrl: string;
  requests: Array<{ path: string; body: any }>;
  responses: Array<() => Response>;
}

function startMockProvider(): MockServer {
  const requests: Array<{ path: string; body: any }> = [];
  const responses: Array<() => Response> = [];
  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    async fetch(request: Request): Promise<Response> {
      const body = await request.text();
      requests.push({
        path: new URL(request.url).pathname,
        body: body ? JSON.parse(body) : null,
      });
      const next = responses.shift();
      if (!next) {
        return Response.json({ error: { message: "no response queued" } }, { status: 500 });
      }
      return next();
    },
  });
  return {
    server,
    baseUrl: `http://127.0.0.1:${server.port}/v1`,
    requests,
    responses,
  };
}

function configBody(baseUrl: string): PutConfigRequest {
  return {
    protocol_version: 1,
    provider_profile_id: "mock-provider",
    protocol: "openai-chat",
    base_url: baseUrl,
    model: "mock-model",
    models: [
      {
        id: "mock-model",
        display_name: "Mock Model",
        context_window: 128_000,
        max_output_tokens: 4_096,
        reasoning: false,
        supports_tools: true,
        supports_strict_schema: false,
        input: ["text"],
      },
    ],
    api_key: "sk-coscience-canary-provider",
    headers: {},
    reasoning_effort: "",
    timeouts: {
      request_ms: 10_000,
      idle_timeout_ms: 5_000,
      max_retries: 1,
      max_retry_delay_ms: 2_000,
    },
    previous_revision: null,
  };
}

function completionStreamWithToolCall(): Response {
  const chunk = (payload: unknown): string => `data: ${JSON.stringify(payload)}\n\n`;
  const base = {
    id: "chatcmpl_mock_1",
    object: "chat.completion.chunk",
    created: 1_760_000_000,
    model: "mock-model",
  };
  const argumentsText = JSON.stringify({ keywords: ["甲", "乙"] });
  const body = [
    chunk({
      ...base,
      choices: [
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [
              {
                index: 0,
                id: "call_mock_1",
                type: "function",
                function: { name: "submit_keywords", arguments: "" },
              },
            ],
          },
          finish_reason: null,
        },
      ],
    }),
    chunk({
      ...base,
      choices: [
        {
          index: 0,
          delta: {
            tool_calls: [{ index: 0, function: { arguments: argumentsText } }],
          },
          finish_reason: null,
        },
      ],
    }),
    chunk({
      ...base,
      choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
    }),
    chunk({
      ...base,
      choices: [],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
    }),
    "data: [DONE]\n\n",
  ].join("");
  return new Response(body, {
    headers: { "Content-Type": "text/event-stream" },
  });
}

function retryable429(retryAfter: string): Response {
  return Response.json(
    { error: { message: "rate limit", type: "rate_limit_error" } },
    {
      status: 429,
      headers: {
        "Content-Type": "application/json",
        "Retry-After": retryAfter,
      },
    },
  );
}

describe("real Pi provider HTTP contract (loopback)", () => {
  const mock = startMockProvider();
  let store: ConfigStore;

  beforeAll(() => {
    store = new ConfigStore();
    store.install(configBody(mock.baseUrl));
  });

  afterAll(() => {
    mock.server.stop(true);
  });

  function request(overrides: Partial<GenerateRequest> = {}): GenerateRequest {
    const config = store.active;
    if (!config) throw new Error("mock config missing");
    return structuredRequest(config, {
      max_retries: 1,
      max_retry_delay_ms: 2_000,
      timeout_ms: 8_000,
      ...overrides,
    });
  }

  async function run(
    overrides: Partial<GenerateRequest> = {},
  ): Promise<{ error?: AiRuntimeError; state: ReturnType<typeof makeState> }> {
    const config = store.active;
    if (!config) throw new Error("mock config missing");
    const state = makeState(request(overrides));
    state.startTimers();
    try {
      await runGeneration(request(overrides), config, state);
      return { state };
    } catch (error) {
      return { error: error as AiRuntimeError, state };
    } finally {
      state.clearTimers();
    }
  }

  test("retries a 429 with Retry-After and counts both attempts", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(() => retryable429("0"), () => completionStreamWithToolCall());

    const outcome = await run();
    expect(outcome.error).toBeUndefined();
    expect(mock.requests.length).toBe(2);
    expect(mock.requests[0]?.path).toBe("/v1/chat/completions");
    expect(outcome.state.attempts).toBe(2);
    expect(outcome.state.usage.snapshot().input).toBe(10);
    expect(outcome.state.usage.snapshot().output).toBe(5);
  });

  test("fails fast when Retry-After exceeds max_retry_delay_ms", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(() => retryable429("30"));

    const outcome = await run({ max_retry_delay_ms: 100 });
    expect(outcome.error?.code).toBe("RATE_LIMITED");
    expect(outcome.error?.detail.retry_after_ms).toBe(30_000);
    expect(mock.requests.length).toBe(1);
  });

  test("does not retry 401 and maps to AUTH_FAILED", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(() =>
      Response.json(
        { error: { message: "invalid api key", type: "authentication_error" } },
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    const outcome = await run();
    expect(outcome.error?.code).toBe("AUTH_FAILED");
    expect(mock.requests.length).toBe(1);
  });

  test("never leaks JSON-form secrets from a real Pi 401 response", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    const canaries = [
      "jsonSecretCanary123",
      "headerSecretCanary456",
      "authSecretCanary789",
      "customSeparatorCanary000",
      "nestedCanary111",
    ];
    mock.responses.push(() =>
      Response.json(
        {
          error: {
            message:
              'invalid api key {"api_key":"jsonSecretCanary123","x_api_key":"headerSecretCanary456","authorization":"authSecretCanary789","x.api.key":"customSeparatorCanary000","nested":{"API-KEY":"nestedCanary111"}}',
            type: "authentication_error",
          },
        },
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    const outcome = await run();
    expect(outcome.error?.code).toBe("AUTH_FAILED");
    const payload = JSON.stringify(outcome.error?.toPayload());
    for (const canary of canaries) {
      expect(payload).not.toContain(canary);
    }
  });

  test("never leaks Authorization Bearer non-sk tokens from a real Pi 401 response", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(() =>
      Response.json(
        {
          error: {
            message:
              "invalid api key Authorization: Bearer plainAuthCanary987",
            type: "authentication_error",
          },
        },
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    const outcome = await run();
    expect(outcome.error?.code).toBe("AUTH_FAILED");
    const payload = JSON.stringify(outcome.error?.toPayload());
    expect(payload).not.toContain("plainAuthCanary987");
    expect(payload).toContain("[redacted]");
  });

  test("retries a 500 and surfaces PROVIDER_REJECTED after exhaustion", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(
      () =>
        Response.json(
          { error: { message: "server error", type: "server_error" } },
          { status: 500, headers: { "Content-Type": "application/json" } },
        ),
      () =>
        Response.json(
          { error: { message: "server error", type: "server_error" } },
          { status: 500, headers: { "Content-Type": "application/json" } },
        ),
    );

    const outcome = await run();
    expect(outcome.error?.code).toBe("PROVIDER_REJECTED");
    expect(outcome.error?.retryable).toBe(true);
    expect(mock.requests.length).toBe(2);
  });

  test("maps 400 to PROVIDER_REJECTED without retrying", async () => {
    mock.requests.length = 0;
    mock.responses.length = 0;
    mock.responses.push(() =>
      Response.json(
        { error: { message: "bad request", type: "invalid_request_error" } },
        { status: 400, headers: { "Content-Type": "application/json" } },
      ),
    );

    const outcome = await run();
    expect(outcome.error?.code).toBe("PROVIDER_REJECTED");
    expect(mock.requests.length).toBe(1);
  });
});
