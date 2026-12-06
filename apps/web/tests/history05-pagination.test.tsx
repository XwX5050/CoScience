import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { ChatProvider, useChat } from "../src/features/chat/ChatContext";
import { Thread } from "../src/features/chat/Thread";
import { HomePage } from "../src/features/home/HomePage";

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("../src/api/client", () => ({ api: apiMock }));

const PAGE_SIZE = 50;

interface MessagePage {
  items: ChatMessage[];
  has_more: boolean;
  next_before_seq: number | null;
}

function message(seq: number): ChatMessage {
  return {
    id: `msg_${seq}`,
    seq,
    role: seq % 2 ? "user" : "assistant",
    status: "complete",
    run_id: seq % 2 ? null : `run_${seq}`,
    content: { text: `消息 ${seq}`, blocks: [{ type: "text", text: `消息 ${seq}` }] },
    used_document_ids: [],
    created_at: null,
  };
}

function pageFor(total: number, beforeSeq: number | null, shift = 0): MessagePage {
  const end = (beforeSeq === null ? total : beforeSeq - 1) + shift;
  const start = Math.max(1, end - PAGE_SIZE + 1);
  return {
    items: Array.from({ length: end - start + 1 }, (_, index) => message(start + index)),
    has_more: start > 1,
    next_before_seq: start > 1 ? start : null,
  };
}

function messagesPath(conversationId: string, beforeSeq?: number): string {
  const base = `/api/v1/conversations/${conversationId}/messages?limit=${PAGE_SIZE}`;
  return beforeSeq === undefined ? base : `${base}&before_seq=${beforeSeq}`;
}

function conversation(id: string, title = "长期会话") {
  return { id, title, project_id: null, updated_at: "2026-12-06T10:00:00Z", has_messages: true };
}

function renderWithChat(children: React.ReactNode, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <ChatProvider>
          <MemoryRouter initialEntries={["/home"]}>{children}</MemoryRouter>
        </ChatProvider>
      </QueryClientProvider>,
    ),
  };
}

function HistoryProbe() {
  const chat = useChat();
  const [applied, setApplied] = useState("");
  return (
    <div>
      <div data-testid="conversation">{chat.conversationId}</div>
      <div data-testid="sequences">{chat.messages.map((item) => item.seq).join(",")}</div>
      <div data-testid="has-more">{String(chat.hasMoreHistory)}</div>
      <div data-testid="applied">{applied}</div>
      <button type="button" onClick={() => void chat.open("cnv_short")}>
        切换到短会话
      </button>
      <button type="button" onClick={() => chat.refresh()}>
        刷新最新页
      </button>
      <button
        type="button"
        onClick={() => {
          if (chat.conversationId) void chat.open(chat.conversationId);
        }}
      >
        重开当前会话
      </button>
      <button
        type="button"
        onClick={async () => {
          setApplied(String(await chat.loadOlder()));
        }}
      >
        加载更早并记录结果
      </button>
      <Thread
        messages={chat.messages}
        pagination={{
          hasMore: chat.hasMoreHistory,
          loading: chat.loadingOlder,
          onLoadOlder: () => void chat.loadOlder(),
        }}
      />
    </div>
  );
}

function ProjectProbe() {
  const chat = useChat();
  return (
    <div>
      <div data-testid="conversation">{chat.conversationId}</div>
      <button type="button" onClick={() => void chat.open("cnv_a")}>
        打开慢会话 A
      </button>
      <button type="button" onClick={() => void chat.open("cnv_b")}>
        打开快会话 B
      </button>
      <button type="button" onClick={() => void chat.ask("用 A 项目提问", { projectId: "prj_a" })}>
        向项目 A 提问
      </button>
    </div>
  );
}

beforeEach(() => {
  for (const method of Object.values(apiMock)) method.mockReset();
  localStorage.clear();
  apiMock.get.mockImplementation(async (path: string) => {
    if (path === "/api/v1/bootstrap") {
      return {
        model_mode: "mock",
        live_configured: false,
        parser_version: "1",
        recent_project: null,
        recent_conversation: null,
        last_message_preview: null,
        unfinished_tasks: [],
        recent_documents: [],
        errors: {},
        server_time: "2026-12-06T10:00:00Z",
      };
    }
    if (path === "/api/v1/projects") return { items: [] };
    if (path === "/api/v1/conversations") return { items: [conversation("cnv_history05")] };
    if (path.includes("/turns?status=running")) return { items: [] };
    throw new Error(`unexpected GET: ${path}`);
  });
});

