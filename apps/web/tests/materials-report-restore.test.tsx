import { StrictMode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import { MaterialsPage } from "../src/features/materials/MaterialsPage";
import { OverviewPage } from "../src/features/papers/OverviewPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn(), postForm: vi.fn() }));
const workspaceMock = vi.hoisted(() => ({
  project: {
    id: "prj_test",
    name: "测试项目",
    research_direction: "反馈与学习",
    research_question: "反馈如何影响学习？",
    documents: [{ id: "doc1", paper_no: "P1", title: "反馈研究", has_card: true, status: "analyzed", last_page_index: 0 }],
  },
  refetch: vi.fn(),
}));

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({ useWorkspace: () => workspaceMock }));
vi.mock("../src/stores/health", () => ({ useHealthStore: (selector: (state: { degraded: boolean }) => unknown) => selector({ degraded: false }) }));
vi.mock("../src/components/EvidenceChip", () => ({ EvidenceChip: ({ evidenceId }: { evidenceId: string }) => <span>{evidenceId}</span> }));
vi.mock("../src/components/Dialog", () => ({
  Dialog: ({ open, title, children }: { open: boolean; title: string; children: React.ReactNode }) =>
    open ? <div role="dialog" aria-label={title}>{children}</div> : null,
}));

const MATERIALS = {
  artifact_id: "art_materials_1",
  document_count: 1,
  provider_mode: "mock",
  reused: true,
  content: {
    cards: [
      {
        document_id: "doc1",
        paper_no: "P1",
        relevance: "与研究问题直接相关",
        usable_content: [{ text: "可用于研究设计", evidence_ids: ["EV-1"] }],
        purpose: "实验设计",
        boundary: "仅限原样本",
        deep_read: "阅读方法部分",
      },
    ],
    summary: { text: "已有研究材料", evidence_ids: ["EV-1"] },
    challenges: [],
  },
};
const REPORT = {
  report_id: "rpt_existing",
  artifact_id: "art_report_1",
  provider_mode: "mock",
  focus: "",
  reused: true,
  content: {
    sections: [
      {
        key: "research_question",
        title: "研究问题",
        origin: "source_statement",
        paragraphs: [{ text: "本地已有报告", evidence_ids: ["EV-1"] }],
      },
    ],
  },
};
const SUMMARY_SLOTS = ["problem", "method", "data", "result", "conclusion_limit"];
const DOCUMENT_DETAIL = {
  id: "doc1",
  paper_no: "P1",
  title: "反馈研究",
  authors: ["作者甲"],
  year: 2024,
  doi: "",
  quality: "good",
  summary: SUMMARY_SLOTS.map((slot) => ({ slot, text: `${slot} 摘要`, statement_type: "direct", status: "ok" })),
  card: {
    summary_sentences: SUMMARY_SLOTS.map((slot) => ({ slot, text: `${slot} 摘要`, evidence_ids: ["EV-1"], statement_type: "direct" })),
  },
  card_meta: { provider_mode: "mock", stale: false },
};

function renderPage(page: React.ReactElement, route: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[route]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>{page}</MemoryRouter>
      </QueryClientProvider>
    </StrictMode>,
  );
}

function mockDocumentAndCurrentReport(current: unknown) {
  apiMock.get.mockImplementation((path: string) => {
    if (path === "/api/v1/documents/doc1") return Promise.resolve(DOCUMENT_DETAIL);
    if (path.startsWith("/api/v1/documents/doc1/reports/current")) {
      return current instanceof Error ? Promise.reject(current) : Promise.resolve(current);
    }
    return Promise.reject(new Error(`未 mock 的 GET：${path}`));
  });
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  workspaceMock.refetch.mockReset();
  window.localStorage.clear();
});

