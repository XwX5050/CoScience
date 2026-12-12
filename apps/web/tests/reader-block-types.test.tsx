import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DocumentDetail, PagePayload } from "../src/api/types";
import { MarginNotes } from "../src/features/pdf/MarginNotes";
import { PdfPage } from "../src/features/pdf/PdfPage";
import { arrangeReadingPages, type ReaderBlock } from "../src/features/pdf/readingOrder";
import { pageSourceBadge } from "../src/features/pdf/sourceBadges";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), workerOptions: { workerSrc: "" } }));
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
          title: "结构化阅读论文",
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

function rb(id: string, text: string, blockType: string | null = null, section: string | null = null): ReaderBlock {
  return { id, text, section, blockType };
}

function pageBlock(
  id: string,
  text: string,
  blockType: string | null,
  section: string | null = null,
  bbox: number[] = [0.1, 0.1, 0.9, 0.2],
): PagePayload["blocks"][number] {
  return { id, block_no: 0, kind: "text", bbox, text, section, indexed: true, block_type: blockType };
}

function legacyBlock(id: string, text: string, indexed = true): PagePayload["blocks"][number] {
  return { id, block_no: 0, kind: "text", bbox: [0.1, 0.1, 0.9, 0.2], text, section: null, indexed };
}

function page(pageIndex: number, textSource: string, blocks: PagePayload["blocks"]): PagePayload {
  return { page_index: pageIndex, width: 600, height: 800, rotation: 0, text: "", text_source: textSource, blocks, evidence: [] };
}

const STRUCTURED_PAGES: PagePayload[] = [
  page(0, "mineru_native", [
    pageBlock("title-0", "论文标题", "title"),
    pageBlock("header-0", "RUNNING HEADER", "header"),
    pageBlock("left-0", "LEFT COLUMN", "body", "introduction", [0.1, 0.2, 0.45, 0.3]),
    pageBlock("right-0", "RIGHT COLUMN", "body", "introduction", [0.5, 0.2, 0.9, 0.3]),
    pageBlock("footer-0", "RUNNING FOOTER", "footer"),
    pageBlock("number-0", "42", "page_number"),
  ]),
  page(1, "mineru_ocr", [
    pageBlock("body-1", "OCR paragraph", "body", null, [0.1, 0.1, 0.9, 0.2]),
    pageBlock("heading-1", "References", "heading", "references", [0.1, 0.2, 0.9, 0.25]),
    pageBlock("reference-1", "Smith, J. (2020). A reference.", "reference", "references", [0.1, 0.3, 0.9, 0.35]),
  ]),
  page(2, "unavailable", []),
];

const LEGACY_PAGES: PagePayload[] = [
  page(0, "text_layer", [
    legacyBlock("header-0", "RUNNING HEADER", false),
    legacyBlock("body-0", "LEGACY BODY TEXT"),
    legacyBlock("references-0", "References"),
    legacyBlock("reference-0", "[1] Legacy reference entry."),
  ]),
];

