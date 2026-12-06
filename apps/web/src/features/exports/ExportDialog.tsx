import { useEffect, useState } from "react";
import { api } from "../../api/client";
import { apiUrl, authHeaders } from "../../api/runtime";
import { Dialog } from "../../components/Dialog";
import { Icon } from "../../components/Icon";

type ExportKind = "markdown" | "csv" | "json";
type ExportPhase = "idle" | "preflight" | "download";

interface ExportIssue {
  code: string;
  origin?: string;
  ref?: string;
  evidence_id?: string;
}

interface ExportOmission {
  product?: string;
  reason?: string;
  document_ids?: string[];
  document_id?: string;
  note_id?: string;
  question_id?: string;
  conversation_id?: string;
  message_id?: string;
  annotation_id?: string;
  evidence_id?: string;
  evidence_ids?: string[];
  artifact_id?: string;
  report_id?: string;
  matrix_id?: string;
  item?: string;
  index?: number;
  status?: string;
}

interface ExportCounts {
  documents?: number;
  claims?: number;
  evidence?: number;
  matrix_cells?: number;
  difference_groups?: number;
  materials?: number;
  reports?: number;
  notes?: number;
  questions?: number;
  question_links?: number;
  conversations?: number;
  messages?: number;
  message_evidence_links?: number;
  annotations?: number;
}

interface ExportResponse {
  export_id: string;
  kind: ExportKind;
  checksum: string;
  checks: {
    ok: boolean;
    issues: ExportIssue[];
    warnings?: ExportOmission[];
    omissions?: ExportOmission[];
    claims?: number;
    evidence?: number;
    matrix_cells?: number;
    difference_groups?: number;
    materials?: number;
    reports?: number;
    notes?: number;
    questions?: number;
    question_links?: number;
    conversations?: number;
    messages?: number;
    message_evidence_links?: number;
    annotations?: number;
  };
}

const ISSUE_LABELS: Record<string, string> = {
  EVIDENCE_STALE: "证据已失效或不存在",
  EVIDENCE_CROSS_PROJECT: "证据不属于当前项目",
  EVIDENCE_OUT_OF_SCOPE: "证据超出导出范围",
  EVIDENCE_DOCUMENT_MISMATCH: "证据与所属论文不一致",
  EVIDENCE_INVALID_LOCATION: "证据页码或坐标无效",
  EVIDENCE_QUOTE_EMPTY: "证据原文为空",
  SUMMARY_WITHOUT_EVIDENCE: "摘要句子缺少证据链接",
  CELL_WITHOUT_EVIDENCE: "矩阵单元格缺少证据",
  DIFFERENCE_SIDE_WITHOUT_EVIDENCE: "差异方缺少证据",
  DIFFERENCE_SAME_PAPER: "差异双方来自同一论文",
};

const OMISSION_PRODUCT_LABELS: Record<string, string> = {
  matrix: "对比矩阵",
  material: "材料卡",
  report: "报告",
  note: "笔记",
  question: "我的疑问",
  message: "项目对话消息",
  annotation: "正文批注",
};

const OMISSION_REASON_LABELS: Record<string, string> = {
  stale: "内容已过期",
  superseded_evidence: "依据的证据已被新的解析取代",
  artifact_unavailable: "生成文件缺失或已损坏",
  artifact_missing: "生成文件不存在",
  documents_archived: "关联论文已归档",
  cross_project: "属于其他项目",
  draft: "仍在生成中（草稿未完成）",
  partial: "内容不完整（部分完成）",
};

const OMISSION_ITEM_LABELS: Record<string, string> = {
  card: "卡片",
  summary: "汇总",
  challenge: "挑战",
  paragraph: "段落",
  evidence_link: "证据关联",
  document_link: "论文关联",
};

function omissionReference(omission: ExportOmission): string {
  const references: string[] = [];
  const add = (value: string | undefined) => {
    if (value && !references.includes(value)) references.push(value);
  };
  for (const documentId of omission.document_ids ?? []) add(documentId);
  add(omission.note_id);
  add(omission.question_id);
  add(omission.conversation_id);
  add(omission.message_id);
  add(omission.annotation_id);
  add(omission.evidence_id);
  for (const evidenceId of omission.evidence_ids ?? []) add(evidenceId);
  add(omission.document_id);
  add(omission.artifact_id);
  add(omission.report_id);
  add(omission.matrix_id);
  if (omission.item) {
    const item = OMISSION_ITEM_LABELS[omission.item] ?? omission.item;
    add(typeof omission.index === "number" ? `${item} ${omission.index + 1}` : item);
  }
  if (omission.status && omission.status !== omission.reason) add(omission.status);
  return references.join("、");
}

