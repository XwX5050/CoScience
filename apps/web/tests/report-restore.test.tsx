import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { OverviewPage } from "../src/features/papers/OverviewPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_test",
      documents: [
        { id: "doc_1", paper_no: "P1", has_card: true },
        { id: "doc_2", paper_no: "P2", has_card: true },
      ],
    },
    refetch: () => {},
  }),
}));
vi.mock("../src/components/EvidenceChip", () => ({ EvidenceChip: () => <span data-testid="chip" /> }));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
  Link: () => null,
}));

const SECTIONS = [
  {
    key: "method",
    title: "方法与数据",
    origin: "source_statement",
    paragraphs: [{ text: "方法段落。", evidence_ids: ["EV-1"] }],
  },
];

const DOCUMENT = {
  id: "doc_1",
  project_id: "prj_test",
  paper_no: "P1",
  title: "论文一",
  status: "analyzed",
  quality: "good",
  page_count: 3,
  authors: ["作者A"],
  year: 2024,
  doi: null,
  card_meta: null,
  card: { summary_sentences: [{ slot: "problem", text: "x", evidence_ids: [] }] },
  summary: [{ slot: "problem", text: "句子", evidence_ids: ["EV-1"], statement_type: "direct" }],
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <OverviewPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.delete.mockReset();
});

afterEach(() => vi.restoreAllMocks());

describe("OverviewPage report dialog (restore + explicit generate)", () => {
  it("restores an existing report via GET when opening the dialog; no POST", async () => {
    apiMock.get.mockImplementation((url: string) => {
      if (url.includes("/reports/current")) {
        return Promise.resolve({ report_id: "rpt_1", focus: "", content: { sections: SECTIONS } });
      }
      return Promise.resolve(DOCUMENT);
    });
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "打开精读报告" }));
    expect(await screen.findByText("方法与数据")).toBeInTheDocument();
    await waitFor(() => {
      const reportUrl = apiMock.get.mock.calls.find(([url]) => String(url).includes("/reports/current"));
      expect(reportUrl).toBeTruthy();
    });
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("generates only on the explicit button, with the typed focus sent along", async () => {
    apiMock.get.mockImplementation((url: string) => {
      if (url.includes("/reports/current")) {
        return Promise.reject(Object.assign(new Error("尚未生成该焦点的精读报告"), { status: 404 }));
      }
      return Promise.resolve(DOCUMENT);
    });
    apiMock.post.mockResolvedValue({ report_id: "rpt_2", reused: false, focus: "方法与局限", content: { sections: SECTIONS } });
    renderPage();
    await screen.findByText("论文一");
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "方法与局限" }),
    );
    expect(await screen.findByText("方法与数据")).toBeInTheDocument();
  });

  it("shows the failure and allows an explicit retry", async () => {
    apiMock.get.mockImplementation((url: string) => {
      if (url.includes("/reports/current")) {
        return Promise.reject(Object.assign(new Error("尚未生成该焦点的精读报告"), { status: 404 }));
      }
      return Promise.resolve(DOCUMENT);
    });
    apiMock.post.mockRejectedValueOnce(Object.assign(new Error("模型上游失败"), { status: 502 }));
    apiMock.post.mockResolvedValueOnce({ report_id: "rpt_3", reused: false, content: { sections: SECTIONS } });
    renderPage();
    await screen.findByText("论文一");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    expect(await screen.findByText(/模型上游失败/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("方法与数据")).toBeInTheDocument();
  });
});
