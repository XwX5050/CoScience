import { Component, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useIsMutating, useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { api, ApiError } from "../../api/client";
import type { Annotation, DocumentDetail, EvidenceDetail, PagePayload } from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { askSideConversation, openSideChatWindow, type SideChatOpenOutcome } from "../chat/sideChatBridge";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import { evidenceMapForBlocks } from "./evidenceBinding";
import { clampManualZoom, OriginalPdfViewer, type ReaderSelection } from "./OriginalPdfViewer";
import { PdfThumbnails } from "./PdfThumbnails";
import { arrangeReadingPages, type ReaderBlock } from "./readingOrder";
import { ReflowView } from "./ReflowView";
import { usePdfDocument } from "./usePdfDocument";
import "./reader.css";

const PAGE_WINDOW_RADIUS = 2;
const PAGE_STALE_TIME = 5 * 60_000;
const EMPTY_ANNOTATIONS: Annotation[] = [];

export interface PageEvidenceEntry {
  pageIndex: number;
  payload: PagePayload;
}

export interface EvidenceMapCacheEntry {
  payload: PagePayload;
  map: Map<string, string>;
}

export function buildEvidenceMap(payload: PagePayload): Map<string, string> {
  return evidenceMapForBlocks(payload, payload.blocks);
}

export function collectEvidenceMaps(
  paperId: string,
  pages: PageEvidenceEntry[],
  cache: Map<string, EvidenceMapCacheEntry>,
): Map<number, Map<string, string>> {
  const maps = new Map<number, Map<string, string>>();
  pages.forEach(({ pageIndex, payload }) => {
    const key = `${paperId}:${pageIndex}`;
    const cached = cache.get(key);
    if (cached?.payload === payload) {
      maps.set(pageIndex, cached.map);
      return;
    }
    const map = buildEvidenceMap(payload);
    cache.set(key, { payload, map });
    maps.set(pageIndex, map);
  });
  return maps;
}

function toReaderBlock(block: PagePayload["blocks"][number]): ReaderBlock {
  return { id: block.id, text: block.text, section: block.section, blockType: block.block_type ?? null };
}

interface ReflowPage {
  pageIndex: number;
  blocks: ReaderBlock[];
  textSource: string;
}

interface NoteDraftTarget {
  mode: "selection" | "page";
  pageIndex: number;
  quote: string;
  evidenceId: string | null;
  blockId: string | null;
  evidenceIds: string[];
  rects: number[][];
  pointer: { x: number; y: number };
}

class ReflowErrorBoundary extends Component<
  { children: ReactNode; onSwitchToOriginal: () => void; resetKey: string },
  { hasError: boolean }
> {
  state = { hasError: false };

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidUpdate(prevProps: { resetKey: string }) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.hasError) {
      this.setState({ hasError: false });
    }
  }

  render() {
    if (this.state.hasError) {
      return (
        <section className="reader-reflow-view" aria-label="重排视图">
          <div className="error-block" role="alert">
            <span>重排视图加载失败</span>
            <button type="button" className="btn btn-sm" onClick={this.props.onSwitchToOriginal}>
              切换到原文
            </button>
          </div>
        </section>
      );
    }
    return this.props.children;
  }
}

