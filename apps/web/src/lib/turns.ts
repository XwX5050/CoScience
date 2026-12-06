import type { ChatMessage, MessageBlock } from "../api/types";

export interface ActiveTurn {
  turnId: string;
  runId: string;
}

export interface TurnRow {
  id: string;
  run_id: string;
  status: string;
}

export interface ChatEventLike {
  type: string;
  payload: Record<string, unknown>;
}

/** Pick the most recent server-side running turn (used after reload). */
export function resolveActiveTurn(turns: TurnRow[]): ActiveTurn | null {
  const running = turns.find((turn) => turn.status === "running");
  return running ? { turnId: running.id, runId: running.run_id } : null;
}

/** Only the current turn's own assistant message may finish it. */
export function isActiveTurnFinished(messages: ChatMessage[], active: ActiveTurn | null): boolean {
  if (!active) return false;
  const message = messages.find((item) => item.run_id === active.runId && item.role === "assistant");
  return Boolean(message && message.status !== "streaming");
}

function revisionOf(message: ChatMessage): number {
  return message.content?.stream_revision ?? 0;
}

function textOf(message: ChatMessage): string {
  return message.content?.text ?? "";
}

/**
 * Merge two snapshots of the same message.
 *
 * A completed/failed/cancelled message always beats a stale streaming snapshot;
 * a finished message is never regressed to streaming. While both are streaming,
 * the higher revision wins (and text length breaks legacy ties). This is what
 * makes an SSE replay or a racing poll idempotent.
 */
export function mergeChatMessage(left: ChatMessage, right: ChatMessage): ChatMessage {
  if (left.id !== right.id) return right;
  const leftStreaming = left.status === "streaming";
  const rightStreaming = right.status === "streaming";
  if (leftStreaming && !rightStreaming) return right;
  if (!leftStreaming && rightStreaming) return left;
  if (leftStreaming && rightStreaming) {
    const leftRevision = revisionOf(left);
    const rightRevision = revisionOf(right);
    if (leftRevision !== rightRevision) return rightRevision >= leftRevision ? right : left;
    return textOf(right).length >= textOf(left).length ? right : left;
  }
  return right;
}

