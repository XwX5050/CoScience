import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, type SseEvent } from "../../api/client";
import type { ChatMessage, SideConversationResponse } from "../../api/types";
import {
  applyChatEvent,
  isActiveTurnFinished,
  mergeChatMessages,
  resolveActiveTurn,
  type ActiveTurn,
  type TurnRow,
} from "../../lib/turns";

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
  /** Monotonic token for one explicit open; stale responses carry an older value. */
  generation: number;
  messages: ChatMessage[];
  hasMore: boolean;
  /** Whether the newest page has ever been merged for this conversation. */
  initialized: boolean;
}

export type ChatSession =
  | { kind: "main" }
  | { kind: "side"; documentId: string };

interface ChatContextValue {
  conversationId: string | null;
  /** Project bound to the current conversation (null for global conversation). */
  projectId: string | null;
  messages: ChatMessage[];
  running: boolean;
  ready: boolean;
  error: string | null;
  errorStatus: number | null;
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
  /** Apply one durable SSE event to the loaded conversation (idempotent). */
  applyEvent: (event: SseEvent) => void;
  refresh: () => void;
  retryInit: () => void;
}

const ChatContext = createContext<ChatContextValue | null>(null);

const MESSAGE_PAGE_SIZE = 50;

function emptyMessages(conversationId: string | null, generation = 0): LoadedMessages {
  return {
    conversationId,
    generation,
    messages: [],
    hasMore: Boolean(conversationId),
    initialized: false,
  };
}

