import { describe, expect, it } from "vitest";
import { buildPdfDocumentOptions, describePdfLoadError } from "../src/features/pdf/pdfDocument";

describe("PDF.js document options", () => {
  it("never sends cookies from the desktop webview", () => {
    const options = buildPdfDocumentOptions("/api/v1/documents/doc_1/file", { "X-CoScience-Token": "t" });
    expect(options.url).toBe("/api/v1/documents/doc_1/file");
    expect(options.httpHeaders).toEqual({ "X-CoScience-Token": "t" });
    expect("withCredentials" in options).toBe(false);
    expect(options.cMapUrl).toBe("/cmaps/");
    expect(options.cMapPacked).toBe(true);
    expect(options.standardFontDataUrl).toBe("/standard_fonts/");
  });

  it("produces readable errors instead of swallowing them", () => {
    expect(describePdfLoadError(new Error("Failed to fetch"))).toContain("Failed to fetch");
    expect(describePdfLoadError({ name: "UnknownErrorException", message: "x" })).toContain("x");
  });
});
