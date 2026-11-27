import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

const captured = vi.hoisted(() => ({ handlers: null as null | { onEvent: (event: unknown) => void; onReconnect?: () => void }, params: null as null | { projectId: string; cursor: number } }));

vi.mock("../src/api/client", () => ({
  subscribeEvents: (params: { projectId: string; cursor: number }, handlers: { onEvent: (event: unknown) => void; onReconnect?: () => void }) => {
    captured.params = params;
    captured.handlers = handlers;
    return () => {};
  },
}));

import { useProjectEvents } from "../src/features/workspace/useProjectEvents";

function wrapper(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

afterEach(() => {
  sessionStorage.clear();
  captured.handlers = null;
  captured.params = null;
});

describe("useProjectEvents", () => {
  it("resumes from the persisted cursor and stores new seqs", () => {
    sessionStorage.setItem("coscience.events.prj_1", "7");
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useProjectEvents("prj_1"), { wrapper: wrapper(client) });
    expect(captured.params).toEqual({ projectId: "prj_1", cursor: 7 });

    captured.handlers?.onEvent({ id: 8, type: "task.finished", payload: {} });
    expect(sessionStorage.getItem("coscience.events.prj_1")).toBe("8");
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["tasks", "prj_1"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["project", "prj_1"] });
  });

  it("refreshes the open PDF page on document.parsed without refreshing it on progress", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useProjectEvents("prj_3"), { wrapper: wrapper(client) });

    captured.handlers?.onEvent({ id: 11, type: "task.progress", payload: {} });
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["page"] });

    invalidate.mockClear();
    captured.handlers?.onEvent({ id: 12, type: "document.parsed", payload: { document_id: "doc_1" } });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["page"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["document"] });
  });

  it("refreshes the PDF page when a parse task finishes or after reconnect", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useProjectEvents("prj_4"), { wrapper: wrapper(client) });
    captured.handlers?.onEvent({ id: 21, type: "task.finished", payload: {} });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["page"] });
    invalidate.mockClear();
    captured.handlers?.onReconnect?.();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["page"] });
  });

  it("reconciles snapshots after a reconnect, not by polling", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useProjectEvents("prj_2"), { wrapper: wrapper(client) });
    captured.handlers?.onReconnect?.();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["bootstrap"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["tasks", "prj_2"] });
  });
});
