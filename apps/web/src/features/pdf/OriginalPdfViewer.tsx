import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import type { PDFDocumentProxy, PageViewport, RenderTask } from "pdfjs-dist";
import type { Annotation, PagePayload } from "../../api/types";
import { evidenceHitsForRects } from "./evidenceBinding";
import { renderTextLayer, type TextLayerHandle } from "./pdfTextLayer";

const RENDER_RADIUS = 2;
const MIN_MANUAL_ZOOM = 0.5;
const MAX_MANUAL_ZOOM = 3;
const HORIZONTAL_PADDING = 32;
const DEFAULT_GUTTER_WIDTH = 266;
export const MAX_FIT_PAGE_WIDTH = 1100;
export const MIN_SIDE_BY_SIDE_PAGE_PX = 480;

export interface ReaderSelection {
  text: string;
  pageIndex: number;
  evidenceIds: string[];
  blockId: string | null;
  rects: number[][];
  pointer: { x: number; y: number };
}

interface PageMetrics {
  width: number;
  height: number;
  rotation: number;
}

interface MetricsFailure {
  pageIndex: number;
  message: string;
}

export interface PageFitResult {
  scale: number;
  sideBySide: boolean;
  pageWidthPx: number;
}

export function clampManualZoom(value: number): number {
  return Math.min(MAX_MANUAL_ZOOM, Math.max(MIN_MANUAL_ZOOM, value));
}

/**
 * Compute per-page fit-width scale directly from the measured container content
 * width and current page dimensions, with NO 0.5 minimum floor so wide/landscape
 * pages and narrow viewports never overflow horizontally.
 */
export function computePageFit(
  available: number,
  pageWidth: number,
  hasPageAnnotations: boolean,
  gutterWidth: number = DEFAULT_GUTTER_WIDTH,
): PageFitResult {
  if (available <= 0 || pageWidth <= 0) {
    return { scale: 1, sideBySide: false, pageWidthPx: Math.max(1, pageWidth) };
  }
  const sideBySide = hasPageAnnotations && available - gutterWidth >= MIN_SIDE_BY_SIDE_PAGE_PX;
  const pageAvailable = sideBySide ? available - gutterWidth : available;
  const targetWidth = Math.max(1, Math.min(pageAvailable, MAX_FIT_PAGE_WIDTH));
  const scale = Math.max(0.05, Math.floor((targetWidth * 1000) / pageWidth) / 1000);
  return {
    scale,
    sideBySide,
    pageWidthPx: pageWidth * scale,
  };
}

function measureWidth(root: HTMLElement | null): number {
  if (!root) return 0;
  const rect = root.getBoundingClientRect();
  return root.clientWidth || Math.round(rect.width) || window.innerWidth || 0;
}

function readGutterWidth(root: HTMLElement | null): number {
  if (!root) return DEFAULT_GUTTER_WIDTH;
  const raw = window.getComputedStyle(root).getPropertyValue("--reader-gutter-width").trim();
  const parsed = Number.parseFloat(raw);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_GUTTER_WIDTH;
}

function availableWidth(root: HTMLElement | null): number {
  const width = measureWidth(root);
  if (!root || !width) return width;
  const style = window.getComputedStyle(root);
  const left = Number.parseFloat(style.paddingLeft);
  const right = Number.parseFloat(style.paddingRight);
  const padding = (Number.isFinite(left) ? left : 0) + (Number.isFinite(right) ? right : 0);
  return Math.max(1, width - (Number.isFinite(left) || Number.isFinite(right) ? padding : HORIZONTAL_PADDING));
}

function metricsFromViewport(viewport: PageViewport): PageMetrics {
  const raw = (viewport as unknown as { rawDims?: { pageWidth?: number; pageHeight?: number } }).rawDims;
  const rotation = viewport.rotation ?? 0;
  const swap = rotation % 180 !== 0;
  if (typeof raw?.pageWidth === "number" && typeof raw.pageHeight === "number") {
    return { width: swap ? raw.pageHeight : raw.pageWidth, height: swap ? raw.pageWidth : raw.pageHeight, rotation };
  }
  return { width: swap ? viewport.height : viewport.width, height: swap ? viewport.width : viewport.height, rotation };
}

