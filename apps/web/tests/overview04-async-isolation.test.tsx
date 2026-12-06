import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../src/api/client";
import { OverviewPage } from "../src/features/papers/OverviewPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));

vi.mock("../src/api/client", async (importOriginal) => ({ ...(await importOriginal()), api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_test",
      documents: [
        { id: "doc_1", paper_no: "P1", title: "论文一", has_card: true, status: "analyzed", last_page_index: 0 },
        { id: "doc_2", paper_no: "P2", title: "论文二", has_card: true, status: "analyzed", last_page_index: 0 },
      ],
    },
    refetch: () => {},
  }),
}));
vi.mock("../src/stores/health", () => ({
  useHealthStore: (selector: (state: { degraded: boolean }) => unknown) => selector({ degraded: false }),
}));
vi.mock("../src/components/EvidenceChip", () => ({ EvidenceChip: () => <span data-testid="chip" /> }));

const DOC_1 = {
  id: "doc_1",
  project_id: "prj_test",
  paper_no: "P1",
  title: "论文一",
  authors: ["作者甲"],
  year: 2024,
  doi: null,
  status: "analyzed",
  quality: "good",
  page_count: 3,
  card: { summary_sentences: [{ slot: "problem", text: "P1 摘要", evidence_ids: [] }] },
  card_meta: null,
  summary: [{ slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct", status: "ok" }],
};

const DOC_2 = {
  ...DOC_1,
  id: "doc_2",
  paper_no: "P2",
  title: "论文二",
  summary: [{ slot: "problem", text: "P2 摘要", evidence_ids: [], statement_type: "direct", status: "ok" }],
};

function report(focus: string, marker: string) {
  return {
    report_id: `rpt_${marker}`,
    reused: false,
    focus,
    content: {
      sections: [
        {
          key: "conclusion",
          title: `${marker} 结论`,
          origin: "agent_summary",
          paragraphs: [{ text: `${marker} 独有结论`, evidence_ids: ["EV-1"] }],
        },
      ],
    },
  };
}

function notFound() {
  return Promise.reject(new ApiError({ code: "NOT_FOUND", message: "尚未生成该焦点的精读报告", retryable: false }, 404));
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderPage(initialEntry: string, retry = 0) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 0 }, mutations: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <OverviewPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

function settled(client: QueryClient) {
  return waitFor(() => {
    expect(client.getMutationCache().getAll().filter((mutation) => mutation.state.status === "pending")).toHaveLength(0);
  });
}

function reportDialogOpen() {
  return Boolean(document.querySelector("dialog[open]"));
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.delete.mockReset();
});

describe("OverviewPage report generation isolation", () => {
  it("does not show a late P1 report after switching to P2, and restores it back on P1", async () => {
    let generated = false;
    const pendingReport = deferred<ReturnType<typeof report>>();
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOC_1);
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.startsWith("/api/v1/documents/doc_1/reports/current")) {
        return generated ? Promise.resolve(report("方法与局限", "P1")) : notFound();
      }
      if (path.startsWith("/api/v1/documents/doc_2/reports/current")) return notFound();
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockReturnValue(pendingReport.promise);

    const { client } = renderPage("/p/prj_test/overview?doc=doc_1");
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "方法与局限" }));

    await userEvent.click(screen.getByRole("link", { name: /P2/ }));
    expect(await screen.findByRole("heading", { name: "论文二" })).toBeVisible();

    generated = true;
    await act(async () => {
      pendingReport.resolve(report("方法与局限", "P1"));
      await pendingReport.promise;
    });
    await settled(client);

    await waitFor(() => expect(screen.queryByText("P1 独有结论")).not.toBeInTheDocument());
    expect(screen.queryByText("P1 结论")).not.toBeInTheDocument();
    expect(reportDialogOpen()).toBe(false);
    expect(screen.getByRole("heading", { name: "论文二" })).toBeVisible();

    await userEvent.click(screen.getByRole("link", { name: /P1/ }));
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "打开精读报告" }));
    expect(await screen.findByText("P1 独有结论")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(1);
  });

  it("does not apply a late report generated for an old focus to the newly typed focus", async () => {
    let generatedFocus: string | null = null;
    const pendingReport = deferred<ReturnType<typeof report>>();
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOC_1);
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.startsWith("/api/v1/documents/doc_1/reports/current")) {
        if (generatedFocus && path.includes(`focus=${encodeURIComponent(generatedFocus)}`)) {
          return Promise.resolve(report(generatedFocus, "焦点A"));
        }
        return notFound();
      }
      if (path.startsWith("/api/v1/documents/doc_2/reports/current")) return notFound();
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockReturnValue(pendingReport.promise);

    const { client } = renderPage("/p/prj_test/overview?doc=doc_1");
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "方法与局限" }));

    await userEvent.clear(screen.getByLabelText("报告焦点"));
    await userEvent.type(screen.getByLabelText("报告焦点"), "主要结果");

    generatedFocus = "方法与局限";
    await act(async () => {
      pendingReport.resolve(report("方法与局限", "焦点A"));
      await pendingReport.promise;
    });
    await settled(client);

    await waitFor(() => expect(screen.queryByText("焦点A 独有结论")).not.toBeInTheDocument());
    expect(reportDialogOpen()).toBe(false);
    expect(screen.getByLabelText("报告焦点")).toHaveValue("主要结果");

    await userEvent.click(screen.getByRole("button", { name: "打开精读报告" }));
    expect(await screen.findByText("尚未生成报告。")).toBeVisible();
    expect(screen.queryByText("焦点A 独有结论")).not.toBeInTheDocument();

    const dialogFocus = screen.getByLabelText("报告焦点");
    await userEvent.clear(dialogFocus);
    await userEvent.type(dialogFocus, "方法与局限");
    expect(await screen.findByText("焦点A 独有结论")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(1);
  });

  it("lets P2 generate while P1 is pending and keeps both results and pending state isolated", async () => {
    let p1Generated = false;
    let p2Generated = false;
    const p1Report = deferred<ReturnType<typeof report>>();
    const p2Report = deferred<ReturnType<typeof report>>();
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOC_1);
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.startsWith("/api/v1/documents/doc_1/reports/current")) {
        return p1Generated ? Promise.resolve(report("方法与局限", "P1")) : notFound();
      }
      if (path.startsWith("/api/v1/documents/doc_2/reports/current")) {
        return p2Generated ? Promise.resolve(report("P2 焦点", "P2")) : notFound();
      }
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1/reports") return p1Report.promise;
      if (path === "/api/v1/documents/doc_2/reports") return p2Report.promise;
      return Promise.reject(new Error(`未 mock 的 POST：${path}`));
    });

    renderPage("/p/prj_test/overview?doc=doc_1");
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "方法与局限" }));

    await userEvent.click(screen.getByRole("link", { name: /P2/ }));
    expect(await screen.findByRole("heading", { name: "论文二" })).toBeVisible();
    await userEvent.type(screen.getByLabelText("报告焦点"), "P2 焦点");
    const p2Button = screen.getByRole("button", { name: "生成精读报告（按需）" });
    expect(p2Button).toBeEnabled();
    await userEvent.click(p2Button);
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_2/reports", { focus: "P2 焦点" }));
    expect(screen.getByRole("button", { name: "生成中…" })).toBeDisabled();

    p2Generated = true;
    await act(async () => {
      p2Report.resolve(report("P2 焦点", "P2"));
      await p2Report.promise;
    });
    expect(await screen.findByText("P2 独有结论")).toBeVisible();
    expect(screen.queryByText("P1 独有结论")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("link", { name: /P1/ }));
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    expect(screen.getByRole("button", { name: "生成中…" })).toBeDisabled();

    p1Generated = true;
    await act(async () => {
      p1Report.resolve(report("方法与局限", "P1"));
      await p1Report.promise;
    });
    expect(await screen.findByText("P1 独有结论")).toBeVisible();
    expect(screen.queryByText("P2 独有结论")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("link", { name: /P2/ }));
    expect(await screen.findByRole("heading", { name: "论文二" })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "打开精读报告" }));
    expect(await screen.findByText("P2 独有结论")).toBeVisible();
    expect(apiMock.post).toHaveBeenCalledTimes(2);
  });

  it("lets another focus generate while one focus is pending and isolates a late error", async () => {
    const focusAReport = deferred<ReturnType<typeof report>>();
    const focusBReport = deferred<ReturnType<typeof report>>();
    let generatedFocus: string | null = null;
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOC_1);
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.startsWith("/api/v1/documents/doc_1/reports/current")) {
        if (generatedFocus && path.includes(`focus=${encodeURIComponent(generatedFocus)}`)) {
          return Promise.resolve(report(generatedFocus, "焦点B"));
        }
        return notFound();
      }
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockImplementation((path: string, body?: { focus?: string }) => {
      if (path !== "/api/v1/documents/doc_1/reports") return Promise.reject(new Error(`未 mock 的 POST：${path}`));
      return body?.focus === "主要结果" ? focusBReport.promise : focusAReport.promise;
    });

    const { client } = renderPage("/p/prj_test/overview?doc=doc_1");
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    await userEvent.click(screen.getByRole("button", { name: "生成精读报告（按需）" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "方法与局限" }));

    await userEvent.clear(screen.getByLabelText("报告焦点"));
    await userEvent.type(screen.getByLabelText("报告焦点"), "主要结果");
    const focusBButton = screen.getByRole("button", { name: "生成精读报告（按需）" });
    expect(focusBButton).toBeEnabled();
    await userEvent.click(focusBButton);
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/documents/doc_1/reports", { focus: "主要结果" }));

    await userEvent.clear(screen.getByLabelText("报告焦点"));
    await userEvent.type(screen.getByLabelText("报告焦点"), "方法与局限");
    expect(screen.getByRole("button", { name: "生成中…" })).toBeDisabled();

    generatedFocus = "主要结果";
    await act(async () => {
      focusBReport.resolve(report("主要结果", "焦点B"));
      await focusBReport.promise;
    });
    await waitFor(() => expect(client.getQueryData(["report-current", "doc_1", "主要结果"])).toBeTruthy());
    expect(screen.getByRole("button", { name: "生成中…" })).toBeDisabled();
    expect(screen.queryByText("焦点B 独有结论")).not.toBeInTheDocument();

    await userEvent.clear(screen.getByLabelText("报告焦点"));
    await userEvent.type(screen.getByLabelText("报告焦点"), "主要结果");
    await userEvent.click(screen.getByRole("button", { name: "打开精读报告" }));
    expect(await screen.findByText("焦点B 独有结论")).toBeVisible();

    await act(async () => {
      focusAReport.reject(new ApiError({ code: "MODEL_UPSTREAM_FAILED", message: "焦点A 上游失败", retryable: true }, 502));
      await focusAReport.promise.catch(() => {});
    });
    await waitFor(() => {
      const failed = client.getMutationCache().getAll().find((mutation) => {
        const variables = mutation.state.variables as { focus?: string } | undefined;
        return variables?.focus === "方法与局限" && mutation.state.status === "error";
      });
      expect(failed).toBeTruthy();
    });
    expect(screen.queryByText(/焦点A 上游失败/)).not.toBeInTheDocument();
    expect(screen.getByText("焦点B 独有结论")).toBeVisible();

    const dialogFocus = screen.getByLabelText("报告焦点");
    await userEvent.clear(dialogFocus);
    await userEvent.type(dialogFocus, "方法与局限");
    expect(await screen.findByText(/焦点A 上游失败/)).toBeVisible();
    expect(screen.queryByText("焦点B 独有结论")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "生成精读报告（按需）" })).toBeEnabled();
    expect(apiMock.post).toHaveBeenCalledTimes(2);
  });
});

