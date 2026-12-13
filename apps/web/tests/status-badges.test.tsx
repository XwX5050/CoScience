import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { MessageBlocks } from "../src/features/chat/Thread";
import { OverviewPage } from "../src/features/papers/OverviewPage";
import { StatusBadge } from "../src/features/status/StatusBadge";
import { uniqueVerificationNotes } from "../src/features/status/verification";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));

vi.mock("../src/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../src/api/client")>()),
  api: apiMock,
}));

vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_1",
      documents: [
        { id: "doc_1", paper_no: "P1", title: "论文一", has_card: true, status: "analyzed", last_page_index: 0 },
      ],
    },
    refetch: () => {},
  }),
}));

vi.mock("../src/stores/health", () => ({
  useHealthStore: (selector: (state: { degraded: boolean }) => unknown) => selector({ degraded: false }),
}));

vi.mock("../src/components/EvidenceChip", () => ({
  EvidenceChip: ({ evidenceId }: { evidenceId: string }) => <span>{evidenceId}</span>,
}));

function message(content: ChatMessage["content"], status = "complete"): ChatMessage {
  return {
    id: "msg_1",
    seq: 2,
    role: "assistant",
    status,
    run_id: "run_1",
    content,
    used_document_ids: [],
  };
}

const REVIEWED: ChatMessage["content"] = {
  kind: "answer",
  text: "样本为 999 名儿童。",
  blocks: [
    {
      type: "citation",
      text: "样本为 999 名儿童。",
      evidence_ids: ["ev_1"],
      citation_state: "unverified",
      verification_note: "模型不确定样本量；引用原文中未找到可对应的数值 999",
      verification: {
        model_note: "模型不确定样本量",
        checks: [{ kind: "numeric", detail: "引用原文中未找到可对应的数值 999" }],
        needs_review: true,
      },
    },
  ],
  verification_notes: ["模型不确定样本量；引用原文中未找到可对应的数值 999"],
  verification_summary: {
    needs_review_count: 1,
    model_notes: ["模型不确定样本量"],
    deterministic_checks: [{ kind: "numeric", detail: "引用原文中未找到可对应的数值 999" }],
  },
};

// Real M39 `_build_answer_content` shape for a deterministic-only message:
// model_notes stays empty while the compatibility `verification_notes` field
// carries the same detail as the check.
const DETERMINISTIC_ONLY: ChatMessage["content"] = {
  kind: "answer",
  text: "加入反馈后效果下降。",
  blocks: [
    {
      type: "citation",
      text: "加入反馈后效果下降。",
      evidence_ids: ["ev_1"],
      citation_state: "unverified",
      verification_note: "原文为提高，回答写成下降",
      verification: {
        model_note: null,
        checks: [{ kind: "direction", detail: "原文为提高，回答写成下降" }],
        needs_review: true,
      },
    },
  ],
  verification_notes: ["原文为提高，回答写成下降"],
  verification_summary: {
    needs_review_count: 1,
    model_notes: [],
    deterministic_checks: [{ kind: "direction", detail: "原文为提高，回答写成下降" }],
  },
};

describe("状态标签", () => {
  it("只为需要复核的引用显示待核验标签，并把原因放进 tooltip", () => {
    render(<StatusBadge kind="needs_review" detail="引用原文中未找到可对应的数值 999" />);
    expect(screen.getByText("待核验")).toBeInTheDocument();
    expect(screen.getByTitle(/999/)).toBeInTheDocument();
  });

  it("干净 not_reported 显示未报告而不是待核验", () => {
    render(<StatusBadge kind="not_reported" />);
    expect(screen.getByText("未报告（已记录否定检索）")).toBeInTheDocument();
    expect(screen.queryByText("待核验")).toBeNull();
  });

  it("否定检索命中时保留真实冲突标签", () => {
    render(<StatusBadge kind="not_reported_conflict" detail="正文检索到样本量证据" />);
    expect(screen.getByText("待核验（否定检索命中）")).toBeInTheDocument();
    expect(screen.getByTitle(/正文检索到样本量证据/)).toBeInTheDocument();
  });

  it("没有默认通过徽标", () => {
    const { container } = render(<StatusBadge kind="none" />);
    expect(container.textContent).toBe("");
  });
});