function validPageIndex(note: Annotation): number | null {
  const raw = note.locator?.page_index;
  return typeof raw === "number" && Number.isInteger(raw) && raw >= 0 ? raw : null;
}

function normalizeRects(pageRect: DOMRect, clientRects: DOMRect[]): number[][] {
  if (pageRect.width <= 0 || pageRect.height <= 0) return [];
  const rects: number[][] = [];
  for (const rect of clientRects) {
    if (rects.length >= 64) break;
    if (rect.width <= 0 || rect.height <= 0) continue;
    const x0 = Math.max(0, Math.min(1, (rect.left - pageRect.left) / pageRect.width));
    const y0 = Math.max(0, Math.min(1, (rect.top - pageRect.top) / pageRect.height));
    const x1 = Math.max(0, Math.min(1, (rect.right - pageRect.left) / pageRect.width));
    const y1 = Math.max(0, Math.min(1, (rect.bottom - pageRect.top) / pageRect.height));
    if (x1 > x0 && y1 > y0) {
      rects.push([
        Number(x0.toFixed(4)),
        Number(y0.toFixed(4)),
        Number(x1.toFixed(4)),
        Number(y1.toFixed(4)),
      ]);
    }
  }
  return rects;
}

function annotationHighlightBoxes(
  note: Annotation,
  evidenceById: Map<string, PagePayload["evidence"][number]>,
  blockById: Map<string, PagePayload["blocks"][number]>,
): number[][] {
  const locatorRects = note.locator?.rects;
  if (Array.isArray(locatorRects) && locatorRects.length > 0) {
    const valid = locatorRects.filter(
      (box) =>
        Array.isArray(box) &&
        box.length === 4 &&
        box[0] >= 0 &&
        box[1] >= 0 &&
        box[2] <= 1 &&
        box[3] <= 1 &&
        box[2] > box[0] &&
        box[3] > box[1],
    );
    if (valid.length > 0) return valid;
  }
  const ev = note.evidence_id ? evidenceById.get(note.evidence_id) : undefined;
  if (ev && ev.bbox.length === 4) return [ev.bbox];
  const blockId = note.locator?.block_id;
  const block = blockId ? blockById.get(blockId) : undefined;
  if (block && block.bbox.length === 4) return [block.bbox];
  return [];
}

interface PageLayerProps {
  doc: PDFDocumentProxy;
  pageNumber: number;
  zoom: number;
  payload: PagePayload | undefined;
  focusEvidence: string | null;
  metrics: PageMetrics;
  retryToken: number;
  pageAnnotations: Annotation[];
  noteNumberById: Map<string, number>;
  activeAnnotationId: string | null;
}