describe("OverviewPage document detail terminal state", () => {
  it("shows a per-paper load error after automatic retries and retries the same paper", async () => {
    let detailCalls = 0;
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") {
        detailCalls += 1;
        if (detailCalls <= 2) {
          return Promise.reject(new ApiError({ code: "SERVICE_UNAVAILABLE", message: "本地服务未就绪（503），请稍后重试。", retryable: true }, 503));
        }
        return Promise.resolve(DOC_1);
      }
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.includes("/reports/current")) return notFound();
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage("/p/prj_test/overview?doc=doc_1", 1);

    expect(await screen.findByText(/P1 文献加载失败/)).toBeVisible();
    expect(await screen.findByText(/本地服务未就绪（503）/)).toBeVisible();
    expect(screen.queryByText("正在加载文献…")).not.toBeInTheDocument();
    await waitFor(() => expect(detailCalls).toBe(2));

    await userEvent.click(screen.getByRole("button", { name: "重试加载" }));
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();
    expect(screen.queryByText(/P1 文献加载失败/)).not.toBeInTheDocument();
    await waitFor(() => expect(detailCalls).toBe(3));

    const detailPaths = apiMock.get.mock.calls
      .map(([path]) => String(path))
      .filter((path) => /^\/api\/v1\/documents\/[^/]+$/.test(path));
    expect(detailPaths.length).toBeGreaterThanOrEqual(3);
    expect(new Set(detailPaths)).toEqual(new Set(["/api/v1/documents/doc_1"]));
  });

  it("keeps a 503 failure scoped to the failing paper while another paper loads", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") {
        return Promise.reject(new ApiError({ code: "SERVICE_UNAVAILABLE", message: "本地服务未就绪（503），请稍后重试。", retryable: true }, 503));
      }
      if (path === "/api/v1/documents/doc_2") return Promise.resolve(DOC_2);
      if (path.includes("/reports/current")) return notFound();
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage("/p/prj_test/overview?doc=doc_1", 1);
    expect(await screen.findByText(/P1 文献加载失败/)).toBeVisible();

    await userEvent.click(screen.getByRole("link", { name: /P2/ }));
    expect(await screen.findByRole("heading", { name: "论文二" })).toBeVisible();
    expect(screen.queryByText(/P1 文献加载失败/)).not.toBeInTheDocument();
  });
});
