import { useEffect, useMemo, useRef } from "react";
import { ApiError } from "../../api/client";
import type { Annotation, PagePayload } from "../../api/types";
import { MarginNotes } from "./MarginNotes";
import { pageSourceBadge, UNAVAILABLE_PAGE_MESSAGE } from "./sourceBadges";
import type { ReaderBlock, ReadingArrangement } from "./readingOrder";

export interface ReflowPageQueryLike {
  data?: PagePayload;
  isError: boolean;
  isFetching: boolean;
  isRefetchError: boolean;
  error: unknown;
  refetch: () => Promise<unknown>;
}

interface Props {
  projectId: string;
  paperId: string;
  pageCount: number;
  parsedPageCount: number;
  pageIndex: number;
  scrollTo: { index: number; token: number };
  pageQueries: ReflowPageQueryLike[];
  reading: ReadingArrangement;
  annotations: Annotation[];
  evidenceMaps: Map<number, Map<string, string>>;
  focusEvidence: string | null;
  activeAnnotationId: string | null;
  onPageChange: (index: number) => void;
  onAnnotationCreated: (annotation: Annotation, requestedEvidenceId: string | null) => void;
  onSwitchToOriginal: (evidenceId?: string | null) => void;
  onStartParse: () => void;
  parsePending: boolean;
  onRequestPageNote: (pageIndex: number, trigger: HTMLElement) => void;
  onSelectEvidence: (evidenceId: string) => void;
}

function validPageIndex(note: Annotation): number | null {
  const raw = note.locator?.page_index;
  return typeof raw === "number" && Number.isInteger(raw) && raw >= 0 ? raw : null;
}

