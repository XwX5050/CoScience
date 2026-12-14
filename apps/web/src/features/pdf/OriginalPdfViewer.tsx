import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import type { PDFDocumentProxy, PageViewport, RenderTask } from "pdfjs-dist";
import type { Annotation, PagePayload } from "../../api/types";
import { evidenceHitsForRects } from "./evidenceBinding";
import { renderTextLayer, type TextLayerHandle } from "./pdfTextLayer";

const RENDER_RADIUS = 2;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 3;
const HORIZONTAL_PADDING = 32;
const MARGIN_GUTTER_WIDTH = 266;
const MIN_SIDE_GUTTER_ZOOM = 0.65;
export interface ReaderSelection {
  text: string;
  pageIndex: number;
  evidenceIds: string[];
  blockId: string | null;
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

function clampZoom(value: number): number {
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, value));
}

function measureWidth(root: HTMLElement | null): number {
  if (!root) return 0;
  const rect = root.getBoundingClientRect();
  return root.clientWidth || Math.round(rect.width) || window.innerWidth || 0;
}

function availableWidth(root: HTMLElement | null): number {
  const width = measureWidth(root);
  if (!root || !width) return width;
  const style = window.getComputedStyle(root);
  const left = Number.parseFloat(style.paddingLeft);
  const right = Number.parseFloat(style.paddingRight);
  const padding = (Number.isFinite(left) ? left : 0) + (Number.isFinite(right) ? right : 0);
  return Math.max(1, width - (padding || HORIZONTAL_PADDING));
}