async function blobSha256(blob: Blob): Promise<string> {
  const bytes = await new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error ?? new Error("读取下载内容失败"));
    reader.readAsArrayBuffer(blob);
  });
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (value) => value.toString(16).padStart(2, "0")).join("");
}

/** Project export dialog: pre-flight issues + real download. */
export function ExportDialog({ projectId, open, onClose }: { projectId: string; open: boolean; onClose: () => void }) {
  const [kind, setKind] = useState<ExportKind>("json");
  const [allowUnverified, setAllowUnverified] = useState(false);
  const [phase, setPhase] = useState<ExportPhase>("idle");
  const [issues, setIssues] = useState<ExportIssue[] | null>(null);
  const [warnings, setWarnings] = useState<ExportOmission[]>([]);
  const [lastExport, setLastExport] = useState<ExportResponse | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  const [counts, setCounts] = useState<ExportCounts | null>(null);

  useEffect(() => {
    setIssues([]);
    setWarnings([]);
    setLastExport(null);
    setDownloadError(null);
    setCreateError(null);
    setAllowUnverified(false);
    setCounts(null);
  }, [projectId, open]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    void (async () => {
      try {
        const result = await api.get<ExportCounts>(`/api/v1/projects/${projectId}/export-counts`);
        if (!cancelled && result) setCounts(result);
      } catch {
        // Counts are an explanatory preview; a failure must never block export.
        if (!cancelled) setCounts(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [projectId, open]);

  const busy = phase !== "idle";

  async function download(result: ExportResponse) {
    setPhase("download");
    try {
      const response = await fetch(apiUrl(`/api/v1/exports/${result.export_id}/download`), {
        headers: { Accept: "*/*", ...authHeaders() },
      });
      if (!response.ok) throw new Error(`下载失败（${response.status}）`);
      const checksumHeader = response.headers.get("X-Checksum-Sha256") ?? response.headers.get("x-checksum-sha256");
      const blob = await response.blob();
      if (checksumHeader && checksumHeader !== result.checksum) {
        throw new Error("校验和不一致，已中止保存。");
      }
      if (globalThis.crypto?.subtle && (await blobSha256(blob)) !== result.checksum) {
        throw new Error("校验和不一致，已中止保存。");
      }
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `coscience_export.${result.kind === "markdown" ? "md" : result.kind}`;
      anchor.click();
      URL.revokeObjectURL(url);
      setWarnings(result.checks.warnings?.length ? result.checks.warnings : result.checks.omissions ?? []);
      setLastExport(result);
    } catch (error) {
      setWarnings([]);
      setLastExport(result);
      setDownloadError(error instanceof Error ? error.message : "下载失败");
    }
  }

  async function runExport(scope?: { allow_unverified?: boolean }) {
    setIssues([]);
    setWarnings([]);
    setLastExport(null);
    setDownloadError(null);
    setCreateError(null);
    setPhase("preflight");
    try {
      const result = await api.post<ExportResponse>("/api/v1/exports", {
        project_id: projectId,
        kind,
        ...(scope ? { scope } : {}),
      });
      setIssues(result.checks.ok ? [] : result.checks.issues);
      await download(result);
    } catch (error) {
      const detail = (error as { detail?: { issues?: ExportIssue[] } }).detail;
      if (Array.isArray(detail?.issues)) {
        setIssues(detail.issues);
      } else {
        setCreateError(error instanceof Error ? error.message : "导出失败");
      }
    } finally {
      setPhase("idle");
    }
  }

  async function retryDownload() {
    if (!lastExport) return;
    setDownloadError(null);
    setPhase("download");
    try {
      await download(lastExport);
    } finally {
      setPhase("idle");
    }
  }

  const issueTexts = (issues ?? []).map((issue) => ({
    key: `${issue.code}:${issue.ref ?? issue.evidence_id ?? ""}`,
    label: ISSUE_LABELS[issue.code] ?? issue.code,
    ref: issue.ref ?? issue.evidence_id ?? "",
    raw: issue.code,
  }));

  const warningTexts = warnings.map((warning, index) => ({
    key: `${warning.product ?? ""}:${warning.reason ?? ""}:${omissionReference(warning)}:${index}`,
    product: OMISSION_PRODUCT_LABELS[warning.product ?? ""] ?? warning.product ?? "部分内容",
    reason: OMISSION_REASON_LABELS[warning.reason ?? ""] ?? warning.reason ?? "不可用",
    reference: omissionReference(warning),
  }));

  const showAllowUnverified = Boolean(issues && issues.length && !lastExport);
  const canRetryDownload = Boolean(lastExport && downloadError && lastExport.kind === kind);
  const primaryLabel =
    phase === "download"
      ? "下载中…"
      : phase === "preflight"
        ? "预检中…"
        : canRetryDownload
          ? "重新下载"
          : `生成并下载${kind === "markdown" ? " Markdown" : kind === "csv" ? " CSV" : " JSON"}`;

  return (
    <Dialog open={open} title="导出研究结果" onClose={onClose}>
      <div className="stack" style={{ gap: 14 }}>
        <div className="export-format-grid">
          {(["markdown", "csv", "json"] as ExportKind[]).map((option) => (
            <label key={option} className={`export-format-card${kind === option ? " active" : ""}`}>
              <input type="radio" name="export-kind" value={option} checked={kind === option} onChange={() => setKind(option)} />
              <span>{option === "markdown" ? "Markdown" : option.toUpperCase()}</span>
            </label>
          ))}
        </div>
        {issues && issues.length ? (
          <div className="notice" role="alert">
            <strong>预检问题（{issues.length}）：</strong>
            <ul style={{ margin: "4px 0 0 18px" }}>
              {issueTexts.slice(0, 8).map((issue) => (
                <li key={issue.key} className="tiny">
                  {issue.label}（{issue.ref}）
                  <code className="tiny">{issue.raw}</code>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {createError ? (
          <div className="error-block" role="alert">
            <strong>导出失败：</strong>
            {createError}
          </div>
        ) : null}
        {downloadError ? (
          <div className="error-block" role="alert">
            <strong>下载未完成：</strong>
            {downloadError}
            <span className="tiny"> 导出已创建，可重新下载，不会重复生成。</span>
          </div>
        ) : null}
        {warnings.length ? (
          <div className="notice" role="status" aria-live="polite">
            <strong>导出完成，以下内容未包含（{warnings.length}）：</strong>
            <ul style={{ margin: "4px 0 0 18px" }}>
              {warningTexts.map((warning) => (
                <li key={warning.key} className="tiny">
                  {warning.product}：{warning.reason}，本次导出已跳过
                  {warning.reference ? `（${warning.reference}）` : ""}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            aria-busy={busy}
            onClick={() => (canRetryDownload ? retryDownload() : runExport())}
            disabled={busy}
          >
            <Icon name="download" size={14} />
            <span>{primaryLabel}</span>
          </button>
          {showAllowUnverified ? (
            <label className="row tiny" style={{ gap: 6 }}>
              <input type="checkbox" checked={allowUnverified} onChange={(event) => setAllowUnverified(event.target.checked)} />
              明确允许导出未核验内容
            </label>
          ) : null}
          {showAllowUnverified && allowUnverified ? (
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => runExport({ allow_unverified: true })}
              disabled={busy}
            >
              仍要导出（含问题）
            </button>
          ) : null}
        </div>
        {counts ? (
          <p className="tiny muted" data-testid="export-counts" style={{ margin: 0 }}>
            将包含：文献 {counts.documents ?? 0} 篇 · 笔记 {counts.notes ?? 0} 条 · 疑问 {counts.questions ?? 0} 条 · 对话{" "}
            {counts.conversations ?? 0} 个（消息 {counts.messages ?? 0} 条） · 正文批注 {counts.annotations ?? 0} 条 · 证据{" "}
            {counts.evidence ?? 0} 条 · 矩阵单元格 {counts.matrix_cells ?? 0} 个 · 材料 {counts.materials ?? 0} 份 · 报告{" "}
            {counts.reports ?? 0} 份
          </p>
        ) : null}
        <p className="tiny muted" style={{ margin: 0 }}>
          导出仅读取本地已有结果（摘要、观点矩阵、研究材料、精读报告、研究笔记、我的疑问、项目对话与分支、正文批注及证据），不调用模型、不重新解析 PDF，也不自动生成缺失的报告或材料。
        </p>
        <p className="tiny muted" style={{ margin: 0 }}>
          项目内疑问、会话分支（parent/fork）、消息顺序与消息—证据关联随导出保留；已归档论文关联的缺失会列在导出警告中。导出不包含模型/服务设置或密钥，也不代表项目已在其他工作区恢复。
        </p>
        <p className="tiny muted" style={{ margin: 0 }}>
          导出的 JSON 可在“文献项目”页通过“从项目归档恢复”导入空工作区；归档不含 PDF 原文，恢复后需重新导入 PDF 才能阅读原文，对比矩阵、材料卡和精读报告等 AI 产物不在恢复范围。
        </p>
      </div>
    </Dialog>
  );
}
