import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { usePdfDocument } from "../src/features/pdf/usePdfDocument";

const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), workerOptions: { workerSrc: "" } }));

vi.mock("pdfjs-dist", () => ({ GlobalWorkerOptions: pdfMock.workerOptions, getDocument: pdfMock.getDocument }));
vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));

function pendingTask() {
  return { promise: new Promise<never>(() => {}), destroy: vi.fn(() => Promise.resolve()) };
}

beforeEach(() => {
  pdfMock.getDocument.mockReset();
});

describe("usePdfDocument", () => {
  it("destroys a pending loading task on unmount", async () => {
    const task = pendingTask();
    pdfMock.getDocument.mockReturnValue(task);
    const { unmount } = renderHook(() => usePdfDocument("doc_1"));
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(1));

    unmount();
    await waitFor(() => expect(task.destroy).toHaveBeenCalledTimes(1));
  });

  it("destroys the pending task and starts a new one when paperId changes", async () => {
    const first = pendingTask();
    const second = pendingTask();
    pdfMock.getDocument.mockReturnValueOnce(first).mockReturnValueOnce(second);
    const { rerender } = renderHook(({ id }: { id: string }) => usePdfDocument(id), {
      initialProps: { id: "doc_1" },
    });
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(1));

    rerender({ id: "doc_2" });
    await waitFor(() => expect(pdfMock.getDocument).toHaveBeenCalledTimes(2));
    expect(first.destroy).toHaveBeenCalledTimes(1);
  });
});
