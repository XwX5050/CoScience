import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { SettingsPage } from "../src/features/settings/SettingsPage";
import { reloadRuntime } from "../src/api/runtime";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("../src/api/runtime", () => ({
  getRuntimeStatus: () => ({ desktop: true, ready: true, error: null, warning: null, port: 8765 }),
  reloadRuntime: vi.fn().mockResolvedValue({ desktop: true, ready: true }),
}));

const models = {
  mock: [{ id: "coscience-mock-1", context: 200000, display_name: "CoScience Mock" }],
  coding: [
    { id: "k3.1-pro", context: 1048576, display_name: "Kimi K3.1 Pro" },
    { id: "k3.1-pro-highspeed", context: 1048576, display_name: "Kimi K3.1 Pro Highspeed" },
    { id: "k3", context: 262144, display_name: "Kimi K3" },
    { id: "k3-256k", context: 262144, display_name: "Kimi K3 256K" },
    { id: "kimi-for-coding", context: 262144, display_name: "Kimi for Coding" },
    { id: "kimi-for-coding-highspeed", context: 262144, display_name: "Kimi for Coding Highspeed" },
  ],
  deepseek: [
    { id: "deepseek-flash", context: 1000000, display_name: "DeepSeek V4.1 Flash" },
    { id: "deepseek-v4-pro", context: 1000000, display_name: "DeepSeek V4 Pro" },
  ],
  opencode: [{ id: "deepseek-v4.1-flash", context: 1000000, display_name: "DeepSeek V4.1 Flash" }],
};

function provider(id: string, name: string, base_url: string, providerModels: unknown[] = []) {
  return {
    id,
    name,
    protocol: "openai-chat",
    base_url,
    headers: id === "opencode-go" ? '{"x-opencode-session":"{env:OPENCODE_SESSION_ID}"}' : "{}",
    reasoning_effort: "",
    models: providerModels,
    key_configured: false,
    active: id === "mock",
  };
}

const providerView = {
  providers: [
    provider("mock", "CoScience Mock", "http://127.0.0.1:8765/mock/v1", models.mock),
    provider("kimi-platform", "Kimi 官方 API", "https://api.moonshot.cn/v1"),
    provider("kimi-code", "Kimi Coding Plan", "https://api.kimi.com/coding/v1", models.coding),
    provider("deepseek", "DeepSeek 官方", "https://api.deepseek.com", models.deepseek),
    provider("opencode-go", "OpenCode Go", "https://opencode.ai/inference/go/openai/v1", models.opencode),
  ],
  active_provider_id: "mock",
  active_model_id: "coscience-mock-1",
  mode: "mock",
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(invoke).mockImplementation(async (command) => {
    if (command === "get_model_providers") return providerView;
    if (command === "save_model_provider" || command === "delete_model_provider") {
      return { ready: true, process_alive: true, hot_applied: true, error: null, warning: null, port: 8765 };
    }
    throw new Error(`Unexpected command: ${command}`);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = String(input);
    if (url.includes("/api/v1/settings")) {
      return new Response(JSON.stringify({ mode: "mock", llm_model: "coscience-mock-1", llm_base_url: "http://127.0.0.1:8765/mock/v1", max_concurrency: 4, data_dir: "/tmp/coscience", parser: "pdfplumber", transmission: "本地处理" }), { status: 200, headers: { "content-type": "application/json" } });
    }
    return new Response(JSON.stringify({ errors: {} }), { status: 200, headers: { "content-type": "application/json" } });
  });
});

afterEach(() => vi.restoreAllMocks());

