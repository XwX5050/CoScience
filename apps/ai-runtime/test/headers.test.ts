import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import type { FauxResponseStep } from "@earendil-works/pi-ai";
import { fauxAssistantMessage, fauxToolCall } from "@earendil-works/pi-ai";
import { ConfigStore, type RuntimeConfig } from "../src/config.ts";
import type { AiRuntimeError } from "../src/errors.ts";
import type { RuntimeDeltaEvent } from "../src/requests.ts";
import { runGeneration } from "../src/runtime.ts";
import type { AiResult, GenerateRequest, PutConfigRequest } from "../src/types.ts";
import {
  agentRequest,
  createTestStore,
  makeState,
  runWithResponses,
  structuredRequest,
  textRequest,
} from "./helpers.ts";

const HEADER_NAME = "X-Runtimefix27-Canary";
const HEADER_VALUE = "hdr-runtimefix27-canary";
const API_KEY = "sk-runtimefix27-provider-key";

const CONFIG_HEADERS: Record<string, string> = {
  [HEADER_NAME]: HEADER_VALUE,
  "X-Tenant": "tenant-27",
  Authorization: "Bearer injected-by-config",
  "X-Api-Key": "injected-by-config",
  "X-CoScience-AI-Token": "injected-by-config",
};

interface RecordedRequest {
  path: string;
  headers: Record<string, string>;
  body: any;
}

interface MockServer {
  server: ReturnType<typeof Bun.serve>;
  baseUrl: string;
  requests: RecordedRequest[];
  responses: Array<() => Response>;
}

