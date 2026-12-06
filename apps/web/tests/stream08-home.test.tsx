import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SseEvent } from "../src/api/client";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { HomePage } from "../src/features/home/HomePage";

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

const eventMock = vi.hoisted(() => ({
  handlers: null as null | { onEvent: (event: SseEvent) => void },
  params: null as null | { projectId: string; cursor: number },
}));

vi.mock("../src/api/client", () => ({
  api: apiMock,
  subscribeEvents: (
    params: { projectId: string; cursor: number },
    handlers: { onEvent: (event: SseEvent) => void },
  ) => {
    eventMock.params = params;
    eventMock.handlers = handlers;
    return () => {};
  },
}));

const userMessage = {
  id: "msg_user",
  seq: 1,
  role: "user",
  status: "complete",
  run_id: null,
  content: { text: "这篇论文的样本量是多少？" },
  used_document_ids: [],
  created_at: null,
};

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  eventMock.handlers = null;
  eventMock.params = null;
  localStorage.clear();
  sessionStorage.clear();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/bootstrap") {
      return {
        model_mode: "mock",
        live_configured: false,
        parser_version: "1",
        recent_project: { id: "prj_1", name: "项目一" },
        recent_conversation: null,
        last_message_preview: null,
        unfinished_tasks: [],
        recent_documents: [],
        errors: {},
        server_time: "2026-12-06T10:00:00Z",
      };
    }
    if (path === "/api/v1/projects") return { items: [{ id: "prj_1", name: "项目一" }] };
    if (path === "/api/v1/conversations") {
      return {
        items: [
          {
            id: "cnv_1",
            title: "长期会话",
            project_id: "prj_1",
            updated_at: "2026-12-06T10:00:00Z",
            has_messages: true,
          },
        ],
      };
    }
    if (path.includes("/turns?status=running")) return { items: [] };
    if (path.includes("/messages")) {
      return { items: [userMessage], has_more: false, next_before_seq: null };
    }
    if (path.startsWith("/api/v1/evidence/")) {
      return {
        id: "EV-1",
        project_id: "prj_1",
        document_id: "doc_1",
        paper_no: "P1",
        page_index: 0,
        page_number: 1,
        bbox: [0, 0, 1, 1],
        quote: "本研究共有 96 名参与者。",
        state: "active",
        confidence: "high",
        section: "methods",
        quote_hash: "h",
        backlinks: [],
      };
    }
    throw new Error(`unexpected GET: ${path}`);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

function renderHome() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ChatProvider>
        <MemoryRouter initialEntries={["/home"]}>
          <HomePage />
        </MemoryRouter>
      </ChatProvider>
    </QueryClientProvider>,
  );
}

describe("STREAM08 home conversation", () => {
  it("shows delta text before completion and replaces it with citation chips afterwards", async () => {
    renderHome();
    await screen.findByText("这篇论文的样本量是多少？");
    await waitFor(() => expect(eventMock.params?.projectId).toBe("prj_1"));
    expect(eventMock.handlers).not.toBeNull();

    act(() => {
      eventMock.handlers!.onEvent({
        id: 2,
        type: "message.delta",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_assistant",
          seq: 2,
          run_id: "run_1",
          text: "第一段：样本量为 96 名参与者。",
          stream_revision: 1,
          stream_label: "正在生成回答 · 引用核验中",
          provisional: true,
        },
      });
    });

    expect(await screen.findByText("第一段：样本量为 96 名参与者。")).toBeInTheDocument();
    expect(screen.getByText("正在生成回答 · 引用核验中")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();

    act(() => {
      eventMock.handlers!.onEvent({
        id: 3,
        type: "message.completed",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_assistant",
          seq: 2,
          run_id: "run_1",
          content: {
            kind: "answer",
            text: "第一段：样本量为 96 名参与者。",
            blocks: [
              {
                type: "citation",
                text: "第一段：样本量为 96 名参与者。",
                evidence_ids: ["EV-1"],
                citation_state: "verified",
              },
            ],
            cited_evidence_ids: ["EV-1"],
            used_document_ids: ["doc_1"],
            answer_status: "answered",
          },
        },
      });
    });

    const link = await screen.findByRole("link");
    expect(link).toHaveAttribute("href", "/p/prj_1/pdf/doc_1?page=0&evidence=EV-1");
    expect(screen.queryByText("正在生成回答 · 引用核验中")).not.toBeInTheDocument();

    // A replayed delta after completion must not append or regress the message.
    act(() => {
      eventMock.handlers!.onEvent({
        id: 4,
        type: "message.delta",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_assistant",
          seq: 2,
          run_id: "run_1",
          text: "第一段：样本量为 96 名参与者。",
          stream_revision: 2,
          stream_label: "正在生成回答 · 引用核验中",
        },
      });
    });
    expect(screen.getAllByText("第一段：样本量为 96 名参与者。")).toHaveLength(1);
    expect(screen.getByRole("link")).toBeInTheDocument();
  });
});