function PageLayer({
  doc,
  pageNumber,
  zoom,
  payload,
  focusEvidence,
  metrics,
  retryToken,
  pageAnnotations,
  noteNumberById,
  activeAnnotationId,
}: PageLayerProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const textRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [localRetry, setLocalRetry] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let renderTask: RenderTask | null = null;
    let textLayer: TextLayerHandle | null = null;
    setError(null);
    (async () => {
      const page = await doc.getPage(pageNumber);
      if (cancelled) return;
      const viewport = page.getViewport({ scale: zoom });
      const canvas = canvasRef.current;
      if (!canvas) return;
      const context = canvas.getContext("2d");
      if (!context) return;
      const ratio = window.devicePixelRatio || 1;
      canvas.width = Math.floor(viewport.width * ratio);
      canvas.height = Math.floor(viewport.height * ratio);
      canvas.style.width = `${viewport.width}px`;
      canvas.style.height = `${viewport.height}px`;
      renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0],
      });
      await renderTask.promise;
      if (cancelled || !textRef.current) return;
      const pdfjs = await import("pdfjs-dist");
      if (cancelled || !textRef.current) return;
      textLayer = renderTextLayer(pdfjs, page, textRef.current, viewport);
      await textLayer.completion;
    })().catch((cause) => {
      if (cancelled) return;
      if (cause instanceof Error && cause.name === "RenderingCancelledException") return;
      setError(cause instanceof Error ? `PDF 页面渲染失败：${cause.message}` : "PDF 页面渲染失败");
    });
    return () => {
      cancelled = true;
      renderTask?.cancel();
      textLayer?.cancel();
    };
  }, [doc, pageNumber, zoom, retryToken, localRetry]);

  useEffect(() => {
    if (!focusEvidence) return;
    const target = Array.from(containerRef.current?.querySelectorAll<HTMLElement>("[data-evidence-id]") ?? []).find(
      (element) => element.dataset.evidenceId === focusEvidence,
    );
    if (typeof target?.scrollIntoView === "function") target.scrollIntoView({ block: "center" });
  }, [focusEvidence, payload]);

  const evidence = payload?.evidence ?? [];
  const blocks = payload?.blocks ?? [];
  const evidenceById = useMemo(() => new Map(evidence.map((item) => [item.id, item])), [evidence]);
  const blockById = useMemo(() => new Map(blocks.map((item) => [item.id, item])), [blocks]);

  return (
    <div
      ref={containerRef}
      className="pdf-page"
      data-page-index={pageNumber - 1}
      style={{ width: metrics.width * zoom, height: metrics.height * zoom }}
    >
      <canvas ref={canvasRef} aria-label={`PDF 第 ${pageNumber} 页`} />
      <div className="pdf-evidence-layer" aria-hidden="true">
        {evidence.map((item) => {
          const [x0, y0, x1, y1] = item.bbox;
          const active = item.id === focusEvidence;
          return (
            <div
              key={item.id}
              data-evidence-id={item.id}
              className={`pdf-evidence${active ? " is-active" : ""}`}
              data-testid={active ? "evidence-highlight" : undefined}
              style={{
                left: `${x0 * 100}%`,
                top: `${y0 * 100}%`,
                width: `${(x1 - x0) * 100}%`,
                height: `${(y1 - y0) * 100}%`,
              }}
            />
          );
        })}
        {pageAnnotations.map((note) => {
          const boxes = annotationHighlightBoxes(note, evidenceById, blockById);
          if (!boxes.length) return null;
          const num = noteNumberById.get(note.id) ?? 1;
          const isCurrent = note.id === activeAnnotationId;
          const firstTop = boxes[0][1];
          return (
            <div key={`pin-${note.id}`}>
              {boxes.map(([x0, y0, x1, y1], boxIdx) => (
                <div
                  key={`${note.id}-${boxIdx}`}
                  className={`pdf-annotation-tint${isCurrent ? " is-active" : ""}`}
                  style={{
                    left: `${x0 * 100}%`,
                    top: `${y0 * 100}%`,
                    width: `${(x1 - x0) * 100}%`,
                    height: `${(y1 - y0) * 100}%`,
                  }}
                />
              ))}
              <span
                className={`pdf-annotation-pin${isCurrent ? " is-active" : ""}`}
                style={{ top: `${firstTop * 100}%` }}
              >
                {num}
              </span>
            </div>
          );
        })}
      </div>
      <div ref={textRef} className="pdf-text-layer" />
      {error ? (
        <div className="error-block pdf-page-error" role="alert">
          <span>{error}</span>
          <button className="btn btn-sm" type="button" onClick={() => setLocalRetry((value) => value + 1)}>
            重试本页
          </button>
        </div>
      ) : null}
    </div>
  );
}

export interface OriginalPdfViewerProps {
  doc: PDFDocumentProxy;
  pageCount: number;
  pageIndex: number;
  zoomMode: "fit" | "manual";
  manualZoom: number;
  pages: Map<number, PagePayload>;
  focusEvidence: string | null;
  scrollTo: { index: number; token: number };
  onEffectiveZoomChange?: (zoom: number) => void;
  onPageChange: (index: number) => void;
  onSelection: (selection: ReaderSelection | null) => void;
  onCrossPageSelection?: () => void;
  onRequestPageNote?: (pageIndex: number, trigger: HTMLElement) => void;
  onSelectEvidence?: (evidenceId: string, fallbackPage?: number) => void;
  annotations?: Annotation[];
  currentEvidenceIds?: Set<string>;
  activeAnnotationId?: string | null;
  onSelectAnnotation?: (annotation: Annotation) => void;
}

