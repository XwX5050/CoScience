import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import type { Annotation, DocumentDetail, PagePayload } from "../src/api/types";
import { PdfPage } from "../src/features/pdf/PdfPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), destroy: vi.fn(), workerOptions: { workerSrc: "" } }));
const uiMock = vi.hoisted(() => ({ setDrawerOpen: vi.fn(), pushToast: vi.fn() }));

vi.mock("../src/api/client", () => {
  class MockApiError extends Error {
    readonly code: string;
    readonly retryable = false;
    readonly status: number = 500;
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

vi.mock("pdfjs-dist", () => ({
  GlobalWorkerOptions: pdfMock.workerOptions,
  getDocument: pdfMock.getDocument,
}));

vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));

vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_test",
      name: "测试项目",
      authors: [],
      documents: [
        {
          id: "doc_1",
          paper_no: "P1",
          title: "连续阅读论文",
          authors: [],
          year: 2025,
          doi: null,
          status: "ready",
          quality: "high",
          page_count: 3,
          has_card: false,
          last_page_index: 0,
          reading_status: "unread",
        },
        {
          id: "doc_2",
          paper_no: "P2",
          title: "第二篇论文",
          authors: [],
          year: 2025,
          doi: null,
          status: "ready",
          quality: "high",
          page_count: 3,
          has_card: false,
          last_page_index: 0,
          reading_status: "unread",
        },
      ],
    },
    refetch: vi.fn(),
  }),
}));

vi.mock("../src/features/chat/ChatContext", () => ({
  useChat: () => ({ ask: vi.fn() }),
}));

vi.mock("../src/stores/ui", () => ({
  useUiStore: (selector: (state: { setDrawerOpen: () => void; pushToast: () => void }) => unknown) =>
    selector(uiMock),
}));

const DOCUMENT: DocumentDetail = {
  id: "doc_1",
  project_id: "prj_test",
  paper_no: "P1",
  title: "连续阅读论文",
  authors: [],
  year: 2025,
  doi: null,
  status: "ready",
  quality: "high",
  page_count: 3,
  card: null,
  card_meta: null,
  summary: [],
};

const DOCUMENT_2: DocumentDetail = {
  ...DOCUMENT,
  id: "doc_2",
  paper_no: "P2",
  title: "第二篇论文",
};

function block(pageIndex: number, text: string, id = `block-${pageIndex}`): PagePayload["blocks"][number] {
  return { id, block_no: 0, kind: "paragraph", bbox: [0.1, 0.1, 0.9, 0.2], text, section: null, indexed: true };
}

const PAGES: PagePayload[] = [
  {
    page_index: 0,
    width: 600,
    height: 800,
    rotation: 0,
    text: "第一页正文",
    text_source: "native",
    blocks: [block(0, "第一页正文"), block(0, "基金项目：国家自然科学基金（12345678）", "fund-0")],
    evidence: [],
  },
  {
    page_index: 1,
    width: 600,
    height: 800,
    rotation: 0,
    text: "第二页正文",
    text_source: "native",
    blocks: [block(1, "第二页正文")],
    evidence: [{ id: "EV-2", bbox: [0.1, 0.2, 0.3, 0.4], quote: "第二页正文", state: "active" }],
  },
  {
    page_index: 2,
    width: 600,
    height: 800,
    rotation: 0,
    text: "第三页正文",
    text_source: "native",
    blocks: [block(2, "第三页正文")],
    evidence: [],
  },
];

const PAGES_4: PagePayload[] = [
  ...PAGES,
  {
    page_index: 3,
    width: 600,
    height: 800,
    rotation: 0,
    text: "第四页正文",
    text_source: "native",
    blocks: [block(3, "第四页正文")],
    evidence: [{ id: "EV-3", bbox: [0.2, 0.3, 0.5, 0.6], quote: "第四页正文", state: "active" }],
  },
];

const EMPTY_PAGE: PagePayload = {
  page_index: 1,
  width: 600,
  height: 800,
  rotation: 0,
  text: "",
  text_source: "native",
  blocks: [],
  evidence: [],
};

interface ObserverRecord {
  callback: IntersectionObserverCallback;
  observe: ReturnType<typeof vi.fn>;
  disconnect: ReturnType<typeof vi.fn>;
}

type ReaderAnnotation = Annotation & { locator?: { block_id?: string; evidence_ids?: string[] } };

const NOTE_PAGE_2: ReaderAnnotation = {
  id: "note-page-2",
  project_id: "prj_test",
  document_id: "doc_1",
  evidence_id: "EV-2",
  kind: "support",
  comment: "第二页已有批注",
  quote: "第二页正文",
  created_at: null,
  locator: { block_id: "block-1", evidence_ids: ["EV-2"] },
};

