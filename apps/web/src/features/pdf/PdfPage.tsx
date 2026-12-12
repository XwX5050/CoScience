import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueries, useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import type { PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import { api, ApiError } from "../../api/client";
import { apiUrl, authHeaders } from "../../api/runtime";
import type { Annotation, DocumentDetail, PagePayload } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { useUiStore } from "../../stores/ui";
import { buildPdfDocumentOptions, describePdfLoadError } from "./pdfDocument";
import { MarginNotes } from "./MarginNotes";
import { arrangeReadingPages, type ReaderBlock } from "./readingOrder";
import { pageSourceBadge, UNAVAILABLE_PAGE_MESSAGE } from "./sourceBadges";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import "./reader.css";

interface Selection {
  text: string;
  evidenceIds: string[];
}

const PAGE_WINDOW_RADIUS = 1;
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
  const map = new Map<string, string>();
  payload.blocks.forEach((block) => {
    const match = payload.evidence.find((evidence) => evidence.quote.trim() === block.text.trim());
    if (match) map.set(block.id, match.id);
  });
  return map;
}

function toReaderBlock(block: PagePayload["blocks"][number]): ReaderBlock {
  return { id: block.id, text: block.text, section: block.section, blockType: block.block_type ?? null };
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

export function PdfPage() {
  const { projectId = "", paperId = "" } = useParams();
  const { project } = useWorkspace();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const requestedPageRaw = params.get("page");
  const requestedPage = Number(requestedPageRaw ?? 0);
  const requestedPageIndex = Number.isInteger(requestedPage) && requestedPage >= 0 ? requestedPage : 0;
  const focusEvidence = params.get("evidence");
  const scrollRef = useRef<HTMLElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const overlayRef = useRef<HTMLDivElement>(null);
  const pdfDocRef = useRef<PDFDocumentProxy | null>(null);
  const observedUrlPage = useRef<number | null>(null);
  const lastScrollKey = useRef("");
  const positionedNavigationKey = useRef("");
  const deepLinkGuardPage = useRef<number | null>(null);
  const deepLinkGuardNavigationKey = useRef("");
  const deepLinkOperationId = useRef(0);
  const deepLinkCleanup = useRef<(() => void) | null>(null);
  const pendingObservedPage = useRef<number | null>(null);
  const targetScrollTop = useRef(0);
  const pageIndexRef = useRef(0);
  const setParamsRef = useRef(setParams);
  setParamsRef.current = setParams;
  const deepLinkScrolledAt = useRef(0);
  const deepLinkScrolling = useRef(false);
  const [pdfDocVersion, setPdfDocVersion] = useState(0);
  const [scale, setScale] = useState(1.2);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [readerMode, setReaderMode] = useState<"pdf" | "chat">("pdf");
  const [pdfError, setPdfError] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);
  const chat = useChat();
  const setDrawerOpen = useUiStore((state) => state.setDrawerOpen);
  const pushToast = useUiStore((state) => state.pushToast);

  const documentInfo = useQuery({ queryKey: ["document", paperId], queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${paperId}`) });
  const pageCount = documentInfo.data?.page_count ?? 0;
  const pageIndex = pageCount > 0 ? Math.min(requestedPageIndex, pageCount - 1) : 0;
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
  const page = pageQueries[pageIndex];
  const targetPageUpdatedAt = pageQueries[pageIndex]?.dataUpdatedAt ?? 0;

  const annotations = useQuery({
    queryKey: ["annotations", projectId, paperId],
    queryFn: () => api.get<{ items: Annotation[] }>(`/api/v1/projects/${projectId}/annotations?document_id=${paperId}`),
  });

  const loadedPagesKey = pageQueries.map((query) => `${query.data?.page_index ?? "-"}:${query.dataUpdatedAt}`).join("|");
  const loadedPages = useMemo(
    () => pageQueries.flatMap((query, index) => (query.data ? [{ pageIndex: index, payload: query.data }] : [])),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [paperId, loadedPagesKey],
  );
  const reading = useMemo(
    () =>
      arrangeReadingPages(
        loadedPages.map(({ pageIndex: index, payload }) => ({
          pageIndex: index,
          blocks: payload.blocks.map(toReaderBlock),
          textSource: payload.text_source,
        })),
      ),
    [loadedPages],
  );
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
  const evidenceMaps = useMemo(
    () => collectEvidenceMaps(paperId, loadedPages, evidenceCache.current),
    [paperId, loadedPages],
  );

  const annotationItems = annotations.data?.items ?? EMPTY_ANNOTATIONS;
  const onAnnotationCreated = useCallback(() => {
    void annotations.refetch();
  }, [annotations.refetch]);

  const pageError = page?.error instanceof ApiError ? page.error : null;
  const currentPaperIndex = Math.max(0, project.documents.findIndex((item) => item.id === paperId));
  const openPaper = (index: number) => {
    const next = project.documents[index];
    if (next) navigate(`/p/${projectId}/pdf/${next.id}`);
  };

  const startParse = useMutation({
    mutationFn: () => api.post(`/api/v1/documents/${paperId}/reprocess`, { stage: "parse" }),
    onSuccess: () => pushToast("已启动解析，完成后本页文本与证据会可用", "info"),
    onError: (error) => pushToast(error instanceof Error ? error.message : "启动解析失败", "error"),
  });
  const { mutate: saveProgress } = useMutation({
    mutationFn: (index: number) => api.put(`/api/v1/documents/${paperId}/progress`, { page_index: index }),
    scope: { id: `reader-progress-${paperId}` },
    onError: (error) => pushToast(error instanceof Error ? `阅读进度保存失败：${error.message}` : "阅读进度保存失败", "error"),
  });

  const navigationKey = `${paperId}:${pageIndex}:${focusEvidence ?? ""}`;
  const positionKey =
    positionedNavigationKey.current === navigationKey ? navigationKey : `${navigationKey}:${targetPageUpdatedAt}`;
  if (lastScrollKey.current !== positionKey) deepLinkScrolling.current = true;

  const applyObservedPage = (next: number) => {
    if (!Number.isInteger(next) || next === pageIndexRef.current) return;
    observedUrlPage.current = next;
    setParamsRef.current((current) => {
      const nextParams = new URLSearchParams(current);
      nextParams.set("page", String(next));
      return nextParams;
    }, { replace: true });
  };

  const cancelDeepLinkGuard = () => {
    deepLinkOperationId.current += 1;
    deepLinkCleanup.current?.();
    deepLinkCleanup.current = null;
    deepLinkGuardPage.current = null;
    deepLinkGuardNavigationKey.current = "";
    pendingObservedPage.current = null;
  };

  const finishDeepLinkGuard = (operation: number) => {
    if (deepLinkOperationId.current !== operation) return;
    deepLinkGuardPage.current = null;
    deepLinkCleanup.current?.();
    deepLinkCleanup.current = null;
    const pending = pendingObservedPage.current;
    pendingObservedPage.current = null;
    const currentTop = scrollRef.current?.scrollTop ?? 0;
    if (pending !== null && Math.abs(currentTop - targetScrollTop.current) > 1) {
      applyObservedPage(pending);
    }
  };

  const startDeepLinkGuard = (targetPage: number, key: string) => {
    deepLinkOperationId.current += 1;
    const operation = deepLinkOperationId.current;
    deepLinkCleanup.current?.();
    deepLinkCleanup.current = null;
    deepLinkGuardPage.current = targetPage;
    if (deepLinkGuardNavigationKey.current !== key) {
      pendingObservedPage.current = null;
      deepLinkGuardNavigationKey.current = key;
    }
    return operation;
  };

  const attachScrollCompletion = (operation: number) => {
    const root = scrollRef.current;
    let timer = 0;
    const finish = () => finishDeepLinkGuard(operation);
    const cleanup = () => {
      window.clearTimeout(timer);
      root?.removeEventListener("scroll", onScroll);
      root?.removeEventListener("scrollend", onEnd);
      if (deepLinkCleanup.current === cleanup) deepLinkCleanup.current = null;
    };
    const onScroll = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(finish, 100);
    };
    const onEnd = () => finish();
    if (root) {
      root.addEventListener("scroll", onScroll);
      root.addEventListener("scrollend", onEnd);
    }
    timer = window.setTimeout(finish, 100);
    deepLinkCleanup.current = cleanup;
  };

  useEffect(() => {
    observedUrlPage.current = null;
    lastScrollKey.current = "";
    positionedNavigationKey.current = "";
    deepLinkScrolledAt.current = 0;
    deepLinkScrolling.current = true;
    cancelDeepLinkGuard();
  }, [paperId]);

  useEffect(() => () => {
    deepLinkOperationId.current += 1;
    deepLinkCleanup.current?.();
    deepLinkCleanup.current = null;
    deepLinkGuardPage.current = null;
    pendingObservedPage.current = null;
  }, []);

  useEffect(() => {
    if (!documentInfo.isSuccess || pageCount === 0) return;
    const timer = window.setTimeout(() => saveProgress(pageIndex), 300);
    return () => window.clearTimeout(timer);
  }, [documentInfo.isSuccess, pageCount, paperId, pageIndex, saveProgress]);

  useEffect(() => {
    if (!documentInfo.isSuccess || pageCount === 0 || requestedPageRaw === null) return;
    const normalized = String(pageIndex);
    if (requestedPageRaw === normalized) return;
    const next = new URLSearchParams(params);
    next.set("page", normalized);
    setParamsRef.current(next, { replace: true });
  }, [documentInfo.isSuccess, pageCount, pageIndex, params, requestedPageRaw]);

  useEffect(() => {
    let cancelled = false;
    setPdfError(null);
    const canvas = canvasRef.current;
    if (canvas) canvas.getContext("2d")?.clearRect(0, 0, canvas.width, canvas.height);

    (async () => {
      try {
        const pdfjs = await import("pdfjs-dist");
        const workerUrl = (await import("pdfjs-dist/build/pdf.worker.min.mjs?url")).default;
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
        const options = buildPdfDocumentOptions(apiUrl(`/api/v1/documents/${paperId}/file`), authHeaders());
        const doc = await pdfjs.getDocument(options).promise;
        if (cancelled) {
          await doc.destroy();
          return;
        }
        pdfDocRef.current = doc;
        setPdfDocVersion((value) => value + 1);
      } catch (error) {
        if (cancelled) return;
        setPdfError(describePdfLoadError(error));
      }
    })();

    return () => {
      cancelled = true;
      const doc = pdfDocRef.current;
      pdfDocRef.current = null;
      if (doc) void doc.destroy();
    };
  }, [paperId, retryToken]);

  useEffect(() => {
    if (readerMode !== "pdf") return;
    const doc = pdfDocRef.current;
    if (!doc) return;
    let cancelled = false;
    let renderTask: RenderTask | null = null;
    setPdfError(null);

    (async () => {
      try {
        const pdfPage = await doc.getPage(pageIndex + 1);
        if (cancelled || pdfDocRef.current !== doc) return;
        const viewport = pdfPage.getViewport({ scale });
        const canvas = canvasRef.current;
        if (!canvas) return;
        const context = canvas.getContext("2d");
        if (!context) return;
        canvas.width = Math.floor(viewport.width);
        canvas.height = Math.floor(viewport.height);
        renderTask = pdfPage.render({ canvasContext: context, viewport });
        await renderTask.promise;
      } catch (error) {
        if (cancelled || pdfDocRef.current !== doc) return;
        if (error instanceof Error && error.name === "RenderingCancelledException") return;
        setPdfError(describePdfLoadError(error));
      }
    })();

    return () => {
      cancelled = true;
      renderTask?.cancel();
    };
  }, [pageIndex, scale, pdfDocVersion, retryToken, readerMode]);

  useEffect(() => {
    const root = scrollRef.current;
    if (!root || pageCount === 0) return;
    const observer = new IntersectionObserver((entries) => {
      if (deepLinkScrolling.current) return;
      const fresh = entries.filter((entry) => entry.isIntersecting && entry.time > deepLinkScrolledAt.current);
      const visible = fresh.sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
      if (!visible) return;
      const next = Number((visible.target as HTMLElement).dataset.pageIndex);
      const guardPage = deepLinkGuardPage.current;
      if (guardPage !== null) {
        if (next === guardPage) {
          pendingObservedPage.current = null;
        } else {
          pendingObservedPage.current = next;
        }
        return;
      }
      applyObservedPage(next);
    }, { root, rootMargin: "-15% 0px -65% 0px", threshold: 0 });
    root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [paperId, pageCount]);

  useEffect(() => {
    const key =
      positionedNavigationKey.current === navigationKey ? navigationKey : `${navigationKey}:${targetPageUpdatedAt}`;
    if (lastScrollKey.current === key) {
      deepLinkScrolling.current = false;
      return;
    }
    const target = scrollRef.current?.querySelector<HTMLElement>(`[data-page-index="${pageIndex}"]`);
    if (!target) return;
    lastScrollKey.current = key;
    deepLinkScrolling.current = false;
    if (observedUrlPage.current === pageIndex) {
      observedUrlPage.current = null;
      positionedNavigationKey.current = navigationKey;
      lastScrollKey.current = navigationKey;
      cancelDeepLinkGuard();
      return;
    }
    observedUrlPage.current = null;
    deepLinkScrolledAt.current = performance.now();
    const root = scrollRef.current;
    const scrollMarginTop = root
      ? Number.parseFloat(window.getComputedStyle(target).scrollMarginTop) || 0
      : 0;
    const desiredTop = root
      ? root.scrollTop + target.getBoundingClientRect().top - root.getBoundingClientRect().top - scrollMarginTop
      : 0;
    const maxTop = root ? Math.max(0, root.scrollHeight - root.clientHeight) : 0;
    targetScrollTop.current = Math.min(Math.max(desiredTop, 0), maxTop);
    const operation = startDeepLinkGuard(pageIndex, navigationKey);
    const scrollResult = target.scrollIntoView({ block: "start" }) as unknown;
    if (scrollResult && typeof (scrollResult as PromiseLike<unknown>).then === "function") {
      const settle = () => finishDeepLinkGuard(operation);
      void Promise.resolve(scrollResult).then(settle, settle);
    } else {
      attachScrollCompletion(operation);
    }
    if (targetPageUpdatedAt > 0) {
      positionedNavigationKey.current = navigationKey;
      lastScrollKey.current = navigationKey;
    }
  }, [navigationKey, pageIndex, targetPageUpdatedAt, pageCount]);

  const focusedRect = useMemo(() => {
    if (!focusEvidence) return null;
    return page?.data?.evidence.find((evidence) => evidence.id === focusEvidence)?.bbox ?? null;
  }, [focusEvidence, page]);

  const onMouseUp = () => {
    const current = window.getSelection();
    if (!current || current.isCollapsed) {
      setSelection(null);
      return;
    }
    const text = current.toString().trim();
    if (!text) {
      setSelection(null);
      return;
    }
    const range = current.getRangeAt(0);
    const ids = new Set<string>();
    overlayRef.current?.querySelectorAll<HTMLElement>("[data-evidence-id]").forEach((element) => {
      if (range.intersectsNode(element) && element.dataset.evidenceId) ids.add(element.dataset.evidenceId);
    });
    setSelection({ text, evidenceIds: [...ids] });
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

  return (
    <div className="reader-layout">
      <section className="reader-document" aria-label="解析后的正文" ref={scrollRef} tabIndex={0}>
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
            <span className="paper-no">第 {pageIndex + 1} 页</span>
            <label className="small row" style={{ gap: 6 }}>
              <span className="sr-only">缩放</span>
              <input
                type="range"
                min={0.8}
                max={2.4}
                step={0.1}
                value={scale}
                onChange={(event) => setScale(Number(event.target.value))}
                aria-label="页面缩放"
              />
            </label>
          </div>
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
          {pdfError ? (
            <div className="error-block" role="alert">
              <span>{pdfError}</span>
              <button type="button" className="btn btn-sm" onClick={() => setRetryToken((value) => value + 1)}>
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

        <article className="reader-article">
          <div className="reader-article-core">
            <div className="reader-article-kicker">RESEARCH ARTICLE</div>
            <h1>{documentInfo.data?.title ?? "文献原文"}</h1>
            <div className="reader-authors">
              <span>{(documentInfo.data?.authors ?? []).join(" · ") || "本地文献"}</span>
              <span className="mono">第 {pageIndex + 1} 页</span>
            </div>

            {documentInfo.isLoading ? <p className="small muted">正在读取文档…</p> : null}
            {!documentInfo.isLoading && !documentInfo.isError && pageCount === 0 ? <p className="small muted">暂无页内文本。</p> : null}

            {pageQueries.map((query, index) => {
              const bodyPage = bodyByPage.get(index);
              const deferred = index > 1;
              const placeholder = !query.data && !query.isError && !query.isFetching;
              const sourceBadge = query.data ? pageSourceBadge(query.data.text_source) : null;
              const unavailable = unavailablePages.has(index);
              return (
                <section
                  className={`reader-page-continuous${deferred ? " reader-page-deferred" : ""}`}
                  data-page-index={index}
                  data-page-placeholder={placeholder ? index : undefined}
                  key={index}
                  style={deferred ? { contentVisibility: "auto", containIntrinsicSize: "auto 900px" } : undefined}
                >
                  <div className="reader-page-label" aria-label={`第 ${index + 1} 页`}>
                    <span>第 {index + 1} 页</span>
                    {sourceBadge ? (
                      <span className={`reader-source-badge reader-source-badge-${sourceBadge.tone}`} title={sourceBadge.title}>
                        {sourceBadge.label}
                      </span>
                    ) : null}
                  </div>
                  {query.data ? (
                    <>
                      {query.isError || query.isRefetchError ? (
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
                    <p className="small muted reader-page-placeholder">滚动到此处后加载第 {index + 1} 页…</p>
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
        </article>
      </section>

      <aside className="reader-side" aria-label="阅读辅助">
        <div className="reader-tabs" role="tablist" aria-label="阅读辅助模式">
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "pdf"} onClick={() => setReaderMode("pdf")}>
            PDF
          </button>
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "chat"} onClick={() => setReaderMode("chat")}>
            AI
          </button>
        </div>
        {readerMode === "pdf" ? (
          <section className="reader-pdf-view" aria-label="PDF 原文">
            <div className="pdf-meta">
              <span>
                P{pageIndex + 1} / {pageCount || "…"}
              </span>
            </div>
            <div className="pdf-stage" onMouseUp={onMouseUp}>
              <div className="pdf-canvas-wrap">
                <canvas ref={canvasRef} aria-label={`${page?.data?.text ? "PDF 页面" : "PDF 页面（无文本层）"}`} />
                <div ref={overlayRef} className="selection-overlay" aria-hidden="false">
                  {page?.data?.blocks.map((block) => {
                    const [x0, y0, x1, y1] = block.bbox;
                    return (
                      <div
                        key={block.id}
                        className="selectable-block"
                        data-block-type={block.block_type ?? undefined}
                        data-evidence-id={evidenceMaps.get(pageIndex)?.get(block.id) ?? ""}
                        style={{
                          left: `${x0 * 100}%`,
                          top: `${y0 * 100}%`,
                          width: `${(x1 - x0) * 100}%`,
                          height: `${(y1 - y0) * 100}%`,
                          fontSize: `${Math.max(6, (y1 - y0) * 900)}px`,
                        }}
                      >
                        {block.text}
                      </div>
                    );
                  })}
                  {page?.data?.evidence.map((evidence) => {
                    const [x0, y0, x1, y1] = evidence.bbox;
                    const active = evidence.id === focusEvidence;
                    return (
                      <div
                        key={`hl-${evidence.id}`}
                        className={`highlight${active ? " is-active" : ""}`}
                        style={{
                          left: `${x0 * 100}%`,
                          top: `${y0 * 100}%`,
                          width: `${(x1 - x0) * 100}%`,
                          height: `${(y1 - y0) * 100}%`,
                          background: active ? "rgba(37, 99, 235, 0.22)" : "rgba(37, 99, 235, 0.035)",
                          outline: active ? "1.5px solid rgba(37, 99, 235, 0.72)" : "none",
                        }}
                        data-testid={active ? "evidence-highlight" : undefined}
                      />
                    );
                  })}
                </div>
              </div>
              {focusedRect ? null : focusEvidence ? <div className="notice">该引用在本页没有可定位坐标，可能已失效。</div> : null}
            </div>
          </section>
        ) : (
          <section className="reader-chat-view" aria-label="选中文字问答">
            <div className="reader-quote">
              <strong>当前引用的正文</strong>
              <blockquote>{selection?.text ?? "尚未选择正文。请先在中间文章中选中一句话。"}</blockquote>
            </div>
            <div className="reader-chat-empty">回答只针对当前选中的句子和当前项目文献。</div>
            <div className="reader-chat-actions">
              <button type="button" className="btn btn-primary btn-sm" disabled={!selection} onClick={() => void askAboutSelection("explain")}>
                解释
              </button>
              <button type="button" className="btn btn-sm" disabled={!selection} onClick={() => void askAboutSelection("followup")}>
                追问
              </button>
              <button type="button" className="btn btn-sm" disabled={!selection} onClick={() => void askAboutSelection("compare")}>
                比较
              </button>
            </div>
          </section>
        )}
      </aside>
    </div>
  );
}
