import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { useHealthStore } from "../src/stores/health";
import { useHealthMonitor } from "../src/features/health/useHealthMonitor";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("../src/api/runtime", () => ({
  getRuntimeStatus: () => ({ desktop: true, ready: false, starting: true, error: "本地服务正在启动", warning: null, port: null }),
  retrySidecar: vi.fn(),
}));

const invokeMock = vi.mocked(invoke);

beforeEach(() => {
  invokeMock.mockReset();
  useHealthStore.getState().clear();
});

afterEach(() => {
  vi.useRealTimers();
  useHealthStore.getState().clear();
});

describe("health monitor during sidecar startup", () => {
  it("does not report the service as exited while the sidecar is starting", async () => {
    invokeMock.mockResolvedValue({ ready: false, process_alive: true, starting: true, error: null, warning: null, port: null });

    renderHook(() => useHealthMonitor());

    await waitFor(() => expect(invokeMock).toHaveBeenCalledWith("get_sidecar_status"));
    expect(useHealthStore.getState().degraded).toBe(false);
  });

  it("keeps polling and still degrades on a real exit after startup completes", async () => {
    vi.useFakeTimers();
    invokeMock
      .mockResolvedValueOnce({ ready: false, process_alive: true, starting: true, error: null, warning: null, port: null })
      .mockResolvedValue({ ready: false, process_alive: false, starting: false, error: "本地服务已退出", warning: null, port: null });

    renderHook(() => useHealthMonitor());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(invokeMock).toHaveBeenCalledTimes(1);
    expect(useHealthStore.getState().degraded).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(invokeMock).toHaveBeenCalledTimes(2);
    expect(useHealthStore.getState().degraded).toBe(true);
    expect(useHealthStore.getState().reason).toBe("本地服务已退出");
  });
});
