/** PDF.js loading options shared by the viewer and its tests. */

export interface PdfDocumentOptions {
  url: string;
  httpHeaders: Record<string, string>;
  cMapUrl: string;
  cMapPacked: boolean;
  standardFontDataUrl: string;
}

/**
 * Authentication is carried by the local handshake header only. Setting
 * `withCredentials` makes the desktop webview request with `credentials:
 * include`, which fails CORS without Access-Control-Allow-Credentials and left
 * the canvas blank. Cookies are never used by the sidecar.
 */
export function buildPdfDocumentOptions(url: string, httpHeaders: Record<string, string>): PdfDocumentOptions {
  return {
    url,
    httpHeaders,
    cMapUrl: "/cmaps/",
    cMapPacked: true,
    standardFontDataUrl: "/standard_fonts/",
  };
}

export function describePdfLoadError(error: unknown): string {
  if (error instanceof Error && error.message) return `PDF 渲染失败：${error.message}`;
  if (error && typeof error === "object" && "message" in error) {
    return `PDF 渲染失败：${String((error as { message: unknown }).message)}`;
  }
  return "PDF 渲染失败：未知错误";
}
