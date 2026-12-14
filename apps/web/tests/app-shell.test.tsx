import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { AppShell } from "../src/features/shell/AppShell";
import { useUiStore } from "../src/stores/ui";

function json(value: unknown) {
  return new Response(JSON.stringify(value), { status: 200, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  useUiStore.setState({ activeProjectId: null, toasts: [] });
});

afterEach(() => vi.restoreAllMocks());

function mockAppFetch(extraConversations: Array<{ id: string; title: string; project_id: string | null; updated_at: string; has_messages: boolean }> = []) {
  const baseConversations = [
    { id: "conv-1", title: "反馈层级与认知负荷", project_id: "feedback", updated_at: "2026-11-25T10:00:00Z", has_messages: true },
    { id: "conv-empty", title: "新任务", project_id: "feedback", updated_at: "2026-11-25T11:00:00Z", has_messages: false },
    ...extraConversations,
  ];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = String(input);
    if (url.includes("/api/v1/projects/feedback")) {
      return json({ id: "feedback", name: "反馈机制文献综述", research_direction: "反馈", research_question: "反馈如何影响学习", purpose: "综述", status: "active", documents: [{ id: "doc-1" }] });
    }
    if (url.includes("/api/v1/projects") && !url.includes("/conversations")) {
      return json({ items: [{ id: "feedback", name: "反馈机制文献综述", research_direction: "反馈", research_question: "反馈如何影响学习", purpose: "综述", status: "active" }] });
    }
    if (url.includes("/api/v1/conversations") && !url.includes("/messages") && !url.includes("/turns")) {
      return json({ items: baseConversations });
    }
    if (url.includes("/messages") || url.includes("/turns")) return json({ items: [] });
    if (url.includes("/api/v1/settings")) return json({ mode: "mock", llm_model: "coscience-mock-1" });
    return json({ errors: {} });
  });
}

function renderShell(initialEntry = "/p/feedback/overview") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ChatProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <AppShell><div>实际项目内容</div></AppShell>
        </MemoryRouter>
      </ChatProvider>
    </QueryClientProvider>,
  );
}