describe("研究材料恢复", () => {
  it("restores current materials on mount without any POST", async () => {
    apiMock.get.mockResolvedValue(MATERIALS);
    renderPage(<MaterialsPage />, "/p/prj_test/materials");
    expect(await screen.findByText("已有研究材料")).toBeVisible();
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/projects/prj_test/materials/current");
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("starts an explicit run=1 workflow only once under StrictMode", async () => {
    apiMock.get.mockRejectedValue(new ApiError({ code: "NOT_FOUND", message: "尚未生成", retryable: false }, 404));
    apiMock.post.mockResolvedValue({ ...MATERIALS, reused: false, content: { ...MATERIALS.content, summary: { text: "新生成的研究材料", evidence_ids: ["EV-1"] } } });
    renderPage(<MaterialsPage />, "/p/prj_test/materials?run=1");
    expect(await screen.findByText("新生成的研究材料")).toBeVisible();
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledTimes(1));
    expect(apiMock.post).toHaveBeenCalledWith("/api/v1/projects/prj_test/materials", {});
  });
  it("shows a local restore failure instead of pretending no materials exist", async () => {
    apiMock.get.mockRejectedValue(new ApiError({ code: "INTERNAL_ERROR", message: "本地材料读取失败", retryable: true }, 500));
    renderPage(<MaterialsPage />, "/p/prj_test/materials");
    expect(await screen.findByText("本地材料读取失败")).toBeVisible();
    expect(apiMock.post).not.toHaveBeenCalled();
  });
});

describe("按需精读报告恢复", () => {
  it("opens an existing report without regenerating it", async () => {
    mockDocumentAndCurrentReport(REPORT);
    renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.click(await screen.findByRole("button", { name: /打开精读报告|查看精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("generates only once after an explicit click and sends the selected focus", async () => {
    mockDocumentAndCurrentReport(new ApiError({ code: "NOT_FOUND", message: "尚无报告", retryable: false }, 404));
    apiMock.post.mockResolvedValue({ ...REPORT, reused: false, focus: "方法与数据" });
    renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.type(await screen.findByLabelText(/报告焦点|重点关注/), "方法与数据");
    await userEvent.click(screen.getByRole("button", { name: /生成精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledTimes(1));
    expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc1/reports", { focus: "方法与数据" });
  });

  it("allows generation from the open dialog with one visible action", async () => {
    mockDocumentAndCurrentReport(new ApiError({ code: "NOT_FOUND", message: "尚无报告", retryable: false }, 404));
    apiMock.post.mockResolvedValue({ ...REPORT, reused: false });
    renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.click(await screen.findByRole("button", { name: /打开精读报告|查看精读报告/ }));
    expect(await screen.findByRole("dialog")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: /生成精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(1);
  });

  it("restores the selected focus after an unmount without generating again", async () => {
    let generated = false;
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc1") return Promise.resolve(DOCUMENT_DETAIL);
      if (path.startsWith("/api/v1/documents/doc1/reports/current")) {
        return generated && path.includes(`focus=${encodeURIComponent("方法与数据")}`)
          ? Promise.resolve({ ...REPORT, focus: "方法与数据" })
          : Promise.reject(new ApiError({ code: "NOT_FOUND", message: "尚无报告", retryable: false }, 404));
      }
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockImplementation(() => {
      generated = true;
      return Promise.resolve({ ...REPORT, reused: false, focus: "方法与数据" });
    });
    const first = renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.type(await screen.findByLabelText(/报告焦点|重点关注/), "方法与数据");
    await userEvent.click(screen.getByRole("button", { name: /生成精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    first.unmount();

    renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.click(await screen.findByRole("button", { name: /打开精读报告|查看精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(1);
  });

  it("allows a failed generation to be retried without duplicate success writes", async () => {
    mockDocumentAndCurrentReport(new ApiError({ code: "NOT_FOUND", message: "尚无报告", retryable: false }, 404));
    apiMock.post
      .mockRejectedValueOnce(new ApiError({ code: "MODEL_UPSTREAM_FAILED", message: "上游失败", retryable: true }, 502))
      .mockResolvedValueOnce({ ...REPORT, reused: false });
    renderPage(<OverviewPage />, "/p/prj_test/overview?doc=doc1");
    await userEvent.click(await screen.findByRole("button", { name: /生成精读报告/ }));
    expect(await screen.findByText(/上游失败/)).toBeVisible();
    expect(apiMock.get).toHaveBeenCalledWith(expect.stringContaining("/api/v1/documents/doc1/reports/current"));
    await userEvent.click(screen.getByRole("button", { name: /重试生成|生成精读报告/ }));
    expect(await screen.findByText("本地已有报告")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(2);
  });
});
