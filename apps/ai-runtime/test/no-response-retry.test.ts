import { afterEach, describe, expect, test } from "bun:test";
import { createServer, type Server, type Socket } from "node:net";
import { ConfigStore } from "../src/config.ts";
import type { AiRuntimeError } from "../src/errors.ts";
import { runGeneration } from "../src/runtime.ts";
import type { GenerateRequest, PutConfigRequest } from "../src/types.ts";
import {
  agentRequest,
  makeState,
  structuredRequest,
  textRequest,
} from "./helpers.ts";

interface RawProvider {
  baseUrl: string;
  hits: () => number;
  stop: () => Promise<void>;
}

function startRawProvider(
  behaviour: (socket: Socket, hit: number) => void,
): Promise<RawProvider> {
  let hits = 0;
  const server: Server = createServer((socket) => {
    hits += 1;
    behaviour(socket, hits);
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (!address || typeof address === "string") {
        reject(new Error("raw provider did not get a TCP address"));
        return;
      }
      resolve({
        baseUrl: `http://127.0.0.1:${address.port}/v1`,
        hits: () => hits,
        stop: () =>
          new Promise<void>((done) => {
            server.close(() => done());
          }),
      });
    });
  });
}

function respondWithSse(socket: Socket, body: string): void {
  let buffer = Buffer.alloc(0);
  const onData = (chunk: Buffer) => {
    buffer = Buffer.concat([buffer, chunk]);
    const headerEnd = buffer.indexOf("\r\n\r\n");
    if (headerEnd < 0) return;
    const headers = buffer.subarray(0, headerEnd).toString("latin1");
    const lengthMatch = /content-length:\s*(\d+)/i.exec(headers);
    const contentLength = lengthMatch ? Number(lengthMatch[1]) : 0;
    if (buffer.length < headerEnd + 4 + contentLength) return;
    socket.off("data", onData);
    socket.write(
      [
        "HTTP/1.1 200 OK",
        "Content-Type: text/event-stream",
        "Connection: close",
        `Content-Length: ${Buffer.byteLength(body)}`,
        "",
        body,
      ].join("\r\n"),
    );
    socket.end();
  };
  socket.on("data", onData);
}

function chunk(payload: unknown): string {
  return `data: ${JSON.stringify(payload)}\n\n`;
}

function baseChunk(choices: unknown[], usage?: unknown): unknown {
  return {
    id: "chatcmpl_raw",
    object: "chat.completion.chunk",
    created: 1_760_000_000,
    model: "raw-model",
    choices,
    ...(usage ? { usage } : {}),
  };
}

function toolSse(toolName: string, args: unknown): string {
  const argumentsText = JSON.stringify(args);
  return [
    chunk(
      baseChunk([
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [
              {
                index: 0,
                id: "call_raw_1",
                type: "function",
                function: { name: toolName, arguments: "" },
              },
            ],
          },
          finish_reason: null,
        },
      ]),
    ),
    chunk(
      baseChunk([
        {
          index: 0,
          delta: {
            tool_calls: [{ index: 0, function: { arguments: argumentsText } }],
          },
          finish_reason: null,
        },
      ]),
    ),
    chunk(
      baseChunk([
        { index: 0, delta: {}, finish_reason: "tool_calls" },
      ]),
    ),
    chunk(
      baseChunk([], { prompt_tokens: 11, completion_tokens: 4, total_tokens: 15 }),
    ),
    "data: [DONE]\n\n",
  ].join("");
}

function textSse(text: string): string {
  return [
    chunk(
      baseChunk([
        {
          index: 0,
          delta: { role: "assistant", content: text },
          finish_reason: null,
        },
      ]),
    ),
    chunk(baseChunk([{ index: 0, delta: {}, finish_reason: "stop" }])),
    chunk(
      baseChunk([], { prompt_tokens: 7, completion_tokens: 3, total_tokens: 10 }),
    ),
    "data: [DONE]\n\n",
  ].join("");
}

