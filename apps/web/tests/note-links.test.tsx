import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { EvidencePage } from "../src/features/evidence/EvidencePage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn() }));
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
  quote: "真实原文",
  state: "active",
  confidence: "high",
  section: "methods",
  char_start: 0,
  char_end: 4,
  parser_version: "1",
  quote_hash: "hash",
};
const NOTE = {
  id: "note_1",
  project_id: "prj_test",
  title: "证据笔记",
  body: "记录这条证据",
  links: [{ type: "evidence", id: "EV-1" }],
  created_at: null,
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ChatProvider>
          <EvidencePage />
        </ChatProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  localStorage.clear();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "会话", project_id: "prj_test" }] };
    if (path.startsWith("/api/v1/evidence?")) {
      return { strategy: "browse", results: [{ evidence_id: "EV-1", document_id: "doc_1", paper_no: "P1", title: "反馈研究", page_index: 0, page_number: 1, bbox: [0, 0, 1, 1], quote: "真实原文" }] };
    }
    if (path === "/api/v1/evidence/EV-1") {
      return { ...EVIDENCE, backlinks: [{ type: "note", note_id: "note_1", title: "证据笔记", excerpt: "记录这条证据" }] };
    }
    if (path === "/api/v1/projects/prj_test/annotations") return { items: [] };
    if (path === "/api/v1/projects/prj_test/notes") return { items: [NOTE] };
    if (path.includes("/messages")) return { items: [] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
});

describe("研究笔记与真实证据关联", () => {
  it("renders existing note links and their original PDF evidence", async () => {
    renderPage();
    const noteCard = (await screen.findByText("证据笔记")).closest(".card-quiet");
    expect(noteCard).not.toBeNull();
    expect(await within(noteCard as HTMLElement).findByRole("link", { name: "P1 · p.1" })).toHaveAttribute("href", "/p/prj_test/pdf/doc_1?page=0&evidence=EV-1");
    expect(screen.queryByLabelText("笔记正文")).not.toBeInTheDocument();
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("keeps evidence results read-only without note-creation controls", async () => {
    renderPage();
    await screen.findByText("真实原文");
    expect(screen.queryByRole("checkbox", { name: /关联证据/ })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("笔记标题")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("笔记正文")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /保存笔记/ })).not.toBeInTheDocument();
  });
});
