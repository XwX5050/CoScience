import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { Dialog } from "../../components/Dialog";
import { Icon } from "../../components/Icon";
import type { ProjectSummary } from "../../api/types";
import { useUiStore } from "../../stores/ui";
import { useHealthStore } from "../../stores/health";
import { getRuntimeStatus } from "../../api/runtime";

interface ImportResult {
  filename: string;
  status: string;
  document_id?: string;
  paper_no?: string;
  message?: string;
  error?: { code: string; message: string };
}

interface Props {
  open: boolean;
  onClose: () => void;
  project: ProjectSummary | null;
  projects?: ProjectSummary[];
  onImported: (projectId: string, imported: number) => void;
}

export function ImportDialog({ open, onClose, project, projects = [], onImported }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const desktop = getRuntimeStatus().desktop;
  const [files, setFiles] = useState<File[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const [results, setResults] = useState<ImportResult[]>([]);
  const [targetId, setTargetId] = useState<string>(project?.id ?? "new");
  const [form, setForm] = useState({ name: "", research_direction: "", research_question: "", purpose: "" });
  const queryClient = useQueryClient();
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);

  useEffect(() => {
    if (open) setTargetId(project?.id ?? "new");
  }, [open, project?.id]);

  const selectedCount = desktop ? paths.length : files.length;

  const pickFiles = async () => {
    if (!desktop) {
      inputRef.current?.click();
      return;
    }
    try {
      const { open } = await import("@tauri-apps/plugin-dialog");
      const selected = await open({
        multiple: true,
        directory: false,
        filters: [{ name: "PDF 文档", extensions: ["pdf"] }],
      });
      if (selected) {
        setPaths(Array.isArray(selected) ? selected : [selected]);
        setResults([]);
      }
    } catch (error) {
      pushToast(error instanceof Error ? error.message : "无法打开文件选择器", "error");
    }
  };

  const upload = useMutation({
    mutationFn: async () => {
      let target: ProjectSummary | null = project && project.id === targetId ? project : projects.find((item) => item.id === targetId) ?? null;
      if (!target) {
        target = await api.post<ProjectSummary>("/api/v1/projects", {
          name: form.name.trim() || "我的文献项目",
          research_direction: form.research_direction,
          research_question: form.research_question,
          purpose: form.purpose,
        });
      }
      if (desktop) {
        const response = await api.post<{ project_id: string; files: ImportResult[]; imported: number }>(
          `/api/v1/projects/${target.id}/imports/paths`,
          { paths },
        );
        return { project: target, response };
      }
      const body = new FormData();
      files.forEach((file) => body.append("files", file));
      const response = await api.postForm<{ project_id: string; files: ImportResult[]; imported: number }>(
        `/api/v1/projects/${target.id}/imports`,
        body,
      );
      return { project: target, response };
    },
    onSuccess: ({ project: target, response }) => {
      setResults(response.files);
      void queryClient.invalidateQueries({ queryKey: ["bootstrap"] });
      void queryClient.invalidateQueries({ queryKey: ["project", target.id] });
      if (response.imported > 0) {
        pushToast(`已导入 ${response.imported} 篇文献（本地托管副本）`, "success");
        onImported(target.id, response.imported);
      } else {
        pushToast("没有新增文献；重复文件已自动跳过", "info");
      }
    },
    onError: (error) => {
      const message = error instanceof ApiError ? `${error.message}（${error.code}）` : "导入失败";
      pushToast(message, "error");
    },
  });

  return (
    <Dialog
      open={open}
      title="添加 PDF"
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="button" className="btn btn-primary" disabled={degraded || !selectedCount || upload.isPending} onClick={() => upload.mutate()}>
            {upload.isPending ? "导入中…" : `导入 ${selectedCount || ""} 篇`}
          </button>
        </>
      }
    >
      <div className="stack" style={{ gap: 14 }}>
        <div className="card-quiet row small" style={{ gap: 8 }}>
          <Icon name="shield" size={15} />
          <span>PDF 只在本机解析、建立索引；除当前任务所需的文本片段与证据别名外，不会上传整本文件。</span>
        </div>
        {projects.length || project ? (
          <label className="stack" style={{ gap: 5 }}>
            <span className="small">导入到</span>
            <select className="select" value={targetId} onChange={(event) => setTargetId(event.target.value)} aria-label="导入到项目">
              {projects.map((item) => (
                <option key={item.id} value={item.id}>{item.name}</option>
              ))}
              {project && !projects.some((item) => item.id === project.id) ? <option value={project.id}>{project.name}</option> : null}
              <option value="new">＋ 新建项目</option>
            </select>
          </label>
        ) : null}
        {targetId === "new" ? (
          <div className="field-grid">
            <label className="stack" style={{ gap: 4 }}>
              <span className="small">新建项目名称</span>
              <input className="input" value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} placeholder="例如：反馈机制文献综述" />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small">研究方向</span>
              <input className="input" value={form.research_direction} onChange={(event) => setForm({ ...form, research_direction: event.target.value })} />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small">研究问题</span>
              <input className="input" value={form.research_question} onChange={(event) => setForm({ ...form, research_question: event.target.value })} />
            </label>
            <label className="stack" style={{ gap: 4 }}>
              <span className="small">用途</span>
              <input className="input" value={form.purpose} onChange={(event) => setForm({ ...form, purpose: event.target.value })} />
            </label>
          </div>
        ) : (
          <p className="tiny muted" style={{ margin: 0 }}>将导入到所选项目。</p>
        )}
        {!desktop ? (
          <input
            ref={inputRef}
            className="sr-only"
            id="pdf-input"
            type="file"
            accept="application/pdf,.pdf"
            multiple
            onChange={(event) => {
              setFiles(Array.from(event.target.files ?? []));
              setResults([]);
            }}
          />
        ) : null}
        <button type="button" className="dropzone-btn" onClick={() => void pickFiles()}>
          <Icon name="upload" size={20} />
          <span>选择 PDF 文件</span>
          <span className="tiny muted">支持一次多选</span>
        </button>
        {desktop && paths.length ? (
          <div className="card-quiet stack" style={{ gap: 6 }}>
            {paths.map((path) => (
              <div key={path} className="row small" style={{ gap: 8 }}>
                <Icon name="file-text" size={14} />
                <span>{path.split("/").pop()}</span>
              </div>
            ))}
          </div>
        ) : null}
        {!desktop && files.length ? (
          <div className="card-quiet stack" style={{ gap: 6 }}>
            {files.map((file) => (
              <div key={file.name} className="row-between small">
                <span className="row" style={{ gap: 6 }}>
                  <Icon name="file-text" size={14} />
                  <span>{file.name}</span>
                </span>
                <span className="mono tiny muted">{(file.size / 1024 / 1024).toFixed(2)} MB</span>
              </div>
            ))}
          </div>
        ) : null}
        {results.length ? (
          <div className="card-quiet stack" style={{ gap: 6 }}>
            {results.map((result) => (
              <div key={result.filename} className="row-between small">
                <span>
                  {result.filename} {result.paper_no ? `· ${result.paper_no}` : ""}
                </span>
                <span className={result.status === "failed" ? "badge badge-danger" : result.status === "duplicate" ? "badge badge-warn" : "badge badge-ok"}>
                  {result.status === "failed" ? result.error?.message ?? "失败" : result.status === "duplicate" ? "重复，已跳过" : "已导入"}
                </span>
              </div>
            ))}
          </div>
        ) : null}
      </div>
    </Dialog>
  );
}
