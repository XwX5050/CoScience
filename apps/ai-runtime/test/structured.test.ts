import { describe, expect, test } from "bun:test";
import {
  fauxAssistantMessage,
  fauxText,
  fauxThinking,
  fauxToolCall,
  type SimpleStreamOptions,
} from "@earendil-works/pi-ai";
import type { AiRuntimeError } from "../src/errors.ts";
import {
  createTestStore,
  jsonTextRequest,
  keywordsTool,
  runWithResponses,
  structuredRequest,
  textRequest,
} from "./helpers.ts";

const GOOD_KEYWORDS = { keywords: ["反馈延迟", "学习效果"] };

function keywordsCall(overrides: Record<string, unknown> = {}) {
  return fauxToolCall("submit_keywords", { ...GOOD_KEYWORDS, ...overrides });
}

describe("structured generation", () => {
  test("accepts exactly one termination tool call", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" })],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "structured",
      arguments: GOOD_KEYWORDS,
      text: null,
      degraded: null,
      tool_name: "submit_keywords",
      tool_calls: 1,
      stop_reason: "toolUse",
    });
    expect(outcome.state.requestAttempted).toBe(true);
    expect(outcome.state.attempts).toBe(1);
    expect(testStore.faux.state.callCount).toBe(1);
  });

  test("ignores text when the tool call is present", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [
        fauxAssistantMessage([fauxText("我先说明一下。"), keywordsCall()], {
          stopReason: "toolUse",
        }),
      ],
    );
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.kind).toBe("structured");
    expect(outcome.result?.arguments).toEqual(GOOD_KEYWORDS);
  });

  test("corrects a missing tool call once and then succeeds", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [
        fauxAssistantMessage("先输出一段文字。"),
        fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_KEYWORDS);
    expect(testStore.faux.state.callCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
  });

  test("fails with TOOL_NOT_CALLED after the bounded correction", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [fauxAssistantMessage("只有文字一"), fauxAssistantMessage("只有文字二")],
    );

    expect(outcome.error?.code).toBe("TOOL_NOT_CALLED");
    expect(outcome.error?.detail.reason).toBe("tool_not_called");
    expect(testStore.faux.state.callCount).toBe(2);
    expect(outcome.state.requestAttempted).toBe(true);
  });

  test("corrects invalid tool arguments once and then succeeds", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [
        fauxAssistantMessage(fauxToolCall("submit_keywords", { keywords: ["只有一个"] }), {
          stopReason: "toolUse",
        }),
        fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_KEYWORDS);
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("fails with TOOL_ARGUMENTS_INVALID after two invalid attempts", async () => {
    const testStore = createTestStore();
    const invalid = fauxAssistantMessage(
      fauxToolCall("submit_keywords", { keywords: ["只有一个"] }),
      { stopReason: "toolUse" },
    );
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [invalid, invalid],
    );

    expect(outcome.error?.code).toBe("TOOL_ARGUMENTS_INVALID");
    expect(outcome.error?.detail.reason).toBe("tool_arguments_invalid");
  });

  test("treats argumentsError as invalid arguments and allows one repair", async () => {
    const testStore = createTestStore();
    const malformed = {
      type: "toolCall" as const,
      id: "call_bad_json",
      name: "submit_keywords",
      arguments: {},
      argumentsError: "unterminated JSON object",
    };
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [
        fauxAssistantMessage(malformed, { stopReason: "toolUse" }),
        fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_KEYWORDS);
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("rejects an unexpected tool name with TOOL_PROTOCOL_VIOLATION", async () => {
    const testStore = createTestStore();
    const wrong = fauxAssistantMessage(fauxToolCall("other_tool", {}), {
      stopReason: "toolUse",
    });
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        repair: { enabled: false, max_attempts: 0 },
      }),
      [wrong],
    );
    expect(outcome.error?.code).toBe("TOOL_PROTOCOL_VIOLATION");
    expect(outcome.error?.detail.reason).toBe("tool_protocol_violation");
  });

  test("rejects multiple tool calls", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        repair: { enabled: false, max_attempts: 0 },
      }),
      [
        fauxAssistantMessage(
          [
            keywordsCall(),
            fauxToolCall("another_tool", { value: 1 }),
          ],
          { stopReason: "toolUse" },
        ),
      ],
    );
    expect(outcome.error?.code).toBe("TOOL_PROTOCOL_VIOLATION");
  });

  test("strict require without capability is rejected before any provider call", async () => {
    const testStore = createTestStore({
      config: {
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
      },
    });
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        tools: [
          keywordsTool({
            constrained_sampling: { type: "json_schema", strict: "require" },
          }),
        ],
      }),
      [fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" })],
    );

    expect(outcome.error?.code).toBe("STRICT_SCHEMA_UNSUPPORTED");
    expect(outcome.error?.requestAttempted).toBe(false);
    expect(outcome.state.requestAttempted).toBe(false);
    expect(testStore.faux.state.callCount).toBe(0);
  });

  test("degrades structured to json_text when tools are unsupported", async () => {
    const testStore = createTestStore({
      config: {
        models: [
          {
            id: "faux-model",
            display_name: "Faux Model",
            context_window: 128_000,
            max_output_tokens: 8_192,
            reasoning: true,
            supports_tools: false,
            supports_strict_schema: false,
            input: ["text"],
          },
        ],
      },
    });
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [fauxAssistantMessage(JSON.stringify(GOOD_KEYWORDS))],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "text",
      arguments: null,
      degraded: "json_text",
      json_valid: true,
      tool_calls: 0,
    });
    expect(JSON.parse(outcome.result?.text ?? "")).toEqual(GOOD_KEYWORDS);
  });

  test("reports EMPTY_RESPONSE for reasoning-only output", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [
        fauxAssistantMessage(fauxThinking("只有思考")),
        fauxAssistantMessage(fauxThinking("还是只有思考")),
      ],
    );

    expect(outcome.error?.code).toBe("EMPTY_RESPONSE");
    expect(outcome.error?.detail.has_reasoning_content).toBe(true);
  });

  test("length stops fail by default without retrying", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config),
      [fauxAssistantMessage("截断的文本", { stopReason: "length" })],
    );
    expect(outcome.error?.code).toBe("LENGTH");
    expect(testStore.faux.state.callCount).toBe(1);
  });

  test("recovers once from a length stop when explicitly enabled", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        length_recovery: { enabled: true },
      }),
      [
        fauxAssistantMessage("截断", { stopReason: "length" }),
        fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_KEYWORDS);
    expect(testStore.faux.state.callCount).toBe(2);
    expect(outcome.state.attempts).toBe(2);
  });

  test("fails with LENGTH when recovery is also truncated", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        length_recovery: { enabled: true },
      }),
      [
        fauxAssistantMessage("截断一", { stopReason: "length" }),
        fauxAssistantMessage("截断二", { stopReason: "length" }),
      ],
    );
    expect(outcome.error?.code).toBe("LENGTH");
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("passes request limits through to Pi", async () => {
    const testStore = createTestStore();
    let captured: SimpleStreamOptions | undefined;
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      structuredRequest(testStore.config, {
        max_tokens: 512,
        temperature: 0.2,
        max_retries: 2,
        max_retry_delay_ms: 750,
      }),
      [
        (_context, options) => {
          captured = options;
          return fauxAssistantMessage(keywordsCall(), { stopReason: "toolUse" });
        },
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(captured?.maxTokens).toBe(512);
    expect(captured?.temperature).toBe(0.2);
    expect(captured?.maxRetries).toBe(2);
    expect(captured?.maxRetryDelayMs).toBe(750);
  });
});

