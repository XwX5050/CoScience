import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useInRouterContext } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectRestoreResult } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";

const MAX_RESTORE_BYTES = 64 * 1024 * 1024;

const RESTORE_SECTION_LABELS: Record<string, string> = {
  matrix: "对比矩阵",
  materials: "材料卡",
  reports: "精读报告",
  pdf_files: "PDF 原文",
};

function restoreSectionLabel(section: string): string {
  return RESTORE_SECTION_LABELS[section] ?? section;
}

function readFileText(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("读取文件失败"));
    reader.readAsText(file);
  });
}

export function ArchiveRestorePanel({ onOpenProject }: { onOpenProject?: () => void }) {
  const queryClient = useQueryClient();
  const inRouter = useInRouterContext();
  const pushToast = useUiStore((state) => state.pushToast);
  const [restoreFile, setRestoreFile] = useState<File | null>(null);
  const [restoreInputKey, setRestoreInputKey] = useState(0);
  const [restorePhase, setRestorePhase] = useState<"idle" | "reading" | "restoring">("idle");
  const [restoreResult, setRestoreResult] = useState<ProjectRestoreResult | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const restoreInputRef = useRef<HTMLInputElement>(null);

  async function restoreArchive() {
    if (!restoreFile || restorePhase !== "idle") return;
    setRestoreError(null);
    setRestoreResult(null);
    if (restoreFile.size > MAX_RESTORE_BYTES) {
      setRestoreError("项目归档超过 64 MB 上限，已拒绝读取。");
      return;
    }
    setRestorePhase("reading");
    try {
      // Parse only for early feedback. The request below must send the original
      // File bytes so 1e400/large integers are never rewritten by JSON.stringify.
      JSON.parse(await readFileText(restoreFile));
    } catch {
      setRestorePhase("idle");
      setRestoreError("文件不是有效的 JSON，请选择由本应用导出的项目归档。");
      return;
    }
    setRestorePhase("restoring");
    try {
      const result = await api.postRaw<ProjectRestoreResult>(
        "/api/v1/projects/restore",
        restoreFile,
        "application/json",
      );
      setRestoreResult(result);
      setRestoreFile(null);
      setRestoreInputKey((value) => value + 1);
      pushToast(
        result.status === "duplicate" ? "该归档已恢复过，未重复导入" : `项目“${result.project.name}”已恢复`,
        "success",
      );
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["bootstrap"] });
    } catch (error) {
      setRestoreError(error instanceof Error ? error.message : "恢复失败");
    } finally {
      setRestorePhase("idle");
    }
  }

  const restoreWarnings = (restoreResult?.warnings ?? []).filter((warning) => warning.code !== "PDF_NOT_INCLUDED");

  return (
    <div className="settings-section">
      <h2>归档与恢复</h2>
      <section className="card stack" aria-label="从项目归档恢复">
        <h3 style={{ fontSize: 14 }}>从项目归档恢复</h3>
        <p className="tiny muted" style={{ margin: 0 }}>
          归档不含 PDF 原文。
        </p>
        <div className="stack" style={{ gap: 6 }}>
          <label htmlFor="restore-archive-input" className="small muted">
            项目归档 JSON 文件
          </label>
          <input
            ref={restoreInputRef}
            id="restore-archive-input"
            key={restoreInputKey}
            className="sr-only"
            type="file"
            accept="application/json,.json"
            aria-label="项目归档 JSON 文件"
            disabled={restorePhase !== "idle"}
            onChange={(event) => {
              setRestoreFile(event.target.files?.[0] ?? null);
              setRestoreResult(null);
              setRestoreError(null);
            }}
          />
          <div className={`file-picker-field${restoreFile ? " has-file" : ""}`}>
            <button
              type="button"
              className="btn btn-sm"
              disabled={restorePhase !== "idle"}
              onClick={() => restoreInputRef.current?.click()}
            >
              <Icon name="folder-open" size={13} />
              <span>{restoreFile ? "更换文件" : "选择 JSON 文件"}</span>
            </button>
            <div className="file-picker-meta">
              {restoreFile ? (
                <>
                  <span className="file-picker-name" title={restoreFile.name}>
                    {restoreFile.name}
                  </span>
                  <span className="file-picker-size">
                    {(restoreFile.size / 1024 / 1024).toFixed(2)} MB
                  </span>
                </>
              ) : (
                <span className="file-picker-placeholder">
                  未选择文件
                </span>
              )}
            </div>
            {restoreFile ? (
              <button
                type="button"
                className="btn btn-ghost btn-icon"
                aria-label="清除所选文件"
                disabled={restorePhase !== "idle"}
                onClick={() => {
                  setRestoreFile(null);
                  setRestoreInputKey((value) => value + 1);
                  setRestoreResult(null);
                  setRestoreError(null);
                }}
              >
                <Icon name="x" size={13} />
              </button>
            ) : null}
          </div>
        </div>
        <div className="row">
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={!restoreFile || restorePhase !== "idle"}
            onClick={() => void restoreArchive()}
          >
            <Icon name="upload" size={14} />
            <span>{restorePhase === "reading" ? "读取中…" : restorePhase === "restoring" ? "恢复中…" : "恢复项目"}</span>
          </button>
        </div>
        {restoreError ? (
          <div className="error-block" role="alert">
            <strong>恢复失败：</strong>
            {restoreError}
          </div>
        ) : null}
        {restoreResult ? (
          <div className="notice stack" style={{ gap: 6 }} role="status" aria-live="polite" data-testid="restore-result">
            <strong>{restoreResult.status === "duplicate" ? "该归档已恢复过，未重复导入。" : "恢复完成："}</strong>
            <div className="tiny">
              文献 {restoreResult.counts.documents} 篇 · 证据 {restoreResult.counts.evidence} 条 · 疑问{" "}
              {restoreResult.counts.questions} 条 · 对话 {restoreResult.counts.conversations} 个（消息{" "}
              {restoreResult.counts.messages} 条） · 正文批注 {restoreResult.counts.annotations} 条 · 笔记{" "}
              {restoreResult.counts.notes} 条
            </div>
            {restoreResult.assets.pdf_missing_document_ids.length ? (
              <div className="tiny">
                缺失 PDF 原文的论文 {restoreResult.assets.pdf_missing_document_ids.length} 篇：当前仅恢复元数据与证据定位。
              </div>
            ) : null}
            <div className="tiny">{restoreResult.assets.note}</div>
            {restoreWarnings.map((warning) => (
              <div key={warning.code} className="tiny">
                {warning.message}
              </div>
            ))}
            {restoreResult.unrestored.length ? (
              <div className="tiny muted">
                未恢复：{restoreResult.unrestored.map((item) => restoreSectionLabel(item.section)).join("、")}。
              </div>
            ) : null}
            <div>
              {inRouter ? (
                <Link className="btn btn-sm btn-primary" to={`/p/${restoreResult.project_id}/overview`} onClick={onOpenProject}>
                  打开恢复的项目
                </Link>
              ) : (
                <a className="btn btn-sm btn-primary" href={`/p/${restoreResult.project_id}/overview`}>
                  打开恢复的项目
                </a>
              )}
            </div>
          </div>
        ) : null}
      </section>
    </div>
  );
}