describe("消息级核验摘要", () => {
  it("重复说明只出现一次，且不再显示通用待核验徽标", () => {
    render(<MessageBlocks message={message(REVIEWED)} />);

    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
    expect(screen.queryByText("待核验")).toBeNull();
    expect(screen.getAllByText("数字未对上").length).toBeGreaterThan(0);
    expect(screen.getByTitle("引用原文中未找到可对应的数值 999")).toBeInTheDocument();
  });

  it("方向冲突与数字失败都就地显示小标签", () => {
    render(
      <MessageBlocks
        message={message({
          blocks: [
            {
              type: "citation",
              text: "加入反馈后效果下降。",
              evidence_ids: ["ev_1"],
              citation_state: "unverified",
              verification: {
                checks: [{ kind: "direction", detail: "原文为提高，回答写成下降" }],
                needs_review: true,
              },
            },
          ],
        })}
      />,
    );

    expect(screen.getByText("方向冲突")).toBeInTheDocument();
    expect(screen.getByTitle("原文为提高，回答写成下降")).toBeInTheDocument();
    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
  });

  it("deterministic-only 的真实 M39 payload 只显示一次确定性原因且不冒充模型自述", () => {
    render(<MessageBlocks message={message(DETERMINISTIC_ONLY)} />);

    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getByText("方向冲突")).toBeInTheDocument();
    expect(screen.getAllByText(/原文为提高，回答写成下降/)).toHaveLength(1);
    expect(screen.queryByText(/模型自述/)).toBeNull();
    expect(screen.getByTitle("原文为提高，回答写成下降")).toBeInTheDocument();
  });

  it("无证据句显示一次无引用证据提示", () => {
    render(
      <MessageBlocks
        message={message({
          blocks: [{ type: "text", text: "该文未报告样本量。", uncited: true }],
        })}
      />,
    );

    expect(screen.getByText("该文未报告样本量。")).toBeInTheDocument();
    expect(screen.getByText("无引用证据")).toBeInTheDocument();
  });

  it("完整旧 wire：正文前缀已承载说明时详情不再重复", () => {
    render(
      <MessageBlocks
        message={message({
          kind: "answer",
          text: "（待核验：引用原文中未找到可对应的数值 999）样本为 999 名儿童。",
          citation_state: "unverified",
          cited_evidence_ids: ["ev_1"],
          unverified_evidence_ids: ["ev_1"],
          blocks: [
            {
              type: "citation",
              text: "（待核验：引用原文中未找到可对应的数值 999）样本为 999 名儿童。",
              evidence_ids: ["ev_1"],
              citation_state: "unverified",
              verification_note: "引用原文中未找到可对应的数值 999",
            },
          ],
          verification_notes: ["引用原文中未找到可对应的数值 999"],
        })}
      />,
    );

    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getAllByText(/引用原文中未找到可对应的数值 999/)).toHaveLength(1);
    expect(screen.queryByText(/模型自述/)).toBeNull();
    expect(document.querySelector("details.verification-summary")).toBeNull();
  });

  it("干净回答不显示任何核验或通过徽标", () => {
    render(
      <MessageBlocks
        message={message({
          kind: "answer",
          text: "样本为 96 名儿童。",
          blocks: [
            {
              type: "citation",
              text: "样本为 96 名儿童。",
              evidence_ids: ["ev_1"],
              citation_state: "verified",
              verification: { model_note: null, checks: [], needs_review: false },
            },
          ],
          verification_notes: [],
          verification_summary: { needs_review_count: 0, model_notes: [], deterministic_checks: [] },
        })}
      />,
    );

    expect(screen.queryByText(/需复核/)).toBeNull();
    expect(screen.queryByText(/待核验/)).toBeNull();
    expect(screen.queryByText(/已核验|通过/)).toBeNull();
    expect(screen.queryByText("无引用证据")).toBeNull();
  });
});

