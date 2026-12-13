import { useEffect, useState } from "react";
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "pdfjs-dist";
import { apiUrl, authHeaders } from "../../api/runtime";
import { buildPdfDocumentOptions, describePdfLoadError } from "./pdfDocument";

export interface PdfDocumentState {
  doc: PDFDocumentProxy | null;
  error: string | null;
  retry: () => void;
}

export function usePdfDocument(paperId: string): PdfDocumentState {
  const [doc, setDoc] = useState<PDFDocumentProxy | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let disposed = false;
    let loadingTask: PDFDocumentLoadingTask | null = null;
    const disposeTask = () => {
      if (disposed) return;
      disposed = true;
      if (loadingTask) {
        try {
          void Promise.resolve(loadingTask.destroy()).catch(() => undefined);
        } catch {
          /* already disposed */
        }
      }
    };
    setDoc(null);
    setError(null);
    (async () => {
      try {
        const [pdfjs, worker] = await Promise.all([
          import("pdfjs-dist"),
          import("pdfjs-dist/build/pdf.worker.min.mjs?url"),
        ]);
        if (cancelled) return;
        pdfjs.GlobalWorkerOptions.workerSrc = worker.default;
        const options = buildPdfDocumentOptions(apiUrl(`/api/v1/documents/${paperId}/file`), authHeaders());
        loadingTask = pdfjs.getDocument(options);
        const loaded = await loadingTask.promise;
        if (cancelled) return;
        setDoc(loaded);
      } catch (cause) {
        if (!cancelled) setError(describePdfLoadError(cause));
      }
    })();
    return () => {
      cancelled = true;
      disposeTask();
    };
  }, [paperId, retryToken]);

  return { doc, error, retry: () => setRetryToken((value) => value + 1) };
}
