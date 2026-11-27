import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatProvider, useChat } from "../src/features/chat/ChatContext";
import { AppShell } from "../src/features/shell/AppShell";

function Ask() {
  const chat = useChat();
  return <button disabled={!chat.ready} onClick={() => void chat.ask("文献的研究范围是什么？", { projectId: "feedback" })}>发送问题</button>;
}

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("项目对话历史", () => {
  it("新任务的首次提问会新建并立即显示会话", async () => {
    let answered = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/conversations" && init?.method === "POST") {
        return Response.json({ id: "cnv-live", title: "新任务", project_id: "feedback" }, { status: 201 });
      }
      if (url.endsWith("/turns") && init?.method === "POST") {
        answered = true;
        return Response.json({ turn_id: "trn-live", run_id: "run-live" }, { status: 202 });
      }
      if (url === "/api/v1/conversations") {
        return Response.json({ items: answered ? [{ id: "cnv-live", title: "文献的研究范围是什么？", project_id: "feedback", updated_at: "2026-11-25T10:00:00Z", has_messages: true }] : [] });
      }
      if (url === "/api/v1/projects") return Response.json({ items: [{ id: "feedback", name: "文献项目", status: "active" }] });
      if (url === "/api/v1/projects/feedback") return Response.json({ id: "feedback", name: "文献项目", documents: [] });
      if (url.includes("/messages") || url.includes("/turns")) return Response.json({ items: [] });
      return Response.json({ errors: {} });
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ChatProvider>
          <MemoryRouter initialEntries={["/home"]}>
            <AppShell><Ask /></AppShell>
          </MemoryRouter>
        </ChatProvider>
      </QueryClientProvider>,
    );
    await userEvent.click(await screen.findByRole("button", { name: /^新任务$/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: "发送问题" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "发送问题" }));
    expect(await screen.findByRole("button", { name: "文献的研究范围是什么？" })).toBeInTheDocument();
    const requests = vi.mocked(globalThis.fetch).mock.calls.filter(([url, init]) => String(url) === "/api/v1/conversations" && init?.method === "POST");
    const latest = JSON.parse(String(requests.at(-1)?.[1]?.body));
    expect(latest).toEqual({ title: "新任务", project_id: "feedback" });
  });
});
