import { describe, expect, test } from "bun:test";
import {
  fauxAssistantMessage,
  fauxText,
  fauxThinking,
  fauxToolCall,
} from "@earendil-works/pi-ai";
import { AiRuntimeError } from "../src/errors.ts";
import { runGeneration } from "../src/runtime.ts";
import {
  agentRequest,
  createTestStore,
  delay,
  makeState,
  runWithResponses,
} from "./helpers.ts";

const GOOD_ANSWER = {
  answer_status: "answered",
  statements: [],
  uncertainties: [],
};

function answerCall(overrides: Record<string, unknown> = {}) {
  return fauxToolCall("submit_answer", { ...GOOD_ANSWER, ...overrides });
}

describe("agent generation", () => {
  test("nudges after text and accepts a single submit", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage("我先想一想。"),
        fauxAssistantMessage(answerCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "structured",
      arguments: GOOD_ANSWER,
      tool_name: "submit_answer",
      tool_calls: 1,
      agent_steps: 2,
    });
    expect(outcome.state.agentSteps).toBe(2);
    expect(outcome.state.attempts).toBe(2);
    expect(testStore.faux.state.callCount).toBe(2);
    expect(outcome.events.some((event) => event.type === "text_delta")).toBe(true);
    expect(outcome.events.some((event) => event.type === "tool_call_start")).toBe(true);
    expect(outcome.events.some((event) => event.type === "tool_call_end")).toBe(true);
  });

  test("stops after max_steps without a submit", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage("第一步"),
        fauxAssistantMessage("第二步"),
        fauxAssistantMessage("第三步"),
      ],
    );

    expect(outcome.error?.code).toBe("TOOL_NOT_CALLED");
    expect(outcome.state.agentSteps).toBe(3);
    expect(testStore.faux.state.callCount).toBe(3);
  });

  test("recovers from one invalid tool argument submission", async () => {
    const testStore = createTestStore();
    const invalid = fauxAssistantMessage(
      answerCall({ statements: [{ text: "", evidence_ids: [], statement_type: "direct", verification_note: "" }] }),
      { stopReason: "toolUse" },
    );
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [invalid, fauxAssistantMessage(answerCall(), { stopReason: "toolUse" })],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_ANSWER);
    expect(outcome.state.agentSteps).toBe(2);
  });

  test("fails after two consecutive tool argument errors", async () => {
    const testStore = createTestStore();
    const invalid = fauxAssistantMessage(
      answerCall({ answer_status: "not_a_status" }),
      { stopReason: "toolUse" },
    );
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [invalid, invalid],
    );

    expect(outcome.error?.code).toBe("TOOL_ARGUMENTS_INVALID");
    expect(outcome.state.agentSteps).toBe(2);
  });

  test("rejects multiple submit calls", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage([answerCall(), answerCall()], {
          stopReason: "toolUse",
        }),
      ],
    );

    expect(outcome.error?.code).toBe("TOOL_PROTOCOL_VIOLATION");
    expect(outcome.error?.detail.submit_calls).toBe(2);
  });

  test("rejects unexpected tool calls even when submit also succeeds", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage(fauxToolCall("search_papers", { query: "x" }), {
          stopReason: "toolUse",
        }),
        fauxAssistantMessage(answerCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error?.code).toBe("TOOL_PROTOCOL_VIOLATION");
  });

  test("abort stops the agent and reports ABORTED", async () => {
    const testStore = createTestStore({ tokensPerSecond: 80 });
    const request = agentRequest(testStore.config);
    const state = makeState(request);
    state.startTimers();
    testStore.faux.setResponses([fauxAssistantMessage(fauxText("很长的回答".repeat(80)))]);

    const promise = runGeneration(request, testStore.config, state).catch(
      (error: unknown) => error,
    );
    await delay(60);
    state.abort("user");
    const error = await promise;
    state.clearTimers();

    expect(error).toBeInstanceOf(AiRuntimeError);
    expect((error as AiRuntimeError).code).toBe("ABORTED");
    expect(state.cancelReason).toBe("user");
  });

  test("streaming length returns LENGTH after visible text", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [fauxAssistantMessage(fauxText("已经输出的部分"), { stopReason: "length" })],
    );

    expect(outcome.error?.code).toBe("LENGTH");
    expect(outcome.state.visibleOutput).toBe(true);
    expect(testStore.faux.state.callCount).toBe(1);
  });

  test("non-streaming length recovery retries once", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config, {
        stream: false,
        stage: "understanding",
        contract_version: "understanding.agent_v1",
        length_recovery: { enabled: true },
      }),
      [
        fauxAssistantMessage(fauxText("截断"), { stopReason: "length" }),
        fauxAssistantMessage(answerCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.arguments).toEqual(GOOD_ANSWER);
    expect(testStore.faux.state.callCount).toBe(2);
  });

  test("provider errors are classified", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage("", {
          stopReason: "error",
          errorMessage: "invalid api key",
        }),
      ],
    );

    expect(outcome.error?.code).toBe("AUTH_FAILED");
    expect(outcome.error?.requestAttempted).toBe(true);
  });

  test("understanding is non-streaming and emits no deltas", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config, {
        stream: false,
        stage: "understanding",
        contract_version: "understanding.agent_v1",
        request_id: "air_understanding",
      }),
      [fauxAssistantMessage(answerCall(), { stopReason: "toolUse" })],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result?.kind).toBe("structured");
    expect(outcome.events).toHaveLength(0);
  });

  test("aggregates usage across agent turns", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage("先说明一句。"),
        fauxAssistantMessage(answerCall(), { stopReason: "toolUse" }),
      ],
    );

    const usage = outcome.state.usage.snapshot();
    expect(usage.input).toBeGreaterThan(0);
    expect(usage.output).toBeGreaterThan(0);
    expect(usage.total_tokens).toBe(usage.input + usage.output);
    expect(outcome.state.usage.messages).toBe(2);
    expect(usage.cost_usd).toBe(0);
  });

  test("maps thinking deltas without treating them as visible chat text", async () => {
    const testStore = createTestStore();
    const outcome = await runWithResponses(
      testStore,
      testStore.faux,
      agentRequest(testStore.config),
      [
        fauxAssistantMessage([fauxThinking("内部推理"), fauxText("公开回答")]),
        fauxAssistantMessage(answerCall(), { stopReason: "toolUse" }),
      ],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.events.some((event) => event.type === "thinking_delta")).toBe(true);
    expect(outcome.events.some((event) => event.type === "text_delta")).toBe(true);
  });

  test("degrades agent to json_text when tools are unsupported", async () => {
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
      agentRequest(testStore.config),
      [fauxAssistantMessage(JSON.stringify(GOOD_ANSWER))],
    );

    expect(outcome.error).toBeUndefined();
    expect(outcome.result).toMatchObject({
      kind: "text",
      degraded: "json_text",
      json_valid: null,
      agent_steps: 0,
    });
    expect(JSON.parse(outcome.result?.text ?? "")).toEqual(GOOD_ANSWER);
    expect(outcome.state.visibleOutput).toBe(true);
  });
});
