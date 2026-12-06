import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { ChatMessage } from "../../api/types";
import { isActiveTurnFinished, resolveActiveTurn, type ActiveTurn, type TurnRow } from "../../lib/turns";

interface Conversation {
  id: string;
  title: string;
  project_id: string | null;
}

interface AskOptions {
  projectId?: string | null;
  kind?: "question" | "understanding";
  scope?: Record<string, unknown>;
  /** Ask from a user question row: persists question→conversation/message/evidence links. */
  questionId?: string;
}

interface MessagePage {
  items: ChatMessage[];
  has_more: boolean;
  next_before_seq: number | null;
}

interface LoadedMessages {
  conversationId: string | null;
  messages: ChatMessage[];
  hasMore: boolean;
  /** Whether the newest page has ever been merged for this conversation. */
  initialized: boolean;
}

interface ChatContextValue {
  conversationId: string | null;
  messages: ChatMessage[];
  running: boolean;
  ready: boolean;
  error: string | null;
  /** Older messages remain reachable before the newest page. */
  hasMoreHistory: boolean;
  loadingOlder: boolean;
  ask: (question: string, options?: AskOptions) => Promise<void>;
  stop: () => Promise<void>;
  newTask: () => Promise<void>;
  branch: (fromMessageId: string) => Promise<void>;
  /** Reopen an existing conversation by id (used by question follow-ups and evidence backlinks). */
  open: (conversationId: string) => Promise<void>;
  /** Fetch the page before the oldest loaded message without dropping loaded pages. */
  loadOlder: () => Promise<boolean>;
  refresh: () => void;
}

const ChatContext = createContext<ChatContextValue | null>(null);

const MESSAGE_PAGE_SIZE = 50;

/** Merge pages by message id, newest input winning, and restore seq order. */
function mergeMessages(...pages: ChatMessage[][]): ChatMessage[] {
  const byId = new Map<string, ChatMessage>();
  for (const message of pages.flat()) byId.set(message.id, message);
  return [...byId.values()].sort((left, right) => left.seq - right.seq || left.id.localeCompare(right.id));
}

function emptyMessages(conversationId: string | null): LoadedMessages {
  return { conversationId, messages: [], hasMore: Boolean(conversationId), initialized: false };
}

