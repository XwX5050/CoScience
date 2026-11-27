import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MaterialsPage } from "../src/features/materials/MaterialsPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: { id: "prj_test", name: "测试项目", research_direction: "反馈与学习" },
    refetch: () => {},
  }),
}));
vi.mock("../src/components/EvidenceChip", () => ({ EvidenceChip: () => <span data-testid="chip" /> }));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
  Link: () => null,
}));

const MATERIALS = {
  artifact_id: "art_1",
  reused: true,
  document_count: 2,
  provider_mode: "mock",
  content: {
    cards: [
      {
        document_id: "doc_1",
        paper_no: "P1",
        relevance: "相关",
        usable_content: [{ text: "可用内容", evidence_ids: ["EV-1"] }],
        purpose: "综述",
        boundary: "原样本",
        deep_read: "方法",
      },
    ],
    summary: { text: "共 1 篇可用材料。", evidence_ids: ["EV-1"] },
    challenges: [],
  },
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MaterialsPage />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
});

afterEach(() => vi.restoreAllMocks());

describe("MaterialsPage (restore + explicit generate)", () => {
  it("restores the current materials via GET without any POST", async () => {
    apiMock.get.mockResolvedValue(MATERIALS);
    renderPage();
    expect(await screen.findByText("P1")).toBeVisible();
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith("/api/v1/projects/prj_test/materials/current"));
    expect(apiMock.post).not.toHaveBeenCalled();
    expect(screen.getByText(/已从本地恢复/)).toBeVisible();
    expect(screen.getByText("Mock 产物")).toBeVisible();
  });

  it("treats a 404 as the not-generated empty state, never as an error", async () => {
    apiMock.get.mockRejectedValue(Object.assign(new Error("尚未生成研究材料"), { status: 404 }));
    renderPage();
    expect(await screen.findByText(/研究材料尚未生成/)).toBeVisible();
    expect(screen.queryByText(/生成失败/)).toBeNull();
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("generates only on the explicit button click and shows the response", async () => {
    apiMock.get.mockRejectedValue(Object.assign(new Error("尚未生成"), { status: 404 }));
    apiMock.post.mockResolvedValue({ ...MATERIALS, reused: false });
    renderPage();
    await screen.findByText(/研究材料尚未生成/);
    await userEvent.click(screen.getByRole("button", { name: "生成研究材料" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith("/api/v1/projects/prj_test/materials", {}));
    expect(await screen.findByText("P1")).toBeVisible();
  });
});
