import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsPage } from "../src/features/settings/SettingsPage";

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  postForm: vi.fn(),
  postRaw: vi.fn(),
  patch: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));

const ARCHIVE = {
  schema_version: 2,
  project: { id: "prj_restore07", name: "完整交接项目", research_direction: "反馈与学习" },
  documents: [{ id: "doc_restore_1", paper_no: "P1", title: "反馈层级研究", authors: [], year: 2024, doi: null }],
  questions: [],
  question_links: [],
  conversations: [],
  messages: [],
  message_evidence_links: [],
  annotations: [],
  evidence: [],
  matrix: null,
  materials: [],
  reports: [],
  notes: [],
  checks: { ok: true, issues: [] },
};

const RESTORED = {
  status: "restored",
  archive_sha256: "a".repeat(64),
  project_id: "prj_restore07",
  project: { id: "prj_restore07", name: "完整交接项目", research_direction: "反馈与学习" },
  counts: {
    documents: 2,
    evidence: 3,
    questions: 1,
    question_links: 3,
    conversations: 2,
    messages: 4,
    message_evidence_links: 2,
    annotations: 1,
    notes: 1,
  },
  assets: {
    pdf_included: false,
    pdf_missing_document_ids: ["doc_restore_1", "doc_restore_2"],
    note: "PDF 原文不在项目归档中。论文元数据、证据引文与定位、疑问、对话分支、消息证据关联和批注已恢复；阅读原文或重新解析前需重新导入 PDF。",
  },
  unrestored: [
    { section: "matrix", reason: "ai_artifact_not_restored" },
    { section: "pdf_files", reason: "not_in_archive" },
  ],
  warnings: [
    {
      code: "PDF_NOT_INCLUDED",
      message: "归档不含 PDF 原文；恢复的是论文元数据、证据定位与用户历史。阅读原文、重新解析或全文检索前需重新导入 PDF。",
    },
  ],
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const result = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SettingsPage initialCategory="archive" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...result, invalidateSpy };
}

function archiveFile(content: unknown = ARCHIVE, name = "coscience_export.json") {
  return new File([JSON.stringify(content)], name, { type: "application/json" });
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  apiMock.get.mockResolvedValue({ items: [] });
  apiMock.postRaw.mockResolvedValue(RESTORED);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("RESTORE07 项目归档恢复", () => {
  it("选择 JSON 归档后调用恢复接口并展示恢复计数与 PDF 缺失边界", async () => {
    const { invalidateSpy } = renderPage();

    expect(await screen.findByText("从项目归档恢复")).toBeVisible();
    expect(screen.getByText(/不含 PDF 原文/)).toBeVisible();
    const file = archiveFile();
    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), file);
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    await waitFor(() =>
      expect(apiMock.postRaw).toHaveBeenCalledWith("/api/v1/projects/restore", file, "application/json"),
    );
    expect(await screen.findByText(/恢复完成/)).toBeVisible();
    expect(screen.getByText(/文献 2 篇/)).toBeVisible();
    expect(screen.getByText(/疑问 1 条/)).toBeVisible();
    expect(screen.getByText(/对话 2 个（消息 4 条）/)).toBeVisible();
    expect(screen.getByText(/PDF 原文不在项目归档中/)).toBeVisible();
    expect(screen.getByRole("link", { name: "打开恢复的项目" })).toHaveAttribute(
      "href",
      "/p/prj_restore07/overview",
    );
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["bootstrap"] });
  });

  it("重复恢复同一归档时明确说明未重复导入", async () => {
    apiMock.postRaw.mockResolvedValue({ ...RESTORED, status: "duplicate" });
    renderPage();

    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), archiveFile());
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    expect(await screen.findByText(/该归档已恢复过，未重复导入/)).toBeVisible();
    expect(screen.getByRole("link", { name: "打开恢复的项目" })).toBeVisible();
  });

  it("展示归档中已移除的疑问论文链接警告", async () => {
    apiMock.postRaw.mockResolvedValue({
      ...RESTORED,
      warnings: [
        ...RESTORED.warnings,
        {
          code: "QUESTION_DOCUMENT_LINKS_DROPPED",
          message: "1 个疑问关联的论文不在归档中（论文已归档或被省略），疑问正文已恢复，论文链接已移除。",
          count: 1,
        },
      ],
    });
    renderPage();

    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), archiveFile());
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    expect(await screen.findByText(/疑问正文已恢复，论文链接已移除/)).toBeVisible();
  });

  it("展示消息引用已在导出时省略的警告", async () => {
    apiMock.postRaw.mockResolvedValue({
      ...RESTORED,
      warnings: [
        ...RESTORED.warnings,
        {
          code: "MESSAGE_REFERENCES_OMITTED",
          message: "2 条消息在导出时已省略 3 条证据引用和 1 篇论文关联；这些引用不在归档中，恢复后不会出现。",
          count: 2,
          messages: 2,
          evidence_count: 3,
          document_count: 1,
          evidence_ids: ["EV-ARCHIVED-1"],
          document_ids: ["doc-archived-1"],
        },
      ],
    });
    renderPage();

    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), archiveFile());
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    expect(await screen.findByText(/2 条消息在导出时已省略 3 条证据引用/)).toBeVisible();
  });

  it("冲突时显示错误且不打开项目，文件仍可重试", async () => {
    apiMock.postRaw.mockRejectedValue(new Error("项目归档中的标识与当前工作区已有数据冲突，为避免覆盖现有项目，本次恢复未做任何修改。"));
    renderPage();

    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), archiveFile());
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("本次恢复未做任何修改");
    expect(screen.queryByRole("link", { name: "打开恢复的项目" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "恢复项目" })).toBeEnabled();
  });

  it("本地 JSON 解析失败时不调用恢复接口", async () => {
    renderPage();

    await userEvent.upload(
      screen.getByLabelText("项目归档 JSON 文件"),
      new File(["not json"], "broken.json", { type: "application/json" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("不是有效的 JSON");
    expect(apiMock.postRaw).not.toHaveBeenCalled();
  });
});