export function PdfPage() {
  const { projectId = "", paperId = "" } = useParams();
  const { project } = useWorkspace();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const viewMode: "original" | "reflow" = params.get("view") === "reflow" ? "reflow" : "original";
  const requestedPageRaw = params.get("page");
  const requestedPage = Number(requestedPageRaw ?? 0);
  const requestedPageIndex = Number.isInteger(requestedPage) && requestedPage >= 0 ? requestedPage : 0;
  const focusEvidence = params.get("evidence");

  const [zoomMode, setZoomMode] = useState<"fit" | "manual">("fit");
  const [manualZoom, setManualZoom] = useState(1);
  const [effectiveZoom, setEffectiveZoom] = useState(1);
  const [scrollTo, setScrollTo] = useState({ index: 0, token: 0 });
  const [selection, setSelection] = useState<ReaderSelection | null>(null);
  const [noteTarget, setNoteTarget] = useState<NoteDraftTarget | null>(null);
  const [draft, setDraft] = useState("");
  const [thumbsOpen, setThumbsOpen] = useState(false);
  const [activeAnnotationId, setActiveAnnotationId] = useState<string | null>(null);
  const [viewAnnouncement, setViewAnnouncement] = useState("");
  const [blockedSideChatUrl, setBlockedSideChatUrl] = useState<string | null>(null);
  const [manualSwitchHintUrl, setManualSwitchHintUrl] = useState<string | null>(null);

  const noteTextareaRef = useRef<HTMLTextAreaElement>(null);
  const noteTriggerRef = useRef<HTMLElement | null>(null);
  const thumbTriggerRef = useRef<HTMLButtonElement | null>(null);
  const pageIndexRef = useRef(0);
  const skipScrollForIndex = useRef<number | null>(null);
  const initialScrollDoc = useRef<PDFDocumentProxy | null>(null);
  const initialViewRef = useRef(viewMode);
  const lastQueuedProgressPage = useRef<number | null>(null);
  const progressReadyRef = useRef(false);
  const pushToast = useUiStore((state) => state.pushToast);
  const pdf = usePdfDocument(paperId);

  const documentInfo = useQuery({
    queryKey: ["document", paperId],
    queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${paperId}`),
  });
  const parsedPageCount = documentInfo.data?.page_count ?? 0;
  const pdfPageCount = pdf.doc?.numPages ?? 0;
  const pageCount = Math.max(parsedPageCount, pdfPageCount);

  const progressQueryKey = useMemo(() => ["progress", paperId] as const, [paperId]);
  const progressMutationKey = useMemo(() => ["progress-save", paperId] as const, [paperId]);
  const pendingProgressSaves = useIsMutating({ mutationKey: progressMutationKey });
  const progress = useQuery({
    queryKey: progressQueryKey,
    queryFn: () => api.get<{ last_page_index: number }>(`/api/v1/documents/${paperId}/progress`),
    retry: false,
    staleTime: 0,
    refetchOnMount: "always",
    enabled: requestedPageRaw !== null || pendingProgressSaves === 0,
  });
  const progressPage = progress.data?.last_page_index ?? 0;
  const progressReady =
    requestedPageRaw !== null ||
    (progress.isFetchedAfterMount && progress.isSuccess && !progress.isFetching && !progress.isRefetchError);
  progressReadyRef.current = progressReady;
  const requested = requestedPageRaw !== null ? requestedPageIndex : progressPage;
  const pageIndex = pageCount > 0 ? Math.min(Math.max(0, requested), pageCount - 1) : 0;
  pageIndexRef.current = pageIndex;

  const windowStart = Math.max(0, pageIndex - PAGE_WINDOW_RADIUS);
  const windowEnd = Math.min(pageCount - 1, pageIndex + PAGE_WINDOW_RADIUS);
  const pageQueryOptions = useMemo(
    () => ({
      queries: Array.from({ length: pageCount }, (_, index) => ({
        queryKey: ["page", paperId, index],
        queryFn: () => api.get<PagePayload>(`/api/v1/documents/${paperId}/pages/${index}`),
        retry: false,
        staleTime: PAGE_STALE_TIME,
        enabled: index >= windowStart && index <= windowEnd,
      })),
    }),
    [paperId, pageCount, windowStart, windowEnd],
  );
  const pageQueries = useQueries(pageQueryOptions);
  const currentQuery = pageQueries[pageIndex];
  const currentPage = currentQuery?.data;
  const pageError =
    currentQuery?.error instanceof ApiError
      ? currentQuery.error
      : currentQuery?.error && typeof currentQuery.error === "object" && "code" in currentQuery.error
        ? (currentQuery.error as ApiError)
        : null;

  const annotations = useQuery({
    queryKey: ["annotations", projectId, paperId],
    queryFn: () => api.get<{ items: Annotation[] }>(`/api/v1/projects/${projectId}/annotations?document_id=${paperId}`),
  });

  const pages = useMemo(() => {
    const map = new Map<number, PagePayload>();
    pageQueries.forEach((query, index) => {
      if (query.data) map.set(index, query.data);
    });
    return map;
  }, [pageQueries]);

  const reflowPages = useMemo<ReflowPage[]>(
    () =>
      [...pages.entries()]
        .sort(([left], [right]) => left - right)
        .map(([index, payload]) => ({
          pageIndex: index,
          blocks: payload.blocks.map(toReaderBlock),
          textSource: payload.text_source,
        })),
    [pages],
  );
  const reading = useMemo(() => arrangeReadingPages(reflowPages), [reflowPages]);

  const evidenceCache = useRef(new Map<string, EvidenceMapCacheEntry>());
  useEffect(() => {
    evidenceCache.current.clear();
  }, [paperId]);
  const loadedPages = useMemo(
    () => [...pages.entries()].map(([index, payload]) => ({ pageIndex: index, payload })),
    [pages],
  );
  const evidenceMaps = useMemo(
    () => collectEvidenceMaps(paperId, loadedPages, evidenceCache.current),
    [paperId, loadedPages],
  );

  const annotationItems = annotations.data?.items ?? EMPTY_ANNOTATIONS;
  const currentEvidenceIds = useMemo(
    () => new Set([...pages.values()].flatMap((payload) => payload.evidence.map((evidence) => evidence.id))),
    [pages],
  );
  const focusMissing = Boolean(
    viewMode === "original" &&
      focusEvidence &&
      currentPage &&
      !currentPage.evidence.some((evidence) => evidence.id === focusEvidence),
  );

  const currentPaperIndex = Math.max(0, project.documents.findIndex((item) => item.id === paperId));
  const currentDocSummary = project.documents[currentPaperIndex];
  const openPaper = (index: number) => {
    const next = project.documents[index];
    if (next) navigate(`/p/${projectId}/pdf/${next.id}`);
  };

  const notifyNoteSaved = (saved: Annotation, requestedEvidenceId: string | null) => {
    queryClient.setQueryData<{ items: Annotation[] }>(["annotations", projectId, paperId], (prev) => {
      const existing = prev?.items ?? [];
      if (existing.some((item) => item.id === saved.id)) return prev ?? { items: existing };
      return { items: [saved, ...existing] };
    });
    void annotations.refetch();
    if (requestedEvidenceId && !saved.evidence_id) {
      pushToast("证据链接已失效，批注已保存", "info");
    } else {
      pushToast("已保存批注", "success");
    }
  };

  const startParse = useMutation({
    mutationFn: () => api.post(`/api/v1/documents/${paperId}/reprocess`, { stage: "parse" }),
    onSuccess: () => {
      pushToast("已启动解析，完成后本页文本与证据会可用", "info");
      void queryClient.invalidateQueries({ queryKey: ["document", paperId] });
      void queryClient.invalidateQueries({ queryKey: ["page", paperId] });
      void queryClient.invalidateQueries({ queryKey: ["annotations", projectId, paperId] });
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "启动解析失败", "error"),
  });

  const { mutate: saveProgress } = useMutation({
    mutationKey: progressMutationKey,
    mutationFn: (index: number) =>
      api.put<{ last_page_index: number }>(`/api/v1/documents/${paperId}/progress`, { page_index: index }),
    scope: { id: `reader-progress-${paperId}` },
    onSuccess: (saved) => {
      if (saved && typeof saved.last_page_index === "number") {
        queryClient.setQueryData(progressQueryKey, saved);
      }
    },
    onError: (error) => pushToast(error instanceof Error ? `阅读进度保存失败：${error.message}` : "阅读进度保存失败", "error"),
  });

  const queueProgressSave = (index: number) => {
    if (lastQueuedProgressPage.current === index) return;
    lastQueuedProgressPage.current = index;
    void queryClient.cancelQueries({ queryKey: progressQueryKey });
    saveProgress(index);
  };

  const createNote = useMutation({
    mutationFn: async (vars: { body: Record<string, unknown>; requestedEvidenceId: string | null }) => {
      const saved = await api.post<Annotation>(`/api/v1/documents/${paperId}/annotations`, vars.body);
      return { saved, requestedEvidenceId: vars.requestedEvidenceId };
    },
    onSuccess: ({ saved, requestedEvidenceId }) => {
      setNoteTarget(null);
      setDraft("");
      setSelection(null);
      notifyNoteSaved(saved, requestedEvidenceId);
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "保存批注失败", "error"),
  });

  useEffect(() => {
    if (documentInfo.isSuccess && pageCount > 0 && requestedPageRaw !== null && requestedPageRaw !== String(pageIndex)) {
      const next = new URLSearchParams(params);
      next.set("page", String(pageIndex));
      setParams(next, { replace: true });
    }
  }, [documentInfo.isSuccess, pageCount, pageIndex, params, requestedPageRaw, setParams]);

  useEffect(() => {
    lastQueuedProgressPage.current = null;
    setZoomMode("fit");
    setManualZoom(1);
    setActiveAnnotationId(null);
    setSelection(null);
    setNoteTarget(null);
    setBlockedSideChatUrl(null);
    setManualSwitchHintUrl(null);
  }, [paperId]);

  useEffect(() => {
    if (!documentInfo.isSuccess || pageCount === 0 || !progressReady) return;
    if (lastQueuedProgressPage.current === pageIndex) return;
    if (requestedPageRaw === null && pendingProgressSaves > 0) return;
    const timer = window.setTimeout(() => {
      if (requestedPageRaw === null) {
        if (queryClient.isMutating({ mutationKey: progressMutationKey }) > 0) return;
        if (!progressReadyRef.current) return;
      }
      queueProgressSave(pageIndex);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [
    documentInfo.isSuccess,
    pageCount,
    paperId,
    pageIndex,
    saveProgress,
    progressReady,
    pendingProgressSaves,
    requestedPageRaw,
    queryClient,
    progressMutationKey,
    progressQueryKey,
  ]);

  useEffect(() => {
    if (skipScrollForIndex.current === pageIndex) {
      skipScrollForIndex.current = null;
      return;
    }
    setScrollTo((current) => (current.index === pageIndex ? current : { index: pageIndex, token: current.token + 1 }));
  }, [pageIndex]);

  useEffect(() => {
    if (!pdf.doc || initialScrollDoc.current === pdf.doc) return;
    initialScrollDoc.current = pdf.doc;
    setScrollTo((current) => ({ index: pageIndexRef.current, token: current.token + 1 }));
  }, [pdf.doc, pageCount]);

  // Restore scroll position on view switch (e.g. original <-> reflow or browser back)
  useEffect(() => {
    if (initialViewRef.current === viewMode) return;
    initialViewRef.current = viewMode;
    setSelection(null);
    setNoteTarget(null);
    setScrollTo((current) => ({ index: pageIndexRef.current, token: current.token + 1 }));
  }, [viewMode]);

  useEffect(() => {
    if (!noteTarget) return;
    const frame = window.requestAnimationFrame(() => {
      noteTextareaRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [noteTarget]);

  const closeNoteEditor = (restoreFocus = false) => {
    setNoteTarget(null);
    setDraft("");
    if (restoreFocus && noteTriggerRef.current && typeof noteTriggerRef.current.focus === "function") {
      const target = noteTriggerRef.current;
      noteTriggerRef.current = null;
      window.requestAnimationFrame(() => target.focus());
    }
  };

  const switchView = (nextView: "original" | "reflow", evidenceOverride?: string | null) => {
    if (nextView === viewMode && !evidenceOverride) return;
    setParams(
      (current) => {
        const updated = new URLSearchParams(current);
        if (nextView === "original") updated.delete("view");
        else updated.set("view", "reflow");
        updated.set("page", String(pageIndexRef.current));
        if (evidenceOverride) updated.set("evidence", evidenceOverride);
        return updated;
      },
      { replace: false },
    );
    setViewAnnouncement(nextView === "reflow" ? "已切换到重排视图" : "已切换到原文视图");
  };

  const goToPage = (index: number, explicit = true) => {
    const next = Math.max(0, Math.min(Math.max(0, pageCount - 1), index));
    setParams(
      (current) => {
        const updated = new URLSearchParams(current);
        updated.set("page", String(next));
        return updated;
      },
      { replace: true },
    );
    if (explicit) setScrollTo((current) => ({ index: next, token: current.token + 1 }));
  };

  const navigateToEvidence = async (evidenceId: string, fallbackPage?: number) => {
    // Check currently loaded pages first
    for (const [idx, payload] of pages.entries()) {
      const found = payload.evidence.find((ev) => ev.id === evidenceId);
      if (found) {
        if (found.state !== "active") {
          if (typeof fallbackPage === "number") goToPage(fallbackPage);
          pushToast("关联证据已失效，仅定位页面", "info");
          return;
        }
        setParams(
          (current) => {
            const updated = new URLSearchParams(current);
            updated.set("page", String(idx));
            updated.set("evidence", evidenceId);
            return updated;
          },
          { replace: true },
        );
        setScrollTo((current) => ({ index: idx, token: current.token + 1 }));
        return;
      }
    }
    try {
      const detail = await api.get<EvidenceDetail>(`/api/v1/evidence/${encodeURIComponent(evidenceId)}`);
      if (detail.document_id !== paperId || detail.state !== "active") {
        if (typeof fallbackPage === "number") goToPage(fallbackPage);
        pushToast("关联证据已失效，仅显示关联标签", "info");
        return;
      }
      const targetPage = Math.max(0, Math.min(Math.max(0, pageCount - 1), detail.page_index));
      setParams(
        (current) => {
          const updated = new URLSearchParams(current);
          updated.set("page", String(targetPage));
          updated.set("evidence", evidenceId);
          return updated;
        },
        { replace: true },
      );
      setScrollTo((current) => ({ index: targetPage, token: current.token + 1 }));
    } catch {
      if (typeof fallbackPage === "number") goToPage(fallbackPage);
      pushToast("关联证据已失效或无法读取", "info");
    }
  };

  const handleSelectAnnotation = (note: Annotation) => {
    setActiveAnnotationId(note.id);
    const hasPage = typeof note.locator?.page_index === "number" && Number.isInteger(note.locator.page_index);
    const fallbackPage = hasPage
      ? Math.max(0, Math.min(Math.max(0, pageCount - 1), note.locator!.page_index!))
      : undefined;
    if (note.evidence_id) {
      void navigateToEvidence(note.evidence_id, fallbackPage);
      return;
    }
    if (typeof fallbackPage === "number") {
      goToPage(fallbackPage);
    }
  };

  const applyOpenOutcome = (outcome: SideChatOpenOutcome) => {
    if (outcome.outcome === "blocked") {
      setBlockedSideChatUrl(outcome.url);
      setManualSwitchHintUrl(null);
    } else if (outcome.outcome === "focus-manual") {
      setManualSwitchHintUrl(outcome.url);
      setBlockedSideChatUrl(null);
    } else {
      setBlockedSideChatUrl(null);
      setManualSwitchHintUrl(null);
    }
  };

  const handleOpenSideChat = async () => {
    try {
      const outcome = await openSideChatWindow(paperId);
      applyOpenOutcome(outcome);
    } catch (error) {
      pushToast(error instanceof Error ? error.message : "无法打开侧聊窗口", "error");
    }
  };

  const handleAskSelection = async () => {
    if (!selection) return;
    const question = `请解释这段原文：${selection.text}`;
    try {
      const result = await askSideConversation({
        documentId: paperId,
        projectId,
        question,
        scope: { evidence_ids: selection.evidenceIds, query: selection.text.slice(0, 40) },
      });
      applyOpenOutcome(result.openResult);
      if (result.status === "busy") {
        pushToast("侧聊正在回答，已为你聚焦侧聊窗口", "info");
      }
      setSelection(null);
      setNoteTarget(null);
    } catch (error) {
      pushToast(error instanceof Error ? error.message : "发送到侧聊失败", "error");
    }
  };

  const openSelectionNoteEditor = (trigger: HTMLElement) => {
    if (!selection) return;
    noteTriggerRef.current = trigger;
    setDraft("");
    setNoteTarget({
      mode: "selection",
      pageIndex: selection.pageIndex,
      quote: selection.text,
      evidenceId: selection.evidenceIds[0] ?? null,
      blockId: selection.blockId,
      evidenceIds: selection.evidenceIds,
      rects: selection.rects,
      pointer: selection.pointer,
    });
  };

  const openPageNoteEditor = (targetPage: number, trigger: HTMLElement) => {
    noteTriggerRef.current = trigger;
    setSelection(null);
    setDraft("");
    const rect = trigger.getBoundingClientRect();
    setNoteTarget({
      mode: "page",
      pageIndex: targetPage,
      quote: "",
      evidenceId: null,
      blockId: null,
      evidenceIds: [],
      rects: [],
      pointer: { x: rect.left, y: rect.bottom + 8 },
    });
  };

  const saveEditorNote = () => {
    if (!noteTarget) return;
    const trimmedComment = draft.trim();
    if (noteTarget.mode === "page" && !trimmedComment) return;
    if (!trimmedComment && !noteTarget.quote.trim()) return;
    const locator: Record<string, unknown> = { page_index: noteTarget.pageIndex };
    if (noteTarget.blockId) locator.block_id = noteTarget.blockId;
    if (noteTarget.evidenceIds.length) locator.evidence_ids = noteTarget.evidenceIds;
    if (noteTarget.rects.length) locator.rects = noteTarget.rects;
    createNote.mutate({
      requestedEvidenceId: noteTarget.evidenceId,
      body: {
        evidence_id: noteTarget.evidenceId,
        kind: "support",
        comment: trimmedComment,
        quote: noteTarget.quote,
        locator,
      },
    });
  };

  const viewportWidth = typeof window !== "undefined" ? window.innerWidth : 1440;
  const viewportHeight = typeof window !== "undefined" ? window.innerHeight : 900;
  const cardWidth = Math.min(304, Math.max(220, viewportWidth - 24));
  const menuWidth = noteTarget ? cardWidth : 220;
  const anchorPointer = noteTarget?.pointer ?? selection?.pointer ?? { x: 24, y: 120 };
  const menuLeft = Math.min(Math.max(anchorPointer.x, 12), Math.max(12, viewportWidth - menuWidth - 12));
  const menuTop = Math.min(Math.max(anchorPointer.y, 12), Math.max(12, viewportHeight - (noteTarget ? 280 : 80)));
  const displayedZoom = zoomMode === "manual" ? manualZoom : effectiveZoom;
  const saveDisabled =
    createNote.isPending ||
    !noteTarget ||
    (noteTarget.mode === "page" ? !draft.trim() : !draft.trim() && !noteTarget.quote.trim());

  return (
    <div className="reader-layout">
      <section className="reader-document" aria-label="文献阅读器">
        <div className="sr-only" role="status" aria-live="polite">
          {viewAnnouncement}
        </div>

        <header className="reader-toolbar">
          <div className="reader-paper-control">
            <Link
              className="btn btn-ghost btn-sm"
              to={sessionStorage.getItem("coscience.pdf.return") ?? `/p/${projectId}/overview`}
              onClick={() => sessionStorage.removeItem("coscience.pdf.return")}
            >
              <Icon name="arrow-left" size={14} />
              <span>返回</span>
            </Link>
            <label htmlFor="reader-paper-select" className="sr-only">
              当前文章
            </label>
            <select
              id="reader-paper-select"
              className="select select-sm"
              aria-label="切换当前阅读文章"
              value={paperId}
              onChange={(event) => navigate(`/p/${projectId}/pdf/${event.target.value}`)}
            >
              {project.documents.map((item, index) => (
                <option key={item.id} value={item.id}>
                  {item.paper_no ?? `P${index + 1}`} · {item.title}
                </option>
              ))}
            </select>
            <div className="reader-paper-nav">
              <button
                type="button"
                className="btn btn-ghost btn-icon"
                aria-label="阅读上一篇"
                disabled={currentPaperIndex === 0}
                onClick={() => openPaper(currentPaperIndex - 1)}
              >
                <Icon name="chevron-left" size={15} />
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-icon"
                aria-label="阅读下一篇"
                disabled={currentPaperIndex >= project.documents.length - 1}
                onClick={() => openPaper(currentPaperIndex + 1)}
              >
                <Icon name="chevron-right" size={15} />
              </button>
            </div>
          </div>

          <div className="reader-page-controls">
            <div className="reader-pill-group" role="group" aria-label="阅读视图">
              <button
                type="button"
                className={`reader-pill-btn${viewMode === "original" ? " is-active" : ""}`}
                aria-pressed={viewMode === "original"}
                onClick={() => switchView("original")}
              >
                原文
              </button>
              <button
                type="button"
                className={`reader-pill-btn${viewMode === "reflow" ? " is-active" : ""}`}
                aria-pressed={viewMode === "reflow"}
                onClick={() => switchView("reflow")}
              >
                重排
              </button>
            </div>

            <div className="reader-pill-group">
              <button
                type="button"
                className="reader-pill-btn"
                aria-label="上一页"
                disabled={pageIndex <= 0}
                onClick={() => goToPage(pageIndex - 1)}
              >
                上一页
              </button>
              <span className="paper-no">
                第 {pageIndex + 1} / {pageCount || "…"} 页
              </span>
              <button
                type="button"
                className="reader-pill-btn"
                aria-label="下一页"
                disabled={pageCount === 0 || pageIndex >= pageCount - 1}
                onClick={() => goToPage(pageIndex + 1)}
              >
                下一页
              </button>
            </div>

            {viewMode === "original" ? (
              <div className="reader-zoom-group">
                <button
                  type="button"
                  className={`btn btn-sm${zoomMode === "fit" ? " is-active" : ""}`}
                  aria-pressed={zoomMode === "fit"}
                  onClick={() => {
                    if (zoomMode === "fit") {
                      setManualZoom(clampManualZoom(effectiveZoom));
                      setZoomMode("manual");
                    } else {
                      setZoomMode("fit");
                    }
                  }}
                >
                  适应宽度
                </button>
                {zoomMode === "manual" ? (
                  <input
                    aria-label="页面缩放"
                    type="range"
                    min={0.5}
                    max={3}
                    step={0.1}
                    value={manualZoom}
                    onChange={(event) => {
                      setZoomMode("manual");
                      setManualZoom(clampManualZoom(Number(event.target.value)));
                    }}
                  />
                ) : null}
                <span className="reader-zoom-value" data-testid="reader-zoom-percent">
                  {Math.round(displayedZoom * 100)}%
                </span>
              </div>
            ) : null}

            <button
              ref={thumbTriggerRef}
              type="button"
              className="btn btn-sm"
              aria-label="页面缩略图"
              onClick={() => setThumbsOpen(true)}
            >
              <Icon name="layout" size={13} />
              <span>缩略图</span>
            </button>

            <button
              type="button"
              className="btn btn-sm"
              aria-label="打开侧聊窗口"
              onClick={() => void handleOpenSideChat()}
            >
              <Icon name="message" size={13} />
              <span>侧聊</span>
            </button>
          </div>
        </header>

        <header className="reader-document-meta">
          <div className="reader-meta-row">
            {currentDocSummary?.paper_no ? <span className="badge mono">{currentDocSummary.paper_no}</span> : null}
            <h1>{documentInfo.data?.title ?? "文献原文"}</h1>
            {annotationItems.length ? (
              <span className="reader-meta-notes-count">{annotationItems.length} 条批注</span>
            ) : null}
          </div>
          <span className="small muted">{(documentInfo.data?.authors ?? []).join(" · ") || "本地文献"}</span>
        </header>

        <div className="reader-alerts">
          {blockedSideChatUrl ? (
            <div className="notice" role="status">
              <span>浏览器拦截了弹窗：</span>
              <a
                className="btn btn-primary btn-sm"
                href={blockedSideChatUrl}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() => setBlockedSideChatUrl(null)}
              >
                在新标签打开侧聊
              </a>
            </div>
          ) : null}
          {manualSwitchHintUrl ? (
            <div className="notice" role="status">
              <span>侧聊标签已打开，请手动切换到已打开的侧聊标签页。</span>
            </div>
          ) : null}
          {documentInfo.isError ? (
            <div className="error-block" role="alert">
              <strong>无法读取文档信息</strong>
              <button type="button" className="btn btn-sm" onClick={() => void documentInfo.refetch()}>
                重试文档信息
              </button>
            </div>
          ) : null}
          {pdf.error && viewMode === "original" ? (
            <div className="error-block" role="alert">
              <span>{pdf.error}</span>
              <button type="button" className="btn btn-sm" onClick={pdf.retry}>
                重试渲染
              </button>
            </div>
          ) : null}
          {pageError?.code === "NOT_PARSED" ? (
            <div className="card-quiet stack" role="status">
              <strong>尚未解析</strong>
              <p className="small" style={{ margin: 0 }}>
                尚未解析：原文可读并可添加批注；解析后才能使用重排、证据与 AI 检索。
              </p>
              <div className="row">
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => startParse.mutate()}
                  disabled={startParse.isPending}
                >
                  {startParse.isPending ? "启动中…" : "解析该文献"}
                </button>
                <Link className="btn btn-sm" to={`/p/${projectId}/tasks`}>
                  查看任务
                </Link>
              </div>
            </div>
          ) : null}
        </div>

        <div className="reader-content">
          {viewMode === "original" ? (
            <section className="reader-original" aria-label="原文视图">
              {pdf.doc ? (
                <OriginalPdfViewer
                  doc={pdf.doc}
                  pageCount={pageCount}
                  pageIndex={pageIndex}
                  zoomMode={zoomMode}
                  manualZoom={manualZoom}
                  pages={pages}
                  focusEvidence={focusEvidence}
                  scrollTo={scrollTo}
                  annotations={annotationItems}
                  currentEvidenceIds={currentEvidenceIds}
                  activeAnnotationId={activeAnnotationId}
                  onSelectAnnotation={handleSelectAnnotation}
                  onSelectEvidence={(evidenceId) => void navigateToEvidence(evidenceId)}
                  onEffectiveZoomChange={(scale) => setEffectiveZoom(scale)}
                  onRequestPageNote={openPageNoteEditor}
                  onCrossPageSelection={() => pushToast("请在同一页内选择", "info")}
                  onPageChange={(index) => {
                    if (index === pageIndexRef.current) return;
                    skipScrollForIndex.current = index;
                    goToPage(index, false);
                  }}
                  onSelection={(next) => {
                    setSelection(next);
                    if (next) setNoteTarget(null);
                  }}
                />
              ) : (
                <p className="small muted">
                  {pdf.error ? "PDF 原文加载失败，请重试。" : "正在加载 PDF 原文…"}
                </p>
              )}
              {focusMissing ? (
                <div className="notice">该引用在本页没有可定位坐标，可能已失效。</div>
              ) : null}
            </section>
          ) : (
            <ReflowErrorBoundary
              resetKey={`${paperId}:${viewMode}`}
              onSwitchToOriginal={() => switchView("original")}
            >
              <ReflowView
                projectId={projectId}
                paperId={paperId}
                pageCount={pageCount}
                parsedPageCount={parsedPageCount}
                pageIndex={pageIndex}
                scrollTo={scrollTo}
                pageQueries={pageQueries}
                reading={reading}
                annotations={annotationItems}
                evidenceMaps={evidenceMaps}
                focusEvidence={focusEvidence}
                activeAnnotationId={activeAnnotationId}
                onPageChange={(index) => {
                  if (index === pageIndexRef.current) return;
                  skipScrollForIndex.current = index;
                  goToPage(index, false);
                }}
                onAnnotationCreated={notifyNoteSaved}
                onSwitchToOriginal={(evidenceId) => switchView("original", evidenceId)}
                onStartParse={() => startParse.mutate()}
                parsePending={startParse.isPending}
                onRequestPageNote={openPageNoteEditor}
                onSelectEvidence={(evidenceId) => void navigateToEvidence(evidenceId)}
              />
            </ReflowErrorBoundary>
          )}
        </div>
      </section>

      {thumbsOpen ? (
        <Dialog
          open={thumbsOpen}
          title="页面缩略图"
          onClose={() => {
            setThumbsOpen(false);
            window.requestAnimationFrame(() => thumbTriggerRef.current?.focus());
          }}
        >
          <PdfThumbnails
            doc={pdf.doc}
            pageCount={pageCount}
            pageIndex={pageIndex}
            annotations={annotationItems}
            onSelectPage={(index) => {
              goToPage(index);
              setThumbsOpen(false);
            }}
          />
        </Dialog>
      ) : null}

      {selection || noteTarget ? (
        <div
          className="reader-selection-menu"
          role={noteTarget ? "region" : "menu"}
          aria-label={noteTarget ? "编辑批注" : "选区操作"}
          style={{ left: menuLeft, top: menuTop }}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              if (noteTarget) {
                closeNoteEditor(true);
              } else {
                setSelection(null);
              }
            }
          }}
        >
          {!noteTarget && selection ? (
            <div className="reader-selection-bar">
              <button
                className="reader-sel-btn"
                role="menuitem"
                type="button"
                onClick={() => void handleAskSelection()}
              >
                <Icon name="sparkles" size={13} />
                <span>问 AI</span>
              </button>
              <span className="reader-sel-divider" aria-hidden="true" />
              <button
                className="reader-sel-btn"
                role="menuitem"
                type="button"
                onClick={(event) => openSelectionNoteEditor(event.currentTarget)}
              >
                <Icon name="pen" size={13} />
                <span>加批注</span>
              </button>
              <span className="reader-sel-divider" aria-hidden="true" />
              <button
                className="reader-sel-btn reader-sel-close"
                type="button"
                aria-label="取消"
                onClick={() => setSelection(null)}
              >
                <Icon name="x" size={13} />
              </button>
            </div>
          ) : noteTarget ? (
            <div className="reader-selection-note-card">
              <div className="reader-selection-note-head">
                <span>{noteTarget.mode === "page" ? `第 ${noteTarget.pageIndex + 1} 页批注` : "添加批注"}</span>
                <button
                  type="button"
                  className="reader-sel-close"
                  aria-label="取消"
                  onClick={() => closeNoteEditor(true)}
                >
                  <Icon name="x" size={13} />
                </button>
              </div>
              {noteTarget.quote ? (
                <p className="reader-selection-excerpt">{noteTarget.quote}</p>
              ) : (
                <p className="reader-selection-excerpt">本页批注（无引文选区，请填写备注）</p>
              )}
              <textarea
                ref={noteTextareaRef}
                className="textarea reader-sel-textarea"
                aria-label="批注内容"
                placeholder={
                  noteTarget.mode === "page"
                    ? "写下对本页内容的理解或批注…"
                    : "写下批注备注（留空也可只保存高亮引文）…"
                }
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
              />
              <div className="reader-selection-note-foot">
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => closeNoteEditor(true)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={saveDisabled}
                  onClick={saveEditorNote}
                >
                  {createNote.isPending ? "保存中…" : "保存"}
                </button>
              </div>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