/** Merge pages/nightly snapshots by id, never regressing a finished message. */
export function mergeChatMessages(...pages: ChatMessage[][]): ChatMessage[] {
  const byId = new Map<string, ChatMessage>();
  for (const message of pages.flat()) {
    const existing = byId.get(message.id);
    byId.set(message.id, existing ? mergeChatMessage(existing, message) : message);
  }
  return [...byId.values()].sort(
    (left, right) => left.seq - right.seq || left.id.localeCompare(right.id),
  );
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function lastSeq(messages: ChatMessage[]): number {
  return messages.reduce((current, message) => Math.max(current, message.seq), 0);
}

function sorted(messages: ChatMessage[]): ChatMessage[] {
  return [...messages].sort(
    (left, right) => left.seq - right.seq || left.id.localeCompare(right.id),
  );
}

function upsert(
  messages: ChatMessage[],
  incoming: ChatMessage,
  { allowInsert }: { allowInsert: boolean },
): ChatMessage[] | null {
  const index = messages.findIndex((message) => message.id === incoming.id);
  if (index >= 0) {
    const next = [...messages];
    next[index] = mergeChatMessage(next[index], incoming);
    return next;
  }
  if (!allowInsert) return null;
  return sorted([...messages, incoming]);
}

/**
 * Apply one durable SSE event to the loaded conversation.
 *
 * Returns ``null`` when the event is not for this conversation or cannot be
 * applied (for example a replayed event older than the loaded window). The
 * caller only replaces its message array when this returns a new array.
 */
export function applyChatEvent(
  messages: ChatMessage[],
  event: ChatEventLike,
  conversationId: string | null,
): ChatMessage[] | null {
  if (!conversationId) return null;
  const payload = event.payload;
  if (asString(payload.conversation_id) !== conversationId) return null;

  if (event.type === "message.delta") {
    const messageId = asString(payload.message_id);
    const text = typeof payload.text === "string" ? payload.text : null;
    if (!messageId || text === null) return null;
    const existing = messages.find((message) => message.id === messageId) ?? null;
    if (existing && existing.status !== "streaming") return null;
    const revision = asNumber(payload.stream_revision) ?? (existing ? revisionOf(existing) : 0);
    if (existing && revision < revisionOf(existing)) return null;
    const seq = asNumber(payload.seq);
    const allowInsert = !existing && seq !== null && seq > lastSeq(messages);
    if (!existing && !allowInsert) return null;

    const label = asString(payload.stream_label) ?? "正在生成回答";
    const blocks: MessageBlock[] = [];
    if (text) blocks.push({ type: "text", text });
    blocks.push({ type: "run_status", state: "running", label });
    const incoming: ChatMessage = {
      id: messageId,
      seq: existing?.seq ?? seq ?? 0,
      role: "assistant",
      status: "streaming",
      run_id: asString(payload.run_id) ?? existing?.run_id ?? null,
      content: {
        ...(existing?.content ?? { kind: "answer" }),
        kind: existing?.content?.kind ?? "answer",
        text,
        blocks,
        answer_status: "streaming",
        provisional: true,
        stream_revision: revision,
        stream_label: label,
        cited_evidence_ids: [],
        unverified_evidence_ids: [],
      },
      used_document_ids: existing?.used_document_ids ?? [],
      created_at: existing?.created_at ?? null,
    };
    return upsert(messages, incoming, { allowInsert });
  }

  if (event.type === "message.completed") {
    const messageId = asString(payload.message_id);
    const content = asRecord(payload.content);
    if (!messageId || !content) return null;
    const existing = messages.find((message) => message.id === messageId) ?? null;
    const seq = asNumber(payload.seq);
    const allowInsert = !existing && seq !== null && seq > lastSeq(messages);
    if (!existing && !allowInsert) return null;
    const typed = content as ChatMessage["content"];
    const incoming: ChatMessage = {
      id: messageId,
      seq: existing?.seq ?? seq ?? 0,
      role: "assistant",
      status: "complete",
      run_id: asString(payload.run_id) ?? existing?.run_id ?? null,
      content: typed,
      used_document_ids: Array.isArray(typed.used_document_ids)
        ? (typed.used_document_ids as string[])
        : (existing?.used_document_ids ?? []),
      created_at: existing?.created_at ?? null,
    };
    return upsert(messages, incoming, { allowInsert });
  }

  if (event.type === "message.failed" || event.type === "turn.cancelled") {
    const messageId = asString(payload.message_id);
    if (!messageId) return null;
    const existing = messages.find((message) => message.id === messageId) ?? null;
    const seq = asNumber(payload.seq);
    const allowInsert = !existing && seq !== null && seq > lastSeq(messages);
    if (!existing && !allowInsert) return null;
    const supplied = asRecord(payload.content);
    let content: ChatMessage["content"];
    if (supplied) {
      content = supplied as ChatMessage["content"];
    } else if (event.type === "message.failed") {
      const error = asRecord(payload.error);
      const message = asString(error?.message) ?? "本轮回答失败。";
      content = {
        kind: "answer",
        text: message,
        blocks: [
          {
            type: "error",
            text: message,
            code: asString(error?.code) ?? undefined,
            retryable: Boolean(error?.retryable),
          },
        ],
        answer_status: "failed",
        cited_evidence_ids: [],
        unverified_evidence_ids: [],
      };
    } else {
      content = existing?.content ?? {
        kind: "answer",
        text: "已停止本次回答。",
        blocks: [{ type: "run_status", state: "cancelled", label: "已停止" }],
      };
    }
    const incoming: ChatMessage = {
      id: messageId,
      seq: existing?.seq ?? seq ?? 0,
      role: "assistant",
      status: event.type === "turn.cancelled" ? "cancelled" : "failed",
      run_id: asString(payload.run_id) ?? existing?.run_id ?? null,
      content,
      used_document_ids: existing?.used_document_ids ?? [],
      created_at: existing?.created_at ?? null,
    };
    return upsert(messages, incoming, { allowInsert });
  }

  return null;
}