describe("确认版应用外壳", () => {
  it("使用双列 Codex 侧边栏区分二级界面图标栏和项目对话树", async () => {
    mockAppFetch();
    renderShell();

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
    expect(document.querySelector(".brand-glyph")).toBeNull();
    expect(document.querySelector(".activity-avatar")).toBeNull();
    expect(screen.queryByText("本地工作区")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建项目" })).toBeInTheDocument();

    const sidebar = document.querySelector("aside.app-sidebar");
    const activityBar = document.querySelector("nav.sidebar-activity-bar");
    const panel = document.querySelector(".sidebar-panel");
    expect(sidebar).not.toBeNull();
    expect(activityBar).not.toBeNull();
    expect(panel).not.toBeNull();
    expect(activityBar?.contains(screen.getByRole("link", { name: "概览" }))).toBe(true);
    expect(activityBar?.contains(screen.getByRole("link", { name: "项目管理" }))).toBe(true);
    expect(panel?.contains(screen.getByRole("button", { name: "反馈层级与认知负荷" }))).toBe(true);
    expect(screen.queryByRole("button", { name: "新任务", description: "新任务" })).not.toBeInTheDocument();
  });

  it("支持打开更多研究工具浮层、收起主侧栏并按 5 条折叠超长对话列表", async () => {
    const user = userEvent.setup();
    const extra = Array.from({ length: 6 }, (_, idx) => ({
      id: `conv-extra-${idx}`,
      title: `额外对话 ${idx + 1}`,
      project_id: "feedback",
      updated_at: "2026-11-25T09:00:00Z",
      has_messages: true,
    }));
    mockAppFetch(extra);
    renderShell();

    expect(await screen.findByRole("button", { name: "反馈层级与认知负荷" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "额外对话 6" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /展开显示/ }));
    expect(screen.getByRole("button", { name: "额外对话 6" })).toBeInTheDocument();

    // More research tools popover
    await user.click(screen.getByRole("button", { name: "更多研究工具" }));
    const menu = screen.getByRole("menu", { name: "更多研究工具" });
    expect(menu).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "研究材料" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "任务" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "项目设置" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu", { name: "更多研究工具" })).not.toBeInTheDocument());

    // Collapse main panel while keeping toggle button fixed at top of activity bar
    const activityBar = document.querySelector("nav.sidebar-activity-bar");
    const collapseBtn = screen.getByRole("button", { name: "收起侧边栏" });
    expect(activityBar?.contains(collapseBtn)).toBe(true);
    await user.click(collapseBtn);
    expect(document.querySelector(".app-shell-v2.sidebar-collapsed")).not.toBeNull();
    const expandBtn = screen.getByRole("button", { name: "展开侧边栏" });
    expect(expandBtn).toBe(collapseBtn);
    expect(activityBar?.contains(expandBtn)).toBe(true);
    expect(screen.getByRole("link", { name: "概览" })).toBeInTheDocument();
    await user.click(expandBtn);
    expect(document.querySelector(".app-shell-v2.sidebar-collapsed")).toBeNull();
  });

  it("在没有项目时依然展示二级界面图标，并在点击时提示先创建或选择项目", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/projects")) return json({ items: [] });
      if (url.includes("/api/v1/conversations") && !url.includes("/messages") && !url.includes("/turns")) {
        return json({ items: [{ id: "cnv_1", title: "新任务", project_id: null, updated_at: "2026-12-13T10:00:00Z", has_messages: false }] });
      }
      if (url.includes("/messages") || url.includes("/turns")) return json({ items: [] });
      return json({ errors: {} });
    });

    renderShell("/home");
    const activityBar = document.querySelector("nav.sidebar-activity-bar");
    expect(await screen.findByRole("button", { name: "概览" })).toBeInTheDocument();
    expect(activityBar?.contains(screen.getByRole("button", { name: "概览" }))).toBe(true);
    expect(screen.getByRole("button", { name: "观点矩阵" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "证据与笔记" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "我的疑问" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "阅读" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "更多研究工具" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "观点矩阵" }));
    expect(useUiStore.getState().toasts.at(-1)?.message).toContain("观点矩阵");
  });

  it("在侧边栏隐藏没有未归档活跃对话的项目", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/v1/projects/feedback")) {
        return json({ id: "feedback", name: "活跃项目", research_direction: "", research_question: "", purpose: "", status: "active", documents: [] });
      }
      if (url.includes("/api/v1/projects") && !url.includes("/conversations")) {
        return json({
          items: [
            { id: "feedback", name: "活跃项目", research_direction: "", research_question: "", purpose: "", status: "active" },
            { id: "empty-proj", name: "空项目", research_direction: "", research_question: "", purpose: "", status: "active" },
            { id: "archived-proj", name: "仅归档对话项目", research_direction: "", research_question: "", purpose: "", status: "active" },
          ],
        });
      }
      if (url.includes("/api/v1/conversations") && !url.includes("/messages") && !url.includes("/turns")) {
        return json({
          items: [
            { id: "c1", title: "有效研究对话", project_id: "feedback", updated_at: "2026-12-13T10:00:00Z", has_messages: true },
            { id: "c2", title: "空白草稿", project_id: "empty-proj", updated_at: "2026-12-13T10:00:00Z", has_messages: false },
            { id: "c3", title: "已归档对话", project_id: "archived-proj", updated_at: "2026-12-13T10:00:00Z", has_messages: true, archived: true },
          ],
        });
      }
      if (url.includes("/messages") || url.includes("/turns")) return json({ items: [] });
      return json({ errors: {} });
    });

    renderShell("/p/feedback/overview");
    expect(await screen.findByRole("button", { name: "有效研究对话" })).toBeInTheDocument();
    expect(screen.getByTitle("活跃项目")).toBeInTheDocument();
    expect(screen.queryByTitle("空项目")).not.toBeInTheDocument();
    expect(screen.queryByTitle("仅归档对话项目")).not.toBeInTheDocument();
    expect(screen.queryByText("暂无对话")).not.toBeInTheDocument();
  });
});
