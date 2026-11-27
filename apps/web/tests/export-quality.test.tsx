import { createHash } from "node:crypto";
import { act, render, screen, waitFor, within } from "@testing-library/react";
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

function exportResponse(checks: Record<string, unknown> = {}) {
  return { export_id: "exp1", kind: "json", checksum: CHECKSUM, checks: { ok: true, issues: [], ...checks } };
}

function okDownload() {
  return new Response(JSON.stringify(EXPORT_CONTENT, null, 2), {
    status: 200,
    headers: { "X-Checksum-Sha256": CHECKSUM },
  });
}

function renderDialog() {
  return render(<ExportDialog projectId="prj_test" open onClose={() => {}} />);
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  fetchMock.mockReset();
  anchorClick.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(anchorClick);
  apiMock.post.mockResolvedValue(exportResponse());
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("导出下载错误与预检问题分离", () => {
  it("下载失败只显示下载错误，重试同一导出且不重复 POST", async () => {
    fetchMock.mockResolvedValueOnce(new Response("server down", { status: 503 })).mockResolvedValueOnce(okDownload());
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("下载失败（503）");
    expect(alert).not.toHaveTextContent("预检问题");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /仍要导出/ })).not.toBeInTheDocument();
    expect(apiMock.post).toHaveBeenCalledTimes(1);

    await userEvent.click(screen.getByRole("button", { name: "重新下载" }));
    await waitFor(() => expect(anchorClick).toHaveBeenCalledTimes(1));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenLastCalledWith(expect.stringContaining("/api/v1/exports/exp1/download"), expect.anything());
    expect(apiMock.post).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("校验和不一致时不提供 allow_unverified 或重复创建入口", async () => {
    fetchMock.mockResolvedValue(
      new Response("corrupted bytes", { status: 200, headers: { "X-Checksum-Sha256": CHECKSUM } }),
    );
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("校验和不一致，已中止保存。");
    expect(alert).not.toHaveTextContent("预检问题");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /仍要导出/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重新下载" })).toBeVisible();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it("只有预检问题显示 allow_unverified，并以显式 scope 重试", async () => {
    apiMock.post
      .mockRejectedValueOnce(
        new ApiError(
          {
            code: "EVIDENCE_STALE",
            message: "导出前检查发现失效引用",
            retryable: false,
            detail: { issues: [{ code: "EVIDENCE_STALE", ref: "EV-1", evidence_id: "EV-1" }] },
          },
          409,
        ),
      )
      .mockResolvedValueOnce(exportResponse());
    fetchMock.mockResolvedValue(okDownload());
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("预检问题");
    expect(screen.queryByRole("button", { name: /仍要导出/ })).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("checkbox", { name: /允许导出未核验内容/ }));
    await userEvent.click(screen.getByRole("button", { name: /仍要导出（含问题）/ }));

    await waitFor(() => expect(anchorClick).toHaveBeenCalled());
    expect(apiMock.post).toHaveBeenNthCalledWith(2, "/api/v1/exports", {
      project_id: "prj_test",
      kind: "json",
      scope: { allow_unverified: true },
    });
  });

  it("预检阶段显示预检中，下载阶段显示下载中", async () => {
    let resolvePost!: (value: ReturnType<typeof exportResponse>) => void;
    apiMock.post.mockReturnValue(new Promise((resolve) => (resolvePost = resolve)));
    let resolveFetch!: (value: Response) => void;
    fetchMock.mockReturnValue(new Promise((resolve) => (resolveFetch = resolve)));
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));
    expect(screen.getByRole("button", { name: "预检中…" })).toBeDisabled();

    await act(async () => resolvePost(exportResponse()));
    expect(await screen.findByRole("button", { name: "下载中…" })).toBeDisabled();

    await act(async () => resolveFetch(okDownload()));
    await waitFor(() => expect(anchorClick).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: /生成并下载/ })).toBeEnabled();
  });

  it("note/draft/partial omission 显示可读标签与引用，且警告为 polite status", async () => {
    const noteOmission = {
      product: "note",
      reason: "documents_archived",
      note_id: "note_1",
      evidence_id: "EV-9",
      document_id: "doc_1",
    };
    const draftOmission = { product: "matrix", reason: "draft", matrix_id: "mtx_draft", status: "draft" };
    const partialOmission = { product: "matrix", reason: "partial", matrix_id: "mtx_partial", status: "partial" };
    apiMock.post.mockResolvedValue(
      exportResponse({
        warnings: [noteOmission, draftOmission, partialOmission],
        omissions: [noteOmission, draftOmission, partialOmission],
      }),
    );
    fetchMock.mockResolvedValue(okDownload());
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: /生成并下载/ }));

    const status = await screen.findByRole("status");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(within(status).getAllByRole("listitem")).toHaveLength(3);
    expect(status).toHaveTextContent("笔记");
    expect(status).toHaveTextContent("note_1");
    expect(status).toHaveTextContent("EV-9");
    expect(status).toHaveTextContent("草稿");
    expect(status).toHaveTextContent("部分完成");
    expect(status).toHaveTextContent("mtx_draft");
    expect(status).toHaveTextContent("mtx_partial");
  });
});