let observers: ObserverRecord[] = [];
let pdfPagesRequested: number[] = [];
let pdfRenders: Array<{ pageNumber: number; cancel: ReturnType<typeof vi.fn> }> = [];
let scrollIntoViewMock: ReturnType<typeof vi.fn>;

class MockIntersectionObserver {
  readonly callback: IntersectionObserverCallback;
  readonly observe = vi.fn();
  readonly unobserve = vi.fn();
  readonly disconnect = vi.fn();
  readonly takeRecords = vi.fn(() => []);
  readonly root = null;
  readonly rootMargin = "";
  readonly thresholds = [0];

  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback;
    observers.push(this);
  }
}

let resolveDocument: (() => void) | null = null;
let resolveDeferredPage: ((index: number) => void) | null = null;

function installApi(options: {
  failPageOnce?: number;
  notParsed?: boolean;
  annotations?: ReaderAnnotation[];
  pages?: PagePayload[];
  document?: DocumentDetail;
  deferDocument?: boolean;
  failDocumentOnce?: boolean;
  deferPages?: number[];
} = {}) {
  const pages = options.pages ?? PAGES;
  const document = options.document ?? { ...DOCUMENT, page_count: pages.length };
  let failedPage = false;
  let failedDocument = false;
  const deferredResolvers = new Map<number, () => void>();
  resolveDocument = null;
  resolveDeferredPage = (index) => deferredResolvers.get(index)?.();

  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/documents/doc_1" || path === "/api/v1/documents/doc_2") {
      if (path === "/api/v1/documents/doc_1" && options.deferDocument) {
        return new Promise<DocumentDetail>((resolve) => {
          resolveDocument = () => resolve(document);
        });
      }
      if (path === "/api/v1/documents/doc_1" && options.failDocumentOnce && !failedDocument) {
        failedDocument = true;
        throw new Error("文档信息读取失败");
      }
      if (path === "/api/v1/documents/doc_2") return { ...document, ...DOCUMENT_2, page_count: document.page_count };
      return document;
    }
    const match = path.match(/\/api\/v1\/documents\/[^/]+\/pages\/(\d+)$/);
    if (match) {
      if (options.notParsed) throw new ApiError({ code: "NOT_PARSED", message: "该文献尚未解析", retryable: false }, 409);
      const index = Number(match[1]);
      if (options.failPageOnce === index && !failedPage) {
        failedPage = true;
        throw new Error("页面读取失败");
      }
      if (options.deferPages?.includes(index)) {
        return new Promise<PagePayload>((resolve) => {
          deferredResolvers.set(index, () => resolve(pages[index]));
        });
      }
      return pages[index];
    }
    if (path.startsWith("/api/v1/projects/prj_test/annotations")) return { items: options.annotations ?? [] };
    throw new Error(`unexpected GET: ${path}`);
  });
  apiMock.put.mockResolvedValue({});
  apiMock.post.mockResolvedValue({ id: "note-created" });
}

