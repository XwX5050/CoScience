import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TaskDetail } from "../src/api/types";
import { TasksPage } from "../src/features/tasks/TasksPage";
import { TaskStatusBar } from "../src/features/workspace/TaskStatusBar";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: { id: "prj_test", documents: [] },
    refetch: () => {},
  }),
}));

const TASK_ID = "task_1234567890";

function listItem(
  overrides: Partial<{ state: string; units_completed: number; units_total: number; error_code: string | null }> = {},
) {
  return {
    id: TASK_ID,
    kind: "literature_review",
    state: "partial",
    units_completed: 4,
    units_total: 6,
    error_code: "MODEL_OUTPUT_TRUNCATED",
    created_at: "2026-12-12T08:00:00Z",
    ...overrides,
  };
}

function taskDetail(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    id: TASK_ID,
    project_id: "prj_test",
    kind: "literature_review",
    state: "partial",
    provider_mode: "mock",
    units_total: 6,
    units_completed: 4,
    error_code: "MODEL_OUTPUT_TRUNCATED",
    error_message: "部分论文或阶段未完成；部分结果不计为完整成功。",
    deadline_at: null,
    created_at: "2026-12-12T08:00:00Z",
    finished_at: "2026-12-12T08:10:00Z",
    steps: [
      {
        id: "step_parse_1",
        stage: "parse",
        stage_label: "本地解析",
        document_id: "doc_1",
        paper_no: "P1",
        state: "succeeded",
        attempt: 1,
        error_code: null,
        error_message: null,
        started_at: "2026-12-12T08:00:00Z",
        finished_at: "2026-12-12T08:00:10Z",
        detail: { reused: true },
      },
      {
        id: "step_card_1",
        stage: "card",
        stage_label: "单篇精读",
        document_id: "doc_1",
        paper_no: "P1",
        state: "failed",
        attempt: 2,
        error_code: "MODEL_OUTPUT_TRUNCATED",
        error_message: "模型在输出最终回答前耗尽了输出预算。",
        started_at: "2026-12-12T08:00:10Z",
        finished_at: "2026-12-12T08:01:10Z",
        detail: {
          stage: "paper_card",
          group_key: "summary",
          finish_reason: "length",
          attempts: 2,
          reason: "tool_not_called",
          provider_status: 504,
          violations: [
            { field: "summary[0]", reason: "missing" },
            { field: "summary[1]", reason: "missing" },
            { field: "summary[2]", reason: "missing" },
            { field: "summary[3]", reason: "missing" },
            { nested: { provider: "raw nested payload" } },
          ],
          errors: [
            "字段 methods 引用了未提供的证据别名: E9",
            "cells[0] 必须是对象。",
            "模型返回 sk-live-secret",
          ],
          provider_message: "raw provider payload sk-live-secret",
          api_key: "sk-live-secret",
          headers: { authorization: "Bearer sk-live-secret" },
          raw: { error: "payload" },
        },
      },
      {
        id: "step_matrix_1",
        stage: "matrix",
        stage_label: "观点矩阵",
        document_id: null,
        paper_no: null,
        state: "succeeded",
        attempt: 1,
        error_code: null,
        error_message: null,
        started_at: "2026-12-12T08:01:10Z",
        finished_at: "2026-12-12T08:02:10Z",
        detail: {},
      },
      {
        id: "step_card_2",
        stage: "card",
        stage_label: "单篇精读",
        document_id: "doc_2",
        paper_no: "P2",
        state: "failed",
        attempt: 1,
        error_code: "MODEL_TIMEOUT",
        error_message: "模型响应超时，可对该阶段单独重试。",
        started_at: "2026-12-12T08:02:10Z",
        finished_at: "2026-12-12T08:03:10Z",
        detail: { provider_status: 504 },
      },
    ],
    ...overrides,
  };
}

function renderPage(initial = "/p/prj_test/tasks") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initial]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <TasksPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

function renderStatusBar() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <TaskStatusBar projectId="prj_test" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
});

