import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  desktop: true,
  ready: false,
  starting: true,
  error: "本地服务正在启动" as string | null,
}));

vi.mock("../src/api/runtime", () => ({
  getRuntimeStatus: () => ({
    desktop: state.desktop,
    ready: state.ready,
    starting: state.starting,
    error: state.error,
    warning: null,
    port: null,
  }),
  retrySidecar: vi.fn(),
}));

import { SidecarBanner } from "../src/app/App";

beforeEach(() => {
  vi.useFakeTimers();
  state.desktop = true;
  state.ready = false;
  state.starting = true;
  state.error = "本地服务正在启动";
});

afterEach(() => {
  vi.useRealTimers();
});

describe("sidecar startup banner", () => {
  it("shows the starting message instead of an exit failure and disappears once ready", async () => {
    render(<SidecarBanner />);

    const banner = screen.getByTestId("sidecar-banner");
    expect(banner).toHaveTextContent("本地服务正在启动");
    expect(banner).not.toHaveTextContent("已退出");
    expect(screen.queryByRole("button", { name: "重试启动" })).not.toBeInTheDocument();

    state.ready = true;
    state.starting = false;
    state.error = null;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });

    expect(screen.queryByTestId("sidecar-banner")).not.toBeInTheDocument();
  });

  it("shows the timeout message with a retry action after startup gives up", () => {
    state.starting = false;
    state.error = "本地服务启动超时，请检查系统钥匙串或点击重试";

    render(<SidecarBanner />);

    expect(screen.getByTestId("sidecar-banner")).toHaveTextContent("本地服务启动超时，请检查系统钥匙串或点击重试");
    expect(screen.getByRole("button", { name: "重试启动" })).toBeInTheDocument();
  });
});
