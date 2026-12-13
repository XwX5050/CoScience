import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { MessageBlocks } from "../src/features/chat/Thread";

afterEach(() => vi.restoreAllMocks());

function message(content: ChatMessage["content"], status = "streaming"): ChatMessage {
  return {
    id: "msg_assistant",
    seq: 2,
    role: "assistant",
    status,
    run_id: "run_stream08",
    content,
    used_document_ids: [],
  };
}

function threadTree(item: ChatMessage, client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <MessageBlocks message={item} />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

function renderMessage(item: ChatMessage) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { ...render(threadTree(item, client)), client };
}

describe("STREAM08 thread rendering", () => {
  it("shows provisional text and the verification label without citation chips", () => {
    renderMessage(
      message({
        kind: "answer",
        text: "第一段已经生成，第二段还在生成。",
        stream_label: "正在生成回答 · 引用核验中",
        provisional: true,
        cited_evidence_ids: [],
        blocks: [
          { type: "text", text: "第一段已经生成，第二段还在生成。" },
          { type: "run_status", state: "running", label: "正在生成回答 · 引用核验中" },
        ],
      }),
    );

    expect(screen.getByText("第一段已经生成，第二段还在生成。")).toBeInTheDocument();
    expect(screen.getByText("正在生成回答 · 引用核验中")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByText("待核验")).not.toBeInTheDocument();
  });

  it("only links a citation after the validated completion replaces the provisional text", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "EV-1",
          project_id: "prj_1",
          document_id: "doc_1",
          paper_no: "P2",
          page_index: 2,
          page_number: 3,
          bbox: [0, 0, 1, 1],
          quote: "样本为 96 名学生",
          state: "active",
          confidence: "high",
          section: "methods",
          quote_hash: "h",
          backlinks: [],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    renderMessage(
      message(
        {
          kind: "answer",
          text: "最终回答",
          cited_evidence_ids: ["EV-1"],
          blocks: [
            {
              type: "citation",
              text: "最终回答",
              evidence_ids: ["EV-1"],
              citation_state: "verified",
            },
          ],
        },
        "complete",
      ),
    );

    const link = await screen.findByRole("link");
    expect(link).toHaveAttribute(
      "href",
      "/p/prj_1/pdf/doc_1?page=2&evidence=EV-1",
    );
    expect(link).toHaveTextContent("P2 · p.3");
    expect(screen.queryByText("待核验")).not.toBeInTheDocument();
  });

  it("renders a cancelled prefix without repeating the review label", () => {
    renderMessage(
      message(
        {
          kind: "answer",
          text: "已生成的前缀。",
          answer_status: "cancelled",
          citation_state: "unverified",
          cited_evidence_ids: [],
          blocks: [
            { type: "text", text: "已生成的前缀。", citation_state: "unverified" },
            { type: "run_status", state: "cancelled", label: "已停止 · 引用核验未完成" },
          ],
        },
        "cancelled",
      ),
    );

    expect(screen.getByText("已生成的前缀。")).toBeInTheDocument();
    expect(screen.getByText("已停止 · 引用核验未完成")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByText("待核验")).not.toBeInTheDocument();
  });

  it("updates one message-level review summary when the completion replaces the provisional text", () => {
    const view = renderMessage(
      message(
        {
          kind: "answer",
          text: "样本为 999 名儿童。",
          provisional: true,
          blocks: [{ type: "text", text: "样本为 999 名儿童。" }],
        },
        "streaming",
      ),
    );
    expect(screen.queryByText("1 条引用需复核")).toBeNull();

    view.rerender(
      threadTree(
        message(
          {
            kind: "answer",
            text: "样本为 999 名儿童。",
            cited_evidence_ids: [],
            blocks: [
              {
                type: "citation",
                text: "样本为 999 名儿童。",
                evidence_ids: [],
                citation_state: "unverified",
                verification: {
                  model_note: "模型不确定样本量",
                  checks: [{ kind: "numeric", detail: "未找到 999" }],
                  needs_review: true,
                },
              },
            ],
            verification_notes: ["模型不确定样本量"],
            verification_summary: {
              needs_review_count: 1,
              model_notes: ["模型不确定样本量"],
              deterministic_checks: [{ kind: "numeric", detail: "未找到 999" }],
            },
          },
          "complete",
        ),
        view.client,
      ),
    );

    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
    expect(screen.queryByText("待核验")).not.toBeInTheDocument();
  });
});
