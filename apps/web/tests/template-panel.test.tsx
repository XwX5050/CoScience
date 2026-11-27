import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TemplatePanel, validateDraft } from "../src/features/matrix/TemplatePanel";
import type { TemplateSummary } from "../src/api/types";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn() }));

vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({ project: { id: "prj_test", name: "测试项目" }, refetch: () => {} }),
}));

const DEFAULT_FIELDS = [
  { key: "research_question", label: "研究问题", source: "body", depends_on: [] },
  { key: "core_claim", label: "核心论点", source: "body", depends_on: [] },
];
const TEMPLATE: TemplateSummary = { id: "tpl_1", name: "默认精读模板", version: 1, fields: DEFAULT_FIELDS, content_hash: "h1" };
const TEMPLATE_V2: TemplateSummary = {
  id: "tpl_2",
  name: "默认精读模板",
  version: 2,
  fields: [{ key: "intervention", label: "干预措施", source: "body", depends_on: [] }, ...DEFAULT_FIELDS],
  content_hash: "h2",
};
const CUSTOM: TemplateSummary = {
  id: "tpl_custom",
  name: "自定义模板",
  version: 3,
  fields: [{ key: "alpha", label: "甲", source: "body", depends_on: [] }],
  content_hash: "h3",
};

function renderPanel(matrixTemplateId: string | null = "tpl_1", items: TemplateSummary[] = [TEMPLATE]) {
  apiMock.get.mockResolvedValue({ items });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <TemplatePanel matrixTemplateId={matrixTemplateId} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.patch.mockReset().mockResolvedValue({
    id: "tpl_2",
    name: "默认精读模板",
    version: 2,
    fields: DEFAULT_FIELDS,
    content_hash: "h2",
    previous_content_hash: "h1",
    changed: true,
    affected: { added: ["intervention"], removed: [], modified: [] },
  });
  apiMock.post.mockReset().mockResolvedValue({ task_id: "task_1" });
});

afterEach(() => vi.restoreAllMocks());

describe("validateDraft", () => {
  it("rejects duplicate keys, empty labels and bad dependencies before any network call", () => {
    expect(validateDraft([{ key: "aa", label: "甲", source: "body", depends_on: [] }, { key: "aa", label: "乙", source: "body", depends_on: [] }])).toContain("重复");
    expect(validateDraft([{ key: "aa", label: " ", source: "body", depends_on: [] }])).toContain("label");
    expect(validateDraft([{ key: "aa", label: "甲", source: "body", depends_on: ["missing"] }])).toContain("不存在的字段");
    expect(validateDraft([{ key: "aa", label: "甲", source: "body", depends_on: ["aa"] }])).toContain("引用自身");
    expect(validateDraft(DEFAULT_FIELDS)).toBeNull();
  });
});

