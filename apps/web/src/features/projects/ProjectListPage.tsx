import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { ImportDialog } from "./ImportDialog";

export function ProjectListPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const pushToast = useUiStore((state) => state.pushToast);
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: ProjectSummary[] }>("/api/v1/projects") });
  const [form, setForm] = useState({ name: "", research_direction: "", research_question: "", purpose: "" });
  const [importFor, setImportFor] = useState<ProjectSummary | null>(null);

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