describe("桌面模型供应商设置", () => {
  it("只显示现有设置分类和单一平铺供应商列表", async () => {
    renderPage();
    expect(await screen.findByText("Kimi 官方 API")).toBeInTheDocument();
    expect(screen.getByText("Kimi Coding Plan")).toBeInTheDocument();
    expect(document.querySelectorAll('[data-testid^="provider-card-"]')).toHaveLength(5);
    expect(document.querySelectorAll(".provider-card-list")).toHaveLength(1);
    expect(screen.queryByText("OAuth")).not.toBeInTheDocument();
    expect(screen.queryByText("Kimi 订阅")).not.toBeInTheDocument();
    expect(screen.queryByText("自定义供应商")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "通用" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "账户" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "快捷键" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "关于" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "浏览器" })).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "通用" }));
    expect(screen.getByRole("group", { name: "外观主题" })).toBeInTheDocument();
    expect(screen.queryByText("PDF 解析器")).not.toBeInTheDocument();
    expect(screen.queryByText("模型并发上限")).not.toBeInTheDocument();
    expect(screen.queryByText("传输范围")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "关于" }));
    expect(screen.queryByText("错误码与恢复动作")).not.toBeInTheDocument();
  });

  it("打开 OpenCode Go 显示真实地址、模型和会话请求头", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("provider-card-opencode-go"));
    expect(screen.getByDisplayValue("OpenCode Go")).toBeInTheDocument();
    expect(screen.getByDisplayValue("https://opencode.ai/inference/go/openai/v1")).toBeInTheDocument();
    expect(screen.getByDisplayValue("deepseek-v4.1-flash")).toBeInTheDocument();
    expect(screen.getByDisplayValue("1000000")).toBeInTheDocument();
    await user.click(screen.getByText("OpenCode 请求头与动态值"));
    expect(screen.getByDisplayValue('{"x-opencode-session":"{env:OPENCODE_SESSION_ID}"}')).toBeInTheDocument();
  });

  it("新增供应商时区分 Kimi 两个预设并联动协议地址", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "添加供应商" }));
    const preset = screen.getByLabelText("服务预设");
    await user.selectOptions(preset, "kimi-platform");
    expect(screen.getByLabelText("Base URL *")).toHaveValue("https://api.moonshot.cn/v1");
    await user.selectOptions(preset, "kimi-code");
    expect(screen.getByLabelText("Base URL *")).toHaveValue("https://api.kimi.com/coding/v1");
    await user.selectOptions(screen.getByLabelText("API 协议 *"), "anthropic");
    expect(screen.getByLabelText("Base URL *")).toHaveValue("https://api.kimi.com/coding/");
  });

  it("保存新增模型和密钥只通过一次 Tauri 载荷传递", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("provider-card-opencode-go"));
    await user.click(screen.getByRole("button", { name: "添加模型" }));
    const rows = document.querySelectorAll("[data-model-row]");
    const added = rows[rows.length - 1];
    await user.type(within(added as HTMLElement).getByLabelText("模型 ID"), "research-model");
    const context = within(added as HTMLElement).getByLabelText("上下文长度");
    await user.clear(context);
    await user.type(context, "128000");
    await user.type(screen.getByLabelText("API Key *"), "secret-key");
    await user.click(screen.getByRole("button", { name: "保存并使用" }));
    expect(vi.mocked(invoke)).toHaveBeenCalledWith("save_model_provider", expect.objectContaining({
      payload: expect.objectContaining({
        active_model_id: "deepseek-v4.1-flash",
        api_key: "secret-key",
        provider: expect.objectContaining({
          id: "opencode-go",
          models: expect.arrayContaining([expect.objectContaining({ id: "research-model", context: 128000 })]),
        }),
      }),
    }));
    expect(localStorage.getItem("apiKey")).toBeNull();
    expect(document.body.textContent).not.toContain("secret-key");
    expect(await screen.findByText(/无需重启/)).toBeInTheDocument();
    expect(vi.mocked(reloadRuntime)).not.toHaveBeenCalled();
  });

  it("回退重启时不会误报无需重启", async () => {
    const user = userEvent.setup();
    vi.mocked(invoke).mockImplementation(async (command) => {
      if (command === "get_model_providers") return providerView;
      if (command === "save_model_provider") {
        return { ready: true, process_alive: true, hot_applied: false, error: null, warning: null, port: 8765 };
      }
      throw new Error(`Unexpected command: ${command}`);
    });
    renderPage();
    await user.click(await screen.findByTestId("provider-card-mock"));
    await user.click(screen.getByRole("button", { name: "保存并使用" }));
    expect(await screen.findByText(/本地服务已重启/)).toBeInTheDocument();
    expect(screen.queryByText(/无需重启/)).not.toBeInTheDocument();
  });

  it("删除供应商需要连续两次确认", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByTestId("provider-card-deepseek"));
    const remove = screen.getByRole("button", { name: "删除供应商" });
    await user.click(remove);
    expect(vi.mocked(invoke)).not.toHaveBeenCalledWith("delete_model_provider", expect.anything());
    await user.click(screen.getByRole("button", { name: "确认删除" }));
    expect(vi.mocked(invoke)).toHaveBeenCalledWith("delete_model_provider", { payload: { provider_id: "deepseek" } });
  });
});