export function ChatProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [conversationId, setConversationId] = useState<string | null>(() => localStorage.getItem("coscience.conversationId"));
  const [activeTurn, setActiveTurn] = useState<ActiveTurn | null>(null);
  const [conversationProject, setConversationProject] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const newTaskPending = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState<LoadedMessages>(() => emptyMessages(null));
  const [loadingOlder, setLoadingOlder] = useState(false);

  const resetLoaded = useCallback((targetConversationId: string | null) => {
    setLoadingOlder(false);
    setLoaded(emptyMessages(targetConversationId));
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const conversations = await api.get<{ items: Conversation[] }>("/api/v1/conversations");
        if (cancelled) return;
        const stored = localStorage.getItem("coscience.conversationId");
        const selected = conversations.items.find((item) => item.id === stored) ?? conversations.items[0];
        if (selected) {
          setConversationId(selected.id);
          setConversationProject(selected.project_id);
          localStorage.setItem("coscience.conversationId", selected.id);
        } else {
          const created = await api.post<Conversation>("/api/v1/conversations", { title: "新任务" });
          if (cancelled) return;
          setConversationId(created.id);
          setConversationProject(created.project_id);
          localStorage.setItem("coscience.conversationId", created.id);
        }
        setReady(true);
      } catch (cause) {
        if (!cancelled) setError(cause instanceof Error ? cause.message : "无法加载会话");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // A conversation switch starts a fresh pagination window. Until the newest
  // page arrives, the previous conversation's messages must not leak through.
  useEffect(() => {
    setLoadingOlder(false);
    setLoaded(emptyMessages(conversationId));
  }, [conversationId]);

  const messagesQuery = useQuery({
    queryKey: ["messages", conversationId],
    queryFn: () =>
      api.get<MessagePage>(`/api/v1/conversations/${conversationId}/messages?limit=${MESSAGE_PAGE_SIZE}`),
    enabled: Boolean(conversationId),
    refetchInterval: (query) => {
      const data = query.state.data as MessagePage | undefined;
      const streaming = data?.items.some((m) => m.status === "streaming");
      return streaming ? 700 : false;
    },
  });

  // Merge each newest-page snapshot into whatever older pages are already
  // loaded. Polling must never replace (or clear) the loaded history.
  useEffect(() => {
    const page = messagesQuery.data;
    if (!page || !conversationId) return;
    setLoaded((previous) => {
      if (previous.conversationId !== conversationId || !previous.initialized) {
        return {
          conversationId,
          messages: mergeMessages(page.items),
          hasMore: page.has_more,
          initialized: true,
        };
      }
      return {
        ...previous,
        messages: mergeMessages(previous.messages, page.items),
      };
    });
  }, [conversationId, messagesQuery.data]);

  const messages = loaded.conversationId === conversationId ? loaded.messages : [];
  const running = useMemo(() => Boolean(activeTurn), [activeTurn]);

  // After a reload, recover the server-side running turn so it can be stopped.
  useEffect(() => {
    if (!conversationId) {
      setActiveTurn(null);
      return;
    }
    let cancelled = false;
    api
      .get<{ items: TurnRow[] }>(`/api/v1/conversations/${conversationId}/turns?status=running`)
      .then((response) => {
        if (!cancelled) setActiveTurn(resolveActiveTurn(response.items));
      })
      .catch(() => {
        if (!cancelled) setActiveTurn(null);
      });
    return () => {
      cancelled = true;
    };
  }, [conversationId]);

  const ask = useCallback(
    async (question: string, options: AskOptions = {}) => {
      setError(null);
      let targetConversation = conversationId;
      const requestedProject = options.projectId ?? null;
      if (!targetConversation || requestedProject !== conversationProject || newTaskPending.current) {
        const fresh = newTaskPending.current;
        const conversation = await api.post<Conversation>("/api/v1/conversations", fresh
          ? { title: "新任务", project_id: requestedProject }
          : { global: true, project_id: requestedProject });
        newTaskPending.current = false;
        targetConversation = conversation.id;
        resetLoaded(conversation.id);
        setConversationId(conversation.id);
        setConversationProject(conversation.project_id);
        localStorage.setItem("coscience.conversationId", conversation.id);
      }
      const turn = await api.post<{ turn_id: string; run_id: string }>(`/api/v1/conversations/${targetConversation}/turns`, {
        question,
        project_id: options.projectId ?? null,
        kind: options.kind ?? "question",
        scope: options.scope ?? {},
        ...(options.questionId ? { question_id: options.questionId } : {}),
      });
      setActiveTurn({ turnId: turn.turn_id, runId: turn.run_id });
      await queryClient.invalidateQueries({ queryKey: ["messages", targetConversation] });
      await queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
    [conversationId, conversationProject, queryClient, resetLoaded],
  );

  const open = useCallback(
    async (targetConversationId: string) => {
      setError(null);
      setReady(false);
      newTaskPending.current = false;
      // resolve the conversation's project when possible; a missing detail
      // endpoint never blocks reopening (messages load through the query and
      // surface their own error state if the conversation is gone).
      try {
        const detail = await api.get<Conversation>(`/api/v1/conversations/${targetConversationId}`);
        setConversationProject(detail.project_id ?? null);
      } catch {
        try {
          const listed = await api.get<{ items: Conversation[] }>("/api/v1/conversations");
          const match = listed.items.find((item) => item.id === targetConversationId);
          if (match) setConversationProject(match.project_id ?? null);
        } catch {
          /* keep the current project binding */
        }
      }
      resetLoaded(targetConversationId);
      setConversationId(targetConversationId);
      setActiveTurn(null);
      localStorage.setItem("coscience.conversationId", targetConversationId);
      await queryClient.invalidateQueries({ queryKey: ["messages", targetConversationId] });
      setReady(true);
    },
    [queryClient, resetLoaded],
  );

  const stop = useCallback(async () => {
    if (!activeTurn) return;
    await api.post(`/api/v1/turns/${activeTurn.turnId}/cancel`);
    setActiveTurn(null);
    await queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
  }, [activeTurn, conversationId, queryClient]);

  const branch = useCallback(
    async (fromMessageId: string) => {
      if (!conversationId) return;
      const created = await api.post<Conversation>("/api/v1/conversations", {
        parent_id: conversationId,
        fork_from_message_id: fromMessageId,
        title: "分支会话",
      });
      resetLoaded(created.id);
      setConversationId(created.id);
      setConversationProject(created.project_id);
      localStorage.setItem("coscience.conversationId", created.id);
      setActiveTurn(null);
      await queryClient.invalidateQueries({ queryKey: ["messages", created.id] });
    },
    [conversationId, queryClient, resetLoaded],
  );

  const newTask = useCallback(async () => {
    setReady(false);
    const created = await api.post<Conversation>("/api/v1/conversations", { title: "新任务" });
    resetLoaded(created.id);
    setConversationId(created.id);
    setConversationProject(created.project_id ?? null);
    localStorage.setItem("coscience.conversationId", created.id);
    setActiveTurn(null);
    newTaskPending.current = true;
    setReady(true);
  }, [resetLoaded]);

  const loadOlder = useCallback(async () => {
    if (!conversationId || loadingOlder || !loaded.hasMore) return false;
    const oldestSeq = loaded.messages[0]?.seq;
    if (oldestSeq === undefined) return false;
    setError(null);
    setLoadingOlder(true);
    try {
      const page = await api.get<MessagePage>(
        `/api/v1/conversations/${conversationId}/messages?limit=${MESSAGE_PAGE_SIZE}&before_seq=${oldestSeq}`,
      );
      setLoaded((previous) => {
        if (previous.conversationId !== conversationId) return previous;
        return {
          ...previous,
          messages: mergeMessages(page.items, previous.messages),
          hasMore: page.has_more,
          initialized: true,
        };
      });
      return true;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "无法加载更早消息");
      return false;
    } finally {
      setLoadingOlder(false);
    }
  }, [conversationId, loaded.hasMore, loaded.messages, loadingOlder]);

  useEffect(() => {
    if (isActiveTurnFinished(messages, activeTurn)) setActiveTurn(null);
  }, [messages, activeTurn]);

  const value: ChatContextValue = {
    conversationId,
    messages,
    running,
    ready: ready && Boolean(conversationId),
    error: error ?? (messagesQuery.error instanceof Error ? messagesQuery.error.message : null),
    hasMoreHistory: loaded.conversationId === conversationId ? loaded.hasMore : false,
    loadingOlder,
    ask,
    stop,
    newTask,
    branch,
    open,
    loadOlder,
    refresh: () => {
      void queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
    },
  };

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextValue {
  const value = useContext(ChatContext);
  if (!value) throw new Error("useChat must be used inside ChatProvider");
  return value;
}
