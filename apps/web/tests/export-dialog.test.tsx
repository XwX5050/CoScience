import { createHash } from "node:crypto";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import { ExportDialog } from "../src/features/exports/ExportDialog";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn(), postForm: vi.fn() }));
const fetchMock = vi.hoisted(() => vi.fn());
const anchorClick = vi.hoisted(() => vi.fn());

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));
vi.mock("../src/components/Dialog", () => ({
  Dialog: ({ open, title, children }: { open: boolean; title: string; children: React.ReactNode }) =>
    open ? <div role="dialog" aria-label={title}>{children}</div> : null,
}));

const EXPORT_CONTENT = {
  documents: [{ id: "doc1", summary: [{ slot: "problem", text: "研究问题", evidence_ids: ["EV-1"] }] }],
  matrix: { dimensions: [], cells: [], difference_groups: [] },
  materials: [{ content: { cards: [] } }],
  reports: [{ content: { sections: [] } }],
  notes: [{ body: "笔记", links: [{ type: "evidence", id: "EV-1" }] }],
  evidence: [{ id: "EV-1", document_id: "doc1", page_number: 1, quote: "原文证据", bbox: [0, 0, 1, 1] }],
};
const CHECKSUM = createHash("sha256").update(JSON.stringify(EXPORT_CONTENT, null, 2)).digest("hex");

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  fetchMock.mockReset();
  anchorClick.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(anchorClick);
  apiMock.post.mockResolvedValue({ export_id: "exp1", kind: "json", checksum: CHECKSUM, checks: { ok: true, issues: [] } });
  fetchMock.mockResolvedValue(new Response(JSON.stringify(EXPORT_CONTENT, null, 2), { status: 200, headers: { "X-Checksum-Sha256": CHECKSUM } }));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("完整导出与下载", () => {
  it("creates and downloads JSON without starting another generation", async () => {
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);
    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    expect(apiMock.post).toHaveBeenCalledWith("/api/v1/exports", { project_id: "prj_test", kind: "json" });
    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining("/api/v1/exports/exp1/download"), expect.anything());
    await waitFor(() => expect(anchorClick).toHaveBeenCalled());
  });

  it("rejects corrupted bytes instead of saving them", async () => {
    fetchMock.mockResolvedValue(new Response("corrupted bytes", { status: 200, headers: { "X-Checksum-Sha256": CHECKSUM } }));
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);
    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("校验和不一致，已中止保存。");
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it("shows evidence preflight issues and never starts a download", async () => {
    apiMock.post.mockRejectedValue(
      new ApiError(
        {
          code: "EVIDENCE_STALE",
          message: "导出前检查发现失效引用",
          retryable: false,
          detail: { issues: [{ code: "DIFFERENCE_SIDE_WITHOUT_EVIDENCE", document_id: "doc1" }] },
        },
        409,
      ),
    );
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);
    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    expect(await screen.findByText("DIFFERENCE_SIDE_WITHOUT_EVIDENCE")).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });
});
