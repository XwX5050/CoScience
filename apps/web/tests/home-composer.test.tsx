import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastHost } from "../src/components/ToastHost";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { HomePage } from "../src/features/home/HomePage";
import { useUiStore } from "../src/stores/ui";

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  postForm: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../src/api/client", () => ({
  api: apiMock,
  subscribeEvents: () => () => {},
}));

beforeEach(() => {
  useUiStore.setState({ activeProjectId: null, draft: "", toasts: [] });
  for (const method of Object.values(apiMock)) method.mockReset();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/bootstrap") {
      return {
        model_mode: "mock",
        live_configured: false,
        parser_version: "1",
        recent_project: { id: "prj_1", name: "本地第一次测试" },
        recent_conversation: null,
        last_message_preview: null,
        unfinished_tasks: [],
        recent_documents: [],
        errors: {},
        server_time: "2026-12-13T10:00:00Z",
      };
    }
    if (path === "/api/v1/projects") {
      return {
        items: [
          { id: "prj_1", name: "本地第一次测试" },
          { id: "prj_2", name: "本地第三次测试" },
        ],
      };
    }
    if (path === "/api/v1/conversations") {
      return {
        items: [{ id: "cnv_1", title: "新任务", project_id: null, updated_at: "2026-12-13T10:00:00Z", has_messages: false }],
      };
    }
    if (path === "/api/v1/settings") {
      return {
        mode: "mock",
        llm_model: "coscience-mock-1",
        llm_base_url: "http://127.0.0.1:8765/mock/v1",
        base_url_host: "127.0.0.1:8765",
        key_configured: false,
      };
    }
    if (path.includes("/turns?status=running")) return { items: [] };
    if (path.includes("/messages")) return { items: [], has_more: false, next_before_seq: null };
    throw new Error(`unexpected GET: ${path}`);
  });
});

afterEach(() => vi.restoreAllMocks());

function renderHome() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ChatProvider>
        <MemoryRouter initialEntries={["/home"]}>
          <HomePage />
        </MemoryRouter>
      </ChatProvider>
    </QueryClientProvider>,
  );
}

describe("HomePage layered composer and secondary cards", () => {
  it("switches project via the layered context tray popover and updates shared UI store", async () => {
    const user = userEvent.setup();
    renderHome();

    const switcher = await screen.findByRole("button", { name: "切换项目空间" });
    expect(switcher).toHaveTextContent("本地第一次测试");

    await user.click(switcher);
    expect(screen.getByRole("menu", { name: "切换项目空间" })).toBeInTheDocument();

    await user.click(screen.getByRole("menuitemradio", { name: "本地第三次测试" }));
    expect(switcher).toHaveTextContent("本地第三次测试");
    expect(useUiStore.getState().activeProjectId).toBe("prj_2");
    expect(screen.queryByRole("menu", { name: "切换项目空间" })).not.toBeInTheDocument();
  });

  it("renders three starter cards that populate the draft and opens the + tool popover", async () => {
    const user = userEvent.setup();
    renderHome();

    await screen.findByRole("button", { name: /精读并总结文献包/ });
    expect(screen.getByRole("button", { name: /比较跨论文关键差异/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /定位关键数据与样本量/ })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /精读并总结文献包/ }));
    expect(useUiStore.getState().draft).toContain("请精读当前文献包");

    const plusBtn = screen.getByRole("button", { name: "更多功能" });
    await user.click(plusBtn);
    expect(screen.getByRole("menu", { name: "更多功能" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /提炼研究材料/ })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu", { name: "更多功能" })).not.toBeInTheDocument());
  });

  it("opens 2-step project creation wizard from workspace switcher and imports PDFs", async () => {
    const user = userEvent.setup();
    apiMock.post.mockResolvedValue({
      id: "prj_new",
      name: "反馈新项目",
      research_direction: "反馈学习",
      research_question: "",
      purpose: "",
      status: "active",
    });
    apiMock.postForm.mockResolvedValue({ project_id: "prj_new", files: [], imported: 1 });
    renderHome();

    await user.click(await screen.findByRole("button", { name: "切换项目空间" }));
    await user.click(screen.getByRole("menuitem", { name: "新建项目" }));
    const dialog = screen.getByRole("dialog", { name: "新建项目" });
    expect(dialog).toBeInTheDocument();

    const scoped = within(dialog);
    await user.type(scoped.getByLabelText("项目名称"), "反馈新项目");
    await user.type(scoped.getByLabelText("研究方向"), "反馈学习");
    await user.click(scoped.getByRole("button", { name: "下一步：导入 PDF" }));

    const input = document.getElementById("create-project-pdf-input") as HTMLInputElement;
    const pdf = new File(["%PDF-1.4"], "paper.pdf", { type: "application/pdf" });
    await user.upload(input, pdf);
    await user.click(scoped.getByRole("button", { name: "创建并导入 1 篇 PDF" }));

    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith("/api/v1/projects", {
        name: "反馈新项目",
        research_direction: "反馈学习",
        research_question: "",
        purpose: "",
      }),
    );
    await waitFor(() => expect(apiMock.postForm).toHaveBeenCalledWith("/api/v1/projects/prj_new/imports", expect.any(FormData)));
    expect(useUiStore.getState().activeProjectId).toBe("prj_new");
  });
});

describe("ToastHost floating HUD notifications", () => {
  it("deduplicates identical messages, caps at 3 visible toasts, and dismisses on click", async () => {
    const user = userEvent.setup();
    render(<ToastHost />);

    act(() => {
      useUiStore.getState().pushToast("第一条提示", "info");
      useUiStore.getState().pushToast("第一条提示", "info");
      useUiStore.getState().pushToast("第二条成功", "success");
      useUiStore.getState().pushToast("第三条错误", "error");
      useUiStore.getState().pushToast("第四条提示", "info");
    });

    expect(screen.queryByText("第一条提示")).not.toBeInTheDocument();
    expect(screen.getByText("第二条成功")).toBeInTheDocument();
    expect(screen.getByText("第三条错误")).toBeInTheDocument();
    expect(screen.getByText("第四条提示")).toBeInTheDocument();
    expect(document.querySelectorAll(".toast")).toHaveLength(3);
    expect(document.querySelectorAll(".toast-icon-badge")).toHaveLength(3);

    await user.click(screen.getAllByRole("button", { name: "关闭提示" })[0]);
    expect(document.querySelectorAll(".toast")).toHaveLength(2);
  });
});
