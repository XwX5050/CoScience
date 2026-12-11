import { describe, expect, test } from "bun:test";
import {
  createModels,
  fauxAssistantMessage,
  fauxProvider,
  fauxText,
  fauxToolCall,
  type AssistantMessage,
  type FauxProviderHandle,
} from "@earendil-works/pi-ai";
import { ConfigStore } from "../src/config.ts";
import { startServer, type RunningServer } from "../src/server.ts";
import type { GenerateRequest, PutConfigRequest } from "../src/types.ts";
import {
  delay,
  keywordsTool,
  structuredRequest,
  validConfig,
} from "./helpers.ts";

const TOKEN = "request-token";
const ADMIN_TOKEN = "admin-token";

interface TestServer {
  running: RunningServer;
  faux: FauxProviderHandle;
  store: ConfigStore;
  base: string;
  revision: string;
}

function startTestServer(options: {
  maxConcurrency?: number;
  tokensPerSecond?: number;
  tokenSize?: { min: number; max: number };
  config?: Partial<PutConfigRequest>;
  installConfig?: boolean;
} = {}): TestServer {
  const faux = fauxProvider({
    models: [
      {
        id: "faux-model",
        name: "Faux Model",
        contextWindow: 128_000,
        maxTokens: 8_192,
      },
    ],
    tokensPerSecond: options.tokensPerSecond ?? 0,
    tokenSize: options.tokenSize ?? { min: 1, max: 2 },
  });
  const store = new ConfigStore({
    buildModels: () => {
      const models = createModels();
      models.setProvider(faux.provider);
      const model = faux.getModel("faux-model");
      if (!model) throw new Error("faux model missing");
      return { models, model };
    },
  });
  let revision = "";
  if (options.installConfig !== false) {
    revision = store.install(validConfig(options.config)).revision;
  }
  const running = startServer({
    port: 0,
    token: TOKEN,
    adminToken: ADMIN_TOKEN,
    configStore: store,
    maxConcurrency: options.maxConcurrency ?? 8,
    logger: { event: () => {} },
  });
  return {
    running,
    faux,
    store,
    base: `http://127.0.0.1:${running.port}`,
    revision,
  };
}

async function jsonFetch(
  url: string,
  init?: RequestInit,
): Promise<{ status: number; body: any; headers: Headers }> {
  const response = await fetch(url, init);
  const text = await response.text();
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch {
    body = text;
  }
  return { status: response.status, body, headers: response.headers };
}

function adminHeaders(): Record<string, string> {
  return {
    "Content-Type": "application/json",
    "X-CoScience-AI-Admin-Token": ADMIN_TOKEN,
  };
}

function requestHeaders(): Record<string, string> {
  return {
    "Content-Type": "application/json",
    "X-CoScience-AI-Token": TOKEN,
  };
}

function putConfig(
  server: TestServer,
  body: PutConfigRequest = validConfig(),
  headers: Record<string, string> = adminHeaders(),
): Promise<{ status: number; body: any; headers: Headers }> {
  return jsonFetch(`${server.base}/v1/config`, {
    method: "PUT",
    headers,
    body: JSON.stringify(body),
  });
}

function generateBody(
  server: TestServer,
  overrides: Partial<GenerateRequest> = {},
): GenerateRequest {
  const config = server.store.active;
  if (!config) throw new Error("no active config");
  return structuredRequest(config, { config_revision: config.revision, ...overrides });
}

