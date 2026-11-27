import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { ModelSelector } from "../src/features/models/ModelSelector";
import { reloadRuntime } from "../src/api/runtime";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("../src/api/runtime", () => ({
  getRuntimeStatus: () => ({ desktop: true, ready: true, starting: false, error: null, warning: null, port: 8765 }),
  reloadRuntime: vi.fn().mockResolvedValue({ desktop: true, ready: true }),
}));

const providerView = {
  providers: [
    {
      id: "deepseek",
      name: "DeepSeek 官方",
      protocol: "openai-chat",
      base_url: "https://api.deepseek.com",
      headers: "{}",
      reasoning_effort: "",
      models: [
        { id: "deepseek-flash", context: 1000000, display_name: "DeepSeek V4.1 Flash" },
        { id: "deepseek-v4-pro", context: 1000000, display_name: "DeepSeek V4 Pro" },
      ],
      key_configured: true,
      active: true,
    },
  ],
  active_provider_id: "deepseek",
  active_model_id: "deepseek-flash",
  mode: "live",
};

describe("模型热切换", () => {
  beforeEach(() => {
    vi.mocked(invoke).mockImplementation(async (command) => {
      if (command === "get_model_providers") return providerView;
      if (command === "save_model_provider") {
        return { ready: true, process_alive: true, starting: false, error: null, warning: null, port: 8765 };
      }
      throw new Error(`Unexpected command: ${command}`);
    });
    vi.mocked(reloadRuntime).mockClear();
  });

  afterEach(() => vi.restoreAllMocks());

  it("应用新模型后局部更新标签且不重启运行时或刷新页面", async () => {
    const user = userEvent.setup();
    render(<ModelSelector />);
    const trigger = await screen.findByRole("button", { name: "选择模型与思考强度" });
    expect(trigger).toHaveTextContent("DeepSeek V4.1 Flash · 默认");
    await user.click(trigger);
    await user.selectOptions(screen.getByLabelText("模型"), "deepseek-v4-pro");
    await user.click(screen.getByRole("button", { name: "应用" }));

    expect(vi.mocked(invoke)).toHaveBeenCalledWith("save_model_provider", expect.objectContaining({
      payload: expect.objectContaining({ active_model_id: "deepseek-v4-pro", api_key: null }),
    }));
    expect(vi.mocked(reloadRuntime)).not.toHaveBeenCalled();
    expect(trigger).toHaveTextContent("DeepSeek V4 Pro · 默认");
  });
});
