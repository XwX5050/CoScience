import { createHash } from "node:crypto";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { ExportDialog } from "../src/features/exports/ExportDialog";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn(), postForm: vi.fn() }));
const fetchMock = vi.hoisted(() => vi.fn());
const anchorClick = vi.hoisted(() => vi.fn());

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));
vi.mock("../src/components/Dialog", () => ({
  Dialog: ({ open, title, children }: { open: boolean; title: string; children: ReactNode }) =>
    open ? <div role="dialog" aria-label={title}>{children}</div> : null,
}));

const EXPORT_CONTENT = {
  documents: [{ id: "doc1", summary: [] }],
  matrix: null,
  materials: [],
  reports: [],
  notes: [],
  evidence: [],
};
const CHECKSUM = createHash("sha256").update(JSON.stringify(EXPORT_CONTENT, null, 2)).digest("hex");

const COUNTS = {
  documents: 2,
  evidence: 9,
  matrix_cells: 4,
  difference_groups: 1,
  materials: 2,
  reports: 1,
  notes: 1,
  questions: 2,
  question_links: 3,
  conversations: 2,
  messages: 6,
  message_evidence_links: 4,
  annotations: 3,
};

function exportResponse(checks: Record<string, unknown> = {}) {
  return { export_id: "exp1", kind: "json", checksum: CHECKSUM, checks: { ok: true, issues: [], ...checks } };
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  fetchMock.mockReset();
  anchorClick.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(anchorClick);
  apiMock.get.mockResolvedValue(COUNTS);
  apiMock.post.mockResolvedValue(exportResponse());
  fetchMock.mockResolvedValue(
    new Response(JSON.stringify(EXPORT_CONTENT, null, 2), { status: 200, headers: { "X-Checksum-Sha256": CHECKSUM } }),
  );
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("EXPORT07 完整项目数据", () => {
  it("打开对话框时读取并展示实际包含的疑问、对话与批注计数", async () => {
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);

    const counts = await screen.findByTestId("export-counts");
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/projects/prj_test/export-counts");
    expect(counts).toHaveTextContent("文献 2 篇");
    expect(counts).toHaveTextContent("笔记 1 条");
    expect(counts).toHaveTextContent("疑问 2 条");
    expect(counts).toHaveTextContent("对话 2 个（消息 6 条）");
    expect(counts).toHaveTextContent("正文批注 3 条");
    expect(counts).toHaveTextContent("证据 9 条");
  });

  it("静态说明明确列出我的疑问、项目对话与正文批注", () => {
    apiMock.get.mockReturnValue(new Promise(() => {}));
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);
    expect(screen.getByText(/我的疑问/)).toBeVisible();
    expect(screen.getByText(/项目对话与分支/)).toBeVisible();
    expect(screen.getByText(/正文批注/)).toBeVisible();
  });

  it("疑问、对话消息与批注的归档跳过提示使用中文产品名", async () => {
    const omissions = [
      { product: "question", reason: "documents_archived", question_id: "qst1" },
      { product: "message", reason: "documents_archived", message_id: "msg1" },
      { product: "message", reason: "documents_archived", message_id: "msg1", item: "document_link" },
      { product: "annotation", reason: "documents_archived", annotation_id: "ann1" },
    ];
    apiMock.post.mockResolvedValue(exportResponse({ warnings: omissions, omissions }));
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent("我的疑问");
    expect(status).toHaveTextContent("项目对话消息");
    expect(status).toHaveTextContent("论文关联");
    expect(status).toHaveTextContent("正文批注");
    expect(status).toHaveTextContent("关联论文已归档");
  });

  it("计数读取失败时仍可正常导出，不出现阻断错误", async () => {
    apiMock.get.mockRejectedValue(new Error("counts unavailable"));
    render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);

    await waitFor(() => expect(apiMock.get).toHaveBeenCalled());
    expect(screen.queryByTestId("export-counts")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    await waitFor(() => expect(anchorClick).toHaveBeenCalled());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