afterEach(() => vi.restoreAllMocks());

describe("HISTORY05 消息分页", () => {
  it("加载更早可拼回 1..202，顺序正确、无重复，并保持阅读位置", async () => {
    let scrollHeight = 1000;
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/bootstrap") {
        return {
          model_mode: "mock",
          live_configured: false,
          parser_version: "1",
          recent_project: null,
          recent_conversation: null,
          last_message_preview: null,
          unfinished_tasks: [],
          recent_documents: [],
          errors: {},
          server_time: "2026-12-06T10:00:00Z",
        };
      }
      if (path === "/api/v1/projects") return { items: [] };
      if (path === "/api/v1/conversations") return { items: [conversation("cnv_history05")] };
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) {
        const url = new URL(path, "http://localhost");
        const before = url.searchParams.get("before_seq");
        if (before) scrollHeight += 600;
        return pageFor(202, before ? Number(before) : null);
      }
      throw new Error(`unexpected GET: ${path}`);
    });

    const { container } = renderWithChat(<HomePage />);

    expect(await screen.findByText("消息 202")).toBeInTheDocument();
    const thread = container.querySelector(".home-thread") as HTMLElement;
    expect(thread).not.toBeNull();
    Object.defineProperty(thread, "scrollHeight", { configurable: true, get: () => scrollHeight });
    thread.scrollTop = 240;

    expect(await screen.findByRole("button", { name: "加载更早消息" })).toBeInTheDocument();
    const expectedCounts = [100, 150, 200, 202];
    for (const expected of expectedCounts) {
      await userEvent.click(screen.getByRole("button", { name: /更早消息/ }));
      await waitFor(() =>
        expect(container.querySelectorAll(".home-thread .msg").length).toBe(expected),
      );
    }
    expect(screen.queryByRole("button", { name: /更早消息/ })).not.toBeInTheDocument();

    // Every prepend grows the thread by 600px. After four pages the original
    // top message is still fixed at its reading offset (240 + 4 * 600).
    expect(thread.scrollTop).toBe(2640);

    const rendered = [...container.querySelectorAll(".home-thread .msg")].map((node) => {
      const match = (node.textContent ?? "").match(/消息 (\d+)/);
      return match ? Number(match[1]) : -1;
    });
    expect(rendered).toEqual(Array.from({ length: 202 }, (_, index) => index + 1));
    expect(new Set(rendered).size).toBe(202);

    const messageCalls = apiMock.get.mock.calls
      .map(([path]) => String(path))
      .filter((path) => path.includes("/messages"));
    expect(messageCalls).toEqual([
      messagesPath("cnv_history05"),
      messagesPath("cnv_history05", 153),
      messagesPath("cnv_history05", 103),
      messagesPath("cnv_history05", 53),
      messagesPath("cnv_history05", 3),
    ]);
  });

  it("轮询/刷新最新页不会清掉旧页，并按消息 ID 去重", async () => {
    let latestShifted = false;
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [conversation("cnv_poll")] };
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) {
        const url = new URL(path, "http://localhost");
        const before = url.searchParams.get("before_seq");
        if (before) return pageFor(200, Number(before));
        return latestShifted ? pageFor(200, null, 2) : pageFor(200, null);
      }
      throw new Error(`unexpected GET: ${path}`);
    });

    renderWithChat(<HistoryProbe />);
    await waitFor(() =>
      expect(screen.getByTestId("conversation").textContent).toBe("cnv_poll"),
    );
    await waitFor(() => {
      const sequences = screen.getByTestId("sequences").textContent ?? "";
      expect(sequences.startsWith("151,")).toBe(true);
      expect(sequences.endsWith(",200")).toBe(true);
    });

    await userEvent.click(screen.getByRole("button", { name: "加载更早消息" }));
    await waitFor(() => {
      const sequences = screen.getByTestId("sequences").textContent ?? "";
      expect(sequences.startsWith("101,")).toBe(true);
      expect(sequences.split(",")).toHaveLength(100);
    });

    latestShifted = true;
    await userEvent.click(screen.getByRole("button", { name: "刷新最新页" }));
    await waitFor(() => {
      const sequences = (screen.getByTestId("sequences").textContent ?? "").split(",").map(Number);
      expect(sequences[0]).toBe(101);
      expect(sequences.at(-1)).toBe(202);
      expect(sequences).toHaveLength(102);
      expect(new Set(sequences).size).toBe(102);
    });
  });

  it("打开/切换会话会重置分页，只显示新会话自己的消息", async () => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [conversation("cnv_long")] };
      if (path === "/api/v1/conversations/cnv_short") return conversation("cnv_short", "短会话");
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) {
        const url = new URL(path, "http://localhost");
        const before = url.searchParams.get("before_seq");
        if (url.pathname.startsWith("/api/v1/conversations/cnv_short/")) {
          return pageFor(2, before ? Number(before) : null);
        }
        return pageFor(120, before ? Number(before) : null);
      }
      throw new Error(`unexpected GET: ${path}`);
    });

    renderWithChat(<HistoryProbe />);
    await waitFor(() =>
      expect(screen.getByTestId("conversation").textContent).toBe("cnv_long"),
    );
    await expectSequences(screen.getByTestId("sequences"), "71,", ",120");

    await userEvent.click(screen.getByRole("button", { name: "加载更早消息" }));
    await expectSequences(screen.getByTestId("sequences"), "21,", ",120");

    await userEvent.click(screen.getByRole("button", { name: "切换到短会话" }));
    await waitFor(() => expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_short"));
    await waitFor(() => {
      expect(screen.getByTestId("conversation").textContent).toBe("cnv_short");
      expect(screen.getByTestId("sequences").textContent).toBe("1,2");
      expect(screen.getByTestId("has-more").textContent).toBe("false");
    });

    const shortCalls = apiMock.get.mock.calls
      .map(([path]) => String(path))
      .filter((path) => path.includes("cnv_short") && path.includes("/messages"));
    expect(shortCalls).toEqual([messagesPath("cnv_short")]);
  });

  it("同 id 重开会重新初始化，即使最新页响应内容完全相同", async () => {
    let latestCalls = 0;
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [conversation("cnv_same_open")] };
      if (path === "/api/v1/conversations/cnv_same_open") return conversation("cnv_same_open");
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) {
        const url = new URL(path, "http://localhost");
        const before = url.searchParams.get("before_seq");
        if (before) return pageFor(202, Number(before));
        latestCalls += 1;
        // A deep-equal page on every call: TanStack Query structural sharing
        // keeps the same data reference, so initialization cannot depend on
        // the query data identity alone.
        return pageFor(202, null);
      }
      throw new Error(`unexpected GET: ${path}`);
    });

    renderWithChat(<HistoryProbe />);
    await waitFor(() => {
      expect(screen.getByTestId("conversation").textContent).toBe("cnv_same_open");
      expect(screen.getByTestId("sequences").textContent?.startsWith("153,")).toBe(true);
    });

    await userEvent.click(screen.getByRole("button", { name: "重开当前会话" }));
    await waitFor(() => expect(latestCalls).toBeGreaterThanOrEqual(2));
    await waitFor(() => {
      const sequences = (screen.getByTestId("sequences").textContent ?? "").split(",");
      expect(sequences[0]).toBe("153");
      expect(sequences.at(-1)).toBe("202");
      expect(sequences).toHaveLength(50);
    });
  });

  it("同 id 重开会作废在途旧页，loadOlder 返回 false", async () => {
    let latestCalls = 0;
    const olderPage = deferred<MessagePage>();
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { items: [conversation("cnv_pending_open")] };
      if (path === "/api/v1/conversations/cnv_pending_open") return conversation("cnv_pending_open");
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) {
        const url = new URL(path, "http://localhost");
        const before = url.searchParams.get("before_seq");
        if (before) return olderPage.promise;
        latestCalls += 1;
        return pageFor(202, null);
      }
      throw new Error(`unexpected GET: ${path}`);
    });

    renderWithChat(<HistoryProbe />);
    await waitFor(() => expect(screen.getByTestId("sequences").textContent?.startsWith("153,")).toBe(true));

    await userEvent.click(screen.getByRole("button", { name: "加载更早并记录结果" }));
    await waitFor(() =>
      expect(
        apiMock.get.mock.calls.some(([path]) => String(path).includes("before_seq=153")),
      ).toBe(true),
    );

    await userEvent.click(screen.getByRole("button", { name: "重开当前会话" }));
    await waitFor(() => expect(latestCalls).toBeGreaterThanOrEqual(2));

    olderPage.resolve(pageFor(202, 153));
    await waitFor(() => expect(screen.getByTestId("applied").textContent).not.toBe(""));
    await waitFor(() => {
      const sequences = (screen.getByTestId("sequences").textContent ?? "").split(",").map(Number);
      expect(sequences[0]).toBe(153);
      expect(sequences.at(-1)).toBe(202);
      expect(sequences).toHaveLength(50);
    });
    expect(screen.getByTestId("applied").textContent).toBe("false");
  });

  it("慢 A detail 完成后不得覆盖快速打开的 B 项目绑定，向 A 提问会新建会话", async () => {
    const aDetail = deferred<{ id: string; title: string; project_id: string }>();
    let aDetailRequested = false;
    let bDetailCalls = 0;
    localStorage.setItem("coscience.conversationId", "cnv_b");
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") {
        return {
          items: [
            { id: "cnv_a", title: "会话 A", project_id: "prj_a", updated_at: null, has_messages: true },
            { id: "cnv_b", title: "会话 B", project_id: "prj_b", updated_at: null, has_messages: true },
          ],
        };
      }
      if (path === "/api/v1/conversations/cnv_a") {
        aDetailRequested = true;
        return aDetail.promise;
      }
      if (path === "/api/v1/conversations/cnv_b") {
        bDetailCalls += 1;
        return { id: "cnv_b", title: "会话 B", project_id: "prj_b" };
      }
      if (path.includes("/turns?status=running")) return { items: [] };
      if (path.includes("/messages")) return { items: [], has_more: false, next_before_seq: null };
      throw new Error(`unexpected GET: ${path}`);
    });
    apiMock.post.mockImplementation(async (path: string) => {
      if (path === "/api/v1/conversations") return { id: "cnv_new_a", title: "新任务", project_id: "prj_a" };
      if (path.endsWith("/turns")) return { turn_id: "trn_new", run_id: "run_new" };
      throw new Error(`unexpected POST: ${path}`);
    });

    renderWithChat(<ProjectProbe />);
    await waitFor(() => expect(screen.getByTestId("conversation").textContent).toBe("cnv_b"));

    await userEvent.click(screen.getByRole("button", { name: "打开慢会话 A" }));
    await waitFor(() => expect(aDetailRequested).toBe(true));

    await userEvent.click(screen.getByRole("button", { name: "打开快会话 B" }));
    await waitFor(() => expect(bDetailCalls).toBeGreaterThanOrEqual(1));
    await waitFor(() => expect(screen.getByTestId("conversation").textContent).toBe("cnv_b"));

    await act(async () => {
      aDetail.resolve({ id: "cnv_a", title: "会话 A", project_id: "prj_a" });
    });
    await waitFor(() => expect(screen.getByTestId("conversation").textContent).toBe("cnv_b"));
    expect(localStorage.getItem("coscience.conversationId")).toBe("cnv_b");

    await userEvent.click(screen.getByRole("button", { name: "向项目 A 提问" }));
    await waitFor(() => {
      expect(apiMock.post.mock.calls.some(([path]) => path === "/api/v1/conversations")).toBe(true);
    });
    const created = apiMock.post.mock.calls.find(([path]) => path === "/api/v1/conversations");
    expect(created?.[1]).toEqual({ global: true, project_id: "prj_a" });
    const turnCall = apiMock.post.mock.calls.find(([path]) => String(path).endsWith("/turns"));
    expect(turnCall?.[0]).toBe("/api/v1/conversations/cnv_new_a/turns");
    expect(turnCall?.[1]).toEqual(expect.objectContaining({ project_id: "prj_a", question: "用 A 项目提问" }));
  });
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

async function expectSequences(element: HTMLElement, prefix: string, suffix: string) {
  await waitFor(() => {
    const text = element.textContent ?? "";
    expect(text.startsWith(prefix)).toBe(true);
    expect(text.endsWith(suffix)).toBe(true);
  });
}
