import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useHealthStore } from "../src/stores/health";
import { useHealthMonitor } from "../src/features/health/useHealthMonitor";

afterEach(() => {
  vi.restoreAllMocks();
  useHealthStore.getState().clear();
});

describe("service health", () => {
  it("marks and clears the degraded state", () => {
    useHealthStore.getState().markDegraded("down");
    expect(useHealthStore.getState().degraded).toBe(true);
    expect(useHealthStore.getState().reason).toBe("down");
    useHealthStore.getState().clear();
    expect(useHealthStore.getState().degraded).toBe(false);
  });

  it("detects an API outage after startup and clears when it recovers", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new Error("connection refused"));
    renderHook(() => useHealthMonitor());
    await waitFor(() => expect(useHealthStore.getState().degraded).toBe(true));
    fetchMock.mockResolvedValue(new Response('{"status":"ok"}', { status: 200 }));
    await waitFor(() => expect(useHealthStore.getState().degraded).toBe(false), { timeout: 7000 });
  }, 10000);
});
