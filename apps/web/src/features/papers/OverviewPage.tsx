import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../../api/client";
import type { DocumentDetail } from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { EvidenceChip } from "../../components/EvidenceChip";
import { Icon } from "../../components/Icon";
import { ImportDialog } from "../projects/ImportDialog";
import { StatusBadge } from "../status/StatusBadge";
import { uniqueVerificationNotes } from "../status/verification";
import "../status/status.css";
import { useUiStore } from "../../stores/ui";
import { useHealthStore } from "../../stores/health";
import { useWorkspace } from "../workspace/WorkspaceLayout";

const SLOT_LABELS: Record<string, string> = {
  problem: "研究问题",
  method: "研究方法",
  data: "样本与数据",
  result: "主要结果",
  conclusion_limit: "结论与局限",
};

const FIELD_LABELS: Array<[keyof NonNullable<DocumentDetail["card"]>, string]> = [
  ["core_contribution", "核心贡献"],
  ["theoretical_framework", "理论框架"],
  ["methods", "方法"],
  ["sample_and_data", "样本与数据"],
  ["main_results", "主要结果"],
  ["conclusions", "结论"],
  ["applicability", "适用边界"],
  ["limitations", "局限"],
];

interface ReportPayload {
  report_id: string;
  artifact_id?: string;
  reused?: boolean;
  focus?: string;
  content: { sections: Array<{ key: string; title: string; origin: string; paragraphs: Array<{ text: string; evidence_ids: string[] }> }> };
}

interface ReportRequest {
  documentId: string;
  focus: string;
}

interface ReportState {
  request: ReportRequest;
  payload: ReportPayload;
}

interface ReportFailure {
  request: ReportRequest;
  message: string;
}

function sameRequest(left: ReportRequest, right: ReportRequest): boolean {
  return left.documentId === right.documentId && left.focus === right.focus;
}

