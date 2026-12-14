import { act, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Annotation, PagePayload } from "../src/api/types";
import { OriginalPdfViewer } from "../src/features/pdf/OriginalPdfViewer";

let clientWidth = 900;
Object.defineProperty(HTMLElement.prototype, "clientWidth", {
  configurable: true,
  get: () => clientWidth,
});

const resizeCallbacks: ResizeObserverCallback[] = [];
class MockResizeObserver {
  constructor(callback: ResizeObserverCallback) {
    resizeCallbacks.push(callback);
  }
  observe() {}
  disconnect() {}
  unobserve() {}
}

const renderTask = { promise: Promise.resolve(), cancel: vi.fn() };
const textLayer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
const page = {
  getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 90 }),
  render: vi.fn(() => renderTask),
  getTextContent: vi.fn().mockResolvedValue({ items: [] }),
};
const doc = { getPage: vi.fn().mockResolvedValue(page) };

vi.mock("pdfjs-dist", () => ({ TextLayer: vi.fn(() => textLayer) }));
vi.mock("../src/features/pdf/pdfTextLayer", () => ({
  renderTextLayer: vi.fn(() => ({ completion: Promise.resolve(), cancel: vi.fn() })),
}));

const PAGES = new Map<number, PagePayload>([
  [
    0,
    {
      page_index: 0,
      width: 600,
      height: 800,
      rotation: 90,
      text: "Participants",
      text_source: "mineru_native",
      blocks: [],
      evidence: [{ id: "ev_0", block_id: "blk_0", bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants", state: "active" }],
    },
  ],
]);

const ANNOTATION: Annotation = {
  id: "note_0",
  project_id: "prj",
  document_id: "doc",
  evidence_id: "ev_0",
  kind: "support",
  comment: "Check the sample.",
  quote: "Participants",
  created_at: null,
  locator: { page_index: 0, block_id: "blk_0", evidence_ids: ["ev_0"] },
};

function renderViewer(overrides: Partial<ComponentProps<typeof OriginalPdfViewer>> = {}) {
  return render(
    <OriginalPdfViewer
      doc={doc as never}
      pageCount={1}
      pageIndex={0}
      zoom={1}
      pages={PAGES}
      focusEvidence={null}
      scrollTo={{ index: 0, token: 0 }}
      onFitWidth={vi.fn()}
      onPageChange={vi.fn()}
      onSelection={vi.fn()}
      {...overrides}
    />,
  );
}

beforeEach(() => {
  clientWidth = 900;
  resizeCallbacks.length = 0;
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({}) as never);
});

describe("OriginalPdfViewer", () => {
  it("computes fit-width and reports it once", async () => {
    const onFitWidth = vi.fn();
    renderViewer({ onFitWidth });
    await waitFor(() => expect(onFitWidth).toHaveBeenCalled());
    expect(onFitWidth.mock.calls[0][0]).toBeGreaterThan(1);
    expect(onFitWidth).toHaveBeenCalledTimes(1);
  });

  it("recomputes fit-width when the viewer narrows", async () => {
    const onFitWidth = vi.fn();
    renderViewer({ onFitWidth });
    await waitFor(() => expect(onFitWidth).toHaveBeenCalledTimes(1));
    const initialFit = onFitWidth.mock.calls[0][0];

    clientWidth = 700;
    act(() => {
      for (const callback of resizeCallbacks) {
        callback([], {} as ResizeObserver);
      }
    });

    await waitFor(() => expect(onFitWidth).toHaveBeenCalledTimes(2));
    expect(onFitWidth.mock.calls[1][0]).toBeLessThan(initialFit);
  });

  it("stacks the margin gutter when side-by-side fit is too small", async () => {
    clientWidth = 650;
    renderViewer({ annotations: [ANNOTATION] });
    await waitFor(() => {
      expect(document.querySelector(".pdf-page-row.is-gutter-stacked")).not.toBeNull();
    });
    expect(screen.getByText("Check the sample.")).toBeInTheDocument();
  });

  it("shows a visible metric error and keeps a retry action", async () => {
    const failingDoc = { getPage: vi.fn().mockRejectedValue(new Error("size failed")) };
    renderViewer({ doc: failingDoc as never });
    expect(await screen.findByText(/无法读取第 1 页尺寸/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试页面尺寸" })).toBeInTheDocument();
  });

  it("uses rotated page metrics for placeholders and shows evidence", async () => {
    renderViewer({ pageCount: 4, focusEvidence: "ev_0" });
    await waitFor(() => expect(document.querySelector('[data-page-index="0"] canvas')).not.toBeNull());
    expect(await screen.findByTestId("evidence-highlight")).toBeInTheDocument();
    const rotatedPage = document.querySelector('[data-page-index="1"]') as HTMLElement;
    expect(rotatedPage.style.height).not.toBe("800px");
    expect(rotatedPage.style.height).not.toBe("");
    const placeholder = document.querySelector('[data-page-index="3"]') as HTMLElement;
    expect(placeholder).toHaveAttribute("aria-busy", "true");
    expect(placeholder.style.height).not.toBe("800px");
  });

  it("ignores malformed evidence ids without throwing", async () => {
    renderViewer({ focusEvidence: '" ]' });
    await waitFor(() => expect(document.querySelector('[data-page-index="0"] canvas')).not.toBeNull());
    expect(screen.queryByTestId("evidence-highlight")).toBeNull();
  });

  it("shows a render error and retries instead of swallowing it", async () => {
    const brokenPage = {
      ...page,
      render: vi.fn(() => ({ promise: Promise.reject(new Error("render failed")), cancel: vi.fn() })),
      getViewport: page.getViewport,
      getTextContent: page.getTextContent,
    };
    const brokenDoc = { getPage: vi.fn().mockResolvedValue(brokenPage) };
    renderViewer({ doc: brokenDoc as never });
    expect(await screen.findByText(/PDF 页面渲染失败/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试本页" })).toBeInTheDocument();
  });

  it("cancels the pending render task when unmounted", async () => {
    const pending = { promise: new Promise<void>(() => {}), cancel: vi.fn() };
    const pendingPage = {
      ...page,
      render: vi.fn(() => pending),
      getViewport: page.getViewport,
      getTextContent: page.getTextContent,
    };
    const pendingDoc = { getPage: vi.fn().mockResolvedValue(pendingPage) };
    const { unmount } = renderViewer({ doc: pendingDoc as never });
    await waitFor(() => expect(pendingPage.render).toHaveBeenCalled());
    unmount();
    expect(pending.cancel).toHaveBeenCalled();
  });
});
