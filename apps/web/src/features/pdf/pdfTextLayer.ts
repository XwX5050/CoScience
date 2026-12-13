import type { PDFPageProxy, PageViewport, TextLayer as PdfTextLayer } from "pdfjs-dist";

export interface TextLayerHandle {
  completion: Promise<void>;
  cancel: () => void;
}

export function renderTextLayer(
  pdfjs: typeof import("pdfjs-dist"),
  page: PDFPageProxy,
  container: HTMLElement,
  viewport: PageViewport,
): TextLayerHandle {
  let cancelled = false;
  let layer: PdfTextLayer | null = null;
  const completion = (async () => {
    container.replaceChildren();
    container.style.setProperty("--scale-factor", String(viewport.scale));
    container.style.width = `${viewport.width}px`;
    container.style.height = `${viewport.height}px`;
    const textContent = await page.getTextContent();
    if (cancelled) return;
    layer = new pdfjs.TextLayer({ textContentSource: textContent, container, viewport });
    await layer.render();
  })();
  return {
    completion,
    cancel: () => {
      cancelled = true;
      layer?.cancel();
    },
  };
}