function installPdf(options: { pendingPages?: number[] } = {}) {
  pdfPagesRequested = [];
  pdfRenders = [];
  pdfMock.getDocument.mockReset();
  pdfMock.destroy.mockReset();
  pdfMock.getDocument.mockImplementation(() => ({
    promise: Promise.resolve({
      getPage: vi.fn(async (pageNumber: number) => {
        pdfPagesRequested.push(pageNumber);
        return {
          getViewport: () => ({ width: 600, height: 800 }),
          render: () => {
            const cancel = vi.fn();
            const promise = options.pendingPages?.includes(pageNumber) ? new Promise<void>(() => {}) : Promise.resolve();
            pdfRenders.push({ pageNumber, cancel });
            return { promise, cancel };
          },
        };
      }),
      destroy: pdfMock.destroy,
    }),
  }));
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

function NavigationProbe() {
  const navigate = useNavigate();
  return <button type="button" onClick={() => navigate("/p/prj_test/pdf/doc_1?page=3&evidence=EV-3")}>新深链接</button>;
}

function renderReader(entry = "/p/prj_test/pdf/doc_1?page=1", options: { client?: QueryClient } = {}) {
  const client = options.client ?? new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/p/:projectId/pdf/:paperId" element={<><PdfPage /><LocationProbe /><NavigationProbe /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...result, client };
}

function currentSearch(): URLSearchParams {
  return new URLSearchParams(screen.getByTestId("location-search").textContent ?? "");
}

function pageSection(pageIndex: number): HTMLElement {
  const element = document.querySelector<HTMLElement>(`[data-page-index="${pageIndex}"]`);
  if (!element) throw new Error(`page section ${pageIndex} is not mounted`);
  return element;
}

async function waitForSections(count: number) {
  await waitFor(() => expect(document.querySelectorAll("[data-page-index]")).toHaveLength(count));
}

function triggerPage(observer: ObserverRecord, pageIndex: number, time = performance.now()) {
  const target = document.querySelector(`[data-page-index="${pageIndex}"]`);
  observer.callback(
    [{ isIntersecting: true, target, boundingClientRect: { top: 100 }, time } as unknown as IntersectionObserverEntry],
    observer as unknown as IntersectionObserver,
  );
}

function triggerPages(
  observer: ObserverRecord,
  pages: Array<{ pageIndex: number; top: number }>,
  time = performance.now(),
) {
  const entries = pages.map(({ pageIndex, top }) => ({
    isIntersecting: true,
    target: document.querySelector(`[data-page-index="${pageIndex}"]`),
    boundingClientRect: { top },
    time,
  }));
  observer.callback(entries as unknown as IntersectionObserverEntry[], observer as unknown as IntersectionObserver);
}

function startUserScroll() {
  const container = document.querySelector(".reader-document");
  if (container) fireEvent.scroll(container);
}

async function completeProgrammaticScroll() {
  const container = document.querySelector(".reader-document");
  if (!container) return;
  fireEvent.scroll(container);
  await act(async () => {
    container.dispatchEvent(new Event("scrollend"));
  });
}

function installProgrammaticGeometry(expectedTop: number) {
  const style = document.createElement("style");
  style.setAttribute("data-test-geometry", "");
  style.textContent = ".reader-page-continuous { scroll-margin-top: 18px; }";
  document.head.appendChild(style);
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const element = this as HTMLElement;
    const root = document.querySelector<HTMLElement>(".reader-document");
    const top = element.dataset.pageIndex === "1" && root ? expectedTop + 18 - root.scrollTop : 0;
    return {
      top,
      bottom: top + 100,
      left: 0,
      right: 0,
      width: 0,
      height: 100,
      x: 0,
      y: top,
      toJSON: () => ({}),
    } as DOMRect;
  });
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(2000);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
}

