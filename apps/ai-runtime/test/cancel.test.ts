import { describe, expect, test } from "bun:test";
import { fauxAssistantMessage, fauxText } from "@earendil-works/pi-ai";
import { AiRuntimeError } from "../src/errors.ts";
import type { RuntimeDeltaEvent } from "../src/requests.ts";
import { RequestState } from "../src/requests.ts";
import { runGeneration } from "../src/runtime.ts";
import {
  agentRequest,
  createTestStore,
  delay,
  makeState,
  textRequest,
} from "./helpers.ts";

function stateWith(timeoutMs: number, idleTimeoutMs: number): RequestState {
  return new RequestState({
    requestId: "air_cancel",
    stage: "chat_text",
    mode: "text",
    timeoutMs,
    idleTimeoutMs,
  });
}

describe("request cancellation and deadlines", () => {
  test("deadline aborts and maps to TIMEOUT", async () => {
    const state = stateWith(100, 5_000);
    state.startTimers();
    await delay(160);
    state.clearTimers();

    expect(state.signal.aborted).toBe(true);
    expect(state.cancelReason).toBe("deadline");
    expect(state.abortError().code).toBe("TIMEOUT");
  });

  test("idle timeout resets while provider events arrive", async () => {
    const state = stateWith(5_000, 100);
    state.startTimers();
    await delay(50);
    state.touch();
    expect(state.signal.aborted).toBe(false);
    await delay(200);
    state.clearTimers();

    expect(state.signal.aborted).toBe(true);
    expect(state.cancelReason).toBe("idle_timeout");
    expect(state.abortError().code).toBe("TIMEOUT");
  });

  test("user and shutdown cancellation map to ABORTED", () => {
    const user = stateWith(5_000, 5_000);
    user.abort("user");
    expect(user.abortError().code).toBe("ABORTED");
    expect(user.abortError().detail.cancel_reason).toBe("user");

    const shutdown = stateWith(5_000, 5_000);
    shutdown.abort("shutdown");
    expect(shutdown.abortError().code).toBe("ABORTED");
    expect(shutdown.abortError().detail.cancel_reason).toBe("shutdown");

    const deadline = stateWith(5_000, 5_000);
    deadline.abort("deadline");
    expect(deadline.abortError().code).toBe("TIMEOUT");
  });

  test("terminate is idempotent and keeps the first payload", () => {
    const state = stateWith(5_000, 5_000);
    expect(state.terminate("done", { value: 1 })).toBe(true);
    expect(state.terminate("error", { value: 2 })).toBe(false);
    expect(state.terminalKind).toBe("done");
    expect(state.terminalPayload).toEqual({ value: 1 });
  });

  test("abort stops in-flight text generation and no deltas follow", async () => {
    const testStore = createTestStore({ tokensPerSecond: 40 });
    const request = textRequest(testStore.config, { stream: true });
    const events: RuntimeDeltaEvent[] = [];
    const state = makeState(request, (event) => events.push(event));
    state.startTimers();
    testStore.faux.setResponses([
      fauxAssistantMessage(fauxText("这是一段足够长的文本，用于验证取消后不会再产生任何可见输出。".repeat(30))),
    ]);

    const promise = runGeneration(request, testStore.config, state).catch(
      (error: unknown) => error,
    );
    await delay(50);
    state.abort("user");
    const error = await promise;
    const countAfterAbort = events.length;
    await delay(120);
    state.clearTimers();

    expect((error as AiRuntimeError).code).toBe("ABORTED");
    expect(events.length).toBe(countAfterAbort);
  });

  test("reset is emitted only after visible output", () => {
    const events: RuntimeDeltaEvent[] = [];
    const state = new RequestState({
      requestId: "air_reset",
      stage: "query_rewrite",
      mode: "structured",
      timeoutMs: 5_000,
      idleTimeoutMs: 5_000,
      emit: (event) => events.push(event),
    });
    state.emitReset("correction");
    expect(events).toHaveLength(0);
    state.emitText("可见文本", 0);
    state.emitReset("correction");
    expect(events.map((event) => event.type)).toEqual(["text_delta", "reset"]);
  });

  test("agent cancellation reports ABORTED within one second", async () => {
    const testStore = createTestStore({ tokensPerSecond: 40 });
    const request = agentRequest(testStore.config);
    const state = makeState(request);
    state.startTimers();
    testStore.faux.setResponses([fauxAssistantMessage(fauxText("很长的回答。".repeat(120)))]);

    const started = Date.now();
    const promise = runGeneration(request, testStore.config, state).catch(
      (error: unknown) => error,
    );
    await delay(40);
    state.abort("user");
    const error = await promise;
    state.clearTimers();

    expect((error as AiRuntimeError).code).toBe("ABORTED");
    expect(Date.now() - started).toBeLessThan(1_000);
  });
});
