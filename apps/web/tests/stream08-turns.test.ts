import { describe, expect, it } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { applyChatEvent, mergeChatMessages } from "../src/lib/turns";

function assistant(overrides: Partial<ChatMessage> = {}): ChatMessage {
  return {
    id: "msg_a",
    seq: 2,
    role: "assistant",
    status: "streaming",
    run_id: "run_1",
    content: { kind: "answer", text: "", blocks: [] },
    used_document_ids: [],
    ...overrides,
  };
}

function delta(payload: Record<string, unknown>) {
  return {
    type: "message.delta",
    payload: {
      conversation_id: "cnv_1",
      message_id: "msg_a",
      seq: 2,
      run_id: "run_1",
      text: "",
      stream_revision: 1,
      stream_label: "正在生成回答 · 引用核验中",
      ...payload,
    },
  };
}

describe("STREAM08 chat event merge", () => {
  it("inserts a delta for a message newer than the loaded window", () => {
    const next = applyChatEvent([], delta({ text: "第一段", stream_revision: 2 }), "cnv_1");
    expect(next).not.toBeNull();
    expect(next).toHaveLength(1);
    expect(next![0]).toMatchObject({
      id: "msg_a",
      seq: 2,
      status: "streaming",
      content: {
        text: "第一段",
        provisional: true,
        stream_revision: 2,
        stream_label: "正在生成回答 · 引用核验中",
      },
    });
    expect(next![0].content.blocks).toEqual([
      { type: "text", text: "第一段" },
      { type: "run_status", state: "running", label: "正在生成回答 · 引用核验中" },
    ]);
  });

  it("replaces provisional text with a newer snapshot, never appends it", () => {
    const first = applyChatEvent([], delta({ text: "第一段", stream_revision: 2 }), "cnv_1")!;
    const second = applyChatEvent(first, delta({ text: "第一段第二段", stream_revision: 3 }), "cnv_1")!;
    expect(second[0].content.text).toBe("第一段第二段");
    expect(second[0].content.blocks?.[0]).toEqual({ type: "text", text: "第一段第二段" });
  });

  it("ignores a replayed older revision and a replay after completion", () => {
    const streaming = applyChatEvent([], delta({ text: "第一段第二段", stream_revision: 4 }), "cnv_1")!;
    expect(
      applyChatEvent(streaming, delta({ text: "第一段", stream_revision: 2 }), "cnv_1"),
    ).toBeNull();
    const completed = applyChatEvent(
      streaming,
      {
        type: "message.completed",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_a",
          seq: 2,
          run_id: "run_1",
          content: { kind: "answer", text: "最终回答", blocks: [{ type: "text", text: "最终回答" }] },
        },
      },
      "cnv_1",
    )!;
    expect(completed[0].status).toBe("complete");
    expect(
      applyChatEvent(completed, delta({ text: "第一段", stream_revision: 5 }), "cnv_1"),
    ).toBeNull();
  });

  it("replaces provisional text with validated citation blocks on completion", () => {
    const streaming = applyChatEvent([], delta({ text: "临时正文", stream_revision: 2 }), "cnv_1")!;
    const next = applyChatEvent(
      streaming,
      {
        type: "message.completed",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_a",
          seq: 2,
          run_id: "run_1",
          content: {
            kind: "answer",
            text: "最终回答",
            blocks: [
              {
                type: "citation",
                text: "最终回答",
                evidence_ids: ["EV-1"],
                citation_state: "verified",
              },
            ],
            cited_evidence_ids: ["EV-1"],
            used_document_ids: ["doc_1"],
          },
        },
      },
      "cnv_1",
    )!;
    expect(next[0].status).toBe("complete");
    expect(next[0].content.blocks?.[0]).toMatchObject({
      type: "citation",
      evidence_ids: ["EV-1"],
      citation_state: "verified",
    });
    expect(next[0].content.cited_evidence_ids).toEqual(["EV-1"]);
    expect(next[0].used_document_ids).toEqual(["doc_1"]);
  });

  it("keeps a cancelled prefix and failed prefix from the server", () => {
    const cancelled = applyChatEvent(
      [],
      {
        type: "turn.cancelled",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_a",
          seq: 2,
          run_id: "run_1",
          content: {
            kind: "answer",
            text: "已生成的前缀。",
            blocks: [
              { type: "text", text: "已生成的前缀。", citation_state: "unverified" },
              { type: "run_status", state: "cancelled", label: "已停止 · 引用核验未完成" },
            ],
            answer_status: "cancelled",
            citation_state: "unverified",
            cited_evidence_ids: [],
          },
        },
      },
      "cnv_1",
    )!;
    expect(cancelled[0].status).toBe("cancelled");
    expect(cancelled[0].content.text).toBe("已生成的前缀。");
    expect(cancelled[0].content.cited_evidence_ids).toEqual([]);

    const failed = applyChatEvent(
      cancelled,
      {
        type: "message.failed",
        payload: {
          conversation_id: "cnv_1",
          message_id: "msg_a",
          seq: 2,
          run_id: "run_1",
          content: {
            kind: "answer",
            text: "前缀\n\n模型超时。",
            blocks: [
              { type: "text", text: "前缀" },
              { type: "error", text: "模型超时。", code: "MODEL_TIMEOUT" },
            ],
            answer_status: "failed",
          },
        },
      },
      "cnv_1",
    )!;
    expect(failed[0].status).toBe("failed");
    expect(failed[0].content.blocks?.at(-1)).toMatchObject({ type: "error", code: "MODEL_TIMEOUT" });
  });

  it("ignores events for another conversation or an old sequence", () => {
    expect(
      applyChatEvent([], delta({ conversation_id: "cnv_other", text: "第一段" }), "cnv_1"),
    ).toBeNull();
    const loaded = [assistant({ id: "msg_old", seq: 4, status: "complete" })];
    expect(applyChatEvent(loaded, delta({ message_id: "msg_old", seq: 4, text: "x" }), "cnv_1")).toBeNull();
    expect(
      applyChatEvent(loaded, delta({ message_id: "msg_older", seq: 2, text: "x" }), "cnv_1"),
    ).toBeNull();
  });

  it("never regresses a finished message to a stale streaming snapshot", () => {
    const complete = assistant({
      status: "complete",
      content: { kind: "answer", text: "最终回答" },
    });
    const stale = assistant({
      status: "streaming",
      content: { kind: "answer", text: "旧", stream_revision: 99 },
    });
    const merged = mergeChatMessages([complete], [stale]);
    expect(merged[0].status).toBe("complete");
    expect(merged[0].content.text).toBe("最终回答");
  });

  it("merges pages by id and keeps seq order", () => {
    const merged = mergeChatMessages(
      [assistant({ id: "msg_2", seq: 2, status: "complete" })],
      [
        assistant({ id: "msg_1", seq: 1, role: "user", status: "complete" }),
        assistant({ id: "msg_2", seq: 2, status: "complete", content: { kind: "answer", text: "更新" } }),
      ],
    );
    expect(merged.map((message) => message.id)).toEqual(["msg_1", "msg_2"]);
    expect(merged[1].content.text).toBe("更新");
  });
});
