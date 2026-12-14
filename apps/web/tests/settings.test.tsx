import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SettingsPage } from "../src/features/settings/SettingsPage";

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("SettingsPage (browser mode)", () => {
  it("explains env-var configuration and never offers a key input in the browser", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/settings")) {
        return new Response(
          JSON.stringify({
            mode: "mock",
            live_configured: false,
            key_configured: false,
            model_id: "coscience-mock-1",
            llm_model: "coscience-mock-1",
            llm_base_url: "http://127.0.0.1:8765/mock/v1",
            base_url_host: "127.0.0.1:8765",
            max_concurrency: 4,
            data_dir: "/tmp/coscience",
            parser: "pdfplumber",
            transmission: "本地处理",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ errors: { EVIDENCE_QUOTE_NOT_FOUND: { message: "x" } } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    const { container } = renderPage();
    expect(await screen.findByText(/浏览器开发模式不提供密钥输入/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "账户" })).not.toBeInTheDocument();
    expect(screen.queryByText("错误码与恢复动作")).not.toBeInTheDocument();
    expect(screen.queryByText("PDF 解析器")).not.toBeInTheDocument();
    expect(screen.queryByText("模型并发上限")).not.toBeInTheDocument();
    expect(screen.queryByText("传输范围")).not.toBeInTheDocument();
    expect(container.querySelector('input[type="password"]')).toBeNull();
    expect(container.textContent).not.toMatch(/sk-[A-Za-z0-9]{8,}/);

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "归档与恢复" }));
    expect(await screen.findByText("从项目归档恢复")).toBeVisible();
  });
});
