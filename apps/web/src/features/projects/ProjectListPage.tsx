import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { ImportDialog } from "./ImportDialog";

export function ProjectListPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: ProjectSummary[] }>("/api/v1/projects") });
  const [importFor, setImportFor] = useState<ProjectSummary | null>(null);

  return (
    <div className="workspace-v2">
      <div className="surface stack" style={{ gap: 28 }}>
        <div className="ws-head" style={{ marginBottom: 2 }}>
          <div className="ws-head-title-group">
            <h1 style={{ fontSize: 19 }}>文献项目</h1>
          </div>
          <Link className="btn btn-sm" to="/home">
            <Icon name="arrow-left" size={13} />
            <span>返回对话</span>
          </Link>
        </div>

        <section className="stack" aria-label="项目列表">
          <h2 style={{ fontSize: 14 }}>全部项目</h2>
          {(projects.data?.items ?? []).map((project) => (
            <div key={project.id} className="card row-between" style={{ flexWrap: "wrap", padding: "16px 20px" }}>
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
          {!projects.data?.items.length ? <div className="empty-state">暂无项目</div> : null}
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
