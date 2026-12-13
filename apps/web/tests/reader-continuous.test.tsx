import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import type { Annotation, DocumentDetail, PagePayload } from "../src/api/types";
import { PdfPage } from "../src/features/pdf/PdfPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), destroy: vi.fn(), workerOptions: { workerSrc: "" }, TextLayer: vi.fn() }));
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
  TextLayer: pdfMock.TextLayer,
}));
vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_test",
      name: "测试项目",
      authors: [],
      documents: [
        { id: "doc_1", paper_no: "P1", title: "连续阅读论文", authors: [], year: 2025, doi: null, status: "ready", quality: "high", page_count: 3, has_card: false, last_page_index: 0, reading_status: "unread" },
        { id: "doc_2", paper_no: "P2", title: "第二篇论文", authors: [], year: 2025, doi: null, status: "ready", quality: "high", page_count: 3, has_card: false, last_page_index: 0, reading_status: "unread" },
      ],
    },
    refetch: vi.fn(),
  }),
}));
vi.mock("../src/features/chat/ChatContext", () => ({ useChat: () => ({ ask: vi.fn() }) }));
vi.mock("../src/stores/ui", () => ({
  useUiStore: (selector: (state: { setDrawerOpen: () => void; pushToast: () => void }) => unknown) => selector(uiMock),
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
const DOCUMENT_2: DocumentDetail = { ...DOCUMENT, id: "doc_2", paper_no: "P2", title: "第二篇论文" };

function block(pageIndex: number, text: string, id = `block-${pageIndex}`, blockType: string | null = "body"): PagePayload["blocks"][number] {
  return { id, block_no: 0, kind: "text", bbox: [0.1, 0.1, 0.9, 0.2], text, section: "methods", indexed: true, block_type: blockType };
}

function makePage(pageIndex: number, text: string, extraBlocks: PagePayload["blocks"] = []): PagePayload {
  return {
    page_index: pageIndex,
    width: 600,
    height: 800,
    rotation: 0,
    text,
    text_source: "mineru_native",
    blocks: [block(pageIndex, text), ...extraBlocks],
    evidence: [],
  };
}

const PAGES: PagePayload[] = [
  makePage(0, "第一页正文", [block(0, "基金项目：国家自然科学基金（12345678）", "fund-0")]),
  { ...makePage(1, "第二页正文"), evidence: [{ id: "EV-2", block_id: "block-1", bbox: [0.1, 0.2, 0.3, 0.4], quote: "第二页正文", state: "active" }] },
  makePage(2, "第三页正文"),
];

const PAGES_4: PagePayload[] = [...PAGES, { ...makePage(3, "第四页正文"), evidence: [{ id: "EV-3", block_id: "block-3", bbox: [0.2, 0.3, 0.5, 0.6], quote: "第四页正文", state: "active" }] }];
const PAGES_6: PagePayload[] = [...PAGES_4, makePage(4, "第五页正文"), makePage(5, "第六页正文")];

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
  disconnect: ReturnType<typeof vi.fn>;
}

const NOTE_PAGE_2: Annotation = {
  id: "note-page-2",
  project_id: "prj_test",
  document_id: "doc_1",
  evidence_id: "EV-2",
  kind: "support",
  comment: "第二页已有批注",
  quote: "第二页正文",
  created_at: null,
  locator: { page_index: 1, block_id: "block-1", evidence_ids: ["EV-2"] },
};

let observers: ObserverRecord[] = [];
let pdfPagesRequested: number[] = [];
let pdfRenders: Array<{ pageNumber: number; cancel: ReturnType<typeof vi.fn> }> = [];
let scrollIntoViewMock: ReturnType<typeof vi.fn>;
let resolveDocument: (() => void) | null = null;
let resolveDeferredPage: ((index: number) => void) | null = null;
let resolveProgress: ((index: number) => void) | null = null;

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

function installApi(options: {
  failPageOnce?: number;
  notParsed?: boolean;
  annotations?: Annotation[];
  pages?: PagePayload[];
  document?: DocumentDetail;
  deferDocument?: boolean;
  failDocumentOnce?: boolean;
  deferPages?: number[];
  deferProgress?: boolean;
  failProgress?: boolean;
} = {}) {
  const pages = options.pages ?? PAGES;
  const document = options.document ?? { ...DOCUMENT, page_count: pages.length };
  let failedPage = false;
  let failedDocument = false;
  const deferredResolvers = new Map<number, () => void>();
  resolveDocument = null;
  resolveDeferredPage = (index) => deferredResolvers.get(index)?.();
  resolveProgress = null;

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
    if (path.endsWith("/progress")) {
      if (options.failProgress) throw new Error("进度读取失败");
      if (options.deferProgress) {
        return new Promise<{ last_page_index: number }>((resolve) => {
          resolveProgress = (index) => resolve({ last_page_index: index });
        });
      }
      return { last_page_index: 0 };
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
  apiMock.put.mockImplementation(async (_path: string, body: { page_index: number }) => ({
    document_id: "doc_1",
    last_page_index: body.page_index,
    max_page_read: body.page_index,
    status: "in_progress",
    updated_at: null,
  }));
  apiMock.post.mockResolvedValue({ id: "note-created" });
}

interface SPAProgressOptions {
  serverPage?: number;
  gets?: Array<"ok" | "defer" | "fail">;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

interface ProgressPayload {
  document_id: string;
  last_page_index: number;
  max_page_read: number;
  status: string;
  updated_at: null;
}

function progressPayload(index: number): ProgressPayload {
  return {
    document_id: "doc_1",
    last_page_index: index,
    max_page_read: index,
    status: "in_progress",
    updated_at: null,
  };
}

function installProgressCoordinationApi(options: {
  serverPage?: number;
  deferFirstGet?: boolean;
  deferFirstPut?: boolean;
} = {}) {
  let serverPage = options.serverPage ?? 0;
  let getCount = 0;
  const putPages: number[] = [];
  const firstGet = deferred<{ last_page_index: number }>();
  const firstPut = deferred<ProgressPayload>();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/documents/doc_1") return { ...DOCUMENT, page_count: PAGES.length };
    if (path.endsWith("/progress")) {
      getCount += 1;
      if (options.deferFirstGet && getCount === 1) {
        const snapshot = serverPage;
        const response = await firstGet.promise;
        return { last_page_index: response.last_page_index ?? snapshot };
      }
      return { last_page_index: serverPage };
    }
    const match = path.match(/\/api\/v1\/documents\/doc_1\/pages\/(\d+)$/);
    if (match) return PAGES[Number(match[1])];
    if (path.startsWith("/api/v1/projects/prj_test/annotations")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
  apiMock.put.mockImplementation((_path: string, body: { page_index: number }) => {
    putPages.push(body.page_index);
    const payload = progressPayload(body.page_index);
    if (options.deferFirstPut && putPages.length === 1) {
      return firstPut.promise.then((saved) => {
        serverPage = saved.last_page_index;
        return saved;
      });
    }
    serverPage = body.page_index;
    return Promise.resolve(payload);
  });
  return {
    getCount: () => getCount,
    putPages,
    serverPage: () => serverPage,
    resolveFirstGet: (index: number) => firstGet.resolve({ last_page_index: index }),
    resolveFirstPut: (index: number) => firstPut.resolve(progressPayload(index)),
  };
}

function installSpaApi(options: SPAProgressOptions = {}) {
  let serverPage = options.serverPage ?? 0;
  let getCount = 0;
  const deferred: Array<(value: { last_page_index: number }) => void> = [];
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/documents/doc_1") return { ...DOCUMENT, page_count: PAGES.length };
    if (path.endsWith("/progress")) {
      const mode = options.gets?.[getCount] ?? "ok";
      getCount += 1;
      if (mode === "fail") throw new Error("进度读取失败");
      if (mode === "defer") {
        return new Promise<{ last_page_index: number }>((resolve) => {
          deferred.push(resolve);
        });
      }
      return { last_page_index: serverPage };
    }
    const match = path.match(/\/api\/v1\/documents\/doc_1\/pages\/(\d+)$/);
    if (match) return PAGES[Number(match[1])];
    if (path.startsWith("/api/v1/projects/prj_test/annotations")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
  apiMock.put.mockImplementation(async (_path: string, body: { page_index: number }) => {
    serverPage = body.page_index;
    return {
      document_id: "doc_1",
      last_page_index: serverPage,
      max_page_read: serverPage,
      status: "in_progress",
      updated_at: null,
    };
  });
  return {
    resolve: (index: number) => deferred.shift()?.({ last_page_index: index }),
    serverPage: () => serverPage,
    getCount: () => getCount,
  };
}

function installPdf(options: { pendingPages?: number[]; failingOnce?: boolean } = {}) {
  pdfPagesRequested = [];
  pdfRenders = [];
  pdfMock.getDocument.mockReset();
  pdfMock.destroy.mockReset();
  pdfMock.TextLayer.mockReset();
  pdfMock.TextLayer.mockImplementation(() => ({ render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() }));
  if (options.failingOnce) pdfMock.getDocument.mockImplementationOnce(() => ({ promise: Promise.reject(new Error("PDF 下载失败")) }));
  pdfMock.getDocument.mockImplementation(() => ({
    promise: Promise.resolve({
      numPages: 3,
      getPage: vi.fn(async (pageNumber: number) => {
        pdfPagesRequested.push(pageNumber);
        return {
          getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 0 }),
          render: () => {
            const cancel = vi.fn();
            const promise = options.pendingPages?.includes(pageNumber) ? new Promise<void>(() => {}) : Promise.resolve();
            pdfRenders.push({ pageNumber, cancel });
            return { promise, cancel };
          },
          getTextContent: vi.fn().mockResolvedValue({ items: [] }),
        };
      }),
      destroy: pdfMock.destroy,
    }),
    destroy: pdfMock.destroy,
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
  const client = options.client ?? new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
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

function rect(top: number, height = 80): DOMRect {
  const bottom = top + height;
  return {
    top,
    bottom,
    left: 0,
    right: 600,
    width: 600,
    height,
    x: 0,
    y: top,
    toJSON: () => ({}),
  } as DOMRect;
}

function mockReflowVisibility(dialog: HTMLElement, visiblePage: number) {
  const body = dialog.querySelector<HTMLElement>(".reader-reflow-body");
  if (!body) throw new Error("reflow body is missing");
  vi.spyOn(body, "getBoundingClientRect").mockReturnValue(rect(0, 600));
  dialog.querySelectorAll<HTMLElement>("[data-reflow-page]").forEach((section) => {
    const index = Number(section.dataset.reflowPage);
    vi.spyOn(section, "getBoundingClientRect").mockReturnValue(rect(index === visiblePage ? 50 : -400 + index * 10));
  });
  return body;
}

function triggerPage(observer: ObserverRecord, pageIndex: number, time = performance.now()) {
  const target = document.querySelector(`[data-page-index="${pageIndex}"]`);
  observer.callback(
    [{ isIntersecting: true, target, boundingClientRect: { top: 100 }, time } as unknown as IntersectionObserverEntry],
    observer as unknown as IntersectionObserver,
  );
}

async function openReflow() {
  fireEvent.click(screen.getByRole("button", { name: "重排（辅助）" }));
  return screen.findByRole("dialog", { name: /重排（辅助，非原文）/ });
}

const originalScrollIntoView = Element.prototype.scrollIntoView;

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
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({}) as never);
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, value: 900 });
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  window.getSelection()?.removeAllRanges();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("原文优先连续阅读", () => {
  it("默认连续原文页，翻页按钮可用，重排抽屉显示正文与行政信息", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
    expect(screen.getByRole("button", { name: "上一页" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下一页" })).toBeInTheDocument();
    expect(screen.queryByText("第一页正文")).toBeNull();
    await screen.findByLabelText("PDF 第 1 页");

    const dialog = await openReflow();
    expect(await within(dialog).findByText("第一页正文")).toBeInTheDocument();
    const details = dialog.querySelector<HTMLDetailsElement>("details.reader-administrative")!;
    expect(details.open).toBe(false);
    expect(within(details).getByText("基金项目：国家自然科学基金（12345678）")).toBeInTheDocument();
    expect(details.querySelector("summary")).toHaveTextContent("出版与作者信息（1）");
  });

  it("深链接保留第二页证据，观察器同步页码与进度，卸载清理", async () => {
    const { unmount } = renderReader("/p/prj_test/pdf/doc_1?page=1&evidence=EV-2");
    await waitForSections(3);
    const highlight = await screen.findByTestId("evidence-highlight");
    expect(highlight).toHaveStyle({ left: "10%", top: "20%", width: "20%", height: "20%" });
    await waitFor(() => expect(scrollIntoViewMock).toHaveBeenCalledWith({ block: "start" }));
    expect(currentSearch().get("page")).toBe("1");
    expect(currentSearch().get("evidence")).toBe("EV-2");
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }),
      { timeout: 2000 },
    );

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    const observer = observers.at(-1)!;
    await act(async () => {
      triggerPage(observer, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    expect(currentSearch().get("evidence")).toBe("EV-2");
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 / 3 页");
    await waitFor(
      () => expect(apiMock.put).toHaveBeenLastCalledWith("/api/v1/documents/doc_1/progress", { page_index: 2 }),
      { timeout: 2000 },
    );
    expect(pdfPagesRequested).toContain(3);

    const currentObserver = observers.at(-1)!;
    unmount();
    expect(currentObserver.disconnect).toHaveBeenCalled();
    expect(pdfMock.destroy).toHaveBeenCalledTimes(1);
  });

  it("单页文本失败只影响该页，局部重试后恢复且不遮挡原文", async () => {
    installApi({ failPageOnce: 1 });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    await screen.findByLabelText("PDF 第 2 页");
    expect(document.querySelector('[data-page-index="1"] canvas')).not.toBeNull();

    const dialog = await openReflow();
    const failedSection = dialog.querySelector<HTMLElement>('[data-reflow-page="1"]')!;
    expect(await within(failedSection).findByText("页面读取失败")).toBeInTheDocument();
    expect(within(dialog).getByText("第一页正文")).toBeInTheDocument();
    expect(within(dialog).getByText("第三页正文")).toBeInTheDocument();

    fireEvent.click(within(failedSection).getByRole("button", { name: "重试本页" }));
    expect(await within(failedSection).findByText("第二页正文")).toBeInTheDocument();
    expect(within(failedSection).queryByText("页面读取失败")).toBeNull();
  });

  it("NOT_PARSED 保留未解析卡片与解析入口", async () => {
    installApi({ notParsed: true });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    expect(await screen.findByText("尚未解析")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析该文献" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/p/prj_test/tasks");
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
  });

  it("翻到远处时取消迟到的渲染并复用同一个 PDF 文档实例", async () => {
    installApi({ pages: PAGES_6, document: { ...DOCUMENT, page_count: 6 } });
    installPdf({ pendingPages: [1] });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(6);
    await screen.findByLabelText("PDF 第 1 页");
    await waitFor(() => expect(pdfRenders.some((render) => render.pageNumber === 1)).toBe(true));
    const firstRender = pdfRenders.find((render) => render.pageNumber === 1)!;

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(firstRender.cancel).not.toHaveBeenCalled();
    for (let step = 0; step < 3; step += 1) {
      fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    }
    await screen.findByText("第 5 / 6 页");
    await waitFor(() => expect(firstRender.cancel).toHaveBeenCalled());
    expect(pdfMock.getDocument).toHaveBeenCalledTimes(1);
  });

  it("重排抽屉内批注键盘可达", async () => {
    installApi({ annotations: [NOTE_PAGE_2] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    const dialog = await openReflow();
    const paragraph = await within(dialog).findByText("第二页正文");
    const blockElement = paragraph.closest<HTMLElement>("[data-paragraph-key]")!;
    expect(within(dialog).getByText("第二页已有批注")).toBeInTheDocument();
    blockElement.focus();
    expect(document.activeElement).toBe(blockElement);

    const text = paragraph.firstChild!;
    const range = document.createRange();
    range.setStart(text, 0);
    range.setEnd(text, 4);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.keyDown(blockElement, { key: "F10", shiftKey: true });
    fireEvent.click(await screen.findByRole("menuitem", { name: "加批注" }));
    const input = await screen.findByLabelText("添加批注");
    await waitFor(() => expect(input).toHaveFocus());
    fireEvent.change(input, { target: { value: "抽屉批注" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        "/api/v1/documents/doc_1/annotations",
        expect.objectContaining({ locator: { page_index: 1, block_id: "block-1", evidence_ids: ["EV-2"] } }),
      ),
    );
  });

  it("切换文章会销毁旧文档并定位新文章", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByLabelText("切换当前阅读文章"), { target: { value: "doc_2" } });
    expect(await screen.findByText("第二篇论文")).toBeInTheDocument();
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(pdfMock.destroy.mock.calls.length).toBeGreaterThan(0));
  });

  it("PDF 加载失败可重试", async () => {
    installPdf({ failingOnce: true });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    expect(await screen.findByText(/PDF 渲染失败/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试渲染" }));
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(2));
    expect(await screen.findByLabelText("PDF 第 1 页")).toBeInTheDocument();
  });

  it("懒加载只请求当前页前后两页，滚动接近时再加载且缓存页不重复请求", async () => {
    installApi({ pages: PAGES_6, document: { ...DOCUMENT, page_count: 6 } });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(6);
    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    await waitFor(() =>
      expect(pagePaths()).toEqual(
        expect.arrayContaining([
          "/api/v1/documents/doc_1/pages/0",
          "/api/v1/documents/doc_1/pages/1",
          "/api/v1/documents/doc_1/pages/2",
          "/api/v1/documents/doc_1/pages/3",
        ]),
      ),
    );
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/4");
    expect(document.querySelector('[data-page-index="5"]')).toHaveAttribute("aria-busy", "true");

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      triggerPage(observers.at(-1)!, 3, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("3"));
    await waitFor(() => expect(pagePaths()).toContain("/api/v1/documents/doc_1/pages/4"));
    for (const index of [0, 1, 2, 3, 4]) {
      expect(pagePaths().filter((path) => path.endsWith(`/pages/${index}`))).toHaveLength(1);
    }
  });

  it("深链接目标页数据到达后重新定位并显示证据", async () => {
    installApi({ pages: PAGES_4, document: { ...DOCUMENT, page_count: 4 }, deferPages: [3] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(4);
    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));

    const scrollsBeforeLink = scrollIntoViewMock.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "新深链接" }));
    await waitFor(() => expect(currentSearch().get("page")).toBe("3"));
    expect(currentSearch().get("evidence")).toBe("EV-3");
    await waitFor(() => expect(scrollIntoViewMock.mock.calls.length).toBeGreaterThan(scrollsBeforeLink));
    expect(pageSection(3).querySelector("canvas")).not.toBeNull();

    await act(async () => {
      resolveDeferredPage!(3);
    });
    const dialog = await openReflow();
    expect(await within(dialog).findByText("第四页正文")).toBeInTheDocument();
    expect(await screen.findByTestId("evidence-highlight")).toBeInTheDocument();
    expect(currentSearch().get("page")).toBe("3");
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
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 / 3 页");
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
      expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 / 3 页");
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
    expect(await screen.findByRole("heading", { name: "连续阅读论文" })).toBeInTheDocument();
    await waitForSections(3);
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

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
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

  it("进度查询未完成时不写默认 0 页，成功后保存恢复页", async () => {
    installApi({ deferProgress: true });
    renderReader("/p/prj_test/pdf/doc_1");
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(apiMock.put).not.toHaveBeenCalled();
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress");

    await act(async () => {
      resolveProgress!(1);
    });
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 / 3 页"));
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }),
      { timeout: 2000 },
    );
  });

  it("进度查询失败时不写回 0 且仍可阅读原文", async () => {
    installApi({ failProgress: true });
    renderReader("/p/prj_test/pdf/doc_1");
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(apiMock.put).not.toHaveBeenCalled();
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 / 3 页");
  });

  it("保存成功后立即同步 progress 查询缓存", async () => {
    const { client } = renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }));
    await waitFor(() =>
      expect(client.getQueryData(["progress", "doc_1"])).toEqual(expect.objectContaining({ last_page_index: 1 })),
    );
  });

  it("fresh 缓存重进仍等待本次 progress 读取，不放行旧页保存", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    client.setQueryData(["progress", "doc_1"], { last_page_index: 0 });
    const spa = installSpaApi({ serverPage: 2 });
    renderReader("/p/prj_test/pdf/doc_1", { client });
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(spa.getCount()).toBeGreaterThanOrEqual(1);
    expect(apiMock.put).not.toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 0 });
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 3 / 3 页"));
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 2 }),
      { timeout: 2000 },
    );
  });

  it("stale 缓存 deferred refetch 期间不保存旧页，完成后恢复服务端页", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    client.setQueryData(["progress", "doc_1"], { last_page_index: 0 }, { updatedAt: Date.now() - 10_000 });
    const spa = installSpaApi({ serverPage: 1, gets: ["defer"] });
    renderReader("/p/prj_test/pdf/doc_1", { client });
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(apiMock.put).not.toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 0 });

    await act(async () => {
      spa.resolve(1);
    });
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 / 3 页"));
    await waitFor(
      () => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }),
      { timeout: 2000 },
    );
    expect(apiMock.put).not.toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 0 });
  });

  it("stale 缓存 refetch 失败时不回写旧页且仍可阅读", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    client.setQueryData(["progress", "doc_1"], { last_page_index: 0 }, { updatedAt: Date.now() - 10_000 });
    installSpaApi({ serverPage: 1, gets: ["fail"] });
    renderReader("/p/prj_test/pdf/doc_1", { client });
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(apiMock.put).not.toHaveBeenCalled();
    expect(document.querySelector('[data-view="original"]')).not.toBeNull();
    expect(document.querySelector(".paper-no")).toHaveTextContent("第 1 / 3 页");
  });

  it("保存后离开再以无 page 重进恢复服务端位置，不回写旧页", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    const spa = installSpaApi({ serverPage: 0 });
    const first = renderReader("/p/prj_test/pdf/doc_1?page=0", { client });
    await waitForSections(3);
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => expect(apiMock.put).toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 1 }));
    await waitFor(() =>
      expect(client.getQueryData(["progress", "doc_1"])).toEqual(expect.objectContaining({ last_page_index: 1 })),
    );
    expect(spa.serverPage()).toBe(1);
    first.unmount();
    apiMock.put.mockClear();

    renderReader("/p/prj_test/pdf/doc_1", { client });
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(apiMock.put).not.toHaveBeenCalledWith("/api/v1/documents/doc_1/progress", { page_index: 0 });
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 / 3 页"));
  });

  it("上一轮 deferred PUT 未完成时重进不排队旧页覆盖", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    const coordination = installProgressCoordinationApi({ serverPage: 0, deferFirstPut: true });
    const first = renderReader("/p/prj_test/pdf/doc_1?page=0", { client });
    await waitForSections(3);
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => expect(coordination.putPages).toEqual([1]));
    first.unmount();

    renderReader("/p/prj_test/pdf/doc_1", { client });
    await waitForSections(3);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450));
    });
    expect(coordination.putPages).toEqual([1]);

    await act(async () => {
      coordination.resolveFirstPut(1);
    });
    await waitFor(() => expect(document.querySelector(".paper-no")).toHaveTextContent("第 2 / 3 页"));
    await waitFor(() => expect(coordination.serverPage()).toBe(1));
    expect(coordination.putPages).not.toContain(0);
    await waitFor(() =>
      expect(client.getQueryData(["progress", "doc_1"])).toEqual(expect.objectContaining({ last_page_index: 1 })),
    );
  });

  it("旧 progress GET 在 PUT 成功后返回不覆盖新页", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5000 }, mutations: { retry: false } } });
    const coordination = installProgressCoordinationApi({ serverPage: 0, deferFirstGet: true });
    renderReader("/p/prj_test/pdf/doc_1?page=0", { client });
    await waitForSections(3);
    await waitFor(() => expect(coordination.getCount()).toBe(1));

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => expect(coordination.putPages).toEqual([1]));
    await act(async () => {
      coordination.resolveFirstGet(0);
    });

    expect(coordination.serverPage()).toBe(1);
    await waitFor(() =>
      expect(client.getQueryData(["progress", "doc_1"])).toEqual(expect.objectContaining({ last_page_index: 1 })),
    );
    expect(await screen.findByText("第 2 / 3 页")).toBeInTheDocument();
    expect(coordination.putPages).not.toContain(0);
  });

  it("重排 dialog 关闭先调用 native close()，Escape 与按钮共用", async () => {
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    const dialog = await openReflow();
    const closeSpy = vi.spyOn(dialog as HTMLDialogElement, "close");
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(closeSpy).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /重排（辅助，非原文）/ })).toBeNull());

    const reopened = await openReflow();
    const secondClose = vi.spyOn(reopened as HTMLDialogElement, "close");
    fireEvent.click(within(reopened).getByRole("button", { name: "关闭重排" }));
    await waitFor(() => expect(secondClose).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: /重排（辅助，非原文）/ })).toBeNull());
  });

  it("重排按可见页单独加载窗口，滚到第 6 页才请求窗口外页", async () => {
    installApi({ pages: PAGES_6, document: { ...DOCUMENT, page_count: 6 } });
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(6);
    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    await waitFor(() => expect(pagePaths()).toContain("/api/v1/documents/doc_1/pages/0"));
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/5");

    const dialog = await openReflow();
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/5");
    expect(pagePaths()).not.toContain("/api/v1/documents/doc_1/pages/3");
    const body = mockReflowVisibility(dialog, 5);
    fireEvent.scroll(body);

    await waitFor(() => expect(pagePaths()).toContain("/api/v1/documents/doc_1/pages/5"));
    const lastPage = dialog.querySelector<HTMLElement>('[data-reflow-page="5"]')!;
    expect(await within(lastPage).findByText("第六页正文")).toBeInTheDocument();
  });

  it("重排辅助信息只显示一次来源页标题", async () => {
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
    const dialog = await openReflow();
    const details = dialog.querySelector<HTMLDetailsElement>("details.reader-administrative")!;
    expect(details.querySelector("summary")).toHaveTextContent("出版与作者信息（2）");
    const headings = within(details).queryAllByRole("heading");
    expect(headings).toHaveLength(1);
    expect(headings[0]).toHaveTextContent("来源：第 1 页");
    expect(within(details).queryByText("正文")).not.toBeInTheDocument();
  });

  it("有缓存正文时刷新失败仍显示正文并提示", async () => {
    const { client } = renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    const dialog = await openReflow();
    expect(await within(dialog).findByText("第二页正文")).toBeInTheDocument();

    apiMock.get.mockImplementation(async (path: string) => {
      if (path.endsWith("/pages/1")) throw new Error("刷新失败");
      throw new Error(`unexpected GET: ${path}`);
    });
    await client.refetchQueries({ queryKey: ["page", "doc_1", 1] });

    expect(within(dialog).getByText("第二页正文")).toBeInTheDocument();
    await waitFor(() => expect(within(dialog).getByText(/本页刷新失败/)).toBeInTheDocument());
  });

  it("滚回已加载页不重复请求，显式 refetch 仍生效", async () => {
    const { client } = renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(3);
    const pagePaths = () => apiMock.get.mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/pages/"));
    await waitFor(() => expect(pagePaths()).toContain("/api/v1/documents/doc_1/pages/0"));
    expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(1);

    await waitFor(() => expect(observers.length).toBeGreaterThan(0));
    await act(async () => {
      triggerPage(observers.at(-1)!, 2, performance.now() + 10_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("2"));
    await act(async () => {
      triggerPage(observers.at(-1)!, 0, performance.now() + 20_000);
    });
    await waitFor(() => expect(currentSearch().get("page")).toBe("0"));
    expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(1);

    await client.refetchQueries({ queryKey: ["page", "doc_1", 0] });
    await waitFor(() => expect(pagePaths().filter((path) => path.endsWith("/pages/0"))).toHaveLength(2));
  });

  it("初始定位后当前页数据刷新不会再次滚动", async () => {
    const { client } = renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    const dialog = await openReflow();
    expect(await within(dialog).findByText("第二页正文")).toBeInTheDocument();
    await act(async () => {
      await Promise.resolve();
    });
    const scrolls = scrollIntoViewMock.mock.calls.length;

    const updatedPage: PagePayload = {
      ...PAGES[1],
      text: "第二页正文（更新）",
      blocks: [{ ...PAGES[1].blocks[0], text: "第二页正文（更新）" }],
    };
    await act(async () => {
      client.setQueryData(["page", "doc_1", 1], updatedPage, { updatedAt: Date.now() + 10_000 });
    });

    expect(await within(dialog).findByText("第二页正文（更新）")).toBeInTheDocument();
    expect(scrollIntoViewMock).toHaveBeenCalledTimes(scrolls);
  });

  it("空页不显示正文但仍可通过重排查看其它页", async () => {
    installApi({ pages: [PAGES[0], EMPTY_PAGE, PAGES[2]] });
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);
    const dialog = await openReflow();
    const emptySection = dialog.querySelector<HTMLElement>('[data-reflow-page="1"]')!;
    expect(within(emptySection).getByText("暂无页内文本。")).toBeInTheDocument();
    expect(within(dialog).getByText("第一页正文")).toBeInTheDocument();
  });
});
