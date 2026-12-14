import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider, useChat } from "../src/features/chat/ChatContext";
import {
  askSideConversation,
  openSideChatWindow,
  parseSideChatEntry,
  resetSideChatHandlesForTests,
} from "../src/features/chat/sideChatBridge";
import { SideChatWindow } from "../src/features/chat/SideChatWindow";

function Probe() {
  const chat = useChat();
  return (
    <div>
      <span data-testid="cid">{chat.conversationId ?? ""}</span>
      <span data-testid="ready">{String(chat.ready)}</span>
      <span data-testid="count">{chat.messages.length}</span>
    </div>
  );
}

beforeEach(() => {
  localStorage.clear();
  resetSideChatHandlesForTests();
  window.__COSCIENCE_SIDE_CHAT__ = undefined;
  window.history.replaceState({}, "", "/");
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("独立侧聊窗口与会话隔离", () => {
  it("side 会话不读写 coscience.conversationId，也不请求主会话列表", async () => {
    localStorage.setItem("coscience.conversationId", "cnv_main_keep");
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/documents/doc_alpha/side-conversation")) {
        return new Response(
          JSON.stringify({
            id: "cnv_side_alpha",
            project_id: "prj_1",
            document_id: "doc_alpha",
            title: "侧聊 · P1",
            created: false,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/conversations/cnv_side_alpha/messages")) {
        return new Response(JSON.stringify({ items: [], has_more: false, next_before_seq: null }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.includes("/api/v1/conversations/cnv_side_alpha/turns")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      throw new Error(`unexpected url: ${url}`);
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ChatProvider session={{ kind: "side", documentId: "doc_alpha" }}>
          <Probe />
        </ChatProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByTestId("ready")).toHaveTextContent("true"));
    expect(screen.getByTestId("cid")).toHaveTextContent("cnv_side_alpha");
    expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_main_keep");
    expect(fetchMock.mock.calls.some(([u]) => String(u) === "/api/v1/conversations")).toBe(false);
  });

  it("focus 事件触发时侧聊重新拉取消息并恢复运行中 turn", async () => {
    let msgCalls = 0;
    let turnCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/documents/doc_focus/side-conversation")) {
        return new Response(
          JSON.stringify({
            id: "cnv_side_focus",
            project_id: "prj_1",
            document_id: "doc_focus",
            title: "侧聊 · P2",
            created: true,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/conversations/cnv_side_focus/messages")) {
        msgCalls += 1;
        return new Response(
          JSON.stringify({
            items:
              msgCalls > 1
                ? [{ id: "m1", seq: 1, role: "user", status: "complete", run_id: null, content: { text: "新问题" }, used_document_ids: [] }]
                : [],
            has_more: false,
            next_before_seq: null,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/conversations/cnv_side_focus/turns")) {
        turnCalls += 1;
        return new Response(
          JSON.stringify({
            items: turnCalls > 1 ? [{ id: "trn_1", run_id: "run_1", status: "running" }] : [],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/documents/doc_focus")) {
        return new Response(
          JSON.stringify({ id: "doc_focus", paper_no: "P2", title: "Test Paper" }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <SideChatWindow documentId="doc_focus" />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByTestId("side-chat-ready")).toBeInTheDocument());
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    await waitFor(() => expect(screen.getByText("新问题")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("button", { name: /停止/ })).toBeInTheDocument());
  });

  it("浏览器窗口句柄存活时只 focus 不重新 window.open；被拦截时返回 blocked", async () => {
    const fakeWin = { closed: false, opener: window, focus: vi.fn() } as unknown as Window;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(fakeWin);

    const first = await openSideChatWindow("doc_h1");
    expect(first.outcome).toBe("opened");
    expect(openSpy).toHaveBeenCalledWith(
      `${window.location.origin}/?side-chat=1&document=doc_h1`,
      "_blank",
    );
    expect(fakeWin.opener).toBeNull();

    const second = await openSideChatWindow("doc_h1");
    expect(second.outcome).toBe("focused");
    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(fakeWin.focus).toHaveBeenCalledTimes(1);

    // Closed handle opens a fresh _blank tab
    (fakeWin as unknown as { closed: boolean }).closed = true;
    openSpy.mockReturnValueOnce(null);
    const blocked = await openSideChatWindow("doc_h1");
    expect(blocked.outcome).toBe("blocked");
  });

  it("parseSideChatEntry 支持原生注入与浏览器 query，缺 documentId 时保留 null", () => {
    window.history.replaceState({}, "", "/?side-chat=1&document=doc_q");
    expect(parseSideChatEntry()).toEqual({ kind: "side-chat", documentId: "doc_q" });

    window.history.replaceState({}, "", "/?side-chat=1");
    expect(parseSideChatEntry()).toEqual({ kind: "side-chat", documentId: null });

    window.__COSCIENCE_SIDE_CHAT__ = { documentId: "doc_native" };
    expect(parseSideChatEntry()).toEqual({ kind: "side-chat", documentId: "doc_native" });
  });

  it("askSideConversation 当已有 running turn 时不重复创建 turn", async () => {
    const postUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST") postUrls.push(url);
      if (url.endsWith("/side-conversation")) {
        return new Response(
          JSON.stringify({ id: "cnv_busy", project_id: "prj_1", document_id: "doc_busy", title: "侧聊", created: false }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.includes("/turns?status=running")) {
        return new Response(
          JSON.stringify({ items: [{ id: "t_run", run_id: "r_run", status: "running" }] }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response("{}", { status: 200 });
    });
    vi.spyOn(window, "open").mockReturnValue({ closed: false, focus: vi.fn() } as unknown as Window);

    const res = await askSideConversation({
      documentId: "doc_busy",
      projectId: "prj_1",
      question: "继续问",
    });
    expect(res.status).toBe("busy");
    expect(postUrls.some((u) => u.endsWith("/turns"))).toBe(false);
  });
});