const DOCUMENT: DocumentDetail = {
  id: "doc_1",
  project_id: "prj_test",
  paper_no: "P1",
  title: "结构化阅读论文",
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

class MockIntersectionObserver {
  readonly root = null;
  readonly rootMargin = "";
  readonly thresholds = [0];
  readonly observe = vi.fn();
  readonly unobserve = vi.fn();
  readonly disconnect = vi.fn();
  readonly takeRecords = vi.fn(() => [] as IntersectionObserverEntry[]);

  constructor(_callback: IntersectionObserverCallback) {}
}

function installApi(pages: PagePayload[]) {
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/documents/doc_1") return { ...DOCUMENT, page_count: pages.length };
    const match = path.match(/\/api\/v1\/documents\/doc_1\/pages\/(\d+)$/);
    if (match) return pages[Number(match[1])];
    if (path.startsWith("/api/v1/projects/prj_test/annotations")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
  apiMock.put.mockResolvedValue({});
  apiMock.post.mockResolvedValue({});
}

function installPdf() {
  pdfMock.getDocument.mockImplementation(() => ({
    promise: Promise.resolve({
      getPage: vi.fn(async () => ({
        getViewport: () => ({ width: 600, height: 800 }),
        render: () => ({ promise: Promise.resolve(), cancel: vi.fn() }),
      })),
      destroy: vi.fn(async () => {}),
    }),
  }));
}

function renderReader(entry: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/p/:projectId/pdf/:paperId" element={<PdfPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function pageSection(pageIndex: number): HTMLElement {
  const element = document.querySelector<HTMLElement>(`[data-page-index="${pageIndex}"]`);
  if (!element) throw new Error(`page section ${pageIndex} is not mounted`);
  return element;
}

async function waitForSections(count: number) {
  await waitFor(() => expect(document.querySelectorAll("[data-page-index]")).toHaveLength(count));
}

const originalScrollIntoView = Element.prototype.scrollIntoView;

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.put.mockReset();
  pdfMock.getDocument.mockReset();
  vi.stubGlobal("IntersectionObserver", MockIntersectionObserver);
  Element.prototype.scrollIntoView = vi.fn();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(
    () => ({ clearRect: vi.fn() }) as unknown as CanvasRenderingContext2D,
  );
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("结构化阅读分组", () => {
  it("新解析隐藏 furniture、折叠参考文献并保留正文原生顺序", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        textSource: "mineru_native",
        blocks: [
          rb("title", "论文标题", "title"),
          rb("header", "RUNNING HEADER", "header"),
          rb("left", "LEFT COLUMN", "body", "introduction"),
          rb("right", "RIGHT COLUMN", "body", "introduction"),
          rb("footer", "RUNNING FOOTER", "footer"),
          rb("number", "42", "page_number"),
        ],
      },
      {
        pageIndex: 1,
        textSource: "mineru_basic",
        blocks: [
          rb("body", "Body paragraph", "body", "results"),
          rb("ref-heading", "References", "heading", "references"),
          rb("ref", "Smith, J. (2020).", "reference", "references"),
          rb("ack-heading", "Acknowledgements", "heading", "acknowledgements"),
          rb("ack", "Thanks to the reviewers.", "body", "acknowledgements"),
          rb("appendix-heading", "Appendix A", "heading", "appendix"),
          rb("appendix", "Extra detail.", "body", "appendix"),
          rb("supplementary", "Supplementary note.", "body", "supplementary"),
        ],
      },
    ]);

    expect(result.bodyPages[0].blocks.map((block) => block.id)).toEqual(["left", "right"]);
    expect(result.bodyPages[1].blocks.map((block) => block.id)).toEqual(["body"]);
    expect(result.references.map(({ pageIndex, block }) => `${pageIndex}:${block.id}`)).toEqual([
      "1:ref-heading",
      "1:ref",
      "1:ack-heading",
      "1:ack",
      "1:appendix-heading",
      "1:appendix",
      "1:supplementary",
    ]);
    expect(result.auxiliary).toEqual([]);
    expect(result.unavailablePages).toEqual([]);
  });

  it("旧解析（blockType 全为 null）保持完整旧渲染与对象引用", () => {
    const page0 = { pageIndex: 0, blocks: [rb("header", "RUNNING HEADER"), rb("body", "正文第一段。")] };
    const result = arrangeReadingPages([page0]);
    expect(result.bodyPages[0]).toBe(page0);
    expect(result.bodyPages[0].blocks.map((block) => block.id)).toEqual(["header", "body"]);
    expect(result.references).toEqual([]);
    expect(result.unavailablePages).toEqual([]);
  });

  it("旧解析仍按首页基金字段归末", () => {
    const result = arrangeReadingPages([
      {
        pageIndex: 0,
        blocks: [rb("fund", "基金项目：国家自然科学基金（12345678）"), rb("body", "本研究以某大学课堂为样本。")],
      },
    ]);
    expect(result.auxiliary.map(({ block }) => block.id)).toEqual(["fund"]);
    expect(result.bodyPages[0].blocks.map((block) => block.id)).toEqual(["body"]);
    expect(result.references).toEqual([]);
  });

  it("text_source=unavailable 的页进入不可用列表", () => {
    const result = arrangeReadingPages([
      { pageIndex: 0, textSource: "mineru_native", blocks: [rb("body", "Body", "body")] },
      { pageIndex: 1, textSource: "unavailable", blocks: [] },
      { pageIndex: 2, textSource: "text_layer", blocks: [rb("legacy", "Legacy body")] },
    ]);
    expect(result.unavailablePages).toEqual([1]);
    expect(result.bodyPages.map((item) => item.pageIndex)).toEqual([0, 1, 2]);
  });
});

