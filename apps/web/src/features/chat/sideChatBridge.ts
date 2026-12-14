import { api } from "../../api/client";
import type { SideConversationResponse } from "../../api/types";
import type { TurnRow } from "../../lib/turns";

export interface SideChatEntry {
  kind: "side-chat";
  documentId: string | null;
}

export type SideChatOpenOutcome =
  | { outcome: "native" }
  | { outcome: "focused"; url: string }
  | { outcome: "focus-manual"; url: string }
  | { outcome: "opened"; url: string }
  | { outcome: "blocked"; url: string };

export interface AskSideResult {
  status: "sent" | "busy";
  conversationId: string;
  openResult: SideChatOpenOutcome;
}

declare global {
  interface Window {
    __COSCIENCE_SIDE_CHAT__?: { documentId?: unknown };
  }
}

const sideChatHandles = new Map<string, Window>();

function hasTauriBridge(): boolean {
  return Boolean((window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__);
}

export function resetSideChatHandlesForTests(): void {
  sideChatHandles.clear();
}

export function sideChatTabUrl(documentId: string): string {
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  return `${origin}/?side-chat=1&document=${encodeURIComponent(documentId)}`;
}

/**
 * Resolve side-chat entry before mounting the app shell.
 * Native windows inject `window.__COSCIENCE_SIDE_CHAT__ = { documentId }`;
 * browser fallback tabs use `/?side-chat=1&document=<id>`.
 */
export function parseSideChatEntry(): SideChatEntry | null {
  if (typeof window === "undefined") return null;
  const injected = window.__COSCIENCE_SIDE_CHAT__;
  if (injected && typeof injected === "object") {
    const raw = injected.documentId;
    return {
      kind: "side-chat",
      documentId: typeof raw === "string" && raw.trim() ? raw.trim() : null,
    };
  }
  const params = new URLSearchParams(window.location.search);
  if (params.get("side-chat") === "1") {
    const doc = params.get("document");
    return {
      kind: "side-chat",
      documentId: doc && doc.trim() ? doc.trim() : null,
    };
  }
  return null;
}

export async function isNativeSideChatWindow(): Promise<boolean> {
  if (!hasTauriBridge()) return false;
  try {
    const { getCurrentWindow } = await import("@tauri-apps/api/window");
    return getCurrentWindow().label.startsWith("side-chat-");
  } catch {
    return false;
  }
}

export async function openSideChatWindow(documentId: string): Promise<SideChatOpenOutcome> {
  if (hasTauriBridge()) {
    const { invoke } = await import("@tauri-apps/api/core");
    await invoke("open_side_chat_window", { documentId });
    return { outcome: "native" };
  }

  const url = sideChatTabUrl(documentId);
  const existing = sideChatHandles.get(documentId);
  if (existing) {
    let isClosed = false;
    try {
      isClosed = Boolean(existing.closed);
    } catch {
      isClosed = true;
    }
    if (!isClosed) {
      try {
        existing.focus();
        return { outcome: "focused", url };
      } catch {
        // Browser denied focus(): keep the existing tab untouched, never reload.
        return { outcome: "focus-manual", url };
      }
    }
    sideChatHandles.delete(documentId);
  }

  const win = window.open(url, "_blank");
  if (!win) {
    return { outcome: "blocked", url };
  }
  try {
    win.opener = null;
  } catch {
    // Ignore cross-browser opener assignment errors.
  }
  sideChatHandles.set(documentId, win);
  return { outcome: "opened", url };
}

export async function askSideConversation({
  documentId,
  projectId,
  question,
  scope,
}: {
  documentId: string;
  projectId: string | null;
  question: string;
  scope?: Record<string, unknown>;
}): Promise<AskSideResult> {
  const conversation = await api.post<SideConversationResponse>(
    `/api/v1/documents/${encodeURIComponent(documentId)}/side-conversation`,
  );

  let hasRunningTurn = false;
  try {
    const running = await api.get<{ items: TurnRow[] }>(
      `/api/v1/conversations/${encodeURIComponent(conversation.id)}/turns?status=running`,
    );
    hasRunningTurn = running.items.some((turn) => turn.status === "running");
  } catch {
    // Do not blindly send another turn if status check fails; focus side chat instead.
    const openResult = await openSideChatWindow(documentId);
    return { status: "busy", conversationId: conversation.id, openResult };
  }

  if (hasRunningTurn) {
    const openResult = await openSideChatWindow(documentId);
    return { status: "busy", conversationId: conversation.id, openResult };
  }

  await api.post(`/api/v1/conversations/${encodeURIComponent(conversation.id)}/turns`, {
    question,
    project_id: projectId ?? conversation.project_id ?? null,
    kind: "question",
    scope: scope ?? {},
  });

  const openResult = await openSideChatWindow(documentId);
  return { status: "sent", conversationId: conversation.id, openResult };
}
