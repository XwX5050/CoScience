import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { EvidencePage } from "../src/features/evidence/EvidencePage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({ project: { id: "prj_test", name: "测试项目" }, refetch: vi.fn() }),
}));

const EVIDENCE = {
  id: "EV-1",
  project_id: "prj_test",
  document_id: "doc_1",
  paper_no: "P1",
  title: "反馈研究",
  page_index: 0,
  page_number: 1,
  bbox: [0, 0, 1, 1],
  quote: "原文证据",
  state: "active",
  confidence: "high",
  section: "methods",
  char_start: 0,
  char_end: 4,
  parser_version: "1",
  quote_hash: "hash",
  backlinks: [
    { type: "claim", claim_id: "claim_1", relation: "supports", origin: "model" },
    {
      type: "message",
      message_id: "msg_answer",
      conversation_id: "cnv_original",
      question_id: "qst_1",
      support_level: "unverified",
      citation_state: "verified",
      preview: "这是引用该证据的原回答",
      created_at: "2026-11-24T12:00:00Z",
    },
    { type: "note", note_id: "note_1", title: "证据笔记", excerpt: "需要复核" },
  ],
};

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  localStorage.clear();
  Element.prototype.scrollIntoView = vi.fn();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "其他会话", project_id: "prj_test" }] };
    if (path === "/api/v1/conversations/cnv_original") return { id: "cnv_original", title: "原回答", project_id: "prj_test" };
    if (path.startsWith("/api/v1/evidence?")) {
      return {
        strategy: "browse",
        results: [{ evidence_id: "EV-1", document_id: "doc_1", paper_no: "P1", title: "反馈研究", page_index: 0, page_number: 1, bbox: [0, 0, 1, 1], quote: "原文证据" }],
      };
    }
    if (path === "/api/v1/evidence/EV-1") return EVIDENCE;
    if (path === "/api/v1/projects/prj_test/annotations") return { items: [] };
    if (path === "/api/v1/projects/prj_test/notes") return { items: [{ id: "note_1", title: "证据笔记", body: "需要复核", links: [{ type: "evidence", id: "EV-1" }], created_at: null }] };
    if (path.includes("/messages")) return { items: [] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
});

describe("证据的消息与笔记反链", () => {
  it("opens the original answer and locates the linked note without generating content", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatProvider>
            <EvidencePage />
          </ChatProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("原文证据")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "查看反链" }));
    expect(await screen.findByText("这是引用该证据的原回答")).toBeVisible();
    expect(screen.getByText(/1 条卡片\/矩阵引用/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "打开会话" }));
    await waitFor(() => expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_original"));
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/conversations/cnv_original/messages?limit=200");
    expect(apiMock.post).not.toHaveBeenCalled();
    const noteLink = screen.getByRole("link", { name: "证据笔记" });
    expect(noteLink).toHaveAttribute("href", "/p/prj_test/evidence?note=note_1");
    await userEvent.click(noteLink);
    await waitFor(() => expect(document.getElementById("note-note_1")).toHaveFocus());
  });
});