describe("页面来源徽标", () => {
  it("只为新解析的升级来源和不可用页显示徽标", () => {
    expect(pageSourceBadge("mineru_native")).toBeNull();
    expect(pageSourceBadge("text_layer")).toBeNull();
    expect(pageSourceBadge(undefined)).toBeNull();
    expect(pageSourceBadge("mineru_ocr")?.label).toBe("OCR");
    expect(pageSourceBadge("mineru_basic")?.label).toBe("结构升级");
    expect(pageSourceBadge("mineru_standard")?.label).toBe("增强解析");
    expect(pageSourceBadge("mineru_rotation")?.label).toBe("旋转校正");
    expect(pageSourceBadge("unavailable")).toMatchObject({ label: "本页不可用", tone: "unavailable" });
  });
});

describe("结构化块渲染", () => {
  function renderNotes(blocks: ReaderBlock[], heading?: string | null) {
    return render(
      <MarginNotes
        projectId="project"
        paperId="paper"
        pageIndex={0}
        blocks={blocks}
        annotations={[]}
        evidenceByBlock={new Map()}
        onCreated={vi.fn()}
        heading={heading}
      />,
    );
  }

  it("隐藏页眉、页脚、页码与标题，正文保持原生顺序", () => {
    renderNotes([
      rb("title", "论文标题", "title"),
      rb("header", "RUNNING HEADER", "header"),
      rb("left", "LEFT COLUMN", "body", "introduction"),
      rb("right", "RIGHT COLUMN", "body", "introduction"),
      rb("footer", "RUNNING FOOTER", "footer"),
      rb("number", "42", "page_number"),
    ]);
    expect(screen.queryByText("论文标题")).toBeNull();
    expect(screen.queryByText("RUNNING HEADER")).toBeNull();
    expect(screen.queryByText("RUNNING FOOTER")).toBeNull();
    expect(screen.queryByText("42")).toBeNull();
    expect([...document.querySelectorAll(".reader-paragraph")].map((element) => element.textContent)).toEqual([
      "LEFT COLUMN",
      "RIGHT COLUMN",
    ]);
  });

  it("heading 块只渲染一次 h3，不再插入同 section 的 h2", () => {
    renderNotes([
      rb("heading-methods", "Methods", "heading", "methods"),
      rb("body-methods", "Participants were recruited.", "body", "methods"),
      rb("heading-results", "Results", "heading", "results"),
      rb("body-results", "The intervention improved learning.", "body", "results"),
    ]);
    expect(screen.getByRole("heading", { level: 3, name: "Methods" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 3, name: "Results" })).toBeInTheDocument();
    expect(screen.queryAllByRole("heading", { level: 2 })).toHaveLength(0);
    expect(screen.getAllByText("Methods")).toHaveLength(1);
    expect(screen.getAllByText("Results")).toHaveLength(1);
  });

  it("表格、图注、公式与空结构占位按 block_type 渲染", () => {
    renderNotes([
      rb("caption", "Table 1. Results", "table_caption", "results"),
      rb("table", "cond\tmean\nA\t1.2", "table", "results"),
      rb("figure", "Figure 1. Model.", "figure_caption", "results"),
      rb("equation", "E = mc^2", "equation", "results"),
      rb("empty-equation", "", "equation", "results"),
      rb("empty-table", "", "table", "results"),
    ]);

    const table = document.querySelector(".reader-table");
    expect(table).toHaveAttribute("data-block-type", "table");
    expect(table?.textContent).toBe("cond\tmean\nA\t1.2");
    expect(document.querySelector(".reader-caption")).toHaveTextContent("Table 1. Results");
    expect(document.querySelector(".reader-equation")).toHaveTextContent("E = mc^2");
    expect(screen.getByText("公式未能识别")).toBeInTheDocument();
    expect(screen.getByText("表格未能提取文本")).toBeInTheDocument();
    expect(document.querySelector('[data-placeholder-key="empty-equation"]')).toHaveAttribute("aria-disabled", "true");
    expect(document.querySelector('[data-paragraph-key="empty-equation"]')).toBeNull();
    expect(document.querySelector('[data-paragraph-key="empty-table"]')).toBeNull();
  });

  it("旧解析块（无 blockType）完整渲染，不隐藏 furniture 也不折叠参考文献", () => {
    renderNotes([
      rb("header", "RUNNING HEADER"),
      rb("body", "LEGACY BODY TEXT"),
      rb("references-heading", "References"),
      rb("reference", "[1] Legacy reference entry."),
    ]);
    expect(screen.getByText("RUNNING HEADER")).toBeInTheDocument();
    expect(screen.getByText("LEGACY BODY TEXT")).toBeInTheDocument();
    expect(screen.getByText("References")).toBeInTheDocument();
    expect(screen.getByText("[1] Legacy reference entry.")).toBeInTheDocument();
    expect(document.querySelectorAll(".reader-paragraph")).toHaveLength(4);
  });
});