function configBody(baseUrl: string): PutConfigRequest {
  return {
    protocol_version: 1,
    provider_profile_id: "raw-provider",
    protocol: "openai-chat",
    base_url: baseUrl,
    model: "raw-model",
    models: [
      {
        id: "raw-model",
        display_name: "Raw Model",
        context_window: 128_000,
        max_output_tokens: 4_096,
        reasoning: false,
        supports_tools: true,
        supports_strict_schema: false,
        input: ["text"],
      },
    ],
    api_key: "test-key",
    headers: {},
    reasoning_effort: "",
    timeouts: {
      request_ms: 15_000,
      idle_timeout_ms: 5_000,
      max_retries: 1,
      max_retry_delay_ms: 2_000,
    },
    previous_revision: null,
  };
}

function createStore(baseUrl: string): ConfigStore {
  const store = new ConfigStore();
  store.install(configBody(baseUrl));
  return store;
}

interface RunOutcome {
  error?: AiRuntimeError;
  state: ReturnType<typeof makeState>;
  result?: Awaited<ReturnType<typeof runGeneration>>;
}

async function run(
  store: ConfigStore,
  request: GenerateRequest,
): Promise<RunOutcome> {
  const config = store.active;
  if (!config) throw new Error("raw config missing");
  const state = makeState(request);
  state.startTimers();
  try {
    const result = await runGeneration(request, config, state);
    return { state, result };
  } catch (error) {
    return { error: error as AiRuntimeError, state };
  } finally {
    state.clearTimers();
  }
}

const activeProviders: RawProvider[] = [];

afterEach(async () => {
  for (const provider of activeProviders.splice(0)) {
    await provider.stop();
  }
});

async function providerWithNoResponseThenSuccess(
  body: string,
): Promise<RawProvider> {
  const provider = await startRawProvider((socket, hit) => {
    if (hit === 1) {
      socket.destroy();
      return;
    }
    respondWithSse(socket, body);
  });
  activeProviders.push(provider);
  return provider;
}

describe("no-response provider retries", () => {
  test("structured counts a network retry that never received a response", async () => {
    const provider = await providerWithNoResponseThenSuccess(
      toolSse("submit_keywords", { keywords: ["甲", "乙"] }),
    );
    const store = createStore(provider.baseUrl);
    const config = store.active!;
    const request = structuredRequest(config, {
      request_id: "air_raw_structured",
      max_retries: 1,
      max_retry_delay_ms: 2_000,
      timeout_ms: 8_000,
    });

    const outcome = await run(store, request);
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual({ keywords: ["甲", "乙"] });
    expect(provider.hits()).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
    expect(outcome.state.requestAttempted).toBe(true);
  }, 15_000);

  test("text counts a network retry that never received a response", async () => {
    const provider = await providerWithNoResponseThenSuccess(
      textSse("重试后的文本"),
    );
    const store = createStore(provider.baseUrl);
    const config = store.active!;
    const request = textRequest(config, {
      request_id: "air_raw_text",
      max_retries: 1,
      max_retry_delay_ms: 2_000,
      timeout_ms: 8_000,
    });

    const outcome = await run(store, request);
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.text).toBe("重试后的文本");
    expect(provider.hits()).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
  }, 15_000);

  test("agent counts a network retry that never received a response", async () => {
    const provider = await providerWithNoResponseThenSuccess(
      toolSse("submit_answer", {
        answer_status: "answered",
        statements: [],
        uncertainties: [],
      }),
    );
    const store = createStore(provider.baseUrl);
    const config = store.active!;
    const request = agentRequest(config, {
      request_id: "air_raw_agent",
      max_retries: 1,
      max_retry_delay_ms: 2_000,
      timeout_ms: 8_000,
    });

    const outcome = await run(store, request);
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.kind).toBe("structured");
    expect(outcome.result?.tool_name).toBe("submit_answer");
    expect(provider.hits()).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
  }, 15_000);

  test("counts every attempt when no-response retries are exhausted", async () => {
    let hits = 0;
    const provider = await startRawProvider((socket) => {
      hits += 1;
      socket.destroy();
    });
    activeProviders.push(provider);
    const store = createStore(provider.baseUrl);
    const config = store.active!;
    const request = structuredRequest(config, {
      request_id: "air_raw_exhausted",
      max_retries: 1,
      max_retry_delay_ms: 2_000,
      timeout_ms: 8_000,
    });

    const outcome = await run(store, request);
    expect(outcome.error?.code).toBe("TIMEOUT");
    expect(hits).toBe(2);
    expect(provider.hits()).toBe(2);
    expect(outcome.state.fetchCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
    expect(outcome.error?.requestAttempted).toBe(true);
  }, 15_000);
});
