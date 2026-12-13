import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useIsMutating, useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { api, ApiError } from "../../api/client";
import type { Annotation, DocumentDetail, PagePayload } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { useUiStore } from "../../stores/ui";
import { MarginNotes } from "./MarginNotes";
import { OriginalPdfViewer, type ReaderSelection } from "./OriginalPdfViewer";
import { evidenceMapForBlocks } from "./evidenceBinding";
import { arrangeReadingPages, type ReaderBlock } from "./readingOrder";
import { pageSourceBadge, UNAVAILABLE_PAGE_MESSAGE } from "./sourceBadges";
import { usePdfDocument } from "./usePdfDocument";
import { useWorkspace } from "../workspace/WorkspaceLayout";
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

export function PdfPage() {
  const { projectId = "", paperId = "" } = useParams();
  const { project } = useWorkspace();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const requestedPageRaw = params.get("page");
  const requestedPage = Number(requestedPageRaw ?? 0);
  const requestedPageIndex = Number.isInteger(requestedPage) && requestedPage >= 0 ? requestedPage : 0;
  const focusEvidence = params.get("evidence");
  const [zoom, setZoom] = useState(1);
  const [scrollTo, setScrollTo] = useState({ index: 0, token: 0 });
  const [selection, setSelection] = useState<ReaderSelection | null>(null);
  const [readerMode, setReaderMode] = useState<"ai" | "notes">("ai");
  const [reflowOpen, setReflowOpen] = useState(false);
  const [reflowPageIndex, setReflowPageIndex] = useState(0);
  const [noteOpen, setNoteOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const reflowRef = useRef<HTMLDialogElement>(null);
  const reflowBodyRef = useRef<HTMLDivElement>(null);
  const reflowPageIndexRef = useRef(0);
  const reflowTriggerRef = useRef<HTMLButtonElement>(null);
  const pageIndexRef = useRef(0);
  const skipScrollForIndex = useRef<number | null>(null);
  const initialScrollDoc = useRef<PDFDocumentProxy | null>(null);
  const lastQueuedProgressPage = useRef<number | null>(null);
  const progressReadyRef = useRef(false);
  const chat = useChat();
  const setDrawerOpen = useUiStore((state) => state.setDrawerOpen);
  const pushToast = useUiStore((state) => state.pushToast);
  const pdf = usePdfDocument(paperId);

  const documentInfo = useQuery({ queryKey: ["document", paperId], queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${paperId}`) });
  const pageCount = documentInfo.data?.page_count || pdf.doc?.numPages || 0;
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
  const reflowPage = Math.min(Math.max(0, reflowPageIndex), Math.max(0, pageCount - 1));
  const reflowStart = reflowOpen ? Math.max(0, reflowPage - PAGE_WINDOW_RADIUS) : -1;
  const reflowEnd = reflowOpen ? Math.min(pageCount - 1, reflowPage + PAGE_WINDOW_RADIUS) : -2;
  const pageQueryOptions = useMemo(
    () => ({
      queries: Array.from({ length: pageCount }, (_, index) => ({
        queryKey: ["page", paperId, index],
        queryFn: () => api.get<PagePayload>(`/api/v1/documents/${paperId}/pages/${index}`),
        retry: false,
        staleTime: PAGE_STALE_TIME,
        enabled: (index >= windowStart && index <= windowEnd) || (reflowOpen && index >= reflowStart && index <= reflowEnd),
      })),
    }),
    [paperId, pageCount, windowStart, windowEnd, reflowOpen, reflowStart, reflowEnd],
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
  const bodyByPage = useMemo(() => new Map(reading.bodyPages.map((item) => [item.pageIndex, item])), [reading]);
  const unavailablePages = useMemo(() => new Set(reading.unavailablePages), [reading]);
  const referenceGroups = useMemo(() => {
    const groups: Array<{ pageIndex: number; blocks: ReaderBlock[] }> = [];
    reading.references.forEach(({ pageIndex: index, block }) => {
      const last = groups[groups.length - 1];
      if (last && last.pageIndex === index) last.blocks.push(block);
      else groups.push({ pageIndex: index, blocks: [block] });
    });
    return groups;
  }, [reading]);
  const auxBlocks = useMemo(() => {
    const map = new Map<string, ReaderBlock[]>();
    reading.auxiliary.forEach(({ pageIndex: index, block }) => map.set(`${index}:${block.id}`, [block]));
    return map;
  }, [reading]);

  const evidenceCache = useRef(new Map<string, EvidenceMapCacheEntry>());
  useEffect(() => {
    evidenceCache.current.clear();
  }, [paperId]);
  const loadedPages = useMemo(() => [...pages.entries()].map(([index, payload]) => ({ pageIndex: index, payload })), [pages]);
  const evidenceMaps = useMemo(
    () => collectEvidenceMaps(paperId, loadedPages, evidenceCache.current),
    [paperId, loadedPages],
  );

  const annotationItems = annotations.data?.items ?? EMPTY_ANNOTATIONS;
  const onAnnotationCreated = useMemo(() => () => void annotations.refetch(), [annotations.refetch]);
  const pageNotes = annotationItems.filter((note) => (note.locator?.page_index ?? 0) === pageIndex);
  const currentEvidenceIds = useMemo(
    () => new Set([...pages.values()].flatMap((payload) => payload.evidence.map((evidence) => evidence.id))),
    [pages],
  );
  const focusMissing = Boolean(
    focusEvidence && currentPage && !currentPage.evidence.some((evidence) => evidence.id === focusEvidence),
  );

  const currentPaperIndex = Math.max(0, project.documents.findIndex((item) => item.id === paperId));
  const openPaper = (index: number) => {
    const next = project.documents[index];
    if (next) navigate(`/p/${projectId}/pdf/${next.id}`);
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
    mutationFn: (body: Record<string, unknown>) => api.post(`/api/v1/documents/${paperId}/annotations`, body),
    onSuccess: () => {
      void annotations.refetch();
      setNoteOpen(false);
      setDraft("");
      setSelection(null);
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

  useEffect(() => {
    if (!reflowOpen) return;
    const dialog = reflowRef.current;
    if (!dialog || dialog.open) return;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    const target = dialog.querySelector<HTMLElement>(`[data-reflow-page="${reflowPageIndexRef.current}"]`);
    if (typeof target?.scrollIntoView === "function") target.scrollIntoView({ block: "start" });
  }, [reflowOpen]);

  const closeReflow = () => {
    const dialog = reflowRef.current;
    if (dialog?.open) {
      dialog.close();
      return;
    }
    setReflowOpen(false);
  };

  useLayoutEffect(() => {
    if (!reflowOpen) return;
    const dialog = reflowRef.current;
    return () => {
      if (dialog?.open) dialog.close();
    };
  }, [reflowOpen]);

  const openReflow = () => {
    const index = Math.min(Math.max(0, pageIndex), Math.max(0, pageCount - 1));
    reflowPageIndexRef.current = index;
    setReflowPageIndex(index);
    setReflowOpen(true);
  };

  const updateReflowVisible = () => {
    const body = reflowBodyRef.current;
    if (!body) return;
    const bodyTop = body.getBoundingClientRect().top;
    let next = reflowPageIndexRef.current;
    for (const section of body.querySelectorAll<HTMLElement>("[data-reflow-page]")) {
      if (section.getBoundingClientRect().bottom > bodyTop + 8) {
        next = Number(section.dataset.reflowPage);
        break;
      }
    }
    if (Number.isInteger(next) && next !== reflowPageIndexRef.current) {
      reflowPageIndexRef.current = next;
      setReflowPageIndex(next);
    }
  };

  const goToPage = (index: number, explicit = true) => {
    const next = Math.max(0, Math.min(Math.max(0, pageCount - 1), index));
    setParams((current) => {
      const updated = new URLSearchParams(current);
      updated.set("page", String(next));
      return updated;
    }, { replace: true });
    if (explicit) setScrollTo((current) => ({ index: next, token: current.token + 1 }));
  };

  const askAboutSelection = async (mode: "explain" | "followup" | "compare") => {
    if (!selection) return;
    const question =
      mode === "explain"
        ? `请解释这段原文：${selection.text}`
        : mode === "compare"
          ? `这段原文与其他论文的观点是否一致？请比较：${selection.text}`
          : `基于这段原文，请回答：${selection.text}`;
    setDrawerOpen(true);
    await chat.ask(question, { projectId, scope: { evidence_ids: selection.evidenceIds, query: selection.text.slice(0, 40) } });
  };

  const menuLeft = selection ? Math.min(Math.max(selection.pointer.x, 12), window.innerWidth - 220) : 0;
  const menuTop = selection ? Math.min(Math.max(selection.pointer.y, 12), window.innerHeight - 220) : 0;

  return (
    <div className="reader-layout">
      <section className="reader-document" aria-label="文献原文">
        <header className="reader-toolbar">
          <div className="reader-paper-control">
            <label htmlFor="reader-paper-select">当前文章</label>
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
            <button
              type="button"
              className="btn btn-ghost btn-icon"
              aria-label="阅读上一篇"
              disabled={currentPaperIndex === 0}
              onClick={() => openPaper(currentPaperIndex - 1)}
            >
              <Icon name="chevron-left" size={16} />
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-icon"
              aria-label="阅读下一篇"
              disabled={currentPaperIndex >= project.documents.length - 1}
              onClick={() => openPaper(currentPaperIndex + 1)}
            >
              <Icon name="chevron-right" size={16} />
            </button>
          </div>
          <div className="reader-page-controls">
            <Link
              className="btn btn-ghost btn-sm"
              to={sessionStorage.getItem("coscience.pdf.return") ?? `/p/${projectId}/overview`}
              onClick={() => sessionStorage.removeItem("coscience.pdf.return")}
            >
              <Icon name="arrow-left" size={14} />
              <span>返回</span>
            </Link>
            <button type="button" className="btn btn-sm" aria-label="上一页" disabled={pageIndex <= 0} onClick={() => goToPage(pageIndex - 1)}>
              上一页
            </button>
            <span className="paper-no">
              第 {pageIndex + 1} / {pageCount || "…"} 页
            </span>
            <button
              type="button"
              className="btn btn-sm"
              aria-label="下一页"
              disabled={pageCount === 0 || pageIndex >= pageCount - 1}
              onClick={() => goToPage(pageIndex + 1)}
            >
              下一页
            </button>
            <input
              aria-label="页面缩放"
              type="range"
              min={0.5}
              max={3}
              step={0.1}
              value={zoom}
              onChange={(event) => setZoom(Number(event.target.value))}
            />
            <button ref={reflowTriggerRef} type="button" className="btn btn-sm" onClick={openReflow}>
              重排（辅助）
            </button>
          </div>
        </header>

        <header className="reader-document-meta">
          <h1>{documentInfo.data?.title ?? "文献原文"}</h1>
          <span className="small muted">{(documentInfo.data?.authors ?? []).join(" · ") || "本地文献"}</span>
        </header>

        <div className="reader-alerts">
          {documentInfo.isError ? (
            <div className="error-block" role="alert">
              <strong>无法读取文档信息</strong>
              <button type="button" className="btn btn-sm" onClick={() => void documentInfo.refetch()}>
                重试文档信息
              </button>
            </div>
          ) : null}
          {pdf.error ? (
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
                当前只能阅读 PDF 原文；页内文本、选区证据与高亮需要先解析该文献。
              </p>
              <div className="row">
                <button type="button" className="btn btn-primary btn-sm" onClick={() => startParse.mutate()} disabled={startParse.isPending}>
                  {startParse.isPending ? "启动中…" : "解析该文献"}
                </button>
                <Link className="btn btn-sm" to={`/p/${projectId}/tasks`}>
                  查看任务
                </Link>
              </div>
            </div>
          ) : null}
        </div>

        <div className="reader-original">
          {pdf.doc ? (
            <OriginalPdfViewer
              doc={pdf.doc}
              pageCount={pageCount}
              pageIndex={pageIndex}
              zoom={zoom}
              pages={pages}
              focusEvidence={focusEvidence}
              scrollTo={scrollTo}
              onFitWidth={(fit) => setZoom((current) => (Math.abs(current - fit) < 0.005 ? current : fit))}
              onPageChange={(index) => {
                if (index === pageIndexRef.current) return;
                skipScrollForIndex.current = index;
                goToPage(index, false);
              }}
              onSelection={(next) => {
                setSelection(next);
                setNoteOpen(false);
              }}
            />
          ) : (
            <p className="small muted">{pdf.error ? "PDF 原文加载失败，请重试。" : "正在加载 PDF 原文…"}</p>
          )}
          {focusMissing ? <div className="notice">该引用在本页没有可定位坐标，可能已失效。</div> : null}
        </div>
      </section>

      <aside className="reader-side" aria-label="阅读辅助">
        <div className="reader-tabs" role="tablist" aria-label="阅读辅助模式">
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "ai"} onClick={() => setReaderMode("ai")}>
            AI
          </button>
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "notes"} onClick={() => setReaderMode("notes")}>
            批注
          </button>
        </div>
        {readerMode === "notes" ? (
          <section className="reader-notes" aria-label="当前文档批注">
            {pageNotes.length ? (
              pageNotes.map((note) => (
                <article className="margin-note" key={note.id}>
                  <p>{note.comment}</p>
                  {note.evidence_id && !currentEvidenceIds.has(note.evidence_id) ? <span className="tiny muted">基于旧解析</span> : null}
                  <button className="btn btn-ghost btn-sm" type="button" onClick={() => goToPage(note.locator?.page_index ?? 0)}>
                    第 {(note.locator?.page_index ?? 0) + 1} 页
                  </button>
                </article>
              ))
            ) : (
              <p className="small muted">本页还没有批注。</p>
            )}
          </section>
        ) : (
          <section className="reader-chat-view" aria-label="选中文字问答">
            <div className="reader-quote">
              <strong>当前引用的正文</strong>
              <blockquote>{selection?.text ?? "尚未选择正文。请先在主区 PDF 上选中一句话。"}</blockquote>
            </div>
            <div className="reader-chat-actions">
              <button className="btn btn-primary btn-sm" type="button" disabled={!selection} onClick={() => void askAboutSelection("explain")}>
                解释
              </button>
              <button className="btn btn-sm" type="button" disabled={!selection} onClick={() => void askAboutSelection("followup")}>
                追问
              </button>
              <button className="btn btn-sm" type="button" disabled={!selection} onClick={() => void askAboutSelection("compare")}>
                比较
              </button>
            </div>
          </section>
        )}
      </aside>

      {selection ? (
        <div className="reader-selection-menu" role="menu" style={{ left: menuLeft, top: menuTop }}>
          <button role="menuitem" type="button" onClick={() => void askAboutSelection("explain")}>
            问 AI
          </button>
          <button
            role="menuitem"
            type="button"
            disabled={!selection.blockId && selection.evidenceIds.length === 0}
            onClick={() => setNoteOpen(true)}
          >
            加批注
          </button>
          {noteOpen ? <textarea aria-label="批注内容" value={draft} onChange={(event) => setDraft(event.target.value)} /> : null}
          {noteOpen ? (
            <button
              type="button"
              disabled={!draft.trim() || createNote.isPending}
              onClick={() =>
                createNote.mutate({
                  evidence_id: selection.evidenceIds[0] ?? null,
                  kind: "support",
                  comment: draft.trim(),
                  quote: selection.text,
                  locator: { page_index: selection.pageIndex, block_id: selection.blockId, evidence_ids: selection.evidenceIds },
                })
              }
            >
              保存
            </button>
          ) : null}
          <button
            type="button"
            onClick={() => {
              setSelection(null);
              setNoteOpen(false);
            }}
          >
            取消
          </button>
        </div>
      ) : null}

      {reflowOpen ? (
        <dialog
          ref={reflowRef}
          className="reader-reflow"
          aria-label="重排（辅助，非原文）"
          onCancel={(event) => {
            event.preventDefault();
            closeReflow();
          }}
          onClose={() => setReflowOpen(false)}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              closeReflow();
            }
          }}
        >
          <header className="reader-reflow-head">
            <h2>重排（辅助，非原文）</h2>
            <button type="button" className="btn btn-sm" onClick={closeReflow} aria-label="关闭重排">
              关闭
            </button>
          </header>
          <div className="reader-reflow-body" ref={reflowBodyRef} onScroll={updateReflowVisible}>
            {pageCount === 0 ? <p className="small muted">正在读取页内文本…</p> : null}
            {pageQueries.map((query, index) => {
              const bodyPage = bodyByPage.get(index);
              const unavailable = unavailablePages.has(index);
              const sourceBadge = query.data ? pageSourceBadge(query.data.text_source) : null;
              return (
                <section className="reader-reflow-page" data-reflow-page={index} key={index}>
                  <div className="reader-page-label" aria-label={`重排第 ${index + 1} 页`}>
                    <span>第 {index + 1} 页</span>
                    {sourceBadge ? (
                      <span className={`reader-source-badge reader-source-badge-${sourceBadge.tone}`} title={sourceBadge.title}>
                        {sourceBadge.label}
                      </span>
                    ) : null}
                  </div>
                  {query.data ? (
                    <>
                      {query.isRefetchError ? (
                        <div className="notice" role="status">
                          本页刷新失败，正在显示缓存内容。
                          <button type="button" className="btn btn-sm" onClick={() => void query.refetch()}>
                            重试本页
                          </button>
                        </div>
                      ) : null}
                      {unavailable ? (
                        <p className="reader-unavailable" role="status">
                          {UNAVAILABLE_PAGE_MESSAGE}
                        </p>
                      ) : null}
                      {bodyPage && bodyPage.blocks.length ? (
                        <MarginNotes
                          projectId={projectId}
                          paperId={paperId}
                          pageIndex={index}
                          blocks={bodyPage.blocks}
                          annotations={annotationItems}
                          evidenceByBlock={evidenceMaps.get(index) ?? new Map()}
                          onCreated={onAnnotationCreated}
                        />
                      ) : unavailable ? null : (
                        <p className="small muted">暂无页内文本。</p>
                      )}
                    </>
                  ) : query.isError ? (
                    <div className="error-block" role="alert">
                      {query.error instanceof Error ? query.error.message : "页面读取失败"}
                      <button type="button" className="btn btn-sm" onClick={() => void query.refetch()}>
                        重试本页
                      </button>
                    </div>
                  ) : query.isFetching ? (
                    <p className="small muted">正在读取第 {index + 1} 页…</p>
                  ) : (
                    <p className="small muted">滚动到此处后加载第 {index + 1} 页…</p>
                  )}
                </section>
              );
            })}

            {reading.auxiliary.length ? (
              <details className="reader-administrative">
                <summary>出版与作者信息（{reading.auxiliary.length}）</summary>
                {reading.auxiliary.map(({ pageIndex: auxiliaryPage, block }, index, all) => {
                  const previous = all[index - 1];
                  const heading = !previous || previous.pageIndex !== auxiliaryPage ? `来源：第 ${auxiliaryPage + 1} 页` : null;
                  const key = `${auxiliaryPage}:${block.id}`;
                  return (
                    <MarginNotes
                      key={key}
                      heading={heading}
                      projectId={projectId}
                      paperId={paperId}
                      pageIndex={auxiliaryPage}
                      blocks={auxBlocks.get(key) ?? [block]}
                      annotations={annotationItems}
                      evidenceByBlock={evidenceMaps.get(auxiliaryPage) ?? new Map()}
                      onCreated={onAnnotationCreated}
                    />
                  );
                })}
              </details>
            ) : null}

            {referenceGroups.length ? (
              <details className="reader-references">
                <summary>参考文献与附录（{reading.references.length}）</summary>
                {referenceGroups.map((group) => (
                  <MarginNotes
                    key={`references-${group.pageIndex}`}
                    heading={`来源：第 ${group.pageIndex + 1} 页`}
                    projectId={projectId}
                    paperId={paperId}
                    pageIndex={group.pageIndex}
                    blocks={group.blocks}
                    annotations={annotationItems}
                    evidenceByBlock={evidenceMaps.get(group.pageIndex) ?? new Map()}
                    onCreated={onAnnotationCreated}
                  />
                ))}
              </details>
            ) : null}
          </div>
        </dialog>
      ) : null}
    </div>
  );
}