export function OverviewPage() {
  const { project, refetch } = useWorkspace();
  const [params] = useSearchParams();
  const queryClient = useQueryClient();
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);
  const documents = project.documents;
  const selectedId = params.get("doc") ?? documents[0]?.id ?? null;
  const [importOpen, setImportOpen] = useState(false);
  const [reportOpen, setReportOpen] = useState(false);
  const [report, setReport] = useState<ReportState | null>(null);
  const [reportErrors, setReportErrors] = useState<ReportFailure[]>([]);
  const [pendingReports, setPendingReports] = useState<ReportRequest[]>([]);
  const focusStorageKey = selectedId ? `coscience.reportFocus.${selectedId}` : null;
  const [focus, setFocus] = useState(() => (focusStorageKey ? (localStorage.getItem(focusStorageKey) ?? "") : ""));
  const selectionRef = useRef<{ documentId: string | null; focus: string }>({ documentId: selectedId, focus });

  useLayoutEffect(() => {
    selectionRef.current = { documentId: selectedId, focus };
  }, [selectedId, focus]);

  const detail = useQuery({
    queryKey: ["document", selectedId],
    queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${selectedId}`),
    enabled: Boolean(selectedId),
  });

  const verificationNotes = useMemo(
    () => uniqueVerificationNotes(detail.data?.card?.summary_sentences),
    [detail.data?.card?.summary_sentences],
  );

  const analyze = useMutation({
    mutationFn: () =>
      api.post(
        `/api/v1/projects/${project.id}/analyze`,
        { document_ids: documents.map((document) => document.id) },
        { headers: { "Idempotency-Key": crypto.randomUUID() } },
      ),
    onSuccess: () => {
      pushToast("已开始首轮精读（本地解析 + 有界并发模型调用）", "info");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["document"] });
    },
    onError: (error) => pushToast(error instanceof ApiError ? error.message : "无法启动精读", "error"),
  });

  const reprocess = useMutation({
    mutationFn: ({ stage }: { stage: "parse" | "card" }) => api.post(`/api/v1/documents/${selectedId}/reprocess`, { stage }),
    onSuccess: () => {
      pushToast("已提交重试，进度见任务状态栏", "info");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      void queryClient.invalidateQueries({ queryKey: ["document"] });
    },
    onError: (error) => pushToast(error instanceof ApiError ? error.message : "重试失败", "error"),
  });

  const archive = useMutation({
    mutationFn: () => api.delete(`/api/v1/documents/${selectedId}`),
    onSuccess: () => {
      pushToast("文献已归档，可在项目设置中恢复", "success");
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
      setReport(null);
    },
    onError: () => pushToast("归档失败", "error"),
  });

  const generateReport = useMutation({
    mutationFn: async (request: ReportRequest) => {
      try {
        return await api.get<ReportPayload>(
          `/api/v1/documents/${request.documentId}/reports/current?focus=${encodeURIComponent(request.focus)}`,
        );
      } catch (error) {
        const status = error instanceof ApiError ? error.status : (error as { status?: number }).status;
        if (status !== 404) throw error;
      }
      return api.post<ReportPayload>(`/api/v1/documents/${request.documentId}/reports`, { focus: request.focus });
    },
    onMutate: (request) => {
      setPendingReports((current) => [...current.filter((item) => !sameRequest(item, request)), request]);
      setReportErrors((current) => current.filter((item) => !sameRequest(item.request, request)));
    },
    onSuccess: (data, request) => {
      queryClient.setQueryData(["report-current", request.documentId, request.focus], data);
      setPendingReports((current) => current.filter((item) => !sameRequest(item, request)));
      setReportErrors((current) => current.filter((item) => !sameRequest(item.request, request)));
      if (!data.reused) void refetch();
      const current = selectionRef.current;
      if (current.documentId === request.documentId && current.focus === request.focus) {
        setReport({ request, payload: data });
        setReportOpen(true);
      }
    },
    onError: (error, request) => {
      setPendingReports((current) => current.filter((item) => !sameRequest(item, request)));
      setReportErrors((current) => [
        ...current.filter((item) => !sameRequest(item.request, request)),
        { request, message: error instanceof Error ? error.message : "报告生成失败" },
      ]);
    },
  });

  const isGeneratingCurrent = pendingReports.some(
    (item) => item.documentId === selectedId && item.focus === focus,
  );
  const reportMatchesCurrent =
    report !== null && report.request.documentId === selectedId && report.request.focus === focus;

  const restoreReport = useQuery({
    queryKey: ["report-current", selectedId, focus],
    queryFn: () => api.get<ReportPayload>(`/api/v1/documents/${selectedId}/reports/current?focus=${encodeURIComponent(focus)}`),
    enabled: Boolean(selectedId) && reportOpen && !reportMatchesCurrent && !isGeneratingCurrent,
    retry: false,
  });
  const displayedReport = reportMatchesCurrent ? report.payload : (restoreReport.data ?? null);
  const currentReportError =
    reportErrors.find((item) => item.request.documentId === selectedId && item.request.focus === focus)?.message ?? null;

  useEffect(() => {
    setReport(null);
    setReportOpen(false);
    setFocus(focusStorageKey ? (localStorage.getItem(focusStorageKey) ?? "") : "");
  }, [focusStorageKey]);

  const analysedCount = useMemo(() => documents.filter((document) => document.has_card).length, [documents]);
  const selectedDocument = documents.find((document) => document.id === selectedId);
  const selectedPaperNo = selectedDocument?.paper_no ?? "该篇";

  const [mergeOpen, setMergeOpen] = useState(false);
  const [mergeGroups, setMergeGroups] = useState<Array<{ key: string; reason: string; documents: Array<{ id: string; paper_no: string; title: string; year: number | null }> }>>([]);
  const [mergeMasterId, setMergeMasterId] = useState<string | null>(null);
  const [mergeResult, setMergeResult] = useState<string | null>(null);
  const [mergeOperationId, setMergeOperationId] = useState<string | null>(null);
  const [mergeError, setMergeError] = useState<string | null>(null);
  const [mergeBusy, setMergeBusy] = useState(false);

  const openMergeDialog = async () => {
    setMergeOpen(true);
    setMergeResult(null);
    setMergeOperationId(null);
    setMergeError(null);
    setMergeMasterId(null);
    const preview = await api.post<{ groups: typeof mergeGroups }>(`/api/v1/projects/${project.id}/merge-preview`, {});
    setMergeGroups(preview.groups ?? []);
  };

  const runMerge = async () => {
    if (!mergeMasterId) return;
    const group = mergeGroups.find((candidate) => candidate.documents.some((document) => document.id === mergeMasterId));
    if (!group) return;
    const mergedIds = group.documents.filter((document) => document.id !== mergeMasterId).map((document) => document.id);
    setMergeBusy(true);
    setMergeError(null);
    try {
      const result = await api.post<{ operation_id: string; merged: string[]; needs_rebuild: string[] }>(
        `/api/v1/projects/${project.id}/merge`,
        { master_document_id: mergeMasterId, merged_ids: mergedIds },
      );
      setMergeOperationId(result.operation_id);
      setMergeResult(`合并完成：${result.merged.length} 个版本并入主版本${result.needs_rebuild?.length ? "；矩阵已标记需重建，重跑由你决定" : ""}。`);
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
    } catch (error) {
      setMergeError(error instanceof Error ? error.message : "合并失败");
    } finally {
      setMergeBusy(false);
    }
  };

  const undoLatestMerge = async () => {
    if (!mergeOperationId) return;
    setMergeBusy(true);
    setMergeError(null);
    try {
      await api.post(`/api/v1/projects/${project.id}/merge/${mergeOperationId}/undo`, {});
      setMergeResult("已撤销合并，所有版本与关联数据恢复原状。");
      setMergeOperationId(null);
      void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
    } catch (error) {
      setMergeError(error instanceof Error ? error.message : "撤销失败");
    } finally {
      setMergeBusy(false);
    }
  };

  if (!documents.length) {
    return (
      <div className="empty-state stack" style={{ alignItems: "center" }}>
        <p style={{ margin: 0 }}>这个项目还没有文献。请先添加 PDF（可一次选择多篇）。</p>
        <button type="button" className="btn btn-primary" onClick={() => setImportOpen(true)}>
          <Icon name="upload" size={14} />
          <span>添加 PDF</span>
        </button>
        <ImportDialog
          open={importOpen}
          onClose={() => setImportOpen(false)}
          project={project}
          onImported={() => {
            setImportOpen(false);
            void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
            void queryClient.invalidateQueries({ queryKey: ["document"] });
            void refetch();
          }}
        />
      </div>
    );
  }

  return (
    <div className="stack" style={{ gap: 18 }}>
      {analysedCount < documents.length ? (
        <div className="card-quiet row-between">
          <span className="small">
            {analysedCount ? `已完成 ${analysedCount}/${documents.length} 篇精读。` : "尚未开始首轮精读。"}
            失败项会显式标注，部分结果不计为完整验收。
          </span>
          <button type="button" className="btn btn-primary btn-sm" onClick={() => analyze.mutate()} disabled={degraded || analyze.isPending}>
            <Icon name="sparkles" size={13} />
            <span>{analyze.isPending ? "启动中…" : analysedCount ? "继续未完成部分" : "开始六篇精读"}</span>
          </button>
        </div>
      ) : null}

      <nav className="paper-tabs" aria-label="选择文章">
        {documents.map((document) => (
          <Link
            key={document.id}
            className={`paper-tab${selectedId === document.id ? " active" : ""}`}
            to={`/p/${project.id}/overview?doc=${document.id}`}
            aria-current={selectedId === document.id ? "page" : undefined}
            title={document.title}
          >
            <span className="paper-no">{document.paper_no}</span>
            <span className="paper-tab-title">{document.title}</span>
          </Link>
        ))}
        <button
          type="button"
          className="btn btn-sm"
          onClick={() => setImportOpen(true)}
          disabled={degraded}
          title="继续向当前项目添加 PDF，可一次选择多篇"
        >
          <Icon name="plus" size={13} />
          <span>添加 PDF</span>
        </button>
      </nav>

      {detail.data ? (
        <article className="stack" style={{ gap: 18 }} aria-label={`${detail.data.paper_no} 精读卡片`}>
          <header className="paper-hero">
            <div className="paper-hero-meta">
              <span className="badge badge-accent mono">{detail.data.paper_no}</span>
              {detail.data.card_meta ? (
                <span className="badge">
                  {detail.data.card_meta.provider_mode === "mock" ? "Mock 产物（非真实模型）" : detail.data.card_meta.provider_mode}
                </span>
              ) : null}
              {detail.data.card_meta?.stale ? (
                <span className="badge badge-warn" title="重新解析后卡片需重跑，旧版本仍可查看">
                  待更新（旧版本只读）
                </span>
              ) : null}
              <span className="tiny muted">{detail.data.quality}</span>
            </div>
            <h2 className="paper-title">{detail.data.title}</h2>
            <div className="small muted">
              {detail.data.authors.join("、")} {detail.data.year ? `· ${detail.data.year}` : ""} {detail.data.doi ? `· ${detail.data.doi}` : ""}
            </div>
            <div className="paper-hero-actions">
              {(() => {
                const document = documents.find((item) => item.id === detail.data!.id);
                const page = document?.last_page_index ?? 0;
                return (
                  <Link className="btn btn-primary btn-sm" to={`/p/${project.id}/pdf/${detail.data!.id}?page=${page}`}>
                    <Icon name="book" size={13} />
                    <span>{document?.status === "imported" ? "打开 PDF（尚未解析）" : `继续阅读（第 ${page + 1} 页）`}</span>
                  </Link>
                );
              })()}
              <div className="paper-hero-secondary">
                <button type="button" className="btn btn-ghost btn-sm" onClick={() => reprocess.mutate({ stage: "parse" })} disabled={degraded || reprocess.isPending}>
                  <Icon name="refresh" size={12} />
                  <span>重试解析</span>
                </button>
                <button type="button" className="btn btn-ghost btn-sm" onClick={() => reprocess.mutate({ stage: "card" })} disabled={degraded || reprocess.isPending}>
                  <Icon name="refresh" size={12} />
                  <span>重试精读</span>
                </button>
                <button type="button" className="btn btn-ghost btn-sm" onClick={() => void openMergeDialog()}>
                  <Icon name="layers" size={12} />
                  <span>管理重复文献</span>
                </button>
                <button type="button" className="btn btn-danger btn-sm" onClick={() => archive.mutate()} disabled={degraded || archive.isPending}>
                  <Icon name="archive" size={12} />
                  <span>归档</span>
                </button>
              </div>
            </div>
          </header>

          {detail.data.summary.length ? (
            <section aria-label="五句摘要" className="card summary-card">
              <div className="row-between" style={{ marginBottom: 6 }}>
                <h3 style={{ fontSize: 14 }}>严格 5 句摘要</h3>
                <span className="tiny muted">每个句子均绑定本地证据</span>
              </div>
              {detail.data.summary.map((sentence, index) => {
                const cardSentence = detail.data?.card?.summary_sentences[index];
                return (
                  <div key={sentence.slot} className="summary-row">
                    <span className="summary-index">{String(index + 1).padStart(2, "0")}</span>
                    <div>
                      <div className="summary-slot">{SLOT_LABELS[sentence.slot] ?? sentence.slot}</div>
                      <div className="summary-text">{sentence.text}</div>
                      <div className="evidence-row">
                        {(cardSentence?.evidence_ids ?? []).map((evidenceId) => (
                          <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                        ))}
                        {sentence.statement_type === "not_reported_conflict" ? (
                          <StatusBadge kind="not_reported_conflict" detail={cardSentence?.verification_note} />
                        ) : sentence.status === "needs_review" ? (
                          <StatusBadge kind="needs_review" detail={cardSentence?.verification_note} />
                        ) : sentence.statement_type === "not_reported" ? (
                          <StatusBadge kind="not_reported" />
                        ) : null}
                      </div>
                    </div>
                  </div>
                );
              })}
              {verificationNotes.length ? (
                <details className="verification-summary">
                  <summary>核验说明（{verificationNotes.length}）</summary>
                  <ul className="verification-reasons">
                    {verificationNotes.map((note) => (
                      <li key={note}>{note}</li>
                    ))}
                  </ul>
                </details>
              ) : null}
            </section>
          ) : (
            <div className="empty-state">该文献尚未生成摘要。可点击上方“开始六篇精读”。</div>
          )}

          {detail.data.card ? (
            <section className="field-grid" aria-label="结构化字段">
              {FIELD_LABELS.map(([key, label]) => {
                const items = (detail.data!.card?.[key] ?? []) as Array<{ text: string; evidence_ids?: string[] }>;
                if (!items?.length) return null;
                return (
                  <div key={String(key)} className="field-card">
                    <h4>{label}</h4>
                    <div className="stack" style={{ gap: 10 }}>
                      {items.map((item, index) => (
                        <div key={index} className="stack" style={{ gap: 4 }}>
                          <span className="small">{item.text}</span>
                          <div className="evidence-row" style={{ marginTop: 2 }}>
                            {(item.evidence_ids ?? []).map((evidenceId) => (
                              <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                );
              })}
            </section>
          ) : null}

          <div className="report-bar">
            {!reportOpen ? (
              <input
                className="input input-sm report-focus-input"
                aria-label="报告焦点"
                placeholder="报告焦点（可选，如：方法与局限）"
                value={focus}
                onChange={(event) => {
                  const value = event.target.value;
                  setFocus(value);
                  if (focusStorageKey) localStorage.setItem(focusStorageKey, value);
                }}
              />
            ) : null}
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setReportOpen(true)}
              disabled={degraded || !detail.data.summary.length}
            >
              <Icon name="file-text" size={13} />
              <span>打开精读报告</span>
            </button>
            {!reportOpen && currentReportError ? <span className="tiny" role="alert" style={{ color: "var(--danger)" }}>{currentReportError} · </span> : null}
            {!reportOpen ? (
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => selectedId && generateReport.mutate({ documentId: selectedId, focus })}
                disabled={degraded || isGeneratingCurrent || !detail.data.summary.length}
              >
                <Icon name="sparkles" size={13} />
                <span>{isGeneratingCurrent ? "生成中…" : "生成精读报告（按需）"}</span>
              </button>
            ) : null}
            <span className="tiny muted">报告只在用户主动请求时生成，不占首轮预算；相同焦点自动复用本地结果。</span>
          </div>
        </article>
      ) : detail.isError ? (
        <div className="empty-state stack" role="alert" style={{ alignItems: "center" }}>
          <p style={{ margin: 0 }}>
            {selectedPaperNo} 文献加载失败
            {detail.error instanceof Error ? `：${detail.error.message}` : ""}
          </p>
          <p className="tiny muted" style={{ margin: 0 }}>自动重试已停止，请检查本地服务后重试该篇文献。</p>
          <button type="button" className="btn btn-primary btn-sm" onClick={() => void detail.refetch()} disabled={detail.isFetching}>
            <Icon name="refresh" size={12} />
            <span>{detail.isFetching ? "重试中…" : "重试加载"}</span>
          </button>
        </div>
      ) : (
        <div className="empty-state">正在加载文献…</div>
      )}

      <Dialog open={reportOpen} title={`精读报告${focus ? ` · ${focus}` : ""}`} onClose={() => setReportOpen(false)}>
        {reportOpen ? (
          <div className="row" style={{ gap: 8, marginBottom: 14, flexWrap: "wrap" }}>
            <input
              className="input input-sm report-focus-input"
              aria-label="报告焦点"
              placeholder="报告焦点（可选）"
              value={focus}
              onChange={(event) => {
                const value = event.target.value;
                setFocus(value);
                if (focusStorageKey) localStorage.setItem(focusStorageKey, value);
              }}
            />
            {!displayedReport ? (
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => selectedId && generateReport.mutate({ documentId: selectedId, focus })}
                disabled={degraded || isGeneratingCurrent || !detail.data?.summary.length}
              >
                {isGeneratingCurrent ? "生成中…" : "生成精读报告（按需）"}
              </button>
            ) : null}
          </div>
        ) : null}
        {reportOpen && currentReportError ? <div className="error-block" role="alert">{currentReportError}</div> : null}
        {isGeneratingCurrent ? (
          <p className="muted ai-shimmer">正在使用独立预算生成报告…</p>
        ) : displayedReport ? (
          <div className="stack" style={{ gap: 14 }}>
            {displayedReport.content.sections.map((section) => (
              <section key={section.key} className="card-quiet stack" style={{ gap: 8 }}>
                <div className="row-between">
                  <h3 style={{ fontSize: 14 }}>{section.title}</h3>
                  <span className="badge">{section.origin === "agent_summary" ? "Agent 归纳" : "原文陈述"}</span>
                </div>
                {section.paragraphs.map((paragraph, index) => (
                  <div key={index} className="stack" style={{ gap: 4 }}>
                    <p style={{ margin: 0 }}>{paragraph.text}</p>
                    <div className="evidence-row" style={{ marginTop: 2 }}>
                      {paragraph.evidence_ids.map((evidenceId) => (
                        <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                      ))}
                    </div>
                  </div>
                ))}
              </section>
            ))}
          </div>
        ) : reportOpen && restoreReport.isPending ? (
          <p className="muted">正在读取报告…</p>
        ) : reportOpen ? (
          <p className="muted">尚未生成报告。</p>
        ) : null}
      </Dialog>

      <Dialog open={mergeOpen} title="重复文献与版本" onClose={() => setMergeOpen(false)}>
        <div className="stack" style={{ gap: 12 }}>
          <p className="tiny muted" style={{ margin: 0 }}>
            仅按 DOI 或文件哈希识别候选；标题相似不会自动合并。选择主版本后，阅读进度、疑问与标签并入主版本；批注、证据与矩阵保留在原版本上（可追溯），矩阵标记为需重建，由你决定是否重跑。
          </p>
          {mergeGroups.length === 0 ? <div className="empty-state" style={{ padding: 20 }}>当前没有检测到重复文献。</div> : null}
          {mergeGroups.map((group) => (
            <div key={group.key} className="card-quiet stack" style={{ gap: 8 }}>
              <strong className="small">{group.reason}</strong>
              {group.documents.map((document) => (
                <label key={document.id} className="row" style={{ gap: 8, cursor: "pointer" }}>
                  <input
                    type="radio"
                    name="merge-master"
                    value={document.id}
                    checked={mergeMasterId === document.id}
                    onChange={() => setMergeMasterId(document.id)}
                    aria-label={`${document.paper_no}`}
                  />
                  <span className="paper-no">{document.paper_no}</span>
                  <span className="small">{document.title}</span>
                </label>
              ))}
            </div>
          ))}
          {mergeError ? <div className="error-block" role="alert">{"合并失败：" + mergeError}</div> : null}
          {mergeResult ? (
            <div className="notice" role="status">
              {mergeResult}
            </div>
          ) : null}
          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => void runMerge()} disabled={!mergeMasterId || mergeBusy}>
              {mergeBusy ? "处理中…" : "合并到所选主版本"}
            </button>
            {mergeOperationId ? (
              <button type="button" className="btn btn-sm" onClick={() => void undoLatestMerge()} disabled={mergeBusy}>
                撤销合并
              </button>
            ) : null}
          </div>
        </div>
      </Dialog>

      <ImportDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        project={project}
        onImported={() => {
          setImportOpen(false);
          void queryClient.invalidateQueries({ queryKey: ["project", project.id] });
          void queryClient.invalidateQueries({ queryKey: ["document"] });
          void refetch();
        }}
      />
    </div>
  );
}