describe("结构化阅读整页", () => {
  it("隐藏家具、显示 OCR 徽标、折叠参考文献、提示不可用页并保持选区顺序与几何", async () => {
    installApi(STRUCTURED_PAGES);
    installPdf();
    renderReader("/p/prj_test/pdf/doc_1?page=1");
    await waitForSections(3);

    const page0 = pageSection(0);
    expect(await within(page0).findByText("LEFT COLUMN")).toBeInTheDocument();
    expect(within(page0).queryByText("论文标题")).toBeNull();
    expect(within(page0).queryByText("RUNNING HEADER")).toBeNull();
    expect(within(page0).queryByText("RUNNING FOOTER")).toBeNull();
    expect(within(page0).queryByText("42")).toBeNull();
    expect([...page0.querySelectorAll(".reader-paragraph")].map((element) => element.textContent)).toEqual([
      "LEFT COLUMN",
      "RIGHT COLUMN",
    ]);

    const page1 = pageSection(1);
    expect(await within(page1).findByText("OCR paragraph")).toBeInTheDocument();
    expect(within(page1).getByText("OCR")).toHaveAttribute("title", expect.stringContaining("OCR"));
    expect(within(page1).queryByText("References")).toBeNull();
    expect(within(page1).queryByText("Smith, J. (2020). A reference.")).toBeNull();

    const references = document.querySelector<HTMLDetailsElement>("details.reader-references");
    expect(references).not.toBeNull();
    expect(references!.open).toBe(false);
    expect(references!.querySelector("summary")).toHaveTextContent("参考文献与附录（2）");
    expect(within(references!).getByText("Smith, J. (2020). A reference.")).toBeInTheDocument();

    const page2 = pageSection(2);
    expect(await within(page2).findByText("本页不可用")).toBeInTheDocument();
    expect(within(page2).getByText("该页没有可提取的文本层，请阅读右侧原始 PDF。")).toBeInTheDocument();
    expect(within(page2).queryByText("暂无页内文本。")).not.toBeInTheDocument();

    const selectable = [...document.querySelectorAll<HTMLElement>(".selectable-block")];
    expect(selectable.map((element) => element.textContent)).toEqual([
      "OCR paragraph",
      "References",
      "Smith, J. (2020). A reference.",
    ]);
    expect(selectable[0]).toHaveAttribute("data-block-type", "body");
    expect(selectable[0]).toHaveStyle({ left: "10%", top: "10%", width: "80%", height: "10%" });
  });

  it("旧数据 block_type 全为 null 时保持完整旧渲染", async () => {
    installApi(LEGACY_PAGES);
    installPdf();
    renderReader("/p/prj_test/pdf/doc_1?page=0");
    await waitForSections(1);

    const page0 = pageSection(0);
    expect(await within(page0).findByText("RUNNING HEADER")).toBeInTheDocument();
    expect(within(page0).getByText("LEGACY BODY TEXT")).toBeInTheDocument();
    expect(within(page0).getByText("References")).toBeInTheDocument();
    expect(within(page0).getByText("[1] Legacy reference entry.")).toBeInTheDocument();
    expect(document.querySelector(".reader-references")).toBeNull();
    expect(within(page0).queryByText("OCR")).toBeNull();
    expect([...page0.querySelectorAll(".reader-paragraph")].map((element) => element.textContent)).toEqual([
      "RUNNING HEADER",
      "LEGACY BODY TEXT",
      "References",
      "[1] Legacy reference entry.",
    ]);
    expect(document.querySelectorAll(".selectable-block")).toHaveLength(4);
    expect(document.querySelector(".selectable-block")).not.toHaveAttribute("data-block-type");
  });
});
