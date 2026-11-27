import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { AppShell } from "../src/features/shell/AppShell";

function json(value: unknown) {
  return new Response(JSON.stringify(value), { status: 200, headers: { "content-type": "application/json" } });
}

afterEach(() => vi.restoreAllMocks());

describe("确认版应用外壳", () => {
  it("使用项目工作区导航和项目对话树而不是旧顶栏", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/projects/feedback")) {
        return json({ id: "feedback", name: "反馈机制文献综述", research_direction: "反馈", research_question: "反馈如何影响学习", purpose: "综述", status: "active", documents: [{ id: "doc-1" }] });
      }
      if (url.includes("/api/v1/projects") && !url.includes("/conversations")) {
        return json({ items: [{ id: "feedback", name: "反馈机制文献综述", research_direction: "反馈", research_question: "反馈如何影响学习", purpose: "综述", status: "active" }] });
      }
      if (url.includes("/api/v1/conversations") && !url.includes("/messages") && !url.includes("/turns")) {
        return json({ items: [
          { id: "conv-1", title: "反馈层级与认知负荷", project_id: "feedback", updated_at: "2026-11-25T10:00:00Z", has_messages: true },
          { id: "conv-empty", title: "新任务", project_id: "feedback", updated_at: "2026-11-25T11:00:00Z", has_messages: false },
        ] });
      }
      if (url.includes("/messages") || url.includes("/turns")) return json({ items: [] });
      if (url.includes("/api/v1/settings")) return json({ mode: "mock", llm_model: "coscience-mock-1" });
      return json({ errors: {} });
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ChatProvider>
          <MemoryRouter initialEntries={["/p/feedback/overview"]}>
            <AppShell><div>实际项目内容</div></AppShell>
          </MemoryRouter>
        </ChatProvider>
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("button", { name: "新任务" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "项目管理" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "概览" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "观点矩阵" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "证据与笔记" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "我的疑问" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "阅读" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "反馈层级与认知负荷" })).toBeInTheDocument();
    expect(screen.getByTitle("反馈机制文献综述")).toBeInTheDocument();
    expect(screen.getByText("实际项目内容")).toBeInTheDocument();
    expect(document.querySelector(".topbar")).toBeNull();
    expect(document.querySelector(".rail")).toBeNull();
    expect(document.querySelector("aside.app-sidebar")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "新任务", description: "新任务" })).not.toBeInTheDocument();
  });
});