describe("text and json_text generation", () => {
  test("returns text and aggregates usage", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      textRequest(testStore.config),
      [fauxAssistantMessage("你好，世界")],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "text",
      text: "你好，世界",
      degraded: null,
      json_valid: null,
    });
    const usage = outcome.state.usage.snapshot();
    expect(usage.input).toBeGreaterThan(0);
    expect(usage.output).toBeGreaterThan(0);
    expect(usage.total_tokens).toBe(usage.input + usage.output);
    expect(usage.cost_usd).toBe(0);
  });

  test("validates json_text output and repairs invalid JSON once", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      jsonTextRequest(testStore.config),
      [
        fauxAssistantMessage("这不是 JSON"),
        fauxAssistantMessage(JSON.stringify(GOOD_KEYWORDS)),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "text",
      degraded: null,
      json_valid: true,
    });
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("returns json_valid=false when repair also fails", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      jsonTextRequest(testStore.config),
      [fauxAssistantMessage("仍不是 JSON"), fauxAssistantMessage("还不是 JSON")],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.kind).toBe("text");
    expect(outcome.result?.json_valid).toBe(false);
  });

  test("does not repair streaming json_text", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      jsonTextRequest(testStore.config, { stream: true }),
      [fauxAssistantMessage("不是 JSON")],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.json_valid).toBeNull();
    expect(outcome.result?.text).toBe("不是 JSON");
    expect(testStore.faux.state.callCount).toBe(1);
  });

  test("length recovery for text retries only when nothing was streamed", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      textRequest(testStore.config),
      [
        fauxAssistantMessage("截断", { stopReason: "length" }),
        fauxAssistantMessage("完整文本"),
      ],
    );
    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.text).toBe("完整文本");
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("does not retry text length after visible deltas", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      textRequest(testStore.config, { stream: true }),
      [fauxAssistantMessage("可见部分", { stopReason: "length" })],
    );
    expect(outcome.error?.code).toBe("LENGTH");
    expect(outcome.state.visibleOutput).toBe(true);
    expect(testStore.faux.state.callCount).toBe(1);
  });
});