function startMockProvider(): MockServer {
  const requests: RecordedRequest[] = [];
  const responses: Array<() => Response> = [];
  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    async fetch(request: Request): Promise<Response> {
      const body = await request.text();
      requests.push({
        path: new URL(request.url).pathname,
        headers: Object.fromEntries(request.headers.entries()),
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
    provider_profile_id: "header-provider",
    protocol: "openai-chat",
    base_url: baseUrl,
    model: "header-model",
    models: [
      {
        id: "header-model",
        display_name: "Header Model",
        context_window: 128_000,
        max_output_tokens: 4_096,
        reasoning: false,
        supports_tools: true,
        supports_strict_schema: false,
        input: ["text"],
      },
    ],
    api_key: API_KEY,
    headers: CONFIG_HEADERS,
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

const completionsBase = {
  id: "chatcmpl_header_1",
  object: "chat.completion.chunk",
  created: 1_760_000_000,
  model: "header-model",
};

function sseResponse(chunks: Array<unknown | string>): Response {
  const body = chunks
    .map((chunk) => (typeof chunk === "string" ? chunk : `data: ${JSON.stringify(chunk)}\n\n`))
    .join("");
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

function textStream(text: string): Response {
  return sseResponse([
    {
      ...completionsBase,
      choices: [
        { index: 0, delta: { role: "assistant", content: "" }, finish_reason: null },
      ],
    },
    {
      ...completionsBase,
      choices: [{ index: 0, delta: { content: text }, finish_reason: null }],
    },
    {
      ...completionsBase,
      choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    },
    {
      ...completionsBase,
      choices: [],
      usage: { prompt_tokens: 7, completion_tokens: 3, total_tokens: 10 },
    },
    "data: [DONE]\n\n",
  ]);
}

function toolCallStream(name: string, args: unknown): Response {
  return sseResponse([
    {
      ...completionsBase,
      choices: [
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [
              {
                index: 0,
                id: "call_header_1",
                type: "function",
                function: { name, arguments: "" },
              },
            ],
          },
          finish_reason: null,
        },
      ],
    },
    {
      ...completionsBase,
      choices: [
        {
          index: 0,
          delta: {
            tool_calls: [{ index: 0, function: { arguments: JSON.stringify(args) } }],
          },
          finish_reason: null,
        },
      ],
    },
    {
      ...completionsBase,
      choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
    },
    {
      ...completionsBase,
      choices: [],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
    },
    "data: [DONE]\n\n",
  ]);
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

function expectForwardedHeaders(headers: Record<string, string>): void {
  expect(headers[HEADER_NAME.toLowerCase()]).toBe(HEADER_VALUE);
  expect(headers["x-tenant"]).toBe("tenant-27");
  expect(headers["authorization"]).toBe(`Bearer ${API_KEY}`);
  expect(headers["x-api-key"]).toBeUndefined();
  expect(Object.keys(headers).filter((name) => name.startsWith("x-coscience-"))).toEqual([]);
}

describe("configured provider headers reach the upstream (loopback)", () => {
  const mock = startMockProvider();
  let store: ConfigStore;

  beforeAll(() => {
    store = new ConfigStore();
    store.install(configBody(mock.baseUrl));
  });

  afterAll(() => {
    mock.server.stop(true);
  });

  function activeConfig(): RuntimeConfig {
    const config = store.active;
    if (!config) throw new Error("header config missing");
    return config;
  }

  async function run(
    request: GenerateRequest,
  ): Promise<{
    result?: AiResult;
    error?: AiRuntimeError;
    state: ReturnType<typeof makeState>;
    events: RuntimeDeltaEvent[];
  }> {
    mock.requests.length = 0;
    const config = activeConfig();
    const events: RuntimeDeltaEvent[] = [];
    const state = makeState(request, (event) => events.push(event));
    state.startTimers();
    try {
      const result = await runGeneration(request, config, state);
      return { result, state, events };
    } catch (error) {
      return { error: error as AiRuntimeError, state, events };
    } finally {
      state.clearTimers();
    }
  }

  test("structured generation forwards custom headers and keeps Pi auth", async () => {
    mock.responses.length = 0;
    mock.responses.push(() => toolCallStream("submit_keywords", { keywords: ["甲", "乙"] }));

    const outcome = await run(structuredRequest(activeConfig()));
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual({ keywords: ["甲", "乙"] });
    expect(mock.requests.length).toBe(1);
    expectForwardedHeaders(mock.requests[0]?.headers ?? {});
    expect(outcome.state.fetchCount).toBe(1);
    expect(outcome.state.attempts).toBe(1);
  });

  test("streaming text generation forwards custom headers", async () => {
    mock.responses.length = 0;
    mock.responses.push(() => textStream("流式转发"));

    const outcome = await run(
      textRequest(activeConfig(), { stream: true, timeout_ms: 8_000 }),
    );
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.text).toBe("流式转发");
    expect(outcome.events.some((event) => event.type === "text_delta")).toBe(true);
    expect(mock.requests.length).toBe(1);
    expectForwardedHeaders(mock.requests[0]?.headers ?? {});
    expect(outcome.state.fetchCount).toBe(1);
  });

  test("agent turns forward custom headers without replacing Pi auth", async () => {
    mock.responses.length = 0;
    mock.responses.push(
      () => textStream("我先想一想。"),
      () =>
        toolCallStream("submit_answer", {
          answer_status: "answered",
          statements: [],
          uncertainties: [],
        }),
    );

    const outcome = await run(agentRequest(activeConfig()));
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.kind).toBe("structured");
    expect(outcome.result?.tool_name).toBe("submit_answer");
    expect(mock.requests.length).toBe(2);
    for (const request of mock.requests) {
      expectForwardedHeaders(request.headers);
    }
    expect(outcome.state.agentSteps).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
  });

  test("retried attempts resend the same custom headers", async () => {
    mock.responses.length = 0;
    mock.responses.push(
      () => retryable429("0"),
      () => toolCallStream("submit_keywords", { keywords: ["甲", "乙"] }),
    );

    const outcome = await run(
      structuredRequest(activeConfig(), {
        max_retries: 1,
        max_retry_delay_ms: 2_000,
        timeout_ms: 8_000,
      }),
    );
    expect(outcome.error).toBeUndefined();
    expect(mock.requests.length).toBe(2);
    for (const request of mock.requests) {
      expectForwardedHeaders(request.headers);
    }
    expect(outcome.state.attempts).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
  });
});

describe("configured header snapshot", () => {
  test("is sanitized, frozen and identical across structured, text and agent options", async () => {
    const testStore = createTestStore({ config: { headers: CONFIG_HEADERS } });
    const config = testStore.config;
    expect(config.headers).toEqual({
      [HEADER_NAME]: HEADER_VALUE,
      "X-Tenant": "tenant-27",
    });
    expect(Object.isFrozen(config.headers)).toBe(true);
    expect(Object.isFrozen(testStore.store.active?.headers)).toBe(true);

    const captured: Array<{
      headers: unknown;
      signal: AbortSignal | undefined;
      fetch: unknown;
    }> = [];
    const capture =
      (step: FauxResponseStep): FauxResponseStep =>
      (context, options) => {
        captured.push({
          headers: options?.headers,
          signal: options?.signal,
          fetch: options?.fetch,
        });
        return typeof step === "function"
          ? step(context, options, testStore.faux.state, config.model)
          : step;
      };

    const structuredCall = fauxAssistantMessage(
      fauxToolCall("submit_keywords", { keywords: ["甲", "乙"] }),
      { stopReason: "toolUse" },
    );
    const structured = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(config),
      [capture(structuredCall)],
    );
    expect(structured.error).toBeUndefined();
    expect(captured.at(-1)?.headers).toEqual(config.headers);
    expect(captured.at(-1)?.signal).toBe(structured.state.signal);
    expect(captured.at(-1)?.fetch).toBe(structured.state.fetch);

    const text = await runWithResponses(testStore, testStore.faux, textRequest(config), [
      capture(fauxAssistantMessage("文本")),
    ]);
    expect(text.error).toBeUndefined();
    expect(captured.at(-1)?.headers).toEqual(config.headers);
    expect(captured.at(-1)?.signal).toBe(text.state.signal);
    expect(captured.at(-1)?.fetch).toBe(text.state.fetch);

    const agent = await runWithResponses(testStore, testStore.faux, agentRequest(config), [
      capture(fauxAssistantMessage("先想一想")),
      capture(
        fauxAssistantMessage(
          fauxToolCall("submit_answer", {
            answer_status: "answered",
            statements: [],
            uncertainties: [],
          }),
          { stopReason: "toolUse" },
        ),
      ),
    ]);
    expect(agent.error).toBeUndefined();
    expect(captured).toHaveLength(4);
    for (const entry of captured) {
      expect(entry.headers).toEqual(config.headers);
    }
    for (const entry of captured.slice(2)) {
      expect(entry.signal).toBe(agent.state.signal);
      expect(entry.fetch).toBe(agent.state.fetch);
    }
  });
});
