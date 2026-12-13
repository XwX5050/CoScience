import { useEffect, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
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
    let loaded: PDFDocumentProxy | null = null;
    setDoc(null);
    setError(null);
    (async () => {
      try {
        const pdfjs = await import("pdfjs-dist");
        const workerUrl = (await import("pdfjs-dist/build/pdf.worker.min.mjs?url")).default;
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
        const options = buildPdfDocumentOptions(apiUrl(`/api/v1/documents/${paperId}/file`), authHeaders());
        loaded = await pdfjs.getDocument(options).promise;
        if (cancelled) {
          await loaded.destroy();
          return;
        }
        setDoc(loaded);
      } catch (cause) {
        if (!cancelled) setError(describePdfLoadError(cause));
      }
    })();
    return () => {
      cancelled = true;
      if (loaded) void loaded.destroy();
    };
  }, [paperId, retryToken]);

  return { doc, error, retry: () => setRetryToken((value) => value + 1) };
}