export function ReflowView({
  projectId,
  paperId,
  pageCount,
  parsedPageCount,
  pageIndex,
  scrollTo,
  pageQueries,
  reading,
  annotations,
  evidenceMaps,
  focusEvidence,
  activeAnnotationId,
  onPageChange,
  onAnnotationCreated,
  onSwitchToOriginal,
  onStartParse,
  parsePending,
  onRequestPageNote,
  onSelectEvidence,
}: Props) {
  const bodyRef = useRef<HTMLDivElement>(null);
  const lastScrollToken = useRef(0);
  const onPageChangeRef = useRef(onPageChange);
  onPageChangeRef.current = onPageChange;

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

  const { documentAnnotations, annotationsByPage } = useMemo(() => {
    const docNotes: Annotation[] = [];
    const byPage = new Map<number, Annotation[]>();
    annotations.forEach((note) => {
      const idx = validPageIndex(note);
      if (idx === null) {
        docNotes.push(note);
        return;
      }
      const targetPage = pageCount > 0 ? Math.min(idx, pageCount - 1) : idx;
      const list = byPage.get(targetPage);
      if (list) list.push(note);
      else byPage.set(targetPage, [note]);
    });
    return { documentAnnotations: docNotes, annotationsByPage: byPage };
  }, [annotations, pageCount]);

  const focusEvidenceMatch = useMemo(() => {
    if (!focusEvidence) return { found: false, blockId: null as string | null };
    const payload = pageQueries[pageIndex]?.data;
    const evidence = payload?.evidence.find((item) => item.id === focusEvidence);
    if (!evidence?.block_id) return { found: false, blockId: null };
    const bodyPage = bodyByPage.get(pageIndex);
    const inBody = Boolean(bodyPage?.blocks.some((block) => block.id === evidence.block_id));
    const inAux = reading.auxiliary.some(
      (item) => item.pageIndex === pageIndex && item.block.id === evidence.block_id,
    );
    const inRef = reading.references.some(
      (item) => item.pageIndex === pageIndex && item.block.id === evidence.block_id,
    );
    return { found: inBody || inAux || inRef, blockId: evidence.block_id };
  }, [bodyByPage, focusEvidence, pageIndex, pageQueries, reading]);

  useEffect(() => {
    const root = bodyRef.current;
    if (!root) return;
    if (scrollTo.token === lastScrollToken.current) return;
    lastScrollToken.current = scrollTo.token;
    const target = root.querySelector<HTMLElement>(`[data-reflow-page="${scrollTo.index}"]`);
    if (typeof target?.scrollIntoView === "function") target.scrollIntoView({ block: "start" });
  }, [scrollTo]);

  useEffect(() => {
    if (!focusEvidenceMatch.found || !focusEvidenceMatch.blockId) return;
    const el = bodyRef.current?.querySelector<HTMLElement>(`[data-block-id="${focusEvidenceMatch.blockId}"]`);
    if (typeof el?.scrollIntoView === "function") el.scrollIntoView({ block: "center" });
  }, [focusEvidenceMatch]);

  const handleScroll = () => {
    const body = bodyRef.current;
    if (!body) return;
    const bodyTop = body.getBoundingClientRect().top;
    for (const section of body.querySelectorAll<HTMLElement>("[data-reflow-page]")) {
      if (section.getBoundingClientRect().bottom > bodyTop + 12) {
        const next = Number(section.dataset.reflowPage);
        if (Number.isInteger(next) && next !== pageIndex) {
          onPageChangeRef.current(next);
        }
        break;
      }
    }
  };

  return (
    <section
      className="reader-reflow-view"
      aria-label="重排视图"
      data-view="reflow"
      ref={bodyRef}
      onScroll={handleScroll}
    >
      {focusEvidence && pageQueries[pageIndex]?.data && !focusEvidenceMatch.found ? (
        <div className="notice reader-reflow-notice" role="status">
          <span>该引用在本视图没有可定位段落</span>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => onSwitchToOriginal(focusEvidence)}
          >
            在原文中定位
          </button>
        </div>
      ) : null}

      {documentAnnotations.length ? (
        <section className="reader-doc-annotations" aria-label="文档级批注">
          <div className="reader-doc-annotations-head">
            <h2>文档级批注</h2>
            <span className="badge">{documentAnnotations.length} 条</span>
          </div>
          <div className="reader-doc-annotations-list">
            {documentAnnotations.map((note) => (
              <article
                key={note.id}
                className={`pdf-margin-card${note.id === activeAnnotationId ? " is-active" : ""}`}
              >
                <div className="pdf-margin-card-head">
                  <span className="pdf-margin-kind">我的批注</span>
                  <span className="badge">文档级</span>
                  {note.evidence_id ? (
                    <button
                      type="button"
                      className="pdf-margin-page-btn"
                      onClick={() => onSelectEvidence(note.evidence_id!)}
                    >
                      关联证据
                    </button>
                  ) : null}
                </div>
                {note.quote ? (
                  <blockquote className="pdf-margin-quote">{note.quote}</blockquote>
                ) : (
                  <p className="pdf-margin-quote-empty">文档级批注</p>
                )}
                {note.comment ? <p className="pdf-margin-body">{note.comment}</p> : null}
              </article>
            ))}
          </div>
        </section>
      ) : null}

      {pageCount === 0 ? <p className="small muted">正在读取页内文本…</p> : null}

      {Array.from({ length: pageCount }, (_, index) => {
        const query = pageQueries[index];
        const bodyPage = bodyByPage.get(index);
        const unavailable = unavailablePages.has(index);
        const sourceBadge = query?.data ? pageSourceBadge(query.data.text_source) : null;
        const pageNotes = annotationsByPage.get(index) ?? [];
        const evidenceMap = evidenceMaps.get(index) ?? new Map<string, string>();
        const renderedBlockIds = new Set((bodyPage?.blocks ?? []).map((b) => b.id));
        const otherNotes = pageNotes.filter((note) => {
          const bid = note.locator?.block_id;
          if (bid && renderedBlockIds.has(bid)) return false;
          if (!bid && note.evidence_id && [...evidenceMap.values()].includes(note.evidence_id)) {
            return false;
          }
          return true;
        });
        const errorObj =
          query?.error instanceof ApiError
            ? query.error
            : query?.error && typeof query.error === "object" && "code" in query.error
              ? (query.error as ApiError)
              : null;
        const outOfParsedRange = parsedPageCount > 0 && index >= parsedPageCount;

        return (
          <section className="reader-reflow-page" data-reflow-page={index} key={index}>
            <div className="reader-page-label" aria-label={`重排第 ${index + 1} 页`}>
              <span>第 {index + 1} 页</span>
              {sourceBadge ? (
                <span
                  className={`reader-source-badge reader-source-badge-${sourceBadge.tone}`}
                  title={sourceBadge.title}
                >
                  {sourceBadge.label}
                </span>
              ) : null}
              <button
                type="button"
                className="btn btn-ghost btn-sm pdf-page-note-btn"
                onClick={(event) => onRequestPageNote(index, event.currentTarget)}
              >
                本页批注
              </button>
            </div>

            {outOfParsedRange ? (
              <div className="reader-unavailable" role="status">
                <span>此页未解析，无法生成重排正文。</span>
                <button type="button" className="btn btn-sm" onClick={() => onSwitchToOriginal()}>
                  切换到原文
                </button>
              </div>
            ) : query?.data ? (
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
                  <div className="reader-unavailable" role="status">
                    <span>{UNAVAILABLE_PAGE_MESSAGE}</span>
                    <button type="button" className="btn btn-sm" onClick={() => onSwitchToOriginal()}>
                      切换到原文
                    </button>
                  </div>
                ) : null}
                {bodyPage && bodyPage.blocks.length ? (
                  <MarginNotes
                    projectId={projectId}
                    paperId={paperId}
                    pageIndex={index}
                    blocks={bodyPage.blocks}
                    annotations={pageNotes}
                    evidenceByBlock={evidenceMap}
                    onCreated={onAnnotationCreated}
                    focusEvidenceBlockId={index === pageIndex ? focusEvidenceMatch.blockId : null}
                  />
                ) : unavailable ? null : (
                  <p className="small muted">此页未解析或暂无页内文本。</p>
                )}
              </>
            ) : errorObj?.code === "NOT_PARSED" ? (
              <div className="card-quiet stack" role="status">
                <strong>此页尚未解析</strong>
                <p className="small muted" style={{ margin: 0 }}>
                  重排视图需要完成解析；你可立即切换到原文视图阅读并批注。
                </p>
                <div className="row">
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={parsePending}
                    onClick={onStartParse}
                  >
                    {parsePending ? "启动中…" : "解析该文献"}
                  </button>
                  <button type="button" className="btn btn-sm" onClick={() => onSwitchToOriginal()}>
                    切换到原文
                  </button>
                </div>
              </div>
            ) : query?.isError ? (
              <div className="error-block" role="alert">
                <span>{query.error instanceof Error ? query.error.message : "页面读取失败"}</span>
                <button type="button" className="btn btn-sm" onClick={() => void query.refetch()}>
                  重试本页
                </button>
                <button type="button" className="btn btn-sm" onClick={() => onSwitchToOriginal()}>
                  查看原文
                </button>
              </div>
            ) : query?.isFetching ? (
              <p className="small muted">正在读取第 {index + 1} 页…</p>
            ) : (
              <p className="small muted">滚动到此处后加载第 {index + 1} 页…</p>
            )}

            {otherNotes.length ? (
              <section className="reader-page-other-notes" aria-label={`第 ${index + 1} 页其他批注`}>
                <h3>本页其他批注</h3>
                <div className="reader-doc-annotations-list">
                  {otherNotes.map((note) => {
                    const originalPage = validPageIndex(note);
                    const relocatedFrom =
                      originalPage !== null && originalPage !== index ? originalPage + 1 : null;
                    return (
                      <article
                        key={note.id}
                        className={`pdf-margin-card${note.id === activeAnnotationId ? " is-active" : ""}`}
                      >
                        <div className="pdf-margin-card-head">
                          <span className="pdf-margin-kind">我的批注</span>
                          <span className="badge">
                            {note.locator?.block_id ? "原文段落已重排" : "本页批注"}
                          </span>
                          {relocatedFrom !== null ? (
                            <span className="pdf-margin-stale">原第 {relocatedFrom} 页（页数已变化）</span>
                          ) : null}
                          {note.evidence_id ? (
                            <button
                              type="button"
                              className="pdf-margin-page-btn"
                              onClick={() => onSelectEvidence(note.evidence_id!)}
                            >
                              关联证据
                            </button>
                          ) : null}
                        </div>
                        {note.quote ? (
                          <blockquote className="pdf-margin-quote">{note.quote}</blockquote>
                        ) : (
                          <p className="pdf-margin-quote-empty">本页批注</p>
                        )}
                        {note.comment ? <p className="pdf-margin-body">{note.comment}</p> : null}
                      </article>
                    );
                  })}
                </div>
              </section>
            ) : null}
          </section>
        );
      })}

      {reading.auxiliary.length ? (
        <details className="reader-administrative">
          <summary>出版与作者信息（{reading.auxiliary.length}）</summary>
          {reading.auxiliary.map(({ pageIndex: auxiliaryPage, block }, index, all) => {
            const previous = all[index - 1];
            const heading =
              !previous || previous.pageIndex !== auxiliaryPage ? `来源：第 ${auxiliaryPage + 1} 页` : null;
            const key = `${auxiliaryPage}:${block.id}`;
            return (
              <MarginNotes
                key={key}
                heading={heading}
                projectId={projectId}
                paperId={paperId}
                pageIndex={auxiliaryPage}
                blocks={auxBlocks.get(key) ?? [block]}
                annotations={annotationsByPage.get(auxiliaryPage) ?? []}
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
              annotations={annotationsByPage.get(group.pageIndex) ?? []}
              evidenceByBlock={evidenceMaps.get(group.pageIndex) ?? new Map()}
              onCreated={onAnnotationCreated}
            />
          ))}
        </details>
      ) : null}
    </section>
  );
}
