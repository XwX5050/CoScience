import { useEffect, useRef, useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { getRuntimeStatus } from "../../api/runtime";
import type { ProjectSummary } from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { Icon } from "../../components/Icon";
import { useHealthStore } from "../../stores/health";
import { useUiStore } from "../../stores/ui";

interface Props {
  open: boolean;
  onClose: () => void;
  onCreated: (project: ProjectSummary) => void;
}

const INITIAL_FORM = {
  name: "",
  research_direction: "",
  research_question: "",
  purpose: "",
};

export function CreateProjectDialog({ open, onClose, onCreated }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const desktop = getRuntimeStatus().desktop;
  const queryClient = useQueryClient();
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);

  const [step, setStep] = useState<1 | 2>(1);
  const [form, setForm] = useState(INITIAL_FORM);
  const [files, setFiles] = useState<File[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const [createdProject, setCreatedProject] = useState<ProjectSummary | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setStep(1);
    setForm(INITIAL_FORM);
    setFiles([]);
    setPaths([]);
    setCreatedProject(null);
    setSubmitting(false);
    setError(null);
  }, [open]);

  const selectedCount = desktop ? paths.length : files.length;

  const handleClose = () => {
    if (submitting) return;
    onClose();
  };

  const goNext = (event?: FormEvent) => {
    event?.preventDefault();
    if (!form.name.trim()) {
      setError("请填写项目名称");
      return;
    }
    setError(null);
    setStep(2);
  };

  const pickFiles = async () => {
    if (!desktop) {
      inputRef.current?.click();
      return;
    }
    try {
      const { open: openFilePicker } = await import("@tauri-apps/plugin-dialog");
      const selected = await openFilePicker({
        multiple: true,
        directory: false,
        filters: [{ name: "PDF 文档", extensions: ["pdf"] }],
      });
      if (selected) {
        const next = Array.isArray(selected) ? selected : [selected];
        setPaths((current) => [...current, ...next.filter((item) => !current.includes(item))]);
        setError(null);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "无法打开文件选择器");
    }
  };

  const submitProject = async () => {
    if (submitting || degraded) return;
    setSubmitting(true);
    setError(null);
    try {
      const project =
        createdProject ??
        (await api.post<ProjectSummary>("/api/v1/projects", {
          name: form.name.trim(),
          research_direction: form.research_direction.trim(),
          research_question: form.research_question.trim(),
          purpose: form.purpose.trim(),
        }));
      setCreatedProject(project);

      let imported = 0;
      if (selectedCount > 0) {
        if (desktop) {
          const response = await api.post<{ imported: number }>(
            `/api/v1/projects/${project.id}/imports/paths`,
            { paths },
          );
          imported = response.imported;
        } else {
          const body = new FormData();
          files.forEach((file) => body.append("files", file));
          const response = await api.postForm<{ imported: number }>(
            `/api/v1/projects/${project.id}/imports`,
            body,
          );
          imported = response.imported;
        }
      }

      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["projects"] }),
        queryClient.invalidateQueries({ queryKey: ["bootstrap"] }),
        queryClient.invalidateQueries({ queryKey: ["project", project.id] }),
      ]);

      pushToast(
        imported > 0 ? `项目「${project.name}」已创建，已导入 ${imported} 篇文献` : `项目「${project.name}」已创建`,
        "success",
      );
      onCreated(project);
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : "操作失败");
    } finally {
      setSubmitting(false);
    }
  };

  const finishLabel = submitting
    ? "处理中…"
    : selectedCount > 0
      ? `创建并导入 ${selectedCount} 篇 PDF`
      : "创建并打开";

  return (
    <Dialog
      open={open}
      title="新建项目"
      onClose={handleClose}
      footer={
        step === 1 ? (
          <>
            <button type="button" className="btn" onClick={handleClose}>
              取消
            </button>
            <button
              type="submit"
              form="create-project-step1-form"
              className="btn btn-primary"
              disabled={!form.name.trim()}
            >
              <span>下一步：导入 PDF</span>
              <Icon name="arrow-right" size={14} />
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={submitting || Boolean(createdProject)}
              onClick={() => {
                setError(null);
                setStep(1);
              }}
            >
              上一步
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={degraded || submitting}
              onClick={() => void submitProject()}
            >
              <span>{finishLabel}</span>
            </button>
          </>
        )
      }
    >
      <div className="stack" style={{ gap: 18 }}>
        <div className="wizard-steps" aria-label="创建步骤">
          <div className={`wizard-step${step === 1 ? " is-active" : " is-done"}`}>
            <span className="wizard-step-badge">{step > 1 ? <Icon name="check" size={11} /> : "1"}</span>
            <span>项目信息</span>
          </div>
          <span className="wizard-step-line" aria-hidden="true" />
          <div className={`wizard-step${step === 2 ? " is-active" : ""}`}>
            <span className="wizard-step-badge">2</span>
            <span>导入 PDF</span>
          </div>
        </div>

        {step === 1 ? (
          <form id="create-project-step1-form" className="stack" style={{ gap: 14 }} onSubmit={goNext}>
            <label className="stack" style={{ gap: 6 }}>
              <span className="small">项目名称</span>
              <input
                className="input"
                aria-label="项目名称"
                autoFocus
                required
                value={form.name}
                onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))}
                placeholder="例如：反馈机制文献综述"
              />
            </label>
            <label className="stack" style={{ gap: 6 }}>
              <span className="small">研究方向</span>
              <input
                className="input"
                aria-label="研究方向"
                value={form.research_direction}
                onChange={(event) => setForm((current) => ({ ...current, research_direction: event.target.value }))}
                placeholder="例如：教育技术中的反馈机制"
              />
            </label>
            <label className="stack" style={{ gap: 6 }}>
              <span className="small">研究问题</span>
              <input
                className="input"
                aria-label="研究问题"
                value={form.research_question}
                onChange={(event) => setForm((current) => ({ ...current, research_question: event.target.value }))}
                placeholder="例如：不同反馈层级如何影响学习效果？"
              />
            </label>
            <label className="stack" style={{ gap: 6 }}>
              <span className="small">用途</span>
              <input
                className="input"
                aria-label="用途"
                value={form.purpose}
                onChange={(event) => setForm((current) => ({ ...current, purpose: event.target.value }))}
                placeholder="例如：文献综述 / 课程论文"
              />
            </label>
          </form>
        ) : (
          <div className="stack" style={{ gap: 14 }}>
            <div className="wizard-project-summary">
              <Icon name="folder" size={14} />
              <strong>{form.name}</strong>
              {form.research_direction.trim() ? (
                <span className="tiny muted">{form.research_direction.trim()}</span>
              ) : null}
            </div>

            {!desktop ? (
              <input
                ref={inputRef}
                id="create-project-pdf-input"
                className="sr-only"
                type="file"
                accept="application/pdf,.pdf"
                multiple
                onChange={(event) => {
                  const chosen = Array.from(event.target.files ?? []);
                  if (chosen.length) {
                    setFiles((current) => [...current, ...chosen]);
                    setError(null);
                  }
                  event.currentTarget.value = "";
                }}
              />
            ) : null}

            <button type="button" className="dropzone-btn" onClick={() => void pickFiles()}>
              <Icon name="upload" size={20} />
              <span>选择 PDF 文件</span>
            </button>

            {desktop && paths.length ? (
              <div className="wizard-file-list">
                {paths.map((item) => {
                  const filename = item.split("/").pop() || item;
                  return (
                    <div key={item} className="wizard-file-row">
                      <span className="row" style={{ gap: 8, minWidth: 0 }}>
                        <Icon name="file-text" size={14} />
                        <span className="wizard-file-name">{filename}</span>
                      </span>
                      <button
                        type="button"
                        className="btn btn-ghost btn-icon"
                        aria-label={`移除 ${filename}`}
                        onClick={() => setPaths((current) => current.filter((entry) => entry !== item))}
                      >
                        <Icon name="x" size={13} />
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : null}

            {!desktop && files.length ? (
              <div className="wizard-file-list">
                {files.map((file, index) => (
                  <div key={`${file.name}-${file.size}-${index}`} className="wizard-file-row">
                    <span className="row" style={{ gap: 8, minWidth: 0 }}>
                      <Icon name="file-text" size={14} />
                      <span className="wizard-file-name">{file.name}</span>
                    </span>
                    <span className="row" style={{ gap: 8 }}>
                      <span className="mono tiny muted">{(file.size / 1024 / 1024).toFixed(2)} MB</span>
                      <button
                        type="button"
                        className="btn btn-ghost btn-icon"
                        aria-label={`移除 ${file.name}`}
                        onClick={() => setFiles((current) => current.filter((_, itemIndex) => itemIndex !== index))}
                      >
                        <Icon name="x" size={13} />
                      </button>
                    </span>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        )}

        {error ? (
          <div className="error-block" role="alert">
            <span>{error}</span>
          </div>
        ) : null}
      </div>
    </Dialog>
  );
}
