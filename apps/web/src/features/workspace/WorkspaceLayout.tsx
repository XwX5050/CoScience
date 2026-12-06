import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, Outlet, useLocation, useOutletContext, useParams } from "react-router-dom";
import { api } from "../../api/client";
import type { DocumentSummary, ProjectSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { AgentDrawer } from "../chat/AgentDrawer";
import { ExportDialog } from "../exports/ExportDialog";
import { TaskStatusBar } from "./TaskStatusBar";
import { useProjectEvents } from "./useProjectEvents";

export interface ProjectDetail extends ProjectSummary {
  documents: DocumentSummary[];
  matrix: { id: string; status: string; artifact_version: number } | null;
}

export interface WorkspaceContext {
  project: ProjectDetail;
  refetch: () => void;
}

export function useWorkspace(): WorkspaceContext {
  return useOutletContext<WorkspaceContext>();
}

function getSectionLabel(pathname: string): string {
  if (pathname.endsWith("/matrix")) return "观点矩阵";
  if (pathname.endsWith("/evidence")) return "证据与笔记";
  if (pathname.endsWith("/questions")) return "我的疑问";
  if (pathname.endsWith("/materials")) return "研究材料";
  if (pathname.endsWith("/tasks")) return "任务";
  if (pathname.endsWith("/settings")) return "项目设置";
  return "概览";
}

export function WorkspaceLayout() {
  const { projectId = "" } = useParams();
  const location = useLocation();
  const drawerOpen = useUiStore((state) => state.drawerOpen);
  const setDrawerOpen = useUiStore((state) => state.setDrawerOpen);
  const [exportOpen, setExportOpen] = useState(false);
  const project = useQuery({
    queryKey: ["project", projectId],
    queryFn: () => api.get<ProjectDetail>(`/api/v1/projects/${projectId}`),
    enabled: Boolean(projectId),
  });
  useProjectEvents(projectId || null);

  if (project.isLoading) {
    return (
      <div className="workspace-v2">
        <div className="empty-state">正在打开项目…</div>
      </div>
    );
  }

  if (project.isError || !project.data) {
    return (
      <div className="workspace-v2">
        <div className="empty-state stack" style={{ alignItems: "center" }}>
          <p>项目不存在或已被删除。</p>
          <Link className="btn" to="/home">返回对话首页</Link>
        </div>
      </div>
    );
  }

  const detail = project.data;
  const sectionLabel = getSectionLabel(location.pathname);
  const outlet = <Outlet context={{ project: detail, refetch: () => void project.refetch() } satisfies WorkspaceContext} />;

  if (location.pathname.includes("/pdf/")) {
    return (
      <>
        <div className="reader-workspace">
          <TaskStatusBar projectId={projectId} />
          {outlet}
        </div>
        <AgentDrawer projectId={projectId} />
      </>
    );
  }

  return (
    <>
      <div className="workspace-v2">
        <header className="ws-head">
          <div className="ws-head-title-group">
            <div className="ws-breadcrumb">
              <Icon name="folder" size={13} />
              <span>{detail.name}</span>
              <span className="ws-breadcrumb-sep" aria-hidden="true">/</span>
              <span className="ws-breadcrumb-current">{sectionLabel}</span>
            </div>
            <h1>{detail.research_question || detail.research_direction || "文献项目"}</h1>
          </div>
          <div className="ws-actions">
            <button type="button" className="btn btn-sm" onClick={() => setExportOpen(true)} aria-expanded={exportOpen}>
              <Icon name="download" size={13} />
              <span>导出</span>
            </button>
            <button
              type="button"
              className={`btn btn-sm${drawerOpen ? " btn-primary" : ""}`}
              onClick={() => setDrawerOpen(!drawerOpen)}
              aria-expanded={drawerOpen}
            >
              <Icon name="message" size={13} />
              <span>{drawerOpen ? "收起 Agent" : "问 Agent"}</span>
            </button>
          </div>
        </header>
        <div className="ws-body">
          <div className="surface stack">
            <TaskStatusBar projectId={projectId} />
            {outlet}
          </div>
        </div>
      </div>
      <AgentDrawer projectId={projectId} />
      <ExportDialog projectId={projectId} open={exportOpen} onClose={() => setExportOpen(false)} />
    </>
  );
}