describe("TasksPage actionable failures", () => {
  it("shows the failed stage, paper, existing Chinese message, safe detail and recovery action", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/tasks?project_id=prj_test") return Promise.resolve({ items: [listItem()] });
      if (path === `/api/v1/tasks/${TASK_ID}`) return Promise.resolve(taskDetail());
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });
    apiMock.post.mockResolvedValue({ task_id: TASK_ID, state: "pending" });

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "查看原因" }));

    const outcome = await screen.findByRole("region", { name: "任务结果" });
    expect(within(outcome).getByText("部分完成")).toBeVisible();
    expect(within(outcome).getByText("已完成 4/6 项")).toBeVisible();
    expect(within(outcome).getByText(/已保留 本地解析 · 论文 P1/)).toBeVisible();
    expect(within(outcome).getAllByText(/复用仍有效的检查点/).length).toBeGreaterThan(0);
    const recovery = within(outcome).getByRole("note", { name: "恢复说明" });
    expect(within(recovery).getByText(/解析器、模型或研究画像变化/)).toBeVisible();
    expect(within(recovery).getByText(/显式 reprocess/)).toBeVisible();
    expect(within(recovery).getByText(/可能产生模型调用/)).toBeVisible();
    expect(document.body.textContent).not.toContain("已成功的阶段不会重复生成");
    expect(document.body.textContent).not.toContain("恢复时直接复用");

    const failure = screen.getByRole("region", { name: "未完成阶段与恢复动作" });
    const card = within(failure).getByRole("article", { name: "单篇精读 · 论文 P1 失败" });
    expect(within(card).getByText("论文 P1")).toBeVisible();
    expect(within(card).getByText("模型在输出最终回答前耗尽了输出预算。")).toBeVisible();
    expect(within(card).getByText("模型输出被截断")).toBeVisible();
    expect(within(card).getByText(/降低思考强度或增大输出预算/)).toBeVisible();
    expect(within(card).getByText("技术错误码与详情")).toBeVisible();
    expect(within(card).getByText("MODEL_OUTPUT_TRUNCATED")).toBeInTheDocument();
    const details = card.querySelector("details");
    expect(details).not.toHaveAttribute("open");
    await userEvent.click(within(card).getByText("技术错误码与详情"));
    expect(details).toHaveAttribute("open");
    expect(within(card).getByText("模型停止原因")).toBeVisible();
    expect(within(card).getByText("length")).toBeVisible();
    expect(within(card).getByText("尝试次数")).toBeVisible();
    expect(within(card).getByText("2")).toBeVisible();

    expect(within(card).getByText("违规项")).toBeVisible();
    expect(within(card).getByText("5 项")).toBeVisible();
    const violationList = within(card).getByRole("list", { name: "违规项摘要" });
    expect(within(violationList).getAllByRole("listitem")).toHaveLength(3);
    expect(within(violationList).getByText("summary[0] · missing")).toBeVisible();
    expect(within(card).getByText("另有 2 项未展示。")).toBeVisible();
    expect(within(card).getByText("错误项")).toBeVisible();
    expect(within(card).getByText("3 项")).toBeVisible();
    const errorList = within(card).getByRole("list", { name: "错误项摘要" });
    expect(within(errorList).getAllByRole("listitem")).toHaveLength(3);
    expect(within(errorList).getByText("字段 methods 引用了未提供的证据别名: E9")).toBeVisible();
    expect(within(errorList).getByText("模型返回 [已隐藏]")).toBeVisible();

    expect(document.body.textContent).not.toContain("sk-live-secret");
    expect(document.body.textContent).not.toContain("raw nested payload");
    expect(document.body.textContent).not.toContain("provider_message");
    expect(document.body.textContent).not.toContain("authorization");
    expect(within(card).queryByText("本地解析")).not.toBeInTheDocument();

    await userEvent.click(within(outcome).getByRole("button", { name: /从检查点恢复（复用仍有效的检查点）/ }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith(`/api/v1/tasks/${TASK_ID}/resume`, {}));
  });

  it("bounds violation summaries and hides empty violation and error lists", async () => {
    const long = "y".repeat(400);
    const failed = taskDetail({
      state: "failed",
      units_completed: 0,
      error_code: "MODEL_SCHEMA_VIOLATION",
      error_message: "模型返回结构不符合契约，已拒绝写入结果。",
      steps: [
        {
          id: "step_card_schema",
          stage: "card",
          stage_label: "单篇精读",
          document_id: "doc_1",
          paper_no: "P1",
          state: "failed",
          attempt: 1,
          error_code: "MODEL_SCHEMA_VIOLATION",
          error_message: "模型返回结构不符合契约，已拒绝写入结果。",
          started_at: "2026-12-12T08:00:00Z",
          finished_at: "2026-12-12T08:00:10Z",
          detail: {
            violations: Array.from({ length: 6 }, (_, index) => ({ field: `summary[${index}]`, reason: long })),
            errors: [],
          },
        },
      ],
    });
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/tasks?project_id=prj_test") {
        return Promise.resolve({
          items: [listItem({ state: "failed", units_completed: 0, error_code: "MODEL_SCHEMA_VIOLATION" })],
        });
      }
      if (path === `/api/v1/tasks/${TASK_ID}`) return Promise.resolve(failed);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "查看原因" }));

    const card = await screen.findByRole("article", { name: "单篇精读 · 论文 P1 失败" });
    await userEvent.click(within(card).getByText("技术错误码与详情"));

    expect(within(card).getByText("违规项")).toBeVisible();
    expect(within(card).getByText("6 项")).toBeVisible();
    expect(within(card).queryByText("错误项")).not.toBeInTheDocument();
    const summaries = within(card).getByRole("list", { name: "违规项摘要" });
    const items = within(summaries).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    for (const item of items) {
      expect(item.textContent?.length ?? 0).toBeLessThanOrEqual(120);
      expect(item.textContent?.endsWith("…")).toBe(true);
    }
    expect(within(card).getByText("另有 3 项未展示。")).toBeVisible();
    expect(document.body.textContent).not.toContain(long);
  });

  it("keeps completed stages visible and explains failed states without successful results", async () => {
    const failed = taskDetail({
      state: "failed",
      units_completed: 0,
      error_code: "DEADLINE_EXCEEDED",
      error_message: "本轮时间预算已耗尽，未能产出任何论文卡片或矩阵。",
      steps: [
        {
          id: "step_matrix_1",
          stage: "matrix",
          stage_label: "观点矩阵",
          document_id: null,
          paper_no: null,
          state: "failed",
          attempt: 1,
          error_code: "DEADLINE_EXCEEDED",
          error_message: "超出本轮时间预算。",
          started_at: "2026-12-12T08:00:00Z",
          finished_at: "2026-12-12T08:00:10Z",
          detail: {},
        },
      ],
    });
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/tasks?project_id=prj_test") {
        return Promise.resolve({ items: [listItem({ state: "failed", units_completed: 0, error_code: "DEADLINE_EXCEEDED" })] });
      }
      if (path === `/api/v1/tasks/${TASK_ID}`) return Promise.resolve(failed);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "查看原因" }));

    const outcome = await screen.findByRole("region", { name: "任务结果" });
    expect(within(outcome).getAllByText("失败").length).toBeGreaterThan(0);
    expect(within(outcome).getByText(/本轮没有可复用的已完成检查点/)).toBeVisible();
    expect(within(outcome).getByText(/减少论文数量或调高任务时间预算/)).toBeVisible();

    const card = screen.getByRole("article", { name: "观点矩阵 失败" });
    expect(within(card).getByText("项目级阶段")).toBeVisible();
    expect(within(card).getByText("超出本轮时间预算。")).toBeVisible();
    expect(within(card).getByText("DEADLINE_EXCEEDED")).toBeInTheDocument();
  });

  it("shows error-bearing cancelled steps for non-cancelled tasks with the deletion-specific next step", async () => {
    const detail = taskDetail({
      state: "partial",
      units_completed: 2,
      units_total: 3,
      error_code: "PARTIAL",
      error_message: "部分论文或阶段未完成；部分结果不计为完整成功。",
      steps: [
        {
          id: "step_parse_1",
          stage: "parse",
          stage_label: "本地解析",
          document_id: "doc_1",
          paper_no: "P1",
          state: "succeeded",
          attempt: 1,
          error_code: null,
          error_message: null,
          started_at: "2026-12-12T08:00:00Z",
          finished_at: "2026-12-12T08:00:10Z",
          detail: {},
        },
        {
          id: "step_card_deleted",
          stage: "card",
          stage_label: "单篇精读",
          document_id: "doc_1",
          paper_no: "P1",
          state: "cancelled",
          attempt: 1,
          error_code: "DOCUMENT_DELETED",
          error_message: "论文已删除，跳过该阶段。",
          started_at: "2026-12-12T08:00:10Z",
          finished_at: "2026-12-12T08:00:20Z",
          detail: {},
        },
        {
          id: "step_matrix_1",
          stage: "matrix",
          stage_label: "观点矩阵",
          document_id: null,
          paper_no: null,
          state: "succeeded",
          attempt: 1,
          error_code: null,
          error_message: null,
          started_at: "2026-12-12T08:00:20Z",
          finished_at: "2026-12-12T08:01:20Z",
          detail: {},
        },
      ],
    });
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/tasks?project_id=prj_test") {
        return Promise.resolve({
          items: [listItem({ state: "partial", units_completed: 2, units_total: 3, error_code: "PARTIAL" })],
        });
      }
      if (path === `/api/v1/tasks/${TASK_ID}`) return Promise.resolve(detail);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage();
    expect(await screen.findByText("部分阶段未完成")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "查看原因" }));

    await screen.findByRole("region", { name: "任务结果" });
    const failure = screen.getByRole("region", { name: "未完成阶段与恢复动作" });
    const card = within(failure).getByRole("article", { name: "单篇精读 · 论文 P1 已取消" });
    expect(within(card).getByText("论文已删除，跳过该阶段。")).toBeVisible();
    expect(within(card).getByText("论文已删除")).toBeVisible();
    expect(within(card).getByText("无需处理；如需分析该论文，请重新导入。")).toBeVisible();
    expect(within(card).getByText("DOCUMENT_DELETED")).toBeInTheDocument();
    expect(screen.queryByText("未识别的任务错误")).not.toBeInTheDocument();
    expect(screen.queryByText("从检查点重试该阶段")).not.toBeInTheDocument();
  });

  it("does not show the failure panel for a user-cancelled task even when a step carries an error", async () => {
    const cancelled = taskDetail({
      state: "cancelled",
      units_completed: 1,
      units_total: 4,
      error_code: "CANCELLED",
      error_message: "任务已取消，已完成阶段保留。",
      steps: [
        {
          id: "step_parse_1",
          stage: "parse",
          stage_label: "本地解析",
          document_id: "doc_1",
          paper_no: "P1",
          state: "succeeded",
          attempt: 1,
          error_code: null,
          error_message: null,
          started_at: "2026-12-12T08:00:00Z",
          finished_at: "2026-12-12T08:00:10Z",
          detail: {},
        },
        {
          id: "step_card_deleted",
          stage: "card",
          stage_label: "单篇精读",
          document_id: "doc_1",
          paper_no: "P1",
          state: "cancelled",
          attempt: 1,
          error_code: "DOCUMENT_DELETED",
          error_message: "论文已删除，跳过该阶段。",
          started_at: "2026-12-12T08:00:10Z",
          finished_at: "2026-12-12T08:00:20Z",
          detail: {},
        },
        {
          id: "step_card_failed",
          stage: "card",
          stage_label: "单篇精读",
          document_id: "doc_2",
          paper_no: "P2",
          state: "failed",
          attempt: 2,
          error_code: "MODEL_SCHEMA_VIOLATION",
          error_message: "模型返回结构不符合契约，已拒绝写入结果。",
          started_at: "2026-12-12T08:00:20Z",
          finished_at: "2026-12-12T08:00:40Z",
          detail: {},
        },
        {
          id: "step_matrix_interrupted",
          stage: "matrix",
          stage_label: "观点矩阵",
          document_id: null,
          paper_no: null,
          state: "interrupted",
          attempt: 1,
          error_code: "SIDECAR_RESTARTED",
          error_message: "任务被中断，可从检查点恢复。",
          started_at: "2026-12-12T08:00:40Z",
          finished_at: "2026-12-12T08:00:50Z",
          detail: {},
        },
      ],
    });
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/tasks?project_id=prj_test") {
        return Promise.resolve({
          items: [listItem({ state: "cancelled", units_completed: 1, units_total: 4, error_code: "CANCELLED" })],
        });
      }
      if (path === `/api/v1/tasks/${TASK_ID}`) return Promise.resolve(cancelled);
      return Promise.reject(new Error(`未 mock 的 GET：${path}`));
    });

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: TASK_ID.slice(-8) }));

    const outcome = await screen.findByRole("region", { name: "任务结果" });
    expect(within(outcome).getByText("已取消")).toBeVisible();
    expect(screen.queryByRole("region", { name: "未完成阶段与恢复动作" })).not.toBeInTheDocument();
    expect(screen.queryByRole("article", { name: /失败|中断|已取消/ })).not.toBeInTheDocument();
    expect(within(outcome).queryByRole("button", { name: /从检查点恢复/ })).not.toBeInTheDocument();
    expect(screen.getByText("模型返回结构不符合契约，已拒绝写入结果。")).toBeVisible();
    expect(screen.getByText("任务被中断，可从检查点恢复。")).toBeVisible();
    expect(screen.getByText("论文已删除，跳过该阶段。")).toBeVisible();
  });
});

