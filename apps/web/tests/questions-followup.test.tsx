import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { QuestionsPage } from "../src/features/questions/QuestionsPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn() }));
vi.mock("../src/api/client", () => ({ api: apiMock }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: { id: "prj_test", name: "测试项目", research_direction: "反馈研究", research_question: "如何反馈？", purpose: "学习" },
    refetch: vi.fn(),
  }),
}));

const QUESTION = {
  id: "qst_original",
  project_id: "prj_test",
  document_id: null,
  body: "原文的样本是否足以支持结论？",
  status: "open",
  answer_note: "",
  created_at: "2026-11-24T12:00:00Z",
  updated_at: "2026-11-24T12:00:00Z",
  conversation_id: "cnv_original",
  answer_message_id: "msg_answer",
  evidence_ids: ["EV-original"],
};

function renderQuestions() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ChatProvider>
          <QuestionsPage />
        </ChatProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  localStorage.clear();
  localStorage.setItem("coscience.conversationId", "cnv_other");
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "其他会话", project_id: "prj_test" }] };
    if (path === "/api/v1/projects/prj_test/questions") return { items: [QUESTION] };
    if (path.includes("/messages")) return { items: [] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
  apiMock.post.mockImplementation(async (path: string) => {
    if (path.endsWith("/turns")) return { turn_id: "trn_new", run_id: "run_new" };
    throw new Error(`unexpected POST: ${path}`);
  });
});

afterEach(() => vi.restoreAllMocks());

type QuestionVariant = Omit<typeof QUESTION, "conversation_id" | "answer_message_id" | "evidence_ids"> & {
  conversation_id: string | null;
  answer_message_id: string | null;
  evidence_ids: string[];
};

function mockQuestion(question: QuestionVariant) {
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "项目会话", project_id: "prj_test" }] };
    if (path === "/api/v1/conversations/cnv_original") return { id: "cnv_original", title: "原回答", project_id: "prj_test" };
    if (path === "/api/v1/projects/prj_test/questions") return { items: [question] };
    if (path.includes("/messages")) return { items: [] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
}

describe("用户疑问的原会话续接", () => {
  it("opens the persisted conversation without generating another answer", async () => {
    renderQuestions();
    await userEvent.click(await screen.findByRole("button", { name: "继续追问" }));
    await waitFor(() => expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_original"));
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/conversations/cnv_original/messages?limit=200");
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("links a new question turn to its question id only after an explicit click", async () => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "项目会话", project_id: "prj_test" }] };
      if (path === "/api/v1/projects/prj_test/questions") return { items: [{ ...QUESTION, conversation_id: null, answer_message_id: null, evidence_ids: [] }] };
      if (path.includes("/messages")) return { items: [] };
      if (path.includes("/turns?status=running")) return { items: [] };
      throw new Error(`unexpected GET: ${path}`);
    });
    renderQuestions();
    expect(apiMock.post).not.toHaveBeenCalled();
    await userEvent.click(await screen.findByRole("button", { name: "向文献包提问" }));
    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        "/api/v1/conversations/cnv_other/turns",
        expect.objectContaining({ question: QUESTION.body, question_id: QUESTION.id, project_id: "prj_test" }),
      ),
    );
  });

  it("keeps a resolved question's original answer traceable without rerunning it", async () => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "其他会话", project_id: "prj_test" }] };
      if (path === "/api/v1/conversations/cnv_original") return { id: "cnv_original", title: "原回答", project_id: "prj_test" };
      if (path === "/api/v1/projects/prj_test/questions") return { items: [{ ...QUESTION, status: "resolved" }] };
      if (path.includes("/messages")) return { items: [] };
      if (path.includes("/turns?status=running")) return { items: [] };
      throw new Error(`unexpected GET: ${path}`);
    });
    renderQuestions();
    await userEvent.click(await screen.findByRole("button", { name: "查看回答" }));
    await waitFor(() => expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_original"));
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("restores an older conversation by id even when it is outside the recent list", async () => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [{ id: "cnv_other", title: "最近会话", project_id: "prj_test" }] };
      if (path === "/api/v1/conversations/cnv_original") return { id: "cnv_original", title: "原回答", project_id: "prj_test" };
      if (path === "/api/v1/projects/prj_test/questions") return { items: [QUESTION] };
      if (path.includes("/messages")) return { items: [] };
      if (path.includes("/turns?status=running")) return { items: [] };
      throw new Error(`unexpected GET: ${path}`);
    });
    renderQuestions();
    await userEvent.click(await screen.findByRole("button", { name: "继续追问" }));
    await waitFor(() => expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_original"));
    expect(apiMock.get).toHaveBeenCalledWith("/api/v1/conversations/cnv_original");
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("does not expose a manual question form because article questions are captured in chat", async () => {
    mockQuestion(QUESTION);
    renderQuestions();
    expect(screen.queryByLabelText("新疑问")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^添加$/ })).not.toBeInTheDocument();
    expect(screen.getByText("无需手动录入；对话中的论文问题会自动出现在这里。")).toBeInTheDocument();
    expect(apiMock.post).not.toHaveBeenCalled();
  });

  it("does not start a second model turn while the first question is pending", async () => {
    mockQuestion({ ...QUESTION, conversation_id: null, answer_message_id: null, evidence_ids: [] });
    let finish!: (value: { turn_id: string; run_id: string }) => void;
    apiMock.post.mockImplementation((path: string) => {
      if (path.endsWith("/turns")) return new Promise((resolve) => { finish = resolve; });
      throw new Error(`unexpected POST: ${path}`);
    });
    renderQuestions();
    const button = await screen.findByRole("button", { name: "向文献包提问" });
    try {
      await userEvent.dblClick(button);
      await waitFor(() => expect(apiMock.post).toHaveBeenCalledTimes(1));
    } finally {
      await act(async () => { finish({ turn_id: "trn_new", run_id: "run_new" }); });
    }
  });
});
