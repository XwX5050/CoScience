import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MarginNotes } from "../src/features/pdf/MarginNotes";

const blocks = [
  { id: "block-1", text: "Feedback supports learning.", section: "Introduction" },
  { id: "block-2", text: "The study compared two feedback conditions.", section: "Method" },
  { id: "block-3", text: "Participants completed a post-test.", section: "Method" },
];

const initialNotes = [
  { id: "note-1", project_id: "project", document_id: "paper", evidence_id: "ev-1", kind: "support", comment: "需要结合任务难度理解。", quote: blocks[0].text, created_at: "2026-11-25T10:00:00Z", locator: { block_id: "block-1", evidence_ids: ["ev-1"] } },
];

function renderNotes(onCreated = vi.fn()) {
  return render(
    <MarginNotes
      projectId="project"
      paperId="paper"
      pageIndex={0}
      blocks={blocks}
      annotations={initialNotes}
      evidenceByBlock={new Map([["block-1", "ev-1"], ["block-2", "ev-2"]])}
      onCreated={onCreated}
    />,
  );
}

afterEach(() => {
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
});

describe("段旁批注", () => {
  it("只有存在批注的段落显示编号侧栏", () => {
    renderNotes();
    expect(document.querySelectorAll(".paragraph-block.has-notes")).toHaveLength(1);
    expect(document.querySelectorAll(".paragraph-note-trigger")).toHaveLength(0);
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.getByText("需要结合任务难度理解。")).toBeInTheDocument();
    expect(document.querySelectorAll(".reader-section h2")).toHaveLength(2);
  });

  it("选中正文后右键加批注并保存为编号 2", async () => {
    const created = vi.fn();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ id: "note-2" }), { status: 201, headers: { "content-type": "application/json" } }));
    const user = userEvent.setup();
    renderNotes(created);
    const paragraph = document.querySelector('[data-paragraph-key="block-2"] .reader-paragraph')!;
    const range = document.createRange();
    range.setStart(paragraph.firstChild!, 0);
    range.setEnd(paragraph.firstChild!, 18);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.contextMenu(paragraph, { clientX: 120, clientY: 80 });
    await user.click(await screen.findByRole("menuitem", { name: "加批注" }));
    await user.type(screen.getByLabelText("添加批注"), "关注前后测设计。");
    await user.click(screen.getByRole("button", { name: "保存" }));
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/documents/paper/annotations", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ evidence_id: "ev-2", kind: "support", comment: "关注前后测设计。", quote: "The study compared", locator: { page_index: 0, block_id: "block-2", evidence_ids: ["ev-2"] } }),
    }));
    expect(created).toHaveBeenCalledWith({ id: "note-2" }, "ev-2");
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(document.querySelectorAll(".paragraph-block.has-notes")).toHaveLength(2);
  });

  it("允许无证据命中且备注为空时保存批注，并以服务端响应的 evidence_id 为准", async () => {
    const created = vi.fn();
    const serverPayload = {
      id: "note-empty-comment",
      project_id: "project",
      document_id: "paper",
      evidence_id: null,
      kind: "support",
      comment: "",
      quote: "Participants completed",
      locator: { page_index: 0, block_id: "block-3", evidence_ids: [] },
      created_at: "2026-12-14T10:00:00Z",
    };
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify(serverPayload), { status: 201, headers: { "content-type": "application/json" } }),
    );
    const user = userEvent.setup();
    renderNotes(created);
    const paragraph = document.querySelector('[data-paragraph-key="block-3"] .reader-paragraph')!;
    const range = document.createRange();
    range.setStart(paragraph.firstChild!, 0);
    range.setEnd(paragraph.firstChild!, 22);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.contextMenu(paragraph, { clientX: 120, clientY: 80 });
    await user.click(await screen.findByRole("menuitem", { name: "加批注" }));
    const saveBtn = screen.getByRole("button", { name: "保存" });
    expect(saveBtn).not.toBeDisabled();
    await user.click(saveBtn);

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/documents/paper/annotations",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          evidence_id: null,
          kind: "support",
          comment: "",
          quote: "Participants completed",
          locator: { page_index: 0, block_id: "block-3", evidence_ids: [] },
        }),
      }),
    );
    expect(created).toHaveBeenCalledWith(serverPayload, null);
    expect(screen.getAllByText("我的批注").length).toBeGreaterThanOrEqual(2);
  });

  it("取消编辑后普通段落恢复完整正文", async () => {
    const user = userEvent.setup();
    renderNotes();
    const paragraph = document.querySelector('[data-paragraph-key="block-2"] .reader-paragraph')!;
    const range = document.createRange();
    range.setStart(paragraph.firstChild!, 0);
    range.setEnd(paragraph.firstChild!, 18);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.contextMenu(paragraph, { clientX: 120, clientY: 80 });
    await user.click(await screen.findByRole("menuitem", { name: "加批注" }));
    await user.click(screen.getByRole("button", { name: "取消" }));
    expect(document.querySelectorAll(".paragraph-block.is-editing")).toHaveLength(0);
    expect(document.querySelectorAll(".paragraph-block.has-notes")).toHaveLength(1);
  });

  it("没有选区时键盘菜单使用当前段落全文作为 quote", async () => {
    const created = vi.fn();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ id: "note-2" }), { status: 201, headers: { "content-type": "application/json" } }));
    const user = userEvent.setup();
    renderNotes(created);
    window.getSelection()?.removeAllRanges();

    const paragraphBlock = document.querySelector<HTMLElement>('[data-paragraph-key="block-2"]')!;
    paragraphBlock.focus();
    expect(document.activeElement).toBe(paragraphBlock);

    fireEvent.keyDown(paragraphBlock, { key: "F10", shiftKey: true });
    await user.click(await screen.findByRole("menuitem", { name: "加批注" }));
    await user.type(screen.getByLabelText("添加批注"), "纯键盘批注");
    await user.click(screen.getByRole("button", { name: "保存" }));

    expect(fetchMock).toHaveBeenCalledWith("/api/v1/documents/paper/annotations", expect.objectContaining({
      body: JSON.stringify({
        evidence_id: "ev-2",
        kind: "support",
        comment: "纯键盘批注",
        quote: blocks[1].text,
        locator: { page_index: 0, block_id: "block-2", evidence_ids: ["ev-2"] },
      }),
    }));
    expect(created).toHaveBeenCalledWith({ id: "note-2" }, "ev-2");
  });

  it("可选 heading 替换默认正文标题，null 时不渲染标题", () => {
    const props = {
      projectId: "project",
      paperId: "paper",
      pageIndex: 1,
      blocks: [blocks[0]],
      annotations: initialNotes,
      evidenceByBlock: new Map([["block-1", "ev-1"]]),
      onCreated: vi.fn(),
    };
    const { rerender } = render(<MarginNotes {...props} heading="来源：第 2 页" />);
    expect(screen.getByRole("heading", { name: "来源：第 2 页" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "正文" })).not.toBeInTheDocument();

    rerender(<MarginNotes {...props} heading={null} />);
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });
});