describe("TemplatePanel", () => {
  it("shows the active template collapsed and the current matrix template on open", async () => {
    renderPanel();
    expect(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    expect(screen.getByRole("region", { name: "提取模板编辑" })).toBeVisible();
    expect(screen.getByText("默认精读模板 v1 · 2 个字段 · 顺序即矩阵列顺序")).toBeVisible();
  });

  it("adds a custom field, moves it to the first column and saves without rerunning", async () => {
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    await userEvent.click(screen.getByRole("button", { name: "添加字段" }));
    const keyInput = screen.getByLabelText("字段 3 key");
    await userEvent.type(keyInput, "intervention");
    await userEvent.type(screen.getByLabelText("字段 3 label"), "干预措施");
    // move up until it is the first column
    await userEvent.click(screen.getByRole("button", { name: "上移 intervention" }));
    await userEvent.click(screen.getByRole("button", { name: "上移 intervention" }));
    await userEvent.click(screen.getByRole("button", { name: "保存模板（不消耗模型额度）" }));

    await waitFor(() => expect(apiMock.patch).toHaveBeenCalled());
    const payload = apiMock.patch.mock.calls[0][1] as { fields: Array<{ key: string }> };
    expect(payload.fields.map((field) => field.key)).toEqual(["intervention", "research_question", "core_claim"]);
    // saving never reruns the analysis by itself
    expect(apiMock.post).not.toHaveBeenCalled();
    const { useUiStore } = await import("../src/stores/ui");
    await waitFor(() => {
      const toasts = useUiStore.getState().toasts;
      expect(toasts.some((toast) => toast.message.includes("受影响字段：intervention"))).toBe(true);
    });
  });

  it("reruns the affected part only when the user clicks the rerun button", async () => {
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    await userEvent.click(screen.getByRole("button", { name: "重跑受影响部分" }));
    await waitFor(() => expect(apiMock.post).toHaveBeenCalled());
    expect(apiMock.post.mock.calls[0][0]).toBe("/api/v1/projects/prj_test/analyze");
    expect(apiMock.post.mock.calls[0][1]).toEqual({ template_id: "tpl_1" });
  });

  it("switches the edited/rerun template via the selector and defaults to the matrix template", async () => {
    renderPanel("tpl_1", [TEMPLATE, CUSTOM]);
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    const select = screen.getByLabelText("选择模板");
    expect(select).toHaveValue("tpl_1");
    // switch to the custom template: editing follows the selection
    await userEvent.selectOptions(select, "tpl_custom");
    expect(screen.getByText("自定义模板 v3 · 1 个字段 · 顺序即矩阵列顺序")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "重跑受影响部分" }));
    expect(apiMock.post.mock.calls[0][1]).toEqual({ template_id: "tpl_custom" });
  });

  it("auto-selects the saved new version after saving", async () => {
    renderPanel("tpl_1", [TEMPLATE]);
    // after the save the list is refetched with the new version included
    apiMock.get.mockResolvedValue({ items: [TEMPLATE, TEMPLATE_V2] });
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    await userEvent.click(screen.getByRole("button", { name: "添加字段" }));
    await userEvent.type(screen.getByLabelText("字段 3 key"), "intervention");
    await userEvent.type(screen.getByLabelText("字段 3 label"), "干预措施");
    await userEvent.click(screen.getByRole("button", { name: "保存模板（不消耗模型额度）" }));
    await waitFor(() => expect(apiMock.patch).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByLabelText("选择模板")).toHaveValue("tpl_2"), { timeout: 3000 });
    expect(screen.getByText(/默认精读模板 v2 · 3 个字段/)).toBeVisible();
  });

  it("edits depends_on through the multi-select and rejects an alpha↔beta cycle", async () => {
    renderPanel("tpl_1", [
      {
        id: "tpl_dep",
        name: "依赖模板",
        version: 1,
        fields: [
          { key: "alpha", label: "甲", source: "body", depends_on: [] },
          { key: "beta", label: "乙", source: "body", depends_on: [] },
        ],
        content_hash: "hd",
      },
    ]);
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（依赖模板 v1）/ }));
    const alphaSelect = screen.getByLabelText("字段 1 depends_on");
    // choose beta as alpha's dependency
    await userEvent.selectOptions(alphaSelect, ["beta"]);
    expect(screen.getByText("依赖：beta")).toBeVisible();
    const betaSelect = screen.getByLabelText("字段 2 depends_on");
    // now make beta depend on alpha -> the two dependency spans show the cycle
    await userEvent.selectOptions(betaSelect, ["alpha"]);
    const dependencySpans = screen.queryAllByText(/依赖：/);
    expect(dependencySpans.length).toBeGreaterThan(0);
    expect(dependencySpans.map((node) => node.textContent).join(" | ")).toContain("beta");
    // the cycle must be rejected before any network call
    expect(validateDraft([
      { key: "alpha", label: "甲", source: "body", depends_on: ["beta"] },
      { key: "beta", label: "乙", source: "body", depends_on: ["alpha"] },
    ])).toContain("成环");
    await userEvent.click(screen.getByRole("button", { name: "保存模板（不消耗模型额度）" }));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(apiMock.patch).not.toHaveBeenCalled();
  });

  it("surfaces duplicate-key errors without hitting the API", async () => {
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: /提取模板（默认精读模板 v1）/ }));
    await userEvent.click(screen.getByRole("button", { name: "添加字段" }));
    await userEvent.type(screen.getByLabelText("字段 3 key"), "research_question");
    await userEvent.type(screen.getByLabelText("字段 3 label"), "重复字段");
    await userEvent.click(screen.getByRole("button", { name: "保存模板（不消耗模型额度）" }));
    expect(await screen.findByText(/字段 key 重复：research_question/)).toBeVisible();
    expect(apiMock.patch).not.toHaveBeenCalled();
  });
});
