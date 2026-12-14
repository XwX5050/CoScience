import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import type { Annotation, DocumentDetail, PagePayload } from "../src/api/types";
import { PdfPage } from "../src/features/pdf/PdfPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), destroy: vi.fn(), workerOptions: { workerSrc: "" }, TextLayer: vi.fn() }));
const uiMock = vi.hoisted(() => ({ setDrawerOpen: vi.fn(), pushToast: vi.fn() }));
const chatMock = vi.hoisted(() => ({ ask: vi.fn() }));

vi.mock("../src/api/client", () => {
  class MockApiError extends Error {
    readonly code: string;
    readonly retryable = false;
    readonly status: number;
    readonly scope = {};
    readonly detail = {};
    readonly traceId = null;
    constructor(problem: { code?: string; message?: string }, status = 500) {
      super(problem.message ?? "请求失败");
      this.name = "ApiError";
      this.code = problem.code ?? "INTERNAL_ERROR";
      this.status = status;
    }
  }
  return { api: apiMock, ApiError: MockApiError };
});
vi.mock("pdfjs-dist", () => ({ GlobalWorkerOptions: pdfMock.workerOptions, getDocument: pdfMock.getDocument, TextLayer: pdfMock.TextLayer }));
vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj",
      name: "项目",
      authors: [],
      documents: [
        { id: "doc_1", paper_no: "P1", title: "原文论文", authors: [], year: 2025, doi: null, status: "ready", quality: "high", page_count: 2, has_card: false, last_page_index: 0, reading_status: "unread" },
        { id: "doc_2", paper_no: "P2", title: "第二篇论文", authors: [], year: 2025, doi: null, status: "ready", quality: "high", page_count: 1, has_card: false, last_page_index: 0, reading_status: "unread" },
      ],
    },
  }),
}));
vi.mock("../src/features/chat/ChatContext", () => ({ useChat: () => ({ ask: chatMock.ask }) }));
vi.mock("../src/stores/ui", () => ({ useUiStore: (selector: (state: { setDrawerOpen: () => void; pushToast: () => void }) => unknown) => selector(uiMock) }));

const DOCUMENT: DocumentDetail = {
  id: "doc_1",
  project_id: "prj",
  paper_no: "P1",
  title: "原文论文",
  authors: ["作者"],
  year: 2025,
  doi: null,
  status: "ready",
  quality: "high",
  page_count: 2,
  card: null,
  card_meta: null,
  summary: [],
};

const PAGES: PagePayload[] = [0, 1].map((index) => ({
  page_index: index,
  width: 600,
  height: 800,
  rotation: 0,
  text: "Participants were 96 children.",
  text_source: "mineru_native",
  blocks: [
    { id: `blk_${index}`, block_no: 0, kind: "text", block_type: "body", bbox: [0.1, 0.1, 0.9, 0.2], text: "Participants were 96 children.", section: "methods", indexed: true },
  ],
  evidence: [
    { id: `ev_${index}`, block_id: `blk_${index}`, bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants were 96 children.", state: "active" },
  ],
}));

function defaultGet(annotations: Annotation[] = []) {
  return (path: string) => {
    if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
    if (path === "/api/v1/documents/doc_2") return Promise.resolve({ ...DOCUMENT, id: "doc_2", title: "第二篇论文", page_count: 1 });
    if (path.endsWith("/pages/0")) return Promise.resolve(PAGES[0]);
    if (path.endsWith("/pages/1")) return Promise.resolve(PAGES[1]);
    if (path.endsWith("/progress")) return Promise.resolve({ last_page_index: 0 });
    if (path.includes("/annotations")) return Promise.resolve({ items: annotations });
    return Promise.reject(new Error(path));
  };
}

function renderReader(entry = "/p/prj/pdf/doc_1?page=0", options: { annotations?: Annotation[]; get?: (path: string) => Promise<unknown> } = {}) {
  apiMock.get.mockImplementation(options.get ?? defaultGet(options.annotations));
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/p/:projectId/pdf/:paperId" element={<><PdfPage /><LocationProbe /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

function installPdf() {
  const page = {
    getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 0 }),
    render: vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() })),
    getTextContent: vi.fn().mockResolvedValue({ items: [] }),
  };
  pdfMock.TextLayer.mockImplementation(() => ({ render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() }));
  pdfMock.getDocument.mockReturnValue({
    promise: Promise.resolve({ numPages: 2, getPage: vi.fn().mockResolvedValue(page), destroy: pdfMock.destroy }),
    destroy: pdfMock.destroy,
  });
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.put.mockReset();
  apiMock.put.mockResolvedValue({});
  apiMock.post.mockResolvedValue({ id: "note-created" });
  pdfMock.getDocument.mockReset();
  pdfMock.destroy.mockReset();
  pdfMock.TextLayer.mockReset();
  uiMock.pushToast.mockReset();
  chatMock.ask.mockReset();
  installPdf();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({}) as never);
  vi.stubGlobal("IntersectionObserver", undefined);
});

