import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../../api/client";
import type { Annotation, EvidenceDetail, SearchResult } from "../../api/types";
import { EvidenceChip } from "../../components/EvidenceChip";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { useChat } from "../chat/ChatContext";
import { useWorkspace } from "../workspace/WorkspaceLayout";

export function EvidencePage() {
  const { project } = useWorkspace();
  const [query, setQuery] = useState("");
  const pushToast = useUiStore((state) => state.pushToast);
  const setDrawerOpen = useUiStore((state) => state.setDrawerOpen);
  const chat = useChat();
  const [backlinkFor, setBacklinkFor] = useState<string | null>(null);
  const [searchParams] = useSearchParams();
  const selectedNoteId = searchParams.get("note");
  const search = useQuery({
    queryKey: ["evidence", project.id, query],
    queryFn: () =>
      api.get<{
        strategy: string;
        results: SearchResult[];
        keywords?: string[];
        original_query?: string;
        rewrite_source?: string;
        degraded_reason?: string | null;
        routes?: string[];
        vector_ready?: boolean;
        vector_reason?: string | null;
      }>(`/api/v1/evidence?project_id=${project.id}&limit=30${query ? `&query=${encodeURIComponent(query)}` : ""}`),
  });
  const annotations = useQuery({
    queryKey: ["annotations", project.id],
    queryFn: () => api.get<{ items: Annotation[] }>(`/api/v1/projects/${project.id}/annotations`),
  });
  const notes = useQuery({
    queryKey: ["notes", project.id],
    queryFn: () => api.get<{ items: Array<{ id: string; title: string; body: string; links?: Array<{ type: string; id: string }> }> }>(`/api/v1/projects/${project.id}/notes`),
  });
  useEffect(() => {
    if (!selectedNoteId || !notes.data) return;
    const target = document.getElementById(`note-${selectedNoteId}`);
    target?.scrollIntoView({ block: "center" });
    target?.focus({ preventScroll: true });
  }, [selectedNoteId, notes.data]);

  return (
    <div className="stack" style={{ gap: 28 }}>
      <section className="stack" style={{ gap: 14 }}>
        <h2 style={{ fontSize: 15 }}>本地证据检索</h2>
        <form
          className="search-form search-shell"
          onSubmit={(event) => {
            event.preventDefault();
            void search.refetch();
          }}
        >
          <Icon name="search" size={14} className="search-shell-icon" />
          <label className="sr-only" htmlFor="evidence-query">
            检索证据
          </label>
          <input
            id="evidence-query"
            className="input search-shell-input"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="中文短语、英文缩写或数字，例如：反馈层级 / 128 / AI"
          />
          <button type="submit" className="btn btn-primary btn-sm">
            <span>检索</span>
          </button>
        </form>
        {search.data?.original_query && search.data.keywords?.length ? (
          <p className="tiny muted" style={{ margin: 0 }}>
            扩展关键词：{search.data.keywords.join(" · ")}
          </p>
        ) : null}
        <div className="stack" style={{ gap: 12 }}>
          {(search.data?.results ?? []).map((result) => (
            <EvidenceResultCard
              key={result.evidence_id}
              projectId={project.id}
              result={result}
              expanded={backlinkFor === result.evidence_id}
              onToggle={() => setBacklinkFor(backlinkFor === result.evidence_id ? null : result.evidence_id)}
              onOpenConversation={async (conversationId) => {
                try {
                  await chat.open(conversationId);
                  setDrawerOpen(true);
                  pushToast("已打开来源会话", "info");
                } catch (error) {
                  pushToast(error instanceof Error ? error.message : "会话不可用", "error");
                }
              }}
            />
          ))}
          {!search.data?.results.length ? <div className="empty-state">暂无匹配证据</div> : null}
        </div>
      </section>

      <section className="stack" style={{ gap: 14 }}>
        <h2 style={{ fontSize: 15 }}>我的批注与证据卡</h2>
        {annotations.data?.items.length ? (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>类型</th>
                  <th>原文</th>
                  <th>批注</th>
                  <th>证据</th>
                </tr>
              </thead>
              <tbody>
                {annotations.data.items.map((annotation) => (
                  <tr key={annotation.id}>
                    <td>
                      <span className="badge">{annotation.kind}</span>
                    </td>
                    <td>{annotation.quote.slice(0, 60)}</td>
                    <td>{annotation.comment}</td>
                    <td>{annotation.evidence_id ? <EvidenceChip evidenceId={annotation.evidence_id} /> : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="empty-state">暂无批注</div>
        )}
      </section>

      <section className="stack" style={{ gap: 14 }}>
        <h2 style={{ fontSize: 15 }}>研究笔记</h2>
        <div className="notes-grid">
          {(notes.data?.items ?? []).map((item) => (
            <div
              key={item.id}
              id={`note-${item.id}`}
              className="card-quiet note-card"
              tabIndex={-1}
              aria-current={selectedNoteId === item.id ? "true" : undefined}
              style={selectedNoteId === item.id ? { boxShadow: "0 0 0 1.5px var(--accent), var(--shadow-md)" } : undefined}
            >
              <strong className="small">{item.title}</strong>
              <p className="small" style={{ margin: "4px 0 0", color: "var(--ink-secondary)" }}>
                {item.body}
              </p>
              {(item.links ?? []).filter((link) => link.type === "evidence").length ? (
                <div className="evidence-row" aria-label="笔记关联证据">
                  {(item.links ?? [])
                    .filter((link) => link.type === "evidence")
                    .map((link) => (
                      <EvidenceChip key={`${item.id}-${link.id}`} evidenceId={link.id} />
                    ))}
                </div>
              ) : null}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

function EvidenceResultCard({
  projectId,
  result,
  expanded,
  onToggle,
  onOpenConversation,
}: {
  projectId: string;
  result: SearchResult;
  expanded: boolean;
  onToggle: () => void;
  onOpenConversation: (conversationId: string) => void;
}) {
  const detail = useQuery({
    queryKey: ["evidence", result.evidence_id],
    queryFn: () => api.get<EvidenceDetail>(`/api/v1/evidence/${encodeURIComponent(result.evidence_id)}`),
    enabled: expanded,
    retry: false,
    staleTime: 5 * 60 * 1000,
  });
  const refetchDetail = detail.refetch;
  useEffect(() => {
    if (expanded) void refetchDetail();
  }, [expanded, refetchDetail]);
  const backlinks = detail.data?.backlinks ?? [];
  const messageLinks = backlinks.filter((item) => item.type === "message");
  const noteLinks = backlinks.filter((item) => item.type === "note");
  const claimLinks = backlinks.filter((item) => item.type === "claim");

  return (
    <div className="card" style={{ padding: "16px 18px" }}>
      <div className="row-between">
        <span className="paper-no">
          {result.paper_no} · 第 {result.page_number} 页
        </span>
        <div className="row" style={{ gap: 6 }}>
          <button type="button" className="btn btn-ghost btn-sm" aria-expanded={expanded} onClick={onToggle}>
            <Icon name={expanded ? "chevron-down" : "chevron-right"} size={13} />
            <span>{expanded ? "收起反链" : "查看反链"}</span>
          </button>
          <EvidenceChip evidenceId={result.evidence_id} page={result.page_number} />
        </div>
      </div>
      <p className="small" style={{ margin: "6px 0 0", lineHeight: 1.62, color: "var(--ink-primary)" }}>
        {result.quote}
      </p>
      {expanded ? (
        <div className="aui-tree" style={{ marginTop: 8, paddingTop: 8, borderTop: "1px solid var(--border-hairline)" }}>
          {detail.isFetching ? <div className="aui-tree-item muted ai-shimmer">正在读取反链…</div> : null}
          {detail.isError ? <div className="aui-tree-item muted">证据缺失或已失效，无法读取反链。</div> : null}
          {messageLinks.map((link) => (
            <div key={link.message_id} className="aui-tree-item row" style={{ gap: 6, flexWrap: "wrap" }}>
              <span className="badge badge-accent">会话引用</span>
              <span className="muted">{link.preview || "（无文本预览）"}</span>
              {link.question_id ? <span className="badge">来自我的疑问</span> : null}
              <button type="button" className="btn btn-sm" onClick={() => onOpenConversation(link.conversation_id)}>
                打开会话
              </button>
            </div>
          ))}
          {noteLinks.map((link) => (
            <div key={link.note_id} className="aui-tree-item row" style={{ gap: 6, flexWrap: "wrap" }}>
              <span className="badge">笔记</span>
              <span className="muted">{link.title}</span>
              <Link className="btn btn-sm" to={`/p/${projectId}/evidence?note=${encodeURIComponent(link.note_id)}`}>
                {link.title}
              </Link>
            </div>
          ))}
          {claimLinks.length ? (
            <div className="aui-tree-item muted">另有 {claimLinks.length} 条卡片/矩阵引用</div>
          ) : null}
          {!messageLinks.length && !noteLinks.length && !claimLinks.length && !detail.isLoading && !detail.isError ? (
            <div className="aui-tree-item muted">暂无引用反链</div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