describe("TaskStatusBar actionable status copy", () => {
  it("explains partial results, keeps the real progress and links to recovery", async () => {
    apiMock.get.mockResolvedValue({ items: [listItem()] });
    renderStatusBar();

    expect(await screen.findByText("部分完成：已保留 4/6 项")).toBeVisible();
    expect(screen.getByText("模型输出被截断")).toBeVisible();
    expect(screen.getByText(/可降低思考强度后重试/)).toBeVisible();
    expect(screen.getByRole("link", { name: "查看原因与恢复" })).toBeInTheDocument();
    expect(screen.getAllByTitle("错误码：MODEL_OUTPUT_TRUNCATED").length).toBeGreaterThan(0);
    expect(document.querySelector(".progress span")).toHaveStyle({ width: "67%" });
  });

  it("qualifies deadline recovery in the status bar instead of promising only unfinished stages rerun", async () => {
    apiMock.get.mockResolvedValue({
      items: [listItem({ state: "partial", units_completed: 2, units_total: 6, error_code: "DEADLINE_EXCEEDED" })],
    });
    renderStatusBar();

    expect(await screen.findByText("部分完成：已保留 2/6 项")).toBeVisible();
    expect(screen.getByText("本轮时间预算耗尽")).toBeVisible();
    expect(
      screen.getByText(/复用仍有效的检查点；解析器、模型或研究画像变化、显式 reprocess 或依赖阶段会重跑并可能产生模型调用/),
    ).toBeVisible();
    expect(screen.queryByText(/只继续未完成阶段/)).not.toBeInTheDocument();
    expect(document.querySelector(".progress span")).toHaveStyle({ width: "33%" });
  });

  it("uses failure wording and next-step guidance for auth failures without raw codes", async () => {
    apiMock.get.mockResolvedValue({
      items: [listItem({ state: "failed", units_completed: 0, error_code: "MODEL_AUTH_FAILED" })],
    });
    renderStatusBar();

    expect(await screen.findByText("生成失败：本轮尚未保留完成结果")).toBeVisible();
    expect(screen.getByText("模型鉴权失败")).toBeVisible();
    expect(screen.getByText(/检查模型密钥后重试/)).toBeVisible();
    expect(screen.getByRole("link", { name: "查看原因与恢复" })).toBeInTheDocument();
    expect(document.querySelector(".progress span")).toHaveStyle({ width: "0%" });
    expect(screen.queryByText("MODEL_AUTH_FAILED")).not.toBeInTheDocument();
  });
});