function reservedGutterWidth(available: number, pageWidth: number, hasAnnotations: boolean): number {
  if (!hasAnnotations || available <= 0 || pageWidth <= 0) return 0;
  if (typeof window.matchMedia === "function" && window.matchMedia("(max-width: 1180px)").matches) return 0;
  return (available - MARGIN_GUTTER_WIDTH) / pageWidth >= MIN_SIDE_GUTTER_ZOOM ? MARGIN_GUTTER_WIDTH : 0;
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
  const evidenceById = useMemo(() => new Map(evidence.map((item) => [item.id, item])), [evidence]);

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
          const hit = note.evidence_id ? evidenceById.get(note.evidence_id) : undefined;
          if (!hit) return null;
          const [x0, y0, x1, y1] = hit.bbox;
          const num = noteNumberById.get(note.id) ?? 1;
          const isCurrent = note.id === activeAnnotationId;
          return (
            <div key={`pin-${note.id}`}>
              <div
                className={`pdf-annotation-tint${isCurrent ? " is-active" : ""}`}
                style={{
                  left: `${x0 * 100}%`,
                  top: `${y0 * 100}%`,
                  width: `${(x1 - x0) * 100}%`,
                  height: `${(y1 - y0) * 100}%`,
                }}
              />
              <span
                className={`pdf-annotation-pin${isCurrent ? " is-active" : ""}`}
                style={{ top: `${y0 * 100}%` }}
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
  zoom: number;
  pages: Map<number, PagePayload>;
  focusEvidence: string | null;
  scrollTo: { index: number; token: number };
  onFitWidth: (zoom: number) => void;
  onPageChange: (index: number) => void;
  onSelection: (selection: ReaderSelection | null) => void;
  annotations?: Annotation[];
  currentEvidenceIds?: Set<string>;
  activeAnnotationId?: string | null;
  onSelectAnnotation?: (annotation: Annotation) => void;
}

export function OriginalPdfViewer({
  doc,
  pageCount,
  pageIndex,
  zoom,
  pages,
  focusEvidence,
  scrollTo,
  onFitWidth,
  onPageChange,
  onSelection,
  annotations = [],
  currentEvidenceIds,
  activeAnnotationId = null,
  onSelectAnnotation,
}: OriginalPdfViewerProps) {
  const viewerRef = useRef<HTMLDivElement>(null);
  const [metrics, setMetrics] = useState<Map<number, PageMetrics>>(new Map());
  const [metricsErrors, setMetricsErrors] = useState<MetricsFailure[]>([]);
  const [metricsRetry, setMetricsRetry] = useState(0);
  const [viewportWidth, setViewportWidth] = useState(0);
  const [gutterStacked, setGutterStacked] = useState(false);
  const lastFitKey = useRef<string | null>(null);
  const lastScrollToken = useRef(0);
  const previousZoom = useRef(zoom);
  const anchorRef = useRef<{ index: number; fraction: number } | null>(null);
  const onPageChangeRef = useRef(onPageChange);
  const onFitWidthRef = useRef(onFitWidth);
  onPageChangeRef.current = onPageChange;
  onFitWidthRef.current = onFitWidth;
  const hasAnnotations = annotations.length > 0;
  const hasAnnotationsRef = useRef(hasAnnotations);
  hasAnnotationsRef.current = hasAnnotations;

  const { annotationsByPage, noteNumberById } = useMemo(() => {
    const byPage = new Map<number, Annotation[]>();
    const numberMap = new Map<string, number>();
    if (!annotations.length) return { annotationsByPage: byPage, noteNumberById: numberMap };

    const indexed = annotations.map((note, originalIndex) => {
      const pageIdx = note.locator?.page_index ?? 0;
      const pageEvidence = pages.get(pageIdx)?.evidence;
      const hit = note.evidence_id ? pageEvidence?.find((ev) => ev.id === note.evidence_id) : undefined;
      return { note, pageIdx, y0: hit?.bbox[1] ?? 1, originalIndex };
    });

    indexed.sort((left, right) => {
      if (left.pageIdx !== right.pageIdx) return left.pageIdx - right.pageIdx;
      if (left.y0 !== right.y0) return left.y0 - right.y0;
      return left.originalIndex - right.originalIndex;
    });

    indexed.forEach(({ note, pageIdx }, seq) => {
      numberMap.set(note.id, seq + 1);
      const list = byPage.get(pageIdx);
      if (list) list.push(note);
      else byPage.set(pageIdx, [note]);
    });

    return { annotationsByPage: byPage, noteNumberById: numberMap };
  }, [annotations, pages]);

  useEffect(() => {
    setMetrics(new Map());
    setMetricsErrors([]);
    let cancelled = false;
    (async () => {
      const next = new Map<number, PageMetrics>();
      const failures: MetricsFailure[] = [];
      for (let index = 0; index < pageCount; index += 1) {
        try {
          const page = await doc.getPage(index + 1);
          if (cancelled) return;
          next.set(index, metricsFromViewport(page.getViewport({ scale: 1 })));
          if (index === 0) {
            setMetrics(new Map(next));
            const first = next.get(0);
            if (first) {
              const available = availableWidth(viewerRef.current);
              const width = available - reservedGutterWidth(available, first.width, hasAnnotationsRef.current);
              if (width > 0) {
                lastFitKey.current = `${Math.round(width)}:${Math.round(first.width)}`;
                onFitWidthRef.current(clampZoom(width / first.width));
              }
            }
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
  }, [doc, pageCount, metricsRetry]);

  useEffect(() => {
    const root = viewerRef.current;
    if (!root) return;
    const update = () => setViewportWidth(measureWidth(root));
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!viewportWidth) return;
    const first = metrics.get(0);
    if (!first) return;
    const available = availableWidth(viewerRef.current);
    const width = available - reservedGutterWidth(available, first.width, hasAnnotations);
    if (width <= 0) return;
    const key = `${Math.round(width)}:${Math.round(first.width)}`;
    if (lastFitKey.current === key) return;
    lastFitKey.current = key;
    onFitWidthRef.current(clampZoom(width / first.width));
  }, [metrics, viewportWidth, hasAnnotations]);

  useLayoutEffect(() => {
    if (!hasAnnotations) {
      setGutterStacked(false);
      return;
    }
    const first = metrics.get(0);
    const available = availableWidth(viewerRef.current);
    const shouldStack = Boolean(
      first && available && reservedGutterWidth(available, first.width, true) === 0,
    );
    setGutterStacked((current) => (current === shouldStack ? current : shouldStack));
  }, [hasAnnotations, metrics, viewportWidth]);

  useEffect(() => {
    const root = viewerRef.current;
    if (!root || pageCount === 0 || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top)[0];
        if (!visible) return;
        const next = Number((visible.target as HTMLElement).dataset.pageIndex);
        if (Number.isInteger(next)) onPageChangeRef.current(next);
      },
      { root, rootMargin: "-20% 0px -60% 0px", threshold: 0 },
    );
    root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [pageCount, metrics, pageIndex]);

  useEffect(() => {
    if (scrollTo.token === lastScrollToken.current) return;
    lastScrollToken.current = scrollTo.token;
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
    if (previousZoom.current === zoom) return;
    previousZoom.current = zoom;
    const root = viewerRef.current;
    const anchor = anchorRef.current;
    if (!root || !anchor) return;
    const target = root.querySelector<HTMLElement>(`[data-page-index="${anchor.index}"]`);
    if (!target) return;
    const rect = target.getBoundingClientRect();
    const top = rect.top - root.getBoundingClientRect().top + root.scrollTop;
    root.scrollTop = Math.max(0, top + anchor.fraction * rect.height);
  }, [zoom]);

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
    const node = range.commonAncestorContainer;
    const element = node instanceof Element ? node : node.parentElement;
    const pageElement = element?.closest<HTMLElement>("[data-page-index]");
    if (!pageElement || !viewerRef.current?.contains(pageElement)) {
      onSelection(null);
      return;
    }
    const index = Number(pageElement.dataset.pageIndex);
    const payload = pages.get(index);
    const hits = payload
      ? evidenceHitsForRects(pageElement.getBoundingClientRect(), Array.from(range.getClientRects()), payload.evidence)
      : [];
    onSelection({
      text,
      pageIndex: index,
      evidenceIds: hits.map((hit) => hit.evidenceId),
      blockId: hits[0]?.blockId ?? null,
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
      {Array.from({ length: pageCount }, (_, index) => {
        const pageMetrics = metrics.get(index);
        const pageAnnotations = annotationsByPage.get(index) ?? [];
        const near = Math.abs(index - pageIndex) <= RENDER_RADIUS;
        if (!near || !pageMetrics) {
          return (
            <div
              key={index}
              className="pdf-page pdf-page-placeholder"
              data-page-index={index}
              aria-busy="true"
              style={
                pageMetrics
                  ? { width: pageMetrics.width * zoom, height: pageMetrics.height * zoom }
                  : { width: "100%", aspectRatio: "3 / 4" }
              }
            />
          );
        }
        return (
          <div
            className={`pdf-page-row${pageAnnotations.length ? " has-annotations" : ""}${
              gutterStacked && pageAnnotations.length ? " is-gutter-stacked" : ""
            }`}
            key={index}
          >
            <div
              className="pdf-page-slot"
              style={{ width: pageMetrics.width * zoom, height: pageMetrics.height * zoom }}
            >
              <PageLayer
                doc={doc}
                pageNumber={index + 1}
                zoom={zoom}
                payload={pages.get(index)}
                focusEvidence={focusEvidence}
                metrics={pageMetrics}
                retryToken={0}
                pageAnnotations={pageAnnotations}
                noteNumberById={noteNumberById}
                activeAnnotationId={activeAnnotationId}
              />
            </div>
            {pageAnnotations.length ? (
              <aside className="pdf-margin-gutter" aria-label={`第 ${index + 1} 页批注`}>
                <div className="pdf-margin-track">
                  {pageAnnotations.map((note) => {
                    const num = noteNumberById.get(note.id) ?? 1;
                    const stale = Boolean(
                      note.evidence_id && currentEvidenceIds && !currentEvidenceIds.has(note.evidence_id),
                    );
                    const targetPage = note.locator?.page_index ?? index;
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
                          {stale ? <span className="pdf-margin-stale">基于旧解析</span> : null}
                          <button
                            type="button"
                            className="pdf-margin-page-btn"
                            onClick={() => onSelectAnnotation?.(note)}
                          >
                            第 {targetPage + 1} 页
                          </button>
                        </div>
                        {note.quote ? <blockquote className="pdf-margin-quote">{note.quote}</blockquote> : null}
                        <p className="pdf-margin-body">{note.comment}</p>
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
