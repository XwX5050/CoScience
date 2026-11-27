import { createHash } from "node:crypto";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { ApiError } from "../src/api/client";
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
  documents: [{ id: "doc1", summary: [{ slot: "problem", text: "研究问题", evidence_ids: ["EV-1"] }] }],
  matrix: { dimensions: [], cells: [], difference_groups: [] },
  materials: [{ content: { cards: [] } }],
  reports: [],
  notes: [],
  evidence: [{ id: "EV-1", document_id: "doc1", page_number: 1, quote: "原文证据", bbox: [0, 0, 1, 1] }],
};
const CHECKSUM = createHash("sha256").update(JSON.stringify(EXPORT_CONTENT, null, 2)).digest("hex");

const MATRIX_OMISSION = { product: "matrix", reason: "stale", matrix_id: "mtx_1" };
const MATERIAL_OMISSION = { product: "material", reason: "artifact_unavailable", artifact_id: "art_1" };

function exportResponse(checks: Record<string, unknown>) {
  return {
    export_id: "exp1",
    kind: "json",
    checksum: CHECKSUM,
    checks: { ok: true, issues: [], ...checks },
  };
}

function renderDialog(projectId = "prj_test", open = true) {
  return render(<ExportDialog projectId={projectId} open={open} onClose={() => {}} />);
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  fetchMock.mockReset();
  anchorClick.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(anchorClick);
  fetchMock.mockResolvedValue(
    new Response(JSON.stringify(EXPORT_CONTENT, null, 2), { status: 200, headers: { "X-Checksum-Sha256": CHECKSUM } }),
  );
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("导出非阻断警告", () => {
  it("成功下载后以中文状态提示矩阵与材料被跳过及原因", async () => {
    apiMock.post.mockResolvedValue(
      exportResponse({
        warnings: [MATRIX_OMISSION, MATERIAL_OMISSION],
        omissions: [MATRIX_OMISSION, MATERIAL_OMISSION],
      }),
    );
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent("导出完成，以下内容未包含");
    expect(status).toHaveTextContent("对比矩阵");
    expect(status).toHaveTextContent("内容已过期");
    expect(status).toHaveTextContent("材料卡");
    expect(status).toHaveTextContent("生成文件缺失或已损坏");
    expect(within(status).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(anchorClick).toHaveBeenCalled();
  });

  it("没有非阻断警告时不显示状态提示", async () => {
    apiMock.post.mockResolvedValue(exportResponse({ warnings: [], omissions: [] }));
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    await waitFor(() => expect(anchorClick).toHaveBeenCalled());
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText(/导出完成，以下内容未包含/)).not.toBeInTheDocument();
  });

  it("阻断问题仍以 alert 显示，且不显示状态提示", async () => {
    apiMock.post.mockRejectedValue(
      new ApiError(
        {
          code: "EVIDENCE_STALE",
          message: "导出前检查发现失效引用",
          retryable: false,
          detail: { issues: [{ code: "EVIDENCE_STALE", ref: "EV-1", evidence_id: "EV-1" }] },
        },
        409,
      ),
    );
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("预检问题");
    expect(alert).toHaveTextContent("证据已失效或不存在");
    expect(alert).toHaveTextContent("EVIDENCE_STALE");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it("新请求开始时清空上一次成功导出的警告", async () => {
    apiMock.post
      .mockResolvedValueOnce(exportResponse({ warnings: [MATRIX_OMISSION], omissions: [MATRIX_OMISSION] }))
      .mockImplementationOnce(() => new Promise(() => {}));
    renderDialog();

    const button = screen.getByRole("button", { name: /生成并下载/ });
    await userEvent.click(button);
    expect(await screen.findByRole("status")).toHaveTextContent("对比矩阵");

    await userEvent.click(button);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("新请求开始时清空上一次失败的问题", async () => {
    apiMock.post
      .mockRejectedValueOnce(
        new ApiError(
          {
            code: "EVIDENCE_STALE",
            message: "导出前检查发现失效引用",
            retryable: false,
            detail: { issues: [{ code: "EVIDENCE_STALE", ref: "EV-1" }] },
          },
          409,
        ),
      )
      .mockImplementationOnce(() => new Promise(() => {}));
    renderDialog();

    const button = screen.getByRole("button", { name: /生成并下载/ });
    await userEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("预检问题");

    await userEvent.click(button);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("切换到另一个项目后不显示上一个项目的警告", async () => {
    apiMock.post.mockResolvedValue(exportResponse({ warnings: [MATRIX_OMISSION], omissions: [MATRIX_OMISSION] }));
    const { rerender } = renderDialog("prj_a");

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    expect(await screen.findByRole("status")).toHaveTextContent("对比矩阵");

    rerender(<ExportDialog projectId="prj_b" open={false} onClose={() => {}} />);
    rerender(<ExportDialog projectId="prj_b" open onClose={() => {}} />);

    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
