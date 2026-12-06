import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

const captured = vi.hoisted(() => ({
  handlers: null as null | {
    onEvent: (event: { id: number; type: string; payload: Record<string, unknown> }) => void;
    onReconnect?: () => void;
  },
  params: null as null | { projectId: string; cursor: number },
  onChatEvent: [] as Array<{ id: number; type: string; payload: Record<string, unknown> }>,
}));

vi.mock("../src/api/client", () => ({
  subscribeEvents: (
    params: { projectId: string; cursor: number },
    handlers: {
      onEvent: (event: { id: number; type: string; payload: Record<string, unknown> }) => void;
      onReconnect?: () => void;
    },
  ) => {
    captured.params = params;
    captured.handlers = handlers;
    return () => {};
  },
}));

import { useProjectEvents } from "../src/features/workspace/useProjectEvents";

function wrapper(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

afterEach(() => {
  sessionStorage.clear();
  captured.handlers = null;
  captured.params = null;
  captured.onChatEvent = [];
});

describe("STREAM08 project event bridge", () => {
  it("forwards chat events to the conversation state and invalidates on completion", () => {
    sessionStorage.setItem("coscience.events.prj_1", "5");
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(
      () =>
        useProjectEvents("prj_1", {
          onChatEvent: (event) => captured.onChatEvent.push(event),
        }),
      { wrapper: wrapper(client) },
    );
    expect(captured.params).toEqual({ projectId: "prj_1", cursor: 5 });

    captured.handlers?.onEvent({
      id: 6,
      type: "task.progress",
      payload: { state: "running" },
    });
    expect(captured.onChatEvent).toHaveLength(0);

    captured.handlers?.onEvent({
      id: 7,
      type: "message.delta",
      payload: {
        conversation_id: "cnv_1",
        message_id: "msg_1",
        seq: 2,
        run_id: "run_1",
        text: "第一段",
        stream_revision: 3,
      },
    });
    captured.handlers?.onEvent({
      id: 8,
      type: "message.completed",
      payload: {
        conversation_id: "cnv_1",
        message_id: "msg_1",
        seq: 2,
        run_id: "run_1",
        content: { kind: "answer", text: "完成" },
      },
    });
    captured.handlers?.onEvent({
      id: 9,
      type: "turn.cancelled",
      payload: { conversation_id: "cnv_1", message_id: "msg_1" },
    });

    expect(captured.onChatEvent.map((event) => event.type)).toEqual([
      "message.delta",
      "message.completed",
      "turn.cancelled",
    ]);
    expect(captured.onChatEvent[0].payload.text).toBe("第一段");
    expect(sessionStorage.getItem("coscience.events.prj_1")).toBe("9");
    const invalidated = invalidate.mock.calls.map(([options]) => options?.queryKey);
    expect(invalidated).toContainEqual(["messages"]);
  });
});
