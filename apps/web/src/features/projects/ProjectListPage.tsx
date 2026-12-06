import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectRestoreResult, ProjectSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { ImportDialog } from "./ImportDialog";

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

export function ProjectListPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const pushToast = useUiStore((state) => state.pushToast);
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: ProjectSummary[] }>("/api/v1/projects") });
  const [form, setForm] = useState({ name: "", research_direction: "", research_question: "", purpose: "" });
  const [importFor, setImportFor] = useState<ProjectSummary | null>(null);
  const [restoreFile, setRestoreFile] = useState<File | null>(null);
  const [restoreInputKey, setRestoreInputKey] = useState(0);
  const [restorePhase, setRestorePhase] = useState<"idle" | "reading" | "restoring">("idle");
  const [restoreResult, setRestoreResult] = useState<ProjectRestoreResult | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);

  const create = useMutation({
    mutationFn: () => api.post<ProjectSummary>("/api/v1/projects", form),
    onSuccess: (project) => {
      setForm({ name: "", research_direction: "", research_question: "", purpose: "" });
      pushToast("项目已创建", "success");
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["bootstrap"] });
      navigate(`/p/${project.id}/overview`);
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "创建项目失败", "error"),
  });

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
    <div className="workspace-v2">
      <div className="surface stack" style={{ gap: 20 }}>
        <div className="ws-head" style={{ marginBottom: 2 }}>
          <div className="ws-head-title-group">
            <h1 style={{ fontSize: 19 }}>文献项目</h1>
            <p className="tiny muted" style={{ margin: 0 }}>
              每个项目独立保存文献包、研究方向与证据。
            </p>
          </div>
          <Link className="btn btn-sm" to="/home">
            <Icon name="arrow-left" size={13} />
            <span>返回对话</span>
          </Link>
        </div>

        <section className="card stack" aria-label="新建项目">
          <h2 style={{ fontSize: 14 }}>新建项目</h2>
          <div className="field-grid">
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">项目名称</span>
              <input
                className="input"
                aria-label="项目名称"
                value={form.name}
                onChange={(event) => setForm({ ...form, name: event.target.value })}
                placeholder="例如：反馈机制文献综述"
              />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">研究方向</span>
              <input
                className="input"
                aria-label="研究方向"
                value={form.research_direction}
                onChange={(event) => setForm({ ...form, research_direction: event.target.value })}
                placeholder="例如：教育技术中的反馈机制"
              />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">研究问题</span>
              <input
                className="input"
                aria-label="研究问题"
                value={form.research_question}
                onChange={(event) => setForm({ ...form, research_question: event.target.value })}
                placeholder="例如：不同反馈层级如何影响学习效果？"
              />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small muted">用途</span>
              <input
                className="input"
                aria-label="用途"
                value={form.purpose}
                onChange={(event) => setForm({ ...form, purpose: event.target.value })}
                placeholder="例如：文献综述 / 课程论文"
              />
            </label>
          </div>
          <div className="row">
            <button type="button" className="btn btn-primary btn-sm" disabled={!form.name.trim() || create.isPending} onClick={() => create.mutate()}>
              <Icon name="plus" size={14} />
              <span>{create.isPending ? "创建中…" : "创建并打开"}</span>
            </button>
          </div>
        </section>

        <section className="card stack" aria-label="从项目归档恢复">
          <h2 style={{ fontSize: 14 }}>从项目归档恢复</h2>
          <p className="tiny muted" style={{ margin: 0 }}>
            选择由本应用导出的 JSON 项目归档。可恢复论文元数据与证据定位、我的疑问及其关联、项目对话与分支、消息顺序与证据关联、正文批注和研究笔记。
          </p>
          <p className="tiny muted" style={{ margin: 0 }}>
            归档不含 PDF 原文、模型/服务设置或密钥。恢复的论文只能查看元数据与引用，阅读原文、重新解析或全文检索前需重新导入 PDF；对比矩阵、材料卡和精读报告等 AI 产物不会被恢复。
          </p>
          <label className="stack" style={{ gap: 4 }}>
            <span className="small muted">项目归档 JSON 文件</span>
            <input
              key={restoreInputKey}
              className="input"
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
          </label>
          {restoreFile ? (
            <div className="tiny muted">
              已选择：{restoreFile.name}（{(restoreFile.size / 1024 / 1024).toFixed(2)} MB）
            </div>
          ) : null}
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
                <Link className="btn btn-sm btn-primary" to={`/p/${restoreResult.project_id}/overview`}>
                  打开恢复的项目
                </Link>
              </div>
            </div>
          ) : null}
        </section>

        <section className="stack" aria-label="项目列表">
          <h2 style={{ fontSize: 14 }}>全部项目</h2>
          {(projects.data?.items ?? []).map((project) => (
            <div key={project.id} className="card row-between" style={{ flexWrap: "wrap", padding: "12px 14px" }}>
              <div className="row" style={{ gap: 10, minWidth: 0 }}>
                <span className="provider-avatar" aria-hidden="true">
                  <Icon name="folder" size={16} />
                </span>
                <div className="stack" style={{ gap: 2, minWidth: 0 }}>
                  <strong style={{ fontSize: 13.5 }}>{project.name}</strong>
                  <div className="tiny muted">{project.research_direction || "未填写研究方向"}</div>
                </div>
              </div>
              <div className="row">
                <button type="button" className="btn btn-sm" onClick={() => setImportFor(project)}>
                  <Icon name="upload" size={12} />
                  <span>添加 PDF</span>
                </button>
                <Link className="btn btn-sm btn-primary" to={`/p/${project.id}/overview`}>
                  打开
                </Link>
              </div>
            </div>
          ))}
          {!projects.data?.items.length ? <div className="empty-state">还没有项目。先新建一个，再添加 PDF。</div> : null}
        </section>
      </div>
      <ImportDialog
        open={Boolean(importFor)}
        onClose={() => setImportFor(null)}
        project={importFor}
        projects={projects.data?.items ?? []}
        onImported={(projectId) => {
          setImportFor(null);
          void queryClient.invalidateQueries({ queryKey: ["projects"] });
          navigate(`/p/${projectId}/overview`);
        }}
      />
    </div>
  );
}
