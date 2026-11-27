import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import * as runtime from "../src/api/runtime";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

const invokeMock = vi.mocked(invoke);
const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };

function enableTauri(): void {
  tauriWindow.__TAURI_INTERNALS__ = {};
}

function disableTauri(): void {
  delete tauriWindow.__TAURI_INTERNALS__;
}

beforeEach(async () => {
  vi.useRealTimers();
  vi.spyOn(console, "error").mockImplementation(() => {});
  disableTauri();
  await runtime.initRuntime();
  invokeMock.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  disableTauri();
});

describe("runtime startup handshake", () => {
  it("keeps the browser dev mode same-origin without auth headers", async () => {
    await runtime.initRuntime();
    expect(runtime.getRuntimeStatus()).toMatchObject({ desktop: false, ready: true, starting: false, error: null });
    expect(runtime.apiUrl("/api/v1/projects")).toBe("/api/v1/projects");
    expect(runtime.authHeaders()).toEqual({});
  });

  it("polls through starting and not-ready states and recovers automatically", async () => {
    vi.useFakeTimers();
    enableTauri();
    let configCalls = 0;
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "get_bootstrap_config") {
        configCalls += 1;
        if (configCalls === 1) throw "本地服务正在启动";
        if (configCalls === 2) throw "本地服务尚未就绪";
        return { base_url: "http://127.0.0.1:8765", token: "handshake-token", port: 8765 };
      }
      if (command === "get_sidecar_status") {
        return {
          ready: configCalls >= 3,
          process_alive: true,
          starting: configCalls < 3,
          error: null,
          warning: "sidecar warning",
          port: configCalls >= 3 ? 8765 : null,
        };
      }
      throw new Error(`unexpected command: ${command}`);
    });

    const init = runtime.initRuntime();
    await vi.advanceTimersByTimeAsync(500);
    await vi.advanceTimersByTimeAsync(500);
    await init;

    expect(configCalls).toBe(3);
    expect(runtime.getRuntimeStatus()).toMatchObject({
      desktop: true,
      ready: true,
      starting: false,
      error: null,
      warning: "sidecar warning",
      port: 8765,
    });
    expect(runtime.apiUrl("/api/v1/projects")).toBe("http://127.0.0.1:8765/api/v1/projects");
    expect(runtime.authHeaders()).toEqual({ "X-CoScience-Token": "handshake-token" });
  });

  it("fails immediately on a real startup error without polling again", async () => {
    enableTauri();
    let configCalls = 0;
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "get_bootstrap_config") {
        configCalls += 1;
        throw "无法读取系统钥匙串：访问被拒绝";
      }
      if (command === "get_sidecar_status") {
        return { ready: false, process_alive: false, starting: false, error: "无法读取系统钥匙串：访问被拒绝", warning: null, port: null };
      }
      throw new Error(`unexpected command: ${command}`);
    });

    await runtime.initRuntime();
    expect(configCalls).toBe(1);
    expect(runtime.getRuntimeStatus()).toMatchObject({
      desktop: true,
      ready: false,
      starting: false,
      error: "无法读取系统钥匙串：访问被拒绝",
    });

    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(configCalls).toBe(1);
  });

  it("stops after about 60 seconds with an actionable timeout message", async () => {
    vi.useFakeTimers();
    enableTauri();
    let configCalls = 0;
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "get_bootstrap_config") {
        configCalls += 1;
        throw "本地服务正在启动";
      }
      if (command === "get_sidecar_status") {
        return { ready: false, process_alive: true, starting: true, error: null, warning: null, port: null };
      }
      throw new Error(`unexpected command: ${command}`);
    });

    const init = runtime.initRuntime();
    await vi.advanceTimersByTimeAsync(60_000);
    await init;

    expect(configCalls).toBeGreaterThan(1);
    expect(runtime.getRuntimeStatus()).toMatchObject({
      desktop: true,
      ready: false,
      starting: false,
      error: "本地服务启动超时，请检查系统钥匙串或点击重试",
    });
  });

  it("reuses the same readiness wait when retrying the sidecar", async () => {
    vi.useFakeTimers();
    enableTauri();
    let retried = false;
    let configCalls = 0;
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "retry_sidecar") {
        retried = true;
        return { ready: false, process_alive: true, starting: true, error: null, warning: null, port: null };
      }
      if (command === "get_bootstrap_config") {
        configCalls += 1;
        if (configCalls === 1) throw "本地服务正在启动";
        return { base_url: "http://127.0.0.1:8766", token: "retry-token", port: 8766 };
      }
      if (command === "get_sidecar_status") {
        return { ready: false, process_alive: true, starting: true, error: null, warning: null, port: null };
      }
      throw new Error(`unexpected command: ${command}`);
    });

    const retry = runtime.retrySidecar();
    await vi.advanceTimersByTimeAsync(500);
    const result = await retry;

    expect(retried).toBe(true);
    expect(configCalls).toBe(2);
    expect(result).toMatchObject({ desktop: true, ready: true, starting: false, port: 8766 });
    expect(runtime.authHeaders()).toEqual({ "X-CoScience-Token": "retry-token" });
  });
});
