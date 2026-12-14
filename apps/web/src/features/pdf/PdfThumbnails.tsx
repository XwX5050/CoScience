import { useEffect, useMemo, useRef, useState } from "react";
import type { PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import type { Annotation } from "../../api/types";

interface Props {
  doc: PDFDocumentProxy | null;
  pageCount: number;
  pageIndex: number;
  annotations: Annotation[];
  onSelectPage: (index: number) => void;
}

function PdfThumbnailTile({
  doc,
  index,
  isActive,
  nearActive,
  noteCount,
  onSelectPage,
}: {
  doc: PDFDocumentProxy | null;
  index: number;
  isActive: boolean;
  nearActive: boolean;
  noteCount: number;
  onSelectPage: (index: number) => void;
}) {
  const buttonRef = useRef<HTMLButtonElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [visible, setVisible] = useState(
    () => nearActive || typeof IntersectionObserver === "undefined",
  );
  const [rendered, setRendered] = useState(false);
  const [aspect, setAspect] = useState<number>(210 / 297);

  const pdfPageCount = (doc as unknown as { numPages?: number })?.numPages ?? 0;
  const outOfRange = !doc || (pdfPageCount > 0 && index >= pdfPageCount);

  useEffect(() => {
    if (visible || outOfRange) return;
    if (nearActive || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const element = buttonRef.current;
    if (!element) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: "160px 0px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [nearActive, outOfRange, visible]);

  useEffect(() => {
    if (!doc || !visible || outOfRange) return;
    let cancelled = false;
    let renderTask: RenderTask | null = null;
    setRendered(false);

    (async () => {
      const page = await doc.getPage(index + 1);
      if (cancelled) return;
      const base = page.getViewport({ scale: 1 });
      if (base.width > 0 && base.height > 0) {
        setAspect(base.width / base.height);
      }
      const scale = base.width > 0 ? Math.min(0.85, 320 / base.width) : 0.5;
      const viewport = page.getViewport({ scale });
      const canvas = canvasRef.current;
      if (!canvas) return;
      const context = canvas.getContext("2d");
      if (!context) return;
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.max(1, Math.floor(viewport.width * ratio));
      canvas.height = Math.max(1, Math.floor(viewport.height * ratio));
      renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0],
      });
      await renderTask.promise;
      if (!cancelled) setRendered(true);
    })().catch((cause) => {
      if (cancelled) return;
      if (cause instanceof Error && cause.name === "RenderingCancelledException") return;
    });

    return () => {
      cancelled = true;
      renderTask?.cancel();
    };
  }, [doc, index, visible]);

  return (
    <button
      ref={buttonRef}
      type="button"
      className={`pdf-thumb-item${isActive ? " is-active" : ""}`}
      aria-current={isActive ? "page" : undefined}
      aria-label={`跳转到第 ${index + 1} 页`}
      onClick={() => onSelectPage(index)}
    >
      <span className={`pdf-thumb-frame${rendered ? " is-rendered" : ""}`} style={{ aspectRatio: String(aspect) }}>
        {outOfRange ? (
          <span className="pdf-thumb-unavailable">不可用</span>
        ) : (
          <canvas ref={canvasRef} />
        )}
        {noteCount > 0 ? (
          <span className="pdf-thumb-notes" title={`${noteCount} 条批注`}>
            {noteCount}
          </span>
        ) : null}
      </span>
      <span className="pdf-thumb-num">{index + 1}</span>
    </button>
  );
}

export function PdfThumbnails({ doc, pageCount, pageIndex, annotations, onSelectPage }: Props) {
  const containerRef = useRef<HTMLDivElement>(null);

  const noteCountByPage = useMemo(() => {
    const counts = new Map<number, number>();
    annotations.forEach((note) => {
      const page = note.locator?.page_index;
      if (typeof page === "number") {
        counts.set(page, (counts.get(page) ?? 0) + 1);
      }
    });
    return counts;
  }, [annotations]);

  useEffect(() => {
    const activeEl = containerRef.current?.querySelector<HTMLElement>(".pdf-thumb-item.is-active");
    if (typeof activeEl?.scrollIntoView === "function") {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }, [pageIndex]);

  if (pageCount === 0) {
    return (
      <div className="pdf-thumbs-body">
        <p className="pdf-thumbs-empty">正在加载页面缩略图…</p>
      </div>
    );
  }

  return (
    <div ref={containerRef} className="pdf-thumbs-body aui-scroll-fade" aria-label="页面缩略图">
      <div className="pdf-thumbs-grid">
        {Array.from({ length: pageCount }, (_, index) => (
          <PdfThumbnailTile
            key={index}
            doc={doc}
            index={index}
            isActive={index === pageIndex}
            nearActive={Math.abs(index - pageIndex) <= 4}
            noteCount={noteCountByPage.get(index) ?? 0}
            onSelectPage={onSelectPage}
          />
        ))}
      </div>
    </div>
  );
}
