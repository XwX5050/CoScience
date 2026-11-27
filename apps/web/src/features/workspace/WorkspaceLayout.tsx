import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, NavLink, Outlet, useLocation, useOutletContext, useParams } from "react-router-dom";
import { api } from "../../api/client";
import type { DocumentSummary, ProjectSummary } from "../../api/types";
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

const TABS = [
  { to: "overview", label: "概览" },
  { to: "matrix", label: "观点矩阵" },
  { to: "evidence", label: "证据与笔记" },
  { to: "questions", label: "我的疑问" },
];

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
    return <div className="empty-state">正在打开项目…</div>;
  }

  if (project.isError || !project.data) {
    return (
      <div className="empty-state stack" style={{ alignItems: "center" }}>
        <p>项目不存在或已被删除。</p>
        <Link className="btn" to="/home">返回对话首页</Link>
      </div>
    );
  }

  const detail = project.data;
  const outlet = <Outlet context={{ project: detail, refetch: () => void project.refetch() } satisfies WorkspaceContext} />;

  if (location.pathname.includes("/pdf/")) {
    return (
      <>
        <div className="reader-workspace"><TaskStatusBar projectId={projectId} />{outlet}</div>
        <AgentDrawer projectId={projectId} />
      </>
    );
  }

  return (
    <>
      <div className="workspace-v2">
        <header className="ws-head">
          <div>
            <div className="tiny muted">{detail.name}</div>
            <h1 style={{ fontSize: 20 }}>{detail.research_question || detail.research_direction || "文献项目"}</h1>
          </div>
          <div className="row" style={{ flexWrap: "wrap" }}>
            <nav className="ws-tabs" aria-label="工作区页面">
              {TABS.map((tab) => (
                <NavLink key={tab.to} to={tab.to} className={({ isActive }) => `ws-tab${isActive ? " active" : ""}`}>
                  {tab.label}
                </NavLink>
              ))}
            </nav>
            <button type="button" className="btn btn-sm" onClick={() => setExportOpen(true)} aria-expanded={exportOpen}>导出</button>
            <button type="button" className="btn btn-sm" onClick={() => setDrawerOpen(!drawerOpen)} aria-expanded={drawerOpen}>
              {drawerOpen ? "收起 Agent" : "问 Agent"}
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