afterEach(() => {
  window.getSelection()?.removeAllRanges();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("原文优先阅读器", () => {
  it("默认原文页，重排在辅助抽屉并可键盘关闭", async () => {
    renderReader();
    await waitFor(() => expect(document.querySelector('[data-view="original"]')).not.toBeNull());
    expect(screen.queryByText("RESEARCH ARTICLE")).toBeNull();
    await screen.findByLabelText("PDF 第 1 页");
    expect(await screen.findByLabelText("PDF 第 2 页")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "重排（辅助）" }));
    const dialog = await screen.findByRole("dialog", { name: /重排（辅助，非原文）/ });
    expect(dialog).toBeInTheDocument();
    expect((await screen.findAllByText("Participants were 96 children.")).length).toBeGreaterThan(0);
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /重排（辅助，非原文）/ })).toBeNull());
  });

  it("上一页/下一页与 fit-width 缩放可用", async () => {
    renderReader();
    await screen.findByLabelText("PDF 第 1 页");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第 2 / 2 页");
    expect(new URLSearchParams(screen.getByTestId("location-search").textContent ?? "").get("page")).toBe("1");
    const slider = screen.getByLabelText("页面缩放") as HTMLInputElement;
    await waitFor(() => expect(Number(slider.value)).toBeGreaterThan(1));
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    await screen.findByText("第 1 / 2 页");
  });

  it("未解析时仍显示 PDF 和解析入口", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0", {
      get: (path: string) => {
        if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
        if (path.endsWith("/progress")) return Promise.resolve({ last_page_index: 0 });
        if (path.includes("/annotations")) return Promise.resolve({ items: [] });
        return Promise.reject(new ApiError({ code: "NOT_PARSED", message: "尚未解析", retryable: false }, 409));
      },
    });
    expect(await screen.findByText("尚未解析")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析该文献" })).toBeInTheDocument();
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
  });

  it("深链接显示证据高亮，缺失时提示可能失效", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0&evidence=ev_0");
    await screen.findByLabelText("PDF 第 1 页");
    expect(await screen.findByTestId("evidence-highlight")).toBeInTheDocument();
    expect(screen.queryByText(/该引用在本页没有可定位坐标/)).toBeNull();
  });

  it("畸形 evidence 深链接只显示定位提示而不崩溃", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0&evidence=%22%5D");
    await screen.findByLabelText("PDF 第 1 页");
    expect(await screen.findByText(/该引用在本页没有可定位坐标/)).toBeInTheDocument();
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
  });

  it("无 page 参数时按进度打开", async () => {
    renderReader("/p/prj/pdf/doc_1", {
      get: (path: string) => {
        if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
        if (path.endsWith("/pages/0")) return Promise.resolve(PAGES[0]);
        if (path.endsWith("/pages/1")) return Promise.resolve(PAGES[1]);
        if (path.endsWith("/progress")) return Promise.resolve({ last_page_index: 1 });
        if (path.includes("/annotations")) return Promise.resolve({ items: [] });
        return Promise.reject(new Error(path));
      },
    });
    await screen.findByText("第 2 / 2 页");
    await waitFor(() => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }));
  });

  it("当前页批注在文章右侧边栏带序号展示、标出旧解析并可跳转", async () => {
    const note: Annotation = {
      id: "note-1",
      project_id: "prj",
      document_id: "doc_1",
      evidence_id: "ev_old",
      kind: "support",
      comment: "旧批注",
      quote: "旧正文",
      created_at: null,
      locator: { page_index: 0, block_id: "blk_0" },
    };
    renderReader("/p/prj/pdf/doc_1?page=0", { annotations: [note] });
    await screen.findByLabelText("PDF 第 1 页");
    expect(screen.queryByRole("tab", { name: "批注" })).toBeNull();
    expect(await screen.findByText("旧批注")).toBeInTheDocument();
    expect(screen.getByLabelText("批注 1")).toHaveTextContent("1");
    expect(screen.getByText("基于旧解析")).toBeInTheDocument();
    expect(document.querySelector(".pdf-margin-gutter")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "第 1 页" }));
    await screen.findByText("第 1 / 2 页");
  });

  it("右侧栏为侧边聊天并支持直接提问与收起重开", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0");
    await screen.findByLabelText("PDF 第 1 页");
    expect(screen.getByRole("complementary", { name: "侧边聊天" })).toBeInTheDocument();

    const input = screen.getByLabelText("向当前文献提问");
    fireEvent.change(input, { target: { value: "这篇论文的样本量是多少？" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() =>
      expect(chatMock.ask).toHaveBeenCalledWith("这篇论文的样本量是多少？", {
        projectId: "prj",
        scope: undefined,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "收起侧边聊天" }));
    expect(screen.queryByRole("complementary", { name: "侧边聊天" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "打开侧边聊天" }));
    expect(screen.getByRole("complementary", { name: "侧边聊天" })).toBeInTheDocument();
  });

  it("支持切换到缩略图标签并点击跳转页面", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0");
    await screen.findByLabelText("PDF 第 1 页");

    fireEvent.click(screen.getByRole("tab", { name: "缩略图" }));
    expect(screen.getByRole("complementary", { name: "页面缩略图" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "跳转到第 1 页" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(screen.getByRole("button", { name: "跳转到第 2 页" }));
    expect(await screen.findByText("第 2 / 2 页")).toBeInTheDocument();
  });

  it("原生选区菜单使用真实坐标并保存 block_id/evidence_ids", async () => {
    renderReader("/p/prj/pdf/doc_1?page=0");
    await screen.findByLabelText("PDF 第 1 页");
    const pageElement = document.querySelector<HTMLElement>('[data-page-index="0"]')!;
    const textLayer = pageElement.querySelector<HTMLElement>(".pdf-text-layer")!;
    const span = document.createElement("span");
    span.textContent = "Participants";
    textLayer.appendChild(span);
    const range = document.createRange();
    range.selectNodeContents(span);
    window.getSelection()?.removeAllRanges();
    window.getSelection()?.addRange(range);
    vi.spyOn(pageElement, "getBoundingClientRect").mockReturnValue({ left: 0, top: 0, width: 600, height: 800, right: 600, bottom: 800, x: 0, y: 0, toJSON: () => ({}) } as DOMRect);
    Object.defineProperty(range, "getClientRects", {
      configurable: true,
      value: () => [{ left: 50, top: 50, right: 550, bottom: 100, width: 500, height: 50, x: 50, y: 50, toJSON: () => ({}) } as DOMRect],
    });

    fireEvent.mouseUp(document.querySelector('[data-view="original"]')!, { clientX: 120, clientY: 80 });
    const menu = await screen.findByRole("menu");
    expect(menu).toHaveStyle({ left: "120px", top: "80px" });
    fireEvent.click(screen.getByRole("menuitem", { name: "加批注" }));
    fireEvent.change(await screen.findByLabelText("批注内容"), { target: { value: "方法段需要复核" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        "/api/v1/documents/doc_1/annotations",
        expect.objectContaining({
          evidence_id: "ev_0",
          quote: "Participants",
          locator: { page_index: 0, block_id: "blk_0", evidence_ids: ["ev_0"] },
        }),
      ),
    );
  });
});