export function OriginalPdfViewer({
  doc,
  pageCount,
  pageIndex,
  zoomMode,
  manualZoom,
  pages,
  focusEvidence,
  scrollTo,
  onEffectiveZoomChange,
  onPageChange,
  onSelection,
  onCrossPageSelection,
  onRequestPageNote,
  onSelectEvidence,
  annotations = [],
  currentEvidenceIds,
  activeAnnotationId = null,
  onSelectAnnotation,
}: OriginalPdfViewerProps) {
  const viewerRef = useRef<HTMLDivElement>(null);
  const [metrics, setMetrics] = useState<Map<number, PageMetrics>>(new Map());
  const [metricsErrors, setMetricsErrors] = useState<MetricsFailure[]>([]);
  const [metricsRetry, setMetricsRetry] = useState(0);
  const [containerAvailable, setContainerAvailable] = useState(0);
  const [gutterWidth, setGutterWidth] = useState(DEFAULT_GUTTER_WIDTH);
  const lastScrollToken = useRef(0);
  const previousZoomKey = useRef("");
  const anchorRef = useRef<{ index: number; fraction: number } | null>(null);
  const ignoreObserverBefore = useRef(0);
  const lastObservedPage = useRef<number | null>(null);
  const onPageChangeRef = useRef(onPageChange);
  const onEffectiveZoomChangeRef = useRef(onEffectiveZoomChange);
  onPageChangeRef.current = onPageChange;
  onEffectiveZoomChangeRef.current = onEffectiveZoomChange;

  const pdfPageCount = (doc as unknown as { numPages?: number }).numPages ?? pageCount;
  const effectivePageCount = Math.max(pageCount, pdfPageCount);

  const { documentAnnotations, annotationsByPage, noteNumberById } = useMemo(() => {
    const docNotes: Annotation[] = [];
    const byPage = new Map<number, Annotation[]>();
    const numberMap = new Map<string, number>();
    if (!annotations.length) {
      return { documentAnnotations: docNotes, annotationsByPage: byPage, noteNumberById: numberMap };
    }

    const pageIndexed: Array<{
      note: Annotation;
      renderPage: number;
      y0: number;
      originalIndex: number;
    }> = [];

    annotations.forEach((note, originalIndex) => {
      const rawPage = validPageIndex(note);
      if (rawPage === null) {
        docNotes.push(note);
        return;
      }
      const renderPage = effectivePageCount > 0 ? Math.min(rawPage, effectivePageCount - 1) : rawPage;
      const pageEvidence = pages.get(renderPage)?.evidence;
      const rectY = note.locator?.rects?.[0]?.[1];
      const hit = note.evidence_id ? pageEvidence?.find((ev) => ev.id === note.evidence_id) : undefined;
      pageIndexed.push({
        note,
        renderPage,
        y0: typeof rectY === "number" ? rectY : (hit?.bbox[1] ?? 1),
        originalIndex,
      });
    });

    pageIndexed.sort((left, right) => {
      if (left.renderPage !== right.renderPage) return left.renderPage - right.renderPage;
      if (left.y0 !== right.y0) return left.y0 - right.y0;
      return left.originalIndex - right.originalIndex;
    });

    pageIndexed.forEach(({ note, renderPage }, seq) => {
      numberMap.set(note.id, seq + 1);
      const list = byPage.get(renderPage);
      if (list) list.push(note);
      else byPage.set(renderPage, [note]);
    });

    return { documentAnnotations: docNotes, annotationsByPage: byPage, noteNumberById: numberMap };
  }, [annotations, effectivePageCount, pages]);

  useEffect(() => {
    setMetrics(new Map());
    setMetricsErrors([]);
    let cancelled = false;
    (async () => {
      const next = new Map<number, PageMetrics>();
      const failures: MetricsFailure[] = [];
      const limit = Math.min(effectivePageCount, pdfPageCount || effectivePageCount);
      for (let index = 0; index < limit; index += 1) {
        try {
          const page = await doc.getPage(index + 1);
          if (cancelled) return;
          next.set(index, metricsFromViewport(page.getViewport({ scale: 1 })));
          if (index === 0) {
            setMetrics(new Map(next));
          }
        } catch (cause) {
          if (cancelled) return;
          failures.push({
            pageIndex: index,
            message: cause instanceof Error ? cause.message : "",
          });
        }
      }
      if (cancelled) return;
      setMetrics(next);
      setMetricsErrors(failures);
    })();
    return () => {
      cancelled = true;
    };
  }, [doc, effectivePageCount, pdfPageCount, metricsRetry]);

  useLayoutEffect(() => {
    const root = viewerRef.current;
    if (!root) return;
    const update = () => {
      setContainerAvailable(availableWidth(root));
      setGutterWidth(readGutterWidth(root));
    };
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  const currentPageScale = useMemo(() => {
    if (zoomMode === "manual") return clampManualZoom(manualZoom);
    const pageMetrics = metrics.get(pageIndex) ?? metrics.get(0);
    if (!pageMetrics || containerAvailable <= 0) return 1;
    const hasNotes = (annotationsByPage.get(pageIndex)?.length ?? 0) > 0;
    return computePageFit(containerAvailable, pageMetrics.width, hasNotes, gutterWidth).scale;
  }, [annotationsByPage, containerAvailable, gutterWidth, manualZoom, metrics, pageIndex, zoomMode]);

  useEffect(() => {
    onEffectiveZoomChangeRef.current?.(currentPageScale);
  }, [currentPageScale]);

  useLayoutEffect(() => {
    if (lastObservedPage.current !== pageIndex) {
      ignoreObserverBefore.current = performance.now() + 200;
    }
    lastObservedPage.current = null;
  }, [pageIndex]);

  useEffect(() => {
    const root = viewerRef.current;
    if (!root || effectivePageCount === 0 || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top)[0];
        if (!visible) return;
        const eventTime = typeof visible.time === "number" ? visible.time : performance.now();
        if (eventTime < ignoreObserverBefore.current) return;
        const next = Number((visible.target as HTMLElement).dataset.pageIndex);
        if (Number.isInteger(next)) {
          lastObservedPage.current = next;
          onPageChangeRef.current(next);
        }
      },
      { root, rootMargin: "-20% 0px -60% 0px", threshold: 0 },
    );
    root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [effectivePageCount, metrics, pageIndex]);

  useEffect(() => {
    if (scrollTo.token === lastScrollToken.current) return;
    lastScrollToken.current = scrollTo.token;
    anchorRef.current = null;
    ignoreObserverBefore.current = performance.now() + 200;
    const target = viewerRef.current?.querySelector<HTMLElement>(`[data-page-index="${scrollTo.index}"]`);
    if (typeof target?.scrollIntoView === "function") target.scrollIntoView({ block: "start" });
  }, [scrollTo]);

  const rememberAnchor = () => {
    const root = viewerRef.current;
    if (!root) return;
    const rootRect = root.getBoundingClientRect();
    const pagesInView = Array.from(root.querySelectorAll<HTMLElement>("[data-page-index]"));
    for (const element of pagesInView) {
      const rect = element.getBoundingClientRect();
      if (rect.height <= 0 || rect.bottom <= rootRect.top || rect.top >= rootRect.bottom) continue;
      anchorRef.current = {
        index: Number(element.dataset.pageIndex),
        fraction: (rootRect.top - rect.top) / rect.height,
      };
      return;
    }
  };

  useLayoutEffect(() => {
    const zoomKey = `${zoomMode}:${manualZoom}:${containerAvailable}:${gutterWidth}`;
    if (previousZoomKey.current === zoomKey) return;
    previousZoomKey.current = zoomKey;
    const root = viewerRef.current;
    const anchor = anchorRef.current;
    if (!root || !anchor) return;
    const target = root.querySelector<HTMLElement>(`[data-page-index="${anchor.index}"]`);
    if (!target) return;
    const rect = target.getBoundingClientRect();
    const top = rect.top - root.getBoundingClientRect().top + root.scrollTop;
    root.scrollTop = Math.max(0, top + anchor.fraction * rect.height);
  }, [containerAvailable, gutterWidth, manualZoom, zoomMode]);

  const onMouseUp = (event: MouseEvent<HTMLDivElement>) => {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed) {
      onSelection(null);
      return;
    }
    const text = selection.toString().trim();
    if (!text) {
      onSelection(null);
      return;
    }
    const range = selection.getRangeAt(0);
    const startEl =
      range.startContainer instanceof Element ? range.startContainer : range.startContainer.parentElement;
    const endEl =
      range.endContainer instanceof Element ? range.endContainer : range.endContainer.parentElement;
    const startPage = startEl?.closest<HTMLElement>("[data-page-index]");
    const endPage = endEl?.closest<HTMLElement>("[data-page-index]");
    if (startPage && endPage && startPage !== endPage) {
      onSelection(null);
      onCrossPageSelection?.();
      return;
    }
    const node = range.commonAncestorContainer;
    const element = node instanceof Element ? node : node.parentElement;
    const pageElement = startPage ?? endPage ?? element?.closest<HTMLElement>("[data-page-index]");
    if (!pageElement || !viewerRef.current?.contains(pageElement)) {
      onSelection(null);
      return;
    }
    const index = Number(pageElement.dataset.pageIndex);
    const payload = pages.get(index);
    const pageRect = pageElement.getBoundingClientRect();
    const clientRects = Array.from(range.getClientRects());
    const hits = payload ? evidenceHitsForRects(pageRect, clientRects, payload.evidence) : [];
    const rects = normalizeRects(pageRect, clientRects);
    onSelection({
      text,
      pageIndex: index,
      evidenceIds: hits.map((hit) => hit.evidenceId),
      blockId: hits[0]?.blockId ?? null,
      rects,
      pointer: { x: event.clientX, y: event.clientY },
    });
  };

  return (
    <div
      className="reader-viewer"
      ref={viewerRef}
      data-view="original"
      tabIndex={0}
      onMouseUp={onMouseUp}
      onScroll={rememberAnchor}
    >
      {metricsErrors.length ? (
        <div className="error-block" role="alert">
          <span>
            无法读取第 {metricsErrors[0].pageIndex + 1} 页尺寸
            {metricsErrors[0].message ? `：${metricsErrors[0].message}` : ""}
          </span>
          <button className="btn btn-sm" type="button" onClick={() => setMetricsRetry((value) => value + 1)}>
            重试页面尺寸
          </button>
        </div>
      ) : null}

      {documentAnnotations.length ? (
        <section className="reader-doc-annotations" aria-label="文档级批注">
          <div className="reader-doc-annotations-head">
            <h2>文档级批注</h2>
            <span className="badge">{documentAnnotations.length} 条</span>
          </div>
          <div className="reader-doc-annotations-list">
            {documentAnnotations.map((note) => {
              const isCurrent = note.id === activeAnnotationId;
              return (
                <article key={note.id} className={`pdf-margin-card${isCurrent ? " is-active" : ""}`}>
                  <div className="pdf-margin-card-head">
                    <span className="pdf-margin-kind">我的批注</span>
                    <span className="badge">文档级</span>
                    {note.evidence_id ? (
                      <button
                        type="button"
                        className="pdf-margin-page-btn"
                        onClick={() => onSelectEvidence?.(note.evidence_id!)}
                      >
                        关联证据
                      </button>
                    ) : null}
                  </div>
                  {note.quote ? (
                    <blockquote className="pdf-margin-quote">{note.quote}</blockquote>
                  ) : (
                    <p className="pdf-margin-quote-empty">文档级批注</p>
                  )}
                  {note.comment ? <p className="pdf-margin-body">{note.comment}</p> : null}
                </article>
              );
            })}
          </div>
        </section>
      ) : null}

      {Array.from({ length: effectivePageCount }, (_, index) => {
        const pageMetrics = metrics.get(index);
        const pageAnnotations = annotationsByPage.get(index) ?? [];
        const hasPageNotes = pageAnnotations.length > 0;
        const fit = pageMetrics
          ? computePageFit(containerAvailable, pageMetrics.width, hasPageNotes, gutterWidth)
          : null;
        const pageZoom = zoomMode === "manual" ? clampManualZoom(manualZoom) : (fit?.scale ?? 1);
        const sideBySide =
          zoomMode === "fit"
            ? Boolean(fit?.sideBySide)
            : Boolean(hasPageNotes && containerAvailable - gutterWidth >= MIN_SIDE_BY_SIDE_PAGE_PX);
        const gutterStacked = hasPageNotes && !sideBySide;
        const outOfPdfRange = pdfPageCount > 0 && index >= pdfPageCount;
        const near = Math.abs(index - pageIndex) <= RENDER_RADIUS;

        if (outOfPdfRange) {
          return (
            <div className="pdf-page-row is-gutter-stacked" key={index} data-page-index={index} aria-busy={!near ? "true" : undefined}>
              <div className="pdf-page-unavailable card-quiet" role="status">
                <strong>第 {index + 1} 页</strong>
                <p className="small muted">原文 PDF 没有第 {index + 1} 页。</p>
              </div>
            </div>
          );
        }

        if (!near || !pageMetrics || (zoomMode === "fit" && containerAvailable <= 0)) {
          return (
            <div
              key={index}
              className="pdf-page pdf-page-placeholder"
              data-page-index={index}
              aria-busy="true"
              style={
                pageMetrics
                  ? { width: pageMetrics.width * pageZoom, height: pageMetrics.height * pageZoom }
                  : { width: "100%", aspectRatio: "3 / 4" }
              }
            />
          );
        }

        const pageWidthPx = pageMetrics.width * pageZoom;
        const rowStyle =
          zoomMode === "fit"
            ? { width: sideBySide ? pageWidthPx + gutterWidth : pageWidthPx }
            : undefined;

        return (
          <div
            className={`pdf-page-row${hasPageNotes ? " has-annotations" : ""}${
              gutterStacked ? " is-gutter-stacked" : ""
            }`}
            style={rowStyle}
            key={index}
          >
            <div className="pdf-page-column">
              <div className="pdf-page-strip">
                <span className="pdf-page-strip-num">第 {index + 1} 页</span>
                {onRequestPageNote ? (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm pdf-page-note-btn"
                    onClick={(event) => onRequestPageNote(index, event.currentTarget)}
                  >
                    本页批注
                  </button>
                ) : null}
              </div>
              <div
                className="pdf-page-slot"
                style={{ width: pageWidthPx, height: pageMetrics.height * pageZoom }}
              >
                <PageLayer
                  doc={doc}
                  pageNumber={index + 1}
                  zoom={pageZoom}
                  payload={pages.get(index)}
                  focusEvidence={focusEvidence}
                  metrics={pageMetrics}
                  retryToken={0}
                  pageAnnotations={pageAnnotations}
                  noteNumberById={noteNumberById}
                  activeAnnotationId={activeAnnotationId}
                />
              </div>
            </div>
            {hasPageNotes ? (
              <aside className="pdf-margin-gutter" aria-label={`第 ${index + 1} 页批注`}>
                <div className="pdf-margin-track">
                  {pageAnnotations.map((note) => {
                    const num = noteNumberById.get(note.id) ?? 1;
                    const stale = Boolean(
                      note.evidence_id && currentEvidenceIds && !currentEvidenceIds.has(note.evidence_id),
                    );
                    const originalPage = validPageIndex(note);
                    const relocatedFrom =
                      originalPage !== null && originalPage !== index ? originalPage + 1 : null;
                    const isCurrent = note.id === activeAnnotationId;
                    return (
                      <article
                        key={note.id}
                        className={`pdf-margin-card${isCurrent ? " is-active" : ""}`}
                      >
                        <div className="pdf-margin-card-head">
                          <span className="pdf-margin-num" aria-label={`批注 ${num}`}>
                            {num}
                          </span>
                          <span className="pdf-margin-kind">我的批注</span>
                          {stale ? <span className="pdf-margin-stale">基于旧解析</span> : null}
                          {relocatedFrom !== null ? (
                            <span className="pdf-margin-stale">原第 {relocatedFrom} 页（页数已变化）</span>
                          ) : null}
                          <button
                            type="button"
                            className="pdf-margin-page-btn"
                            onClick={() => onSelectAnnotation?.(note)}
                          >
                            {note.evidence_id ? "关联证据" : `第 ${index + 1} 页`}
                          </button>
                        </div>
                        {note.quote ? (
                          <blockquote className="pdf-margin-quote">{note.quote}</blockquote>
                        ) : (
                          <p className="pdf-margin-quote-empty">本页批注</p>
                        )}
                        {note.comment ? <p className="pdf-margin-body">{note.comment}</p> : null}
                      </article>
                    );
                  })}
                </div>
              </aside>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