function postGenerate(
  server: TestServer,
  body: GenerateRequest | Record<string, unknown>,
  headers: Record<string, string> = requestHeaders(),
): Promise<{ status: number; body: any; headers: Headers }> {
  return jsonFetch(`${server.base}/v1/generate`, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
}

function parseSse(text: string): Array<{ event: string; data: any }> {
  const events: Array<{ event: string; data: any }> = [];
  for (const block of text.split("\n\n")) {
    if (!block.trim() || block.startsWith(":")) continue;
    const lines = block.split("\n");
    const event = lines.find((line) => line.startsWith("event: "))?.slice(7);
    const data = lines.find((line) => line.startsWith("data: "))?.slice(6);
    if (event && data) {
      events.push({ event, data: JSON.parse(data) });
    }
  }
  return events;
}

describe("loopback HTTP protocol", () => {
  test("health is unauthenticated, versioned and degraded without config", async () => {
    const server = startTestServer({ installConfig: false });
    try {
      const health = await jsonFetch(`${server.base}/health`);
      expect(health.status).toBe(200);
      expect(health.body.protocol_version).toBe(1);
      expect(health.body.status).toBe("degraded");
      expect(health.body.revision).toBeNull();
      expect(health.body.key_configured).toBe(false);
      expect(health.body.capabilities.max_concurrency).toBe(8);

      const body = {
        protocol_version: 1,
        request_id: "air_not_ready",
        stage: "query_rewrite",
        contract_version: "query_rewrite.tool_v1",
        mode: "structured",
        config_revision: "cfg_1_abcd",
        provider_profile_id: "p1",
        model: "faux-model",
        stream: false,
        system_prompt: "test",
        messages: [{ role: "user", content: "{}" }],
        tools: [
          {
            name: "submit_keywords",
            description: "keywords",
            parameters: { type: "object", properties: {} },
          },
        ],
        max_tokens: 100,
      };
      const response = await postGenerate(server, body);
      expect(response.status).toBe(503);
      expect(response.body.error.code).toBe("NOT_READY");
    } finally {
      await server.running.stop();
    }
  });

  test("config requires the admin token and never exposes secrets", async () => {
    const server = startTestServer({ installConfig: false });
    try {
      expect((await putConfig(server, validConfig(), {})).status).toBe(401);
      expect(
        (await putConfig(server, validConfig(), requestHeaders())).status,
      ).toBe(403);
      expect(
        (
          await putConfig(server, validConfig(), {
            ...adminHeaders(),
            Origin: "http://evil.example",
          })
        ).status,
      ).toBe(403);
      expect(
        (
          await putConfig(server, validConfig(), {
            ...adminHeaders(),
            "X-CoScience-AI-Admin-Token": "wrong",
          })
        ).status,
      ).toBe(401);

      const installed = await putConfig(server);
      expect(installed.status).toBe(200);
      expect(installed.body.ok).toBe(true);
      expect(installed.body.revision).toMatch(/^cfg_\d+_[a-z0-9]{4}$/);
      expect(installed.body.key_configured).toBe(true);

      const publicConfig = await jsonFetch(`${server.base}/v1/config`, {
        headers: { "X-CoScience-AI-Admin-Token": ADMIN_TOKEN },
      });
      expect(publicConfig.status).toBe(200);
      expect(JSON.stringify(publicConfig.body)).not.toContain("canary");
      expect(JSON.stringify(publicConfig.body)).not.toContain("sk-");
      expect(publicConfig.body.headers["X-Secret"]).toBe("[redacted]");

      const health = await jsonFetch(`${server.base}/health`);
      expect(health.body.status).toBe("ready");
      expect(health.body.revision).toBe(installed.body.revision);
    } finally {
      await server.running.stop();
    }
  });

  test("generate enforces token, origin, protocol and JSON shape", async () => {
    const server = startTestServer();
    try {
      const body = generateBody(server);
      expect(
        (
          await postGenerate(server, body, {
            "Content-Type": "application/json",
          })
        ).status,
      ).toBe(401);
      expect(
        (
          await postGenerate(server, body, {
            ...requestHeaders(),
            Origin: "http://evil.example",
          })
        ).status,
      ).toBe(403);
      expect(
        (await postGenerate(server, { ...body, protocol_version: 2 })).status,
      ).toBe(426);
      const malformed = await fetch(`${server.base}/v1/generate`, {
        method: "POST",
        headers: requestHeaders(),
        body: "{not json",
      });
      expect(malformed.status).toBe(400);
      const malformedJson = (await malformed.json()) as {
        error: { code: string };
      };
      expect(malformedJson.error.code).toBe("INVALID_REQUEST");
    } finally {
      await server.running.stop();
    }
  });

  test("stale revisions and provider/model drift return CONFIG_STALE", async () => {
    const server = startTestServer();
    try {
      const stale = await postGenerate(
        server,
        generateBody(server, { config_revision: "cfg_999_none" }),
      );
      expect(stale.status).toBe(409);
      expect(stale.body.error.code).toBe("CONFIG_STALE");

      const mismatch = await postGenerate(
        server,
        generateBody(server, { model: "other-model" }),
      );
      expect(mismatch.status).toBe(409);
      expect(mismatch.body.error.code).toBe("CONFIG_STALE");
    } finally {
      await server.running.stop();
    }
  });

  test("non-streaming structured generation returns the protocol envelope", async () => {
    const server = startTestServer();
    try {
      server.faux.setResponses([
        fauxAssistantMessage(
          fauxToolCall("submit_keywords", { keywords: ["甲", "乙"] }),
          { stopReason: "toolUse" },
        ),
      ]);
      const body = generateBody(server);
      const response = await postGenerate(server, body);

      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(true);
      expect(response.body.protocol_version).toBe(1);
      expect(response.body.request_id).toBe(body.request_id);
      expect(response.body.result.kind).toBe("structured");
      expect(response.body.result.arguments).toEqual({ keywords: ["甲", "乙"] });
      expect(response.body.request_attempted).toBe(true);
      expect(response.body.attempts).toBe(1);
      expect(response.body.config_revision).toBe(server.revision);
      expect(response.headers.get("cache-control")).toBe("no-store");
      expect(response.headers.get("x-coscience-ai-protocol-version")).toBe("1");
      expect(response.headers.get("x-coscience-ai-request-id")).toBe(body.request_id);
    } finally {
      await server.running.stop();
    }
  });

  test("missing key returns NOT_CONFIGURED without a provider call", async () => {
    const server = startTestServer();
    try {
      const noKey = await putConfig(
        server,
        validConfig({ api_key: undefined }),
      );
      expect(noKey.status).toBe(200);
      const body = generateBody(server, {
        config_revision: noKey.body.revision,
      });
      const response = await postGenerate(server, body);

      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(false);
      expect(response.body.error.code).toBe("NOT_CONFIGURED");
      expect(response.body.error.request_attempted).toBe(false);
      expect(server.faux.state.callCount).toBe(0);
    } finally {
      await server.running.stop();
    }
  });

  test("strict require is rejected before dispatch", async () => {
    const server = startTestServer();
    try {
      const strictUnsupported = await putConfig(
        server,
        validConfig({
          models: [
            {
              id: "faux-model",
              display_name: "Faux Model",
              context_window: 128_000,
              max_output_tokens: 8_192,
              reasoning: true,
              supports_tools: true,
              supports_strict_schema: false,
              input: ["text"],
            },
          ],
        }),
      );
      const body = generateBody(server, {
        config_revision: strictUnsupported.body.revision,
        tools: [
          keywordsTool({
            constrained_sampling: { type: "json_schema", strict: "require" },
          }),
        ],
      });
      const response = await postGenerate(server, body);

      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(false);
      expect(response.body.error.code).toBe("STRICT_SCHEMA_UNSUPPORTED");
      expect(response.body.error.request_attempted).toBe(false);
      expect(server.faux.state.callCount).toBe(0);
    } finally {
      await server.running.stop();
    }
  });

  test("duplicate in-flight ids conflict and completed ids replay", async () => {
    const server = startTestServer();
    try {
      server.faux.setResponses([
        async () => {
          await delay(250);
          return fauxAssistantMessage(
            fauxToolCall("submit_keywords", { keywords: ["甲", "乙"] }),
            { stopReason: "toolUse" },
          );
        },
      ]);
      const body = generateBody(server);
      const first = postGenerate(server, body);
      await delay(50);
      const duplicate = await postGenerate(server, body);
      expect(duplicate.status).toBe(409);
      expect(duplicate.body.error.code).toBe("REQUEST_IN_FLIGHT");
      expect((await first).status).toBe(200);

      const replay = await postGenerate(server, body);
      expect(replay.status).toBe(200);
      expect(replay.body.replayed).toBe(true);
      expect(replay.body.ok).toBe(true);

      const otherBody = await postGenerate(server, {
        ...body,
        max_tokens: body.max_tokens + 1,
      });
      expect(otherBody.status).toBe(409);
      expect(otherBody.body.error.detail.reason).toBe("request_id_reused");
    } finally {
      await server.running.stop();
    }
  });

  test("cancel is idempotent and renders ABORTED", async () => {
    const server = startTestServer();
    try {
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_cancel_http",
        mode: "text",
        contract_version: "chat_text.text_v1",
        stage: "chat_text",
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      server.faux.setResponses([
        async () => {
          await delay(500);
          return fauxAssistantMessage("迟到的回答");
        },
      ]);
      const first = postGenerate(server, body);
      await delay(50);
      const cancel = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}/cancel`,
        {
          method: "POST",
          headers: requestHeaders(),
          body: JSON.stringify({ protocol_version: 1, reason: "user" }),
        },
      );
      expect(cancel.status).toBe(200);
      expect(cancel.body.accepted).toBe(true);
      expect(cancel.body.state).toBe("cancelling");

      const response = await first;
      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(false);
      expect(response.body.error.code).toBe("ABORTED");

      const reconciled = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}`,
        { headers: { "X-CoScience-AI-Token": TOKEN } },
      );
      expect(reconciled.body.state).toBe("cancelled");
      expect(reconciled.body.error.code).toBe("ABORTED");

      const repeat = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}/cancel`,
        {
          method: "POST",
          headers: requestHeaders(),
          body: JSON.stringify({ protocol_version: 1 }),
        },
      );
      expect(repeat.body.accepted).toBe(false);
      expect(repeat.body.state).toBe("cancelled");
    } finally {
      await server.running.stop();
    }
  });

  test("unknown requests are 404 and completed requests reconcile", async () => {
    const server = startTestServer();
    try {
      const unknown = await jsonFetch(`${server.base}/v1/requests/air_missing`, {
        headers: { "X-CoScience-AI-Token": TOKEN },
      });
      expect(unknown.status).toBe(404);
      expect(unknown.body.error.code).toBe("REQUEST_NOT_FOUND");

      server.faux.setResponses([
        fauxAssistantMessage(
          fauxToolCall("submit_keywords", { keywords: ["甲", "乙"] }),
          { stopReason: "toolUse" },
        ),
      ]);
      const body = generateBody(server, { request_id: "air_reconcile" });
      await postGenerate(server, body);
      const completed = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}`,
        { headers: { "X-CoScience-AI-Token": TOKEN } },
      );
      expect(completed.body.state).toBe("completed");
      expect(completed.body.result.arguments).toEqual({ keywords: ["甲", "乙"] });
      expect(completed.body.error).toBeNull();
    } finally {
      await server.running.stop();
    }
  });

  test("streaming emits start, deltas and exactly one done", async () => {
    const server = startTestServer();
    try {
      server.faux.setResponses([fauxAssistantMessage("你好世界，这是流式输出。")]);
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_stream",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        stream: true,
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      const response = await fetch(`${server.base}/v1/generate`, {
        method: "POST",
        headers: requestHeaders(),
        body: JSON.stringify(body),
      });
      expect(response.status).toBe(200);
      expect(response.headers.get("content-type")).toContain("text/event-stream");
      const events = parseSse(await response.text());

      expect(events[0]?.event).toBe("start");
      expect(events[0]?.data.effective_mode).toBe("text");
      const deltas = events.filter((event) => event.event === "text_delta");
      expect(deltas.length).toBeGreaterThan(0);
      expect(deltas.map((event) => event.data.delta).join("")).toBe(
        "你好世界，这是流式输出。",
      );
      const terminals = events.filter(
        (event) => event.event === "done" || event.event === "error",
      );
      expect(terminals).toHaveLength(1);
      expect(terminals[0]?.event).toBe("done");
      expect(terminals[0]?.data.result.text).toBe("你好世界，这是流式输出。");
    } finally {
      await server.running.stop();
    }
  });

  test("stream precheck failures emit error without start", async () => {
    const server = startTestServer();
    try {
      const noKey = await putConfig(server, validConfig({ api_key: undefined }));
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_stream_nokey",
        config_revision: noKey.body.revision,
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        stream: true,
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      const response = await fetch(`${server.base}/v1/generate`, {
        method: "POST",
        headers: requestHeaders(),
        body: JSON.stringify(body),
      });
      const events = parseSse(await response.text());
      expect(events).toHaveLength(1);
      expect(events[0]?.event).toBe("error");
      expect(events[0]?.data.error.code).toBe("NOT_CONFIGURED");
    } finally {
      await server.running.stop();
    }
  });

  test("concurrency above the limit returns 429 OVERLOADED", async () => {
    const server = startTestServer({ maxConcurrency: 1 });
    try {
      const config = server.store.active!;
      const slow = (): Promise<AssistantMessage> =>
        new Promise((resolve) =>
          setTimeout(() => resolve(fauxAssistantMessage("完成")), 250),
        );
      server.faux.setResponses([slow]);
      const firstBody = structuredRequest(config, {
        request_id: "air_slow",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      const first = postGenerate(server, firstBody);
      await delay(50);
      const secondBody = structuredRequest(config, {
        request_id: "air_fast",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      const second = await postGenerate(server, secondBody);
      expect(second.status).toBe(429);
      expect(second.body.error.code).toBe("OVERLOADED");
      expect((await first).status).toBe(200);
    } finally {
      await server.running.stop();
    }
  });

  test("request body limit returns 413", async () => {
    const server = startTestServer();
    try {
      const body = generateBody(server);
      const hugeBody = {
        ...body,
        system_prompt: "x".repeat(16 * 1024 * 1024 + 16),
      };
      expect((await postGenerate(server, hugeBody)).status).toBe(413);
    } finally {
      await server.running.stop();
    }
  }, 30_000);

  test("message and schema size limits return 413", async () => {
    const server = startTestServer();
    try {
      const body = generateBody(server);
      const hugeMessage = {
        ...body,
        messages: [{ role: "user", content: "y".repeat(4 * 1024 * 1024 + 16) }],
      };
      expect((await postGenerate(server, hugeMessage)).status).toBe(413);

      const hugeSchema = {
        ...body,
        tools: [
          keywordsTool({
            parameters: {
              type: "object",
              properties: {
                big: { type: "string", description: "z".repeat(70_000) },
              },
            },
          }),
        ],
      };
      expect((await postGenerate(server, hugeSchema)).status).toBe(413);
    } finally {
      await server.running.stop();
    }
  }, 30_000);

  test("oversized SSE done frames terminate with an error", async () => {
    const server = startTestServer({ tokenSize: { min: 100_000, max: 200_000 } });
    try {
      server.faux.setResponses([
        fauxAssistantMessage(fauxText("x".repeat(1_100_000))),
      ]);
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_big_sse",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        stream: true,
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
        max_tokens: 4_000,
      });
      const response = await fetch(`${server.base}/v1/generate`, {
        method: "POST",
        headers: requestHeaders(),
        body: JSON.stringify(body),
      });
      const events = parseSse(await response.text());
      const last = events[events.length - 1];
      expect(last?.event).toBe("error");
      expect(last?.data.error.code).toBe("INTERNAL");
      expect(events.some((event) => event.event === "done")).toBe(false);

      const reconciled = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}`,
        { headers: { "X-CoScience-AI-Token": TOKEN } },
      );
      expect(reconciled.body.state).toBe("completed_no_payload");
      expect(reconciled.body.result).toBeNull();
    } finally {
      await server.running.stop();
    }
  });

  test("request deadline renders TIMEOUT and reconciles as failed", async () => {
    const server = startTestServer();
    try {
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_deadline_http",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
        timeout_ms: 100,
        idle_timeout_ms: 5_000,
      });
      server.faux.setResponses([
        async () => {
          await delay(500);
          return fauxAssistantMessage("迟到的回答");
        },
      ]);
      const response = await postGenerate(server, body);
      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(false);
      expect(response.body.error.code).toBe("TIMEOUT");
      expect(response.body.error.detail.reason).toBe("deadline");

      const reconciled = await jsonFetch(
        `${server.base}/v1/requests/${body.request_id}`,
        { headers: { "X-CoScience-AI-Token": TOKEN } },
      );
      expect(reconciled.body.state).toBe("failed");
      expect(reconciled.body.error.code).toBe("TIMEOUT");
    } finally {
      await server.running.stop();
    }
  });

  test("clamped request timeout reports detail.clamped and stops at the config ceiling", async () => {
    const server = startTestServer({
      config: {
        timeouts: {
          request_ms: 300,
          idle_timeout_ms: 5_000,
          max_retries: 0,
          max_retry_delay_ms: 0,
        },
      },
    });
    try {
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_clamped_timeout",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
        timeout_ms: 5_000,
        idle_timeout_ms: 5_000,
      });
      server.faux.setResponses([
        async () => {
          await delay(2_000);
          return fauxAssistantMessage("迟到的回答");
        },
      ]);
      const started = Date.now();
      const response = await postGenerate(server, body);
      const elapsed = Date.now() - started;

      expect(response.status).toBe(200);
      expect(response.body.ok).toBe(false);
      expect(response.body.error.code).toBe("TIMEOUT");
      expect(response.body.error.detail.reason).toBe("deadline");
      expect(response.body.error.detail.clamped).toBe(true);
      expect(elapsed).toBeLessThan(1_500);
    } finally {
      await server.running.stop();
    }
  }, 10_000);

  test("client disconnect cancels the provider request", async () => {
    const server = startTestServer({ tokensPerSecond: 30 });
    try {
      const config = server.store.active!;
      const body = structuredRequest(config, {
        request_id: "air_disconnect",
        mode: "text",
        stage: "chat_text",
        contract_version: "chat_text.text_v1",
        stream: true,
        tools: [],
        system_prompt: "你是助手。",
        messages: [{ role: "user", content: "你好" }],
      });
      server.faux.setResponses([
        fauxAssistantMessage(fauxText("很长的流式输出。".repeat(200))),
      ]);
      const controller = new AbortController();
      const response = await fetch(`${server.base}/v1/generate`, {
        method: "POST",
        headers: requestHeaders(),
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      expect(response.status).toBe(200);
      const reader = response.body?.getReader();
      expect(reader).toBeDefined();
      await reader?.read();
      controller.abort();
      try {
        await reader?.cancel();
      } catch {
        // The aborted fetch may already have closed the stream.
      }

      let entryState = "unknown";
      for (let attempt = 0; attempt < 40; attempt += 1) {
        await delay(50);
        const lookup = await jsonFetch(
          `${server.base}/v1/requests/${body.request_id}`,
          { headers: { "X-CoScience-AI-Token": TOKEN } },
        );
        if (lookup.status === 200) {
          entryState = lookup.body.state;
          if (entryState !== "running") break;
        }
      }
      expect(["cancelled", "failed"]).toContain(entryState);
    } finally {
      await server.running.stop();
    }
  });
});
