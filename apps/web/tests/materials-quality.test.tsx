import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { MaterialsPage } from "../src/features/materials/MaterialsPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: { id: "prj_test", name: "测试项目", research_direction: "反馈与学习" },
    refetch: vi.fn(),
  }),
}));
vi.mock("../src/stores/health", () => ({
  useHealthStore: (selector: (state: { degraded: boolean }) => unknown) => selector({ degraded: false }),
}));
vi.mock("../src/components/EvidenceChip", () => ({
  EvidenceChip: ({ evidenceId }: { evidenceId: string }) => <span>{evidenceId}</span>,
}));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams(), vi.fn()] as const,
  Link: ({ children }: { children: ReactNode }) => <span>{children}</span>,
}));

function card(documentId: string, paperNo: string, extra: Record<string, unknown>) {
  return {
    document_id: documentId,
    paper_no: paperNo,
    usable_content: [{ text: `${paperNo} 可用内容`, evidence_ids: ["EV-1"] }],
    purpose: "研究设计",
    boundary: "仅限原样本",
    deep_read: "阅读方法部分",
    ...extra,
  };
}

const MATERIALS = {
  artifact_id: "art_1",
  reused: true,
  document_count: 3,
  provider_mode: "mock",
  content: {
    cards: [
      card("doc_high", "P1", { relevance_level: "high", relevance: "直接回答研究问题" }),
      card("doc_low", "P2", { relevance_level: "low" }),
      card("doc_legacy", "P3", { relevance: "仅背景参考" }),
    ],
    summary: { text: "共 3 篇材料。", evidence_ids: ["EV-1"] },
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

function cardFor(paperNo: string): HTMLElement {
  const article = screen.getByText(paperNo).closest("article");
  expect(article).not.toBeNull();
  return article as HTMLElement;
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.get.mockResolvedValue(MATERIALS);
});

describe("材料卡相关度等级", () => {
  it("优先显示 relevance_level，旧的 relevance 只作为可选理由", async () => {
    renderPage();
    await screen.findByText("P1");

    const high = cardFor("P1");
    expect(within(high).getByText("高相关")).toBeVisible();
    expect(within(high).getByText(/理由：直接回答研究问题/)).toBeVisible();

    const low = cardFor("P2");
    expect(within(low).getByText("低相关")).toBeVisible();
    expect(within(low).queryByText(/理由：/)).not.toBeInTheDocument();
  });

  it("缺少 relevance_level 的旧材料显示未评级而不是空白", async () => {
    renderPage();
    await screen.findByText("P3");

    const legacy = cardFor("P3");
    expect(within(legacy).getByText("未评级")).toBeVisible();
    expect(within(legacy).getByText(/理由：仅背景参考/)).toBeVisible();
  });
});
