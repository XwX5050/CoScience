import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { EvidencePage } from "../src/features/evidence/EvidencePage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("../src/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/client")>();
  return { ...actual, api: apiMock };
});
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({ project: { id: "prj_test", name: "测试项目" }, refetch: vi.fn() }),
}));

const RESULTS = [
  { evidence_id: "EV-1", document_id: "doc_1", paper_no: "P1", title: "反馈研究", page_index: 0, page_number: 1, bbox: [0, 0, 1, 1], quote: "样本为 96 名学生" },
  { evidence_id: "EV-2", document_id: "doc_1", paper_no: "P1", title: "反馈研究", page_index: 1, page_number: 2, bbox: [0, 0, 1, 1], quote: "效应量为 0.31" },
];
const NOTE = {
  id: "note_1",
  title: "双重支撑",
  body: "两条证据相互支撑。",
  links: [{ type: "evidence", id: "EV-1" }, { type: "evidence", id: "EV-2" }],
};

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path.startsWith("/api/v1/evidence?")) return { strategy: "browse", results: RESULTS, rewrite_source: "local" };
    if (path.startsWith("/api/v1/evidence/")) {
      const id = path.split("/").pop();
      const result = RESULTS.find((item) => item.evidence_id === id);
      return { ...result, id, project_id: "prj_test" };
    }
    if (path === "/api/v1/projects/prj_test/annotations") return { items: [] };
    if (path === "/api/v1/projects/prj_test/notes") return { items: [NOTE] };
    if (path.includes("/messages")) return { items: [] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
});

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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

describe("笔记—证据关联（只读证据页）", () => {
  it("保留已有多条证据链接，但不提供新建笔记入口", async () => {
    renderPage();
    const card = (await screen.findByText("双重支撑")).closest(".card-quiet");
    expect(card).not.toBeNull();
    await within(card as HTMLElement).findByText("P1 · p.2");
    expect(within(card as HTMLElement).getAllByRole("link")).toHaveLength(2);
    expect(screen.queryByLabelText("笔记正文")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /保存笔记/ })).not.toBeInTheDocument();
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("证据结果没有勾选关联控件", async () => {
    renderPage();
    await screen.findByText("样本为 96 名学生");
    expect(screen.queryByRole("checkbox", { name: /关联证据/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/已选 .* 条证据将关联到笔记/)).not.toBeInTheDocument();
  });
});