const originalScrollIntoView = Element.prototype.scrollIntoView;
let canvasContext: { clearRect: ReturnType<typeof vi.fn> };

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.put.mockReset();
  uiMock.pushToast.mockReset();
  uiMock.setDrawerOpen.mockReset();
  observers = [];
  window.getSelection()?.removeAllRanges();
  installApi();
  installPdf();
  vi.stubGlobal("IntersectionObserver", MockIntersectionObserver);
  scrollIntoViewMock = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoViewMock;
  canvasContext = { clearRect: vi.fn() };
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => canvasContext as never);
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  window.getSelection()?.removeAllRanges();
  document.querySelectorAll("style[data-test-geometry]").forEach((element) => element.remove());
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("连续阅读正文", () => {
  it("三页正文连续显示，无上一页/下一页按钮，只有第三页延迟渲染", async () => {
    renderReader();

    await waitForSections(3);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    expect(await within(pageSection(2)).findByText("第三页正文")).toBeInTheDocument();

    const sections = [...document.querySelectorAll<HTMLElement>("[data-page-index]")];
    expect(sections).toHaveLength(3);
    expect(sections.map((section) => section.dataset.pageIndex)).toEqual(["0", "1", "2"]);

    expect(screen.queryByRole("button", { name: "上一页" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "下一页" })).not.toBeInTheDocument();
    expect(document.querySelector('[data-page-index="0"]')).not.toHaveClass("reader-page-deferred");
    expect(document.querySelector('[data-page-index="1"]')).not.toHaveClass("reader-page-deferred");

    const deferred = document.querySelectorAll<HTMLElement>(".reader-page-deferred");
    expect(deferred).toHaveLength(1);
    expect(deferred[0]).toHaveAttribute("data-page-index", "2");
    expect(deferred[0]).toHaveStyle({ contentVisibility: "auto", containIntrinsicSize: "auto 900px" });

    const details = document.querySelector<HTMLDetailsElement>("details.reader-administrative");
    expect(details).not.toBeNull();
    expect(details!.open).toBe(false);
    expect(within(details!).getByText("基金项目：国家自然科学基金（12345678）")).toBeInTheDocument();
    expect(details!.querySelector("summary")).toHaveTextContent("出版与作者信息（1）");
    for (const section of sections) expect(section).not.toHaveTextContent("基金项目：国家自然科学基金（12345678）");

    const summary = details!.querySelector("summary")!;
    summary.focus();
    expect(document.activeElement).toBe(summary);
    fireEvent.click(summary);
    expect(details!.open).toBe(true);
  });

  it("深链接保留第二页，证据使用第二页 bbox，观察器同步页码与进度并在卸载时清理", async () => {
    const { unmount } = renderReader("/p/prj_test/pdf/doc_1?page=1&evidence=EV-2");

    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    const highlight = await screen.findByTestId("evidence-highlight");
    expect(highlight).toHaveStyle({ left: "10%", top: "20%", width: "20%", height: "20%" });
    expect(scrollIntoViewMock).toHaveBeenCalledWith({ block: "start" });
    const initialScrollCalls = scrollIntoViewMock.mock.calls.length;
    expect(initialScrollCalls).toBeGreaterThan(0);
    const scrollTime = performance.now();

    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 页"));
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }),
      { timeout: 2000 },
    );

    expect(currentSearch().get("page")).toBe("1");
    expect(currentSearch().get("evidence")).toBe("EV-2");

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;
    await act(async () => {
      triggerPage(observer, 0, Math.max(0, scrollTime - 10_000));
    });
    expect(currentSearch().get("page")).toBe("1");
    expect(currentSearch().get("evidence")).toBe("EV-2");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 页");

    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observer, 2, scrollTime + 10_000);
    });

    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(currentSearch().get("evidence")).toBe("EV-2");
    expect(observers).toHaveLength(1);
    expect(scrollIntoViewMock).toHaveBeenCalledTimes(initialScrollCalls);
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页"));
    await waitFor(
      () => expect(apiMock.put).toHaveBeenLastCalledWith("/api/v1/documents/doc_1/progress", { page_index: 2 }),
      { timeout: 2000 },
    );
    await waitFor(() => expect(pdfPagesRequested).toContain(3));
    expect(pdfMock.getDocument).toHaveBeenCalledTimes(1);

    const currentObserver = observers.at(-1)!;
    unmount();
    expect(currentObserver.disconnect).toHaveBeenCalled();
    expect(pdfMock.destroy).toHaveBeenCalledTimes(1);
  });

  it("单页失败只影响该页，局部重试后恢复连续正文", async () => {
    installApi({ failPageOnce: 1 });
    renderReader("/p/prj_test/pdf/doc_1?page=1");

    await waitForSections(3);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
    expect(await within(pageSection(2)).findByText("第三页正文")).toBeInTheDocument();
    const failedSection = pageSection(1);
    expect(await within(failedSection).findByText("页面读取失败")).toBeInTheDocument();
    expect(within(failedSection).queryByText("第二页正文")).not.toBeInTheDocument();

    fireEvent.click(within(failedSection).getByRole("button", { name: "重试本页" }));
    expect(await within(failedSection).findByText("第二页正文")).toBeInTheDocument();
    expect(within(failedSection).queryByText("页面读取失败")).not.toBeInTheDocument();
  });

  it("NOT_PARSED 保留未解析卡片与解析入口", async () => {
    installApi({ notParsed: true });
    renderReader("/p/prj_test/pdf/doc_1?page=0");

    expect(await screen.findByText("尚未解析")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析该文献" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/p/prj_test/tasks");
  });

  it("切换页时取消迟到的渲染并始终复用同一个 PDF 文档实例", async () => {
    installPdf({ pendingPages: [1] });
    renderReader("/p/prj_test/pdf/doc_1?page=0");

    await waitForSections(3);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
    await waitFor(() => expect(pdfRenders.some((render) => render.pageNumber === 1)).toBe(true));
    const firstRender = pdfRenders.find((render) => render.pageNumber === 1)!;

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      triggerPage(observers.at(-1)!, 0, 0);
    });
    expect(firstRender.cancel).not.toHaveBeenCalled();
    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observers.at(-1)!, 1);
    });

    await waitFor(() => expect(firstRender.cancel).toHaveBeenCalled());
    expect(pdfMock.getDocument).toHaveBeenCalledTimes(1);
    expect(pdfPagesRequested).toContain(2);
  });

  it("后续页段落与批注键盘可达，details 可展开", async () => {
    installApi({ annotations: [NOTE_PAGE_2] });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 页");

    const section = pageSection(1);
    expect(await within(section).findByText("第二页已有批注")).toBeInTheDocument();
    const paragraph = section.querySelector<HTMLElement>('[data-paragraph-key="block-1"]')!;
    paragraph.focus();
    expect(document.activeElement).toBe(paragraph);

    const text = paragraph.querySelector(".reader-paragraph")!.firstChild!;
    const range = document.createRange();
    range.setStart(text, 0);
    range.setEnd(text, 4);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.keyDown(paragraph, { key: "F10", shiftKey: true });
    expect(await screen.findByRole("menuitem", { name: "加批注" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "加批注" }));
    const noteInput = await screen.findByLabelText("添加批注");
    await waitFor(() => expect(noteInput).toHaveFocus());

    const details = document.querySelector<HTMLDetailsElement>("details.reader-administrative")!;
    const summary = details.querySelector("summary")!;
    summary.focus();
    expect(document.activeElement).toBe(summary);
    fireEvent.click(summary);
    expect(details.open).toBe(true);
  });

  it("连续阅读时第二页批注的 locator.page_index 为 1", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 页");
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();

    const paragraph = pageSection(1).querySelector<HTMLElement>('[data-paragraph-key="block-1"]')!;
    const text = paragraph.querySelector(".reader-paragraph")!.firstChild!;
    const range = document.createRange();
    range.setStart(text, 0);
    range.setEnd(text, 4);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);

    fireEvent.contextMenu(paragraph, { clientX: 120, clientY: 80 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "加批注" }));
    fireEvent.change(await screen.findByLabelText("添加批注"), { target: { value: "定位第二页" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        "/api/v1/documents/doc_1/annotations",
        expect.objectContaining({
          evidence_id: "EV-2",
          locator: { page_index: 1, block_id: "block-1", evidence_ids: ["EV-2"] },
        }),
      ),
    );
  });

  it("切到 AI 再切回 PDF 会重绘当前页并复用同一个 PDF 文档", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    await waitFor(() => expect(pdfRenders.length).toBeGreaterThan(0));
    const rendersBefore = pdfRenders.length;
    expect(document.querySelector("canvas")).not.toBeNull();

    fireEvent.click(screen.getByRole("tab", { name: "AI" }));
    expect(document.querySelector("canvas")).toBeNull();

    fireEvent.click(screen.getByRole("tab", { name: "PDF" }));
    expect(document.querySelector("canvas")).not.toBeNull();
    await waitFor(() => expect(pdfRenders.length).toBeGreaterThan(rendersBefore));
    expect(pdfMock.getDocument).toHaveBeenCalledTimes(1);
  });

  it("切换文章会清空旧 canvas 并重新定位到新文章", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    await waitFor(() => expect(pdfRenders.length).toBeGreaterThan(0));
    const clearsBefore = canvasContext.clearRect.mock.calls.length;
    const scrollsBefore = scrollIntoViewMock.mock.calls.length;

    fireEvent.change(screen.getByLabelText("切换当前阅读文章"), { target: { value: "doc_2" } });

    expect(await screen.findByText("第二篇论文")).toBeInTheDocument();
    await waitFor(() => expect(canvasContext.clearRect.mock.calls.length).toBeGreaterThan(clearsBefore));
    await waitFor(() => expect(scrollIntoViewMock.mock.calls.length).toBeGreaterThan(scrollsBefore));
  });

  it("重试渲染会清空旧 canvas", async () => {
    installPdf();
    pdfMock.getDocument.mockImplementationOnce(() => ({ promise: Promise.reject(new Error("PDF 下载失败")) }));
    renderReader("/p/prj_test/pdf/doc_1?page=0");

    expect(await screen.findByText(/PDF 渲染失败/)).toBeInTheDocument();
    const clearsBefore = canvasContext.clearRect.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "重试渲染" }));

    await waitFor(() => expect(canvasContext.clearRect.mock.calls.length).toBeGreaterThan(clearsBefore));
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(2));
  });

  it("辅助信息只显示一次来源页标题，不重复正文", async () => {
    const pages = [
      {
        ...PAGES[0],
        blocks: [
          block(0, "第一页正文"),
          block(0, "基金项目：国家自然科学基金", "fund-0"),
          block(0, "中图分类号：G40", "class-0"),
        ],
      },
      PAGES[1],
      PAGES[2],
    ];
    installApi({ pages });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);

    const details = document.querySelector<HTMLDetailsElement>("details.reader-administrative")!;
    expect(details).not.toBeNull();
    expect(details.querySelector("summary")).toHaveTextContent("出版与作者信息（2）");
    const headings = within(details).queryAllByRole("heading");
    expect(headings).toHaveLength(1);
    expect(headings[0]).toHaveTextContent("来源：第 1 页");
    expect(within(details).queryByText("正文")).not.toBeInTheDocument();
  });

  it("滚动容器可聚焦，纯键盘可保存后续页全文批注", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();

    const container = document.querySelector<HTMLElement>(".reader-document")!;
    expect(container).toHaveAttribute("tabindex", "0");
    container.focus();
    expect(document.activeElement).toBe(container);

    window.getSelection()?.removeAllRanges();
    const paragraph = pageSection(1).querySelector<HTMLElement>('[data-paragraph-key="block-1"]')!;
    paragraph.focus();
    expect(document.activeElement).toBe(paragraph);
    fireEvent.keyDown(paragraph, { key: "F10", shiftKey: true });
    fireEvent.click(await screen.findByRole("menuitem", { name: "加批注" }));
    const input = await screen.findByLabelText("添加批注");
    await waitFor(() => expect(input).toHaveFocus());
    fireEvent.change(input, { target: { value: "纯键盘第二页" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        "/api/v1/documents/doc_1/annotations",
        expect.objectContaining({
          quote: "第二页正文",
          locator: { page_index: 1, block_id: "block-1", evidence_ids: ["EV-2"] },
        }),
      ),
    );
  });

  it("有缓存正文时页面刷新失败仍显示正文并提示", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    renderReader("/p/prj_test/pdf/doc_1?page=1", { client });
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();

    apiMock.get.mockImplementation(async (path: string) => {
      if (path.endsWith("/pages/1")) throw new Error("刷新失败");
      throw new Error(`unexpected GET: ${path}`);
    });
    await client.refetchQueries({ queryKey: ["page", "doc_1", 1] });

    expect(within(pageSection(1)).getByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(within(pageSection(1)).getByText(/刷新失败/)).toBeInTheDocument());
  });

  it("首次真实回调 page=3 会同步，滚动前的旧报告不覆盖深链接", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    expect(scrollIntoViewMock).toHaveBeenCalled();
    const scrollTime = performance.now();
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;
    const scrollsBefore = scrollIntoViewMock.mock.calls.length;

    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observer, 2, scrollTime + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页");
    expect(scrollIntoViewMock).toHaveBeenCalledTimes(scrollsBefore);

    await act(async () => {
      triggerPage(observer, 0, Math.max(0, scrollTime - 10_000));
    });
    expect(currentSearch().get("page")).toBe("2");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页");
  });

  it("观察器页码更新后新深链接可定位，目标页数据到达后重新定位", async () => {
    installApi({ pages: PAGES_4, document: { ...DOCUMENT, page_count: 4 }, deferPages: [3] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(4);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/3");

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    await waitFor(() => expect(pagePaths()).toContain("/api/v1/documents/doc_1/pages/3"));
    await waitFor(() => expect(resolveDeferredPage).not.toBeNull());

    const scrollsBeforeLink = scrollIntoViewMock.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "新深链接" }));
    await waitFor(() => expect(currentSearch().get("page")).toBe("3"));
    expect(currentSearch().get("evidence")).toBe("EV-3");
    await waitFor(() => expect(scrollIntoViewMock.mock.calls.length).toBeGreaterThan(scrollsBeforeLink));
    expect(within(pageSection(3)).getByText("正在读取第 4 页…")).toBeInTheDocument();

    const scrollsBeforeData = scrollIntoViewMock.mock.calls.length;
    await act(async () => {
      resolveDeferredPage!(3);
    });
    expect(await within(pageSection(3)).findByText("第四页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock.mock.calls.length).toBeGreaterThan(scrollsBeforeData));
    expect(currentSearch().get("page")).toBe("3");
    expect(currentSearch().get("evidence")).toBe("EV-3");
    const highlight = await screen.findByTestId("evidence-highlight");
    expect(highlight).toHaveStyle({ left: "20%", top: "30%", width: "30%", height: "30%" });
    expect(pagePaths().filter((path) => path.endsWith("/pages/3"))).toHaveLength(1);
  });

  it("懒加载只请求当前页前后一页，滚动接近时再加载且缓存页不重复请求", async () => {
    installApi({ pages: PAGES_4, document: { ...DOCUMENT, page_count: 4 } });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(4);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();

    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    expect(pagePaths()).toEqual(expect.arrayContaining([
      "/api/v1/documents/doc_1/pages/0",
      "/api/v1/documents/doc_1/pages/1",
      "/api/v1/documents/doc_1/pages/2",
    ]));
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/3");
    expect(document.querySelector('[data-page-index="3"]')).toHaveAttribute("data-page-placeholder", "3");
    expect(document.querySelectorAll(".reader-page-deferred")).toHaveLength(2);

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(await within(pageSection(3)).findByText("第四页正文")).toBeInTheDocument();

    for (const index of [0, 1, 2, 3]) {
      expect(pagePaths().filter((path) => path.endsWith(`/pages/${index}`))).toHaveLength(1);
    }
  });

  it("文档元数据未加载不保存越界页，加载后规范化 URL 并保存正确页", async () => {
    installApi({ deferDocument: true });
    renderReader("/p/prj_test/pdf/doc_1?page=99");
    await waitFor(() => expect(resolveDocument).not.toBeNull());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 400));
    });
    expect(apiMock.put).not.toHaveBeenCalled();
    expect(currentSearch().get("page")).toBe("99");

    await act(async () => {
      resolveDocument!();
    });
    await waitForSections(3);
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页");
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 2 }),
      { timeout: 2000 },
    );
    expect(apiMock.put).not.toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 99 });
  });

  it("负数或非法页码回退到第 1 页并保存 0", async () => {
    for (const page of ["-5", "abc"]) {
      apiMock.put.mockClear();
      const { unmount } = renderReader(`/p/prj_test/pdf/doc_1?page=${page}`);
      await waitForSections(3);
      await waitFor(() => expect(currentSearch().get("page")).toBe("0"));
      expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 页");
      await waitFor(
        () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 0 }),
        { timeout: 2000 },
      );
      unmount();
    }
  });

  it("文档信息读取失败可重试", async () => {
    installApi({ failDocumentOnce: true });
    renderReader("/p/prj_test/pdf/doc_1?page=0");

    expect(await screen.findByText("无法读取文档信息")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试文档信息" }));
    await waitForSections(3);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
  });

  it("进度保存失败显示错误提示", async () => {
    apiMock.put.mockRejectedValue(new Error("网络中断"));
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    await waitFor(
      () => expect(uiMock.pushToast).toHaveBeenCalledWith(expect.stringContaining("阅读进度保存失败"), "error"),
      { timeout: 2000 },
    );
  });

  it("连续翻页时进度保存串行执行", async () => {
    let resolveFirst: (() => void) | null = null;
    const order: number[] = [];
    apiMock.put.mockImplementation((_path: string, body: { page_index: number }) => {
      order.push(body.page_index);
      if (body.page_index === 0) {
        return new Promise((resolve) => {
          resolveFirst = () => resolve({});
        });
      }
      return Promise.resolve({});
    });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    await waitFor(() => expect(order).toEqual([0]), { timeout: 2000 });

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observers.at(-1)!, 1, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("1"));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(order).toEqual([0]);

    await act(async () => {
      resolveFirst!();
    });
    await waitFor(() => expect(order).toEqual([0, 1]));
  });

  it("初始定位完成后当前页数据刷新不会再次滚动", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    renderReader("/p/prj_test/pdf/doc_1?page=1", { client });
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    const scrolls = scrollIntoViewMock.mock.calls.length;

    const updatedPage: PagePayload = {
      ...PAGES[1],
      text: "第二页正文（更新）",
      blocks: [{ ...PAGES[1].blocks[0], text: "第二页正文（更新）" }],
    };
    await act(async () => {
      client.setQueryData(["page", "doc_1", 1], updatedPage, { updatedAt: Date.now() + 10_000 });
    });

    expect(await within(pageSection(1)).findByText("第二页正文（更新）")).toBeInTheDocument();
    expect(scrollIntoViewMock).toHaveBeenCalledTimes(scrolls);
  });

  it("保护期内记录待同步页，scrollTop 变化后 scrollend 回放一次", async () => {
    installApi({ pages: [PAGES[0], EMPTY_PAGE, PAGES[2]] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(within(pageSection(1)).getByText("暂无页内文本。")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;

    startUserScroll();
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    expect(currentSearch().get("page")).toBe("1");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 页");

    const container = document.querySelector<HTMLElement>(".reader-document")!;
    const scrollsBefore = scrollIntoViewMock.mock.calls.length;
    container.scrollTop = 240;
    await completeProgrammaticScroll();

    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页");
    expect(scrollIntoViewMock).toHaveBeenCalledTimes(scrollsBefore);
  });

  it("保护期内目标页与上一页同现时仍回放上一页", async () => {
    installApi({ pages: [PAGES[0], EMPTY_PAGE, PAGES[2]] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(within(pageSection(1)).getByText("暂无页内文本。")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;

    startUserScroll();
    await act(async () => {
      triggerPages(
        observer,
        [
          { pageIndex: 0, top: 10 },
          { pageIndex: 1, top: 300 },
        ],
        performance.now() + 10_000,
      );
    });
    expect(currentSearch().get("page")).toBe("1");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 页");

    const container = document.querySelector<HTMLElement>(".reader-document")!;
    container.scrollTop = 240;
    await completeProgrammaticScroll();

    await waitFor(() => expect(currentSearch().get("page")).toBe("0"));
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 页");
    expect(document.querySelector(".pdf-meta")).toHaveTextContent("P1 / 3");
    expect(pdfPagesRequested).toContain(1);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
  });

  it("Promise 异步完成后程序位置不触发 pending 回放", async () => {
    installProgrammaticGeometry(500);
    let resolveScroll: (() => void) | null = null;
    scrollIntoViewMock.mockImplementation(() => new Promise<void>((resolve) => {
      resolveScroll = resolve;
    }));
    installApi();
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    await waitFor(() => expect(resolveScroll).not.toBeNull());
    const observer = observers.at(-1)!;

    startUserScroll();
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    expect(currentSearch().get("page")).toBe("1");

    const container = document.querySelector<HTMLElement>(".reader-document")!;
    container.scrollTop = 500;
    await act(async () => {
      resolveScroll!();
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(currentSearch().get("page")).toBe("1");

    container.scrollTop = 700;
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
  });

  it("Promise 完成前用户已离开期望位置时回放 pending", async () => {
    installProgrammaticGeometry(500);
    let resolveScroll: (() => void) | null = null;
    scrollIntoViewMock.mockImplementation(() => new Promise<void>((resolve) => {
      resolveScroll = resolve;
    }));
    installApi();
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    await waitFor(() => expect(resolveScroll).not.toBeNull());
    const observer = observers.at(-1)!;

    startUserScroll();
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    expect(currentSearch().get("page")).toBe("1");

    const container = document.querySelector<HTMLElement>(".reader-document")!;
    container.scrollTop = 700;
    await act(async () => {
      resolveScroll!();
    });
    await act(async () => {
      await Promise.resolve();
    });

    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 页");
    expect(document.querySelector(".pdf-meta")).toHaveTextContent("P3 / 3");
    expect(pdfPagesRequested).toContain(3);
  });

  it("没有后续 scrollTop 变化时不回放待同步页", async () => {
    installApi({ pages: [PAGES[0], EMPTY_PAGE, PAGES[2]] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(within(pageSection(1)).getByText("暂无页内文本。")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;

    startUserScroll();
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    expect(currentSearch().get("page")).toBe("1");

    await completeProgrammaticScroll();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(currentSearch().get("page")).toBe("1");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 页");

    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
  });

  it("目标已可见时 100ms 滚动空闲 fallback 会结束深链接保护", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));

    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 150));
    });
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
  });

  it("scrollIntoView 返回 Promise 时按完成释放深链接保护", async () => {
    scrollIntoViewMock.mockReturnValue(Promise.resolve());
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    expect(await within(pageSection(1)).findByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
  });

  it("滚回已加载页不重复请求，显式 refetch 仍生效", async () => {
    const { client } = renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    expect(await within(pageSection(0)).findByText("第一页正文")).toBeInTheDocument();
    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(1);

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await completeProgrammaticScroll();
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(await within(pageSection(2)).findByText("第三页正文")).toBeInTheDocument();
    expect(pagePaths().filter((path) => path.endsWith("/pages/2"))).toHaveLength(1);

    await act(async () => {
      triggerPage(observers.at(-1)!, 0, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("0"));
    expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(1);
    expect(pagePaths().filter((path) => path.endsWith("/pages/1"))).toHaveLength(1);

    await client.refetchQueries({ queryKey: ["page", "doc_1", 0] });
    expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(2);
  });

  it("证据 Map 按页缓存，单页更新不改变其他页引用", async () => {
    const { collectEvidenceMaps } = await import("../src/features/pdf/PdfPage");
    const cache = new Map<string, { payload: PagePayload; map: Map<string, string> }>();
    const page1 = { pageIndex: 1, payload: PAGES[1] };
    const page2 = { pageIndex: 2, payload: PAGES[2] };
    const first = collectEvidenceMaps("doc_1", [page1, page2], cache);
    expect(first.get(1)?.get("block-1")).toBe("EV-2");

    const updatedPage2 = {
      pageIndex: 2,
      payload: { ...PAGES[2], text: "第三页更新", blocks: [{ ...PAGES[2].blocks[0], text: "第三页更新" }] },
    };
    const second = collectEvidenceMaps("doc_1", [page1, updatedPage2], cache);
    expect(second.get(1)).toBe(first.get(1));
    expect(second.get(2)).not.toBe(first.get(2));
  });
});
