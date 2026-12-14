import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { ModelSelector } from "../src/features/models/ModelSelector";
import { reloadRuntime } from "../src/api/runtime";

const runtimeMock = vi.hoisted(() => ({
  status: {
    desktop: true,
    ready: true,
    starting: false,
    error: null as string | null,
    warning: null as string | null,
    port: 8765 as number | null,
  },
}));

const apiMock = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/api/runtime", () => ({
  getRuntimeStatus: () => runtimeMock.status,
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
    {
      id: "openai",
      name: "OpenAI 官方",
      protocol: "openai-responses",
      base_url: "https://api.openai.com/v1",
      headers: "{}",
      reasoning_effort: "low",
      models: [{ id: "gpt-5.4", context: 1000000, display_name: "GPT-5.4" }],
      key_configured: false,
      active: false,
    },
    {
      id: "mock",
      name: "Mock 模式",
      protocol: "openai-chat",
      base_url: "http://127.0.0.1",
      headers: "{}",
      reasoning_effort: "",
      models: [{ id: "coscience-mock-1", context: 128000, display_name: "Mock 演示模型" }],
      key_configured: true,
      active: false,
    },
  ],
  active_provider_id: "deepseek",
  active_model_id: "deepseek-flash",
  mode: "live",
};

describe("模型热切换", () => {
  beforeEach(() => {
    runtimeMock.status = { desktop: true, ready: true, starting: false, error: null, warning: null, port: 8765 };
    vi.mocked(invoke).mockClear();
    apiMock.get.mockReset();
    apiMock.get.mockResolvedValue({
      mode: "mock",
      llm_model: "coscience-mock-1",
      llm_base_url: "http://127.0.0.1:8765/mock/v1",
      base_url_host: "127.0.0.1:8765",
      key_configured: false,
    });
    vi.mocked(invoke).mockImplementation(async (command) => {
      if (command === "get_model_providers") return structuredClone(providerView);
      if (command === "save_model_provider") {
        return { ready: true, process_alive: true, starting: false, error: null, warning: null, port: 8765 };
      }
      throw new Error(`Unexpected command: ${command}`);
    });
    vi.mocked(reloadRuntime).mockClear();
  });

  afterEach(() => vi.restoreAllMocks());

  it("点击菜单项直接切换模型并局部更新标签，不重启运行时", async () => {
    const user = userEvent.setup();
    render(<ModelSelector />);

    const modelTrigger = await screen.findByRole("button", { name: "选择模型" });
    const effortTrigger = screen.getByRole("button", { name: "选择思考强度" });
    expect(modelTrigger).toHaveTextContent("DeepSeek V4.1 Flash");
    expect(effortTrigger).toHaveTextContent("Low");

    await user.click(modelTrigger);
    const menu = screen.getByRole("menu", { name: "选择模型" });
    expect(menu.querySelectorAll("select")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: "应用" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("menuitemradio", { name: /DeepSeek V4 Pro/ }));

    expect(vi.mocked(invoke)).toHaveBeenCalledWith(
      "save_model_provider",
      expect.objectContaining({
        payload: expect.objectContaining({ active_model_id: "deepseek-v4-pro", api_key: null }),
      }),
    );
    expect(vi.mocked(reloadRuntime)).not.toHaveBeenCalled();
    expect(modelTrigger).toHaveTextContent("DeepSeek V4 Pro");
    expect(screen.queryByRole("menu", { name: "选择模型" })).not.toBeInTheDocument();
  });

  it("统一展示 Low / High / Max 思考强度（无默认挡位），并在失败时保留错误提示", async () => {
    const user = userEvent.setup();
    render(<ModelSelector />);

    const effortTrigger = await screen.findByRole("button", { name: "选择思考强度" });
    await user.click(effortTrigger);
    expect(screen.getByRole("menu", { name: "思考强度" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitemradio", { name: /默认/ })).not.toBeInTheDocument();
    expect(screen.getByRole("menuitemradio", { name: /^Low/ })).toBeInTheDocument();
    expect(screen.getByRole("menuitemradio", { name: /^High/ })).toBeInTheDocument();
    expect(screen.getByRole("menuitemradio", { name: /^Max/ })).toBeInTheDocument();

    await user.click(screen.getByRole("menuitemradio", { name: /^High/ }));
    expect(vi.mocked(invoke)).toHaveBeenCalledWith(
      "save_model_provider",
      expect.objectContaining({
        payload: expect.objectContaining({
          active_model_id: "deepseek-flash",
          provider: expect.objectContaining({ id: "deepseek", reasoning_effort: "high" }),
        }),
      }),
    );
    expect(effortTrigger).toHaveTextContent("High");
    expect(screen.queryByRole("menu", { name: "思考强度" })).not.toBeInTheDocument();

    // Failure keeps popover open and shows alert
    vi.mocked(invoke).mockImplementationOnce(async () => ({
      ready: false,
      process_alive: true,
      error: "API Key 未配置",
      warning: null,
      port: 8765,
    }));
    await user.click(screen.getByRole("button", { name: "选择模型" }));
    expect(screen.getByText("未配置密钥")).toBeInTheDocument();
    await user.click(screen.getByRole("menuitemradio", { name: /GPT-5\.4/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("API Key 未配置");
    expect(screen.getByRole("menu", { name: "选择模型" })).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu", { name: "选择模型" })).not.toBeInTheDocument());
  });

  it("切换到 Mock 模式后禁用思考强度按钮", async () => {
    const user = userEvent.setup();
    render(<ModelSelector />);

    const modelTrigger = await screen.findByRole("button", { name: "选择模型" });
    await user.click(modelTrigger);
    await user.click(screen.getByRole("menuitemradio", { name: /Mock 演示模型/ }));

    expect(modelTrigger).toHaveTextContent("Mock 演示模型");
    expect(screen.getByRole("button", { name: "选择思考强度" })).toBeDisabled();
  });

  it("非桌面模式绑定真实 sidecar Mock 配置并只读展示，不伪造已配置供应商", async () => {
    runtimeMock.status = { desktop: false, ready: true, starting: false, error: null, warning: null, port: null };
    const user = userEvent.setup();
    render(<ModelSelector />);

    const modelTrigger = await screen.findByRole("button", { name: "选择模型" });
    const effortTrigger = screen.getByRole("button", { name: "选择思考强度" });
    expect(modelTrigger).toHaveTextContent("Mock · coscience-mock-1");
    expect(modelTrigger).not.toHaveTextContent("DeepSeek V4.1 Flash");
    expect(effortTrigger).toBeDisabled();
    expect(effortTrigger).toHaveTextContent("只读");

    await user.click(modelTrigger);
    const menu = screen.getByRole("menu", { name: "当前模型（只读）" });
    expect(menu).toHaveTextContent("浏览器只读");
    expect(menu).toHaveTextContent("coscience-mock-1");
    expect(menu).toHaveTextContent("127.0.0.1:8765");
    expect(screen.queryByText("DeepSeek V4.1 Flash")).not.toBeInTheDocument();
    expect(screen.queryByText("未配置密钥")).not.toBeInTheDocument();
    expect(screen.queryByRole("menuitemradio")).not.toBeInTheDocument();
    expect(vi.mocked(invoke)).not.toHaveBeenCalled();
  });

  it("非桌面模式 live 配置展示真实模型而不是预设供应商", async () => {
    runtimeMock.status = { desktop: false, ready: true, starting: false, error: null, warning: null, port: null };
    apiMock.get.mockResolvedValueOnce({
      mode: "live",
      llm_model: "gpt-5.4",
      llm_base_url: "https://api.openai.com/v1",
      base_url_host: "api.openai.com",
      key_configured: true,
    });
    render(<ModelSelector />);

    const modelTrigger = await screen.findByRole("button", { name: "选择模型" });
    expect(modelTrigger).toHaveTextContent("Live · gpt-5.4");
    expect(modelTrigger).not.toHaveTextContent("DeepSeek");
  });
});