export function ChatProvider({
  children,
  session = { kind: "main" },
}: {
  children: ReactNode;
  session?: ChatSession;
}) {
  const isSide = session.kind === "side";
  const sideDocumentId = isSide ? session.documentId : null;
  const queryClient = useQueryClient();
  const [conversationId, setConversationId] = useState<string | null>(() =>
    isSide ? null : localStorage.getItem("coscience.conversationId"),
  );
  const [activeTurn, setActiveTurn] = useState<ActiveTurn | null>(null);
  const [conversationProject, setConversationProject] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const newTaskPending = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [initTick, setInitTick] = useState(0);

  // Every explicit open (including reopening the same conversation) starts a
  // new generation. The generation is part of the message query key, so a
  // latest-page refetch from before the open cannot land in the new window.
  const generationRef = useRef(0);
  const [generation, setGeneration] = useState(0);
  const conversationIdRef = useRef(conversationId);
  const loadedRef = useRef<LoadedMessages>(emptyMessages(null));
  const [loaded, setLoaded] = useState<LoadedMessages>(loadedRef.current);
  const [loadingOlder, setLoadingOlder] = useState(false);

  const commitLoaded = useCallback((next: LoadedMessages) => {
    loadedRef.current = next;
    setLoaded(next);
  }, []);

  const activateConversation = useCallback((targetConversationId: string | null) => {
    conversationIdRef.current = targetConversationId;
    setConversationId(targetConversationId);
  }, []);

  const beginOpen = useCallback(
    (targetConversationId: string | null) => {
      const nextGeneration = generationRef.current + 1;
      generationRef.current = nextGeneration;
      setGeneration(nextGeneration);
      setLoadingOlder(false);
      commitLoaded(emptyMessages(targetConversationId, nextGeneration));
      return nextGeneration;
    },
    [commitLoaded],
  );

  useEffect(() => {
    let cancelled = false;
    setError(null);
    setErrorStatus(null);
    setReady(false);
    (async () => {
      try {
        if (isSide && sideDocumentId) {
          const resolved = await api.post<SideConversationResponse>(
            `/api/v1/documents/${encodeURIComponent(sideDocumentId)}/side-conversation`,
          );
          if (cancelled) return;
          beginOpen(resolved.id);
          activateConversation(resolved.id);
          setConversationProject(resolved.project_id ?? null);
          setReady(true);
          return;
        }
        const conversations = await api.get<{ items: Conversation[] }>("/api/v1/conversations");
        if (cancelled) return;
        const stored = localStorage.getItem("coscience.conversationId");
        const selected = conversations.items.find((item) => item.id === stored) ?? conversations.items[0];
        if (selected) {
          activateConversation(selected.id);
          setConversationProject(selected.project_id);
          localStorage.setItem("coscience.conversationId", selected.id);
        } else {
          const created = await api.post<Conversation>("/api/v1/conversations", { title: "新任务" });
          if (cancelled) return;
          activateConversation(created.id);
          setConversationProject(created.project_id);
          localStorage.setItem("coscience.conversationId", created.id);
        }
        setReady(true);
      } catch (cause) {
        if (!cancelled) {
          setError(cause instanceof Error ? cause.message : "无法加载会话");
          setErrorStatus(cause instanceof ApiError ? cause.status : null);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activateConversation, beginOpen, initTick, isSide, sideDocumentId]);

  const messagesQuery = useQuery({
    queryKey: ["messages", conversationId, generation],
    queryFn: () =>
      api.get<MessagePage>(`/api/v1/conversations/${conversationId}/messages?limit=${MESSAGE_PAGE_SIZE}`),
    enabled: Boolean(conversationId),
    refetchOnWindowFocus: isSide,
    refetchInterval: (query) => {
      const data = query.state.data as MessagePage | undefined;
      const streaming = data?.items.some((m) => m.status === "streaming") ?? false;
      // Keep a bounded polling fallback while a turn is active even when the
      // newest server page has not observed it yet (SSE may be reconnecting).
      return activeTurn || streaming ? 700 : false;
    },
  });

  // Merge each newest-page snapshot into whatever older pages are already
  // loaded. Polling must never replace (or clear) the loaded history. The
  // generation check also drops an effect for a window that an open replaced
  // after this render committed.
  useEffect(() => {
    const page = messagesQuery.data;
    if (!page || !conversationId) return;
    if (generationRef.current !== generation || conversationIdRef.current !== conversationId) return;
    const current = loadedRef.current;
    if (
      current.conversationId !== conversationId ||
      current.generation !== generation ||
      !current.initialized
    ) {
      commitLoaded({
        conversationId,
        generation,
        messages: mergeChatMessages(page.items),
        hasMore: page.has_more,
        initialized: true,
      });
      return;
    }
    commitLoaded({
      ...current,
      messages: mergeChatMessages(current.messages, page.items),
    });
  }, [commitLoaded, conversationId, generation, messagesQuery.data]);

  const windowIsCurrent = loaded.conversationId === conversationId && loaded.generation === generation;
  const messages = windowIsCurrent ? loaded.messages : [];
  const running = useMemo(() => Boolean(activeTurn), [activeTurn]);

  // After a reload (or window focus in side chat), recover the server-side
  // running turn so it can be stopped.
  useEffect(() => {
    if (!conversationId) {
      setActiveTurn(null);
      return;
    }
    let cancelled = false;
    const syncRunningTurn = () => {
      api
        .get<{ items: TurnRow[] }>(`/api/v1/conversations/${conversationId}/turns?status=running`)
        .then((response) => {
          if (!cancelled) setActiveTurn(resolveActiveTurn(response.items));
        })
        .catch(() => {
          if (!cancelled) setActiveTurn(null);
        });
    };
    syncRunningTurn();
    if (!isSide) {
      return () => {
        cancelled = true;
      };
    }
    const onFocus = () => {
      syncRunningTurn();
      void queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
    };
    window.addEventListener("focus", onFocus);
    return () => {
      cancelled = true;
      window.removeEventListener("focus", onFocus);
    };
  }, [conversationId, isSide, queryClient]);

  const ask = useCallback(
    async (question: string, options: AskOptions = {}) => {
      setError(null);
      let targetConversation = conversationId;
      if (isSide) {
        if (!targetConversation) {
          throw new Error("侧聊会话尚未就绪");
        }
        const turn = await api.post<{ turn_id: string; run_id: string }>(`/api/v1/conversations/${targetConversation}/turns`, {
          question,
          project_id: options.projectId ?? conversationProject ?? null,
          kind: options.kind ?? "question",
          scope: options.scope ?? {},
        });
        setActiveTurn({ turnId: turn.turn_id, runId: turn.run_id });
        await queryClient.invalidateQueries({ queryKey: ["messages", targetConversation] });
        return;
      }
      const requestedProject = options.projectId ?? null;
      if (!targetConversation || requestedProject !== conversationProject || newTaskPending.current) {
        const fresh = newTaskPending.current;
        const conversation = await api.post<Conversation>("/api/v1/conversations", fresh
          ? { title: "新任务", project_id: requestedProject }
          : { global: true, project_id: requestedProject });
        newTaskPending.current = false;
        targetConversation = conversation.id;
        beginOpen(conversation.id);
        activateConversation(conversation.id);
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
    [activateConversation, beginOpen, conversationId, conversationProject, isSide, queryClient],
  );

  const open = useCallback(
    async (targetConversationId: string) => {
      if (isSide) return;
      setError(null);
      setReady(false);
      newTaskPending.current = false;
      // A same-id reopen must still invalidate any in-flight older page and
      // force the newest window to be rendered again, so the generation is
      // bumped before anything can await.
      const openGeneration = beginOpen(targetConversationId);
      activateConversation(targetConversationId);
      setActiveTurn(null);
      localStorage.setItem("coscience.conversationId", targetConversationId);
      const isCurrentOpen = () =>
        generationRef.current === openGeneration &&
        conversationIdRef.current === targetConversationId;
      // resolve the conversation's project when possible; a missing detail
      // endpoint never blocks reopening (messages load through the query and
      // surface their own error state if the conversation is gone).
      try {
        const detail = await api.get<Conversation>(`/api/v1/conversations/${targetConversationId}`);
        if (!isCurrentOpen()) return;
        setConversationProject(detail.project_id ?? null);
      } catch {
        if (!isCurrentOpen()) return;
        try {
          const listed = await api.get<{ items: Conversation[] }>("/api/v1/conversations");
          if (!isCurrentOpen()) return;
          const match = listed.items.find((item) => item.id === targetConversationId);
          if (match) setConversationProject(match.project_id ?? null);
        } catch {
          /* keep the current project binding */
        }
      }
      if (!isCurrentOpen()) return;
      await queryClient.invalidateQueries({ queryKey: ["messages", targetConversationId] });
      if (!isCurrentOpen()) return;
      setReady(true);
    },
    [activateConversation, beginOpen, queryClient],
  );

  const applyEvent = useCallback(
    (event: SseEvent) => {
      const current = loadedRef.current;
      if (!current.initialized || current.conversationId !== conversationIdRef.current) return;
      const next = applyChatEvent(current.messages, event, conversationIdRef.current);
      if (next === null) return;
      commitLoaded({ ...current, messages: next });
      if (
        event.type === "message.completed" ||
        event.type === "message.failed" ||
        event.type === "turn.cancelled"
      ) {
        const runId = typeof event.payload.run_id === "string" ? event.payload.run_id : null;
        if (runId) {
          setActiveTurn((previous) => (previous && previous.runId === runId ? null : previous));
        }
      }
    },
    [commitLoaded],
  );

  const stop = useCallback(async () => {
    if (!activeTurn) return;
    await api.post(`/api/v1/turns/${activeTurn.turnId}/cancel`);
    setActiveTurn(null);
    await queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
  }, [activeTurn, conversationId, queryClient]);

  const branch = useCallback(
    async (fromMessageId: string) => {
      if (!conversationId || isSide) return;
      const created = await api.post<Conversation>("/api/v1/conversations", {
        parent_id: conversationId,
        fork_from_message_id: fromMessageId,
        title: "分支会话",
      });
      beginOpen(created.id);
      activateConversation(created.id);
      setConversationProject(created.project_id);
      localStorage.setItem("coscience.conversationId", created.id);
      setActiveTurn(null);
      await queryClient.invalidateQueries({ queryKey: ["messages", created.id] });
    },
    [activateConversation, beginOpen, conversationId, queryClient],
  );

  const newTask = useCallback(async () => {
    if (isSide) return;
    setReady(false);
    const created = await api.post<Conversation>("/api/v1/conversations", { title: "新任务" });
    beginOpen(created.id);
    activateConversation(created.id);
    setConversationProject(created.project_id ?? null);
    localStorage.setItem("coscience.conversationId", created.id);
    setActiveTurn(null);
    newTaskPending.current = true;
    setReady(true);
  }, [activateConversation, beginOpen]);

  const loadOlder = useCallback(async () => {
    const conversationAtStart = conversationId;
    const generationAtStart = generation;
    const current = loadedRef.current;
    if (
      !conversationAtStart ||
      loadingOlder ||
      !current.hasMore ||
      !current.initialized ||
      current.conversationId !== conversationAtStart ||
      current.generation !== generationAtStart ||
      generationRef.current !== generationAtStart ||
      conversationIdRef.current !== conversationAtStart
    ) {
      return false;
    }
    const oldestSeq = current.messages[0]?.seq;
    if (oldestSeq === undefined) return false;
    setError(null);
    setLoadingOlder(true);
    try {
      const page = await api.get<MessagePage>(
        `/api/v1/conversations/${conversationAtStart}/messages?limit=${MESSAGE_PAGE_SIZE}&before_seq=${oldestSeq}`,
      );
      const latest = loadedRef.current;
      if (
        generationRef.current !== generationAtStart ||
        conversationIdRef.current !== conversationAtStart ||
        latest.conversationId !== conversationAtStart ||
        latest.generation !== generationAtStart
      ) {
        return false;
      }
      commitLoaded({
        ...latest,
        messages: mergeChatMessages(page.items, latest.messages),
        hasMore: page.has_more,
        initialized: true,
      });
      return true;
    } catch (cause) {
      if (generationRef.current === generationAtStart && conversationIdRef.current === conversationAtStart) {
        setError(cause instanceof Error ? cause.message : "无法加载更早消息");
      }
      return false;
    } finally {
      if (generationRef.current === generationAtStart && conversationIdRef.current === conversationAtStart) {
        setLoadingOlder(false);
      }
    }
  }, [commitLoaded, conversationId, generation, loadingOlder]);

  useEffect(() => {
    if (isActiveTurnFinished(messages, activeTurn)) setActiveTurn(null);
  }, [messages, activeTurn]);

  const value: ChatContextValue = {
    conversationId,
    projectId: conversationProject,
    messages,
    running,
    ready: ready && Boolean(conversationId),
    error: error ?? (messagesQuery.error instanceof Error ? messagesQuery.error.message : null),
    errorStatus,
    hasMoreHistory: windowIsCurrent ? loaded.hasMore : false,
    loadingOlder,
    ask,
    stop,
    newTask,
    branch,
    open,
    loadOlder,
    applyEvent,
    refresh: () => {
      void queryClient.invalidateQueries({ queryKey: ["messages", conversationId] });
    },
    retryInit: () => setInitTick((count) => count + 1),
  };

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextValue {
  const value = useContext(ChatContext);
  if (!value) throw new Error("useChat must be used inside ChatProvider");
  return value;
}

/** Safe access for shared event plumbing that may render without ChatProvider. */
export function useOptionalChat(): ChatContextValue | null {
  return useContext(ChatContext);
}