const DETAIL = {
  id: "doc_1",
  project_id: "prj_1",
  paper_no: "P1",
  title: "论文一",
  authors: ["作者甲"],
  year: 2024,
  doi: null,
  status: "analyzed",
  quality: "good",
  page_count: 3,
  card: {
    summary_sentences: [
      { slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct", verification_note: "模型不确定样本量" },
      { slot: "method", text: "P1 方法", evidence_ids: [], statement_type: "direct", verification_note: "模型不确定样本量" },
      { slot: "data", text: "P1 数据", evidence_ids: [], statement_type: "not_reported" },
      {
        slot: "conclusion_limit",
        text: "P1 局限",
        evidence_ids: [],
        statement_type: "not_reported_conflict",
        verification_note: "正文检索到样本量证据",
      },
    ],
  },
  card_meta: null,
  summary: [
    { slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct", status: "needs_review" },
    { slot: "method", text: "P1 方法", evidence_ids: [], statement_type: "direct", status: "needs_review" },
    { slot: "data", text: "P1 数据", evidence_ids: [], statement_type: "not_reported", status: "not_reported" },
    {
      slot: "conclusion_limit",
      text: "P1 局限",
      evidence_ids: [],
      statement_type: "not_reported_conflict",
      status: "needs_review",
    },
  ],
};

const CLEAN_DETAIL = {
  ...DETAIL,
  card: {
    summary_sentences: [{ slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct" }],
  },
  summary: [{ slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct", status: "ok" }],
};

// Persisted cards can carry malformed summary_sentences ({} instead of an
// array, null entries, array entries); the page must still render and keep the
// valid notes.
const BROKEN_SENTENCES_DETAIL = {
  ...DETAIL,
  card: {
    summary_sentences: [
      null,
      { slot: "problem", text: "P1 摘要", evidence_ids: [], statement_type: "direct", verification_note: "模型不确定样本量" },
      {},
    ],
  },
};

function renderOverview() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={["/p/prj_1/overview?doc=doc_1"]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <OverviewPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.delete.mockReset();
});

describe("核验说明输入归一化", () => {
  it("summary_sentences 不是数组时返回空列表", () => {
    expect(uniqueVerificationNotes({})).toEqual([]);
    expect(uniqueVerificationNotes("not-an-array")).toEqual([]);
    expect(uniqueVerificationNotes(null)).toEqual([]);
    expect(uniqueVerificationNotes(undefined)).toEqual([]);
  });

  it("跳过 null/数组项，保留有效 note 的顺序、trim 与去重", () => {
    expect(uniqueVerificationNotes([null])).toEqual([]);
    expect(
      uniqueVerificationNotes([
        null,
        [],
        { verification_note: "  第一条  " },
        { verification_note: "" },
        { verification_note: 42 },
        { verification_note: "第一条" },
        { verification_note: "第二条" },
      ]),
    ).toEqual(["第一条", "第二条"]);
  });
});

describe("Overview 核验说明", () => {
  it("核验说明在卡片底部只展示一次，逐行只留复核标签", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DETAIL);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderOverview();
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();

    expect(screen.getByText("核验说明（2）")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
    expect(screen.getAllByText(/正文检索到样本量证据/)).toHaveLength(1);
    expect(screen.getAllByText("待核验")).toHaveLength(2);
    expect(screen.getByText("未报告（已记录否定检索）")).toBeInTheDocument();
    expect(screen.getByText("待核验（否定检索命中）")).toBeInTheDocument();

    // The note lives once in the card-level details, never in a row tooltip.
    for (const badge of screen.getAllByText("待核验")) {
      expect(badge.getAttribute("title")).not.toContain("模型不确定样本量");
    }
    expect(screen.getByText("待核验（否定检索命中）").getAttribute("title")).not.toContain(
      "正文检索到样本量证据",
    );
    const titles = [...document.querySelectorAll("[title]")].map((element) => element.getAttribute("title") ?? "");
    expect(titles.some((title) => title.includes("模型不确定样本量"))).toBe(false);
    expect(titles.some((title) => title.includes("正文检索到样本量证据"))).toBe(false);

    expect(screen.queryByText("已核验")).toBeNull();
    expect(screen.queryByText("通过")).toBeNull();
  });

  it("干净摘要不显示核验说明或通过徽标", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(CLEAN_DETAIL);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderOverview();
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();

    expect(screen.queryByText(/核验说明/)).toBeNull();
    expect(screen.queryByText(/待核验/)).toBeNull();
    expect(screen.queryByText(/已核验|通过/)).toBeNull();
  });

  it("异常 summary_sentences 不阻断渲染且保留有效核验说明", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(BROKEN_SENTENCES_DETAIL);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderOverview();
    expect(await screen.findByRole("heading", { name: "论文一" })).toBeVisible();

    expect(screen.getByText("核验说明（1）")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
    expect(screen.getAllByText("待核验")).toHaveLength(2);
  });
});
