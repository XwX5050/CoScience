import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectSummary } from "../../api/types";
import { useChat } from "../chat/ChatContext";
import "./shell.css";

interface ConversationItem {
  id: string;
  title: string;
  project_id: string | null;
  updated_at: string | null;
  has_messages: boolean;
}

interface ProjectDetail extends ProjectSummary {
  documents: Array<{ id: string }>;
}

function Icon({ name }: { name: "folder" | "document" | "matrix" | "link" | "question" | "settings" | "plus" | "collapse" }) {
  const paths = {
    folder: "M3 7a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
    document: "M6 3h8l4 4v14H6zM14 3v5h5M9 13h6M9 17h6",
    matrix: "M3 4h18v16H3zM3 10h18M9 4v16M15 4v16M3 15h18",
    link: "m9 15 6-6M7 17l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M17 7l1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0",
    question: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM9.5 9a2.5 2.5 0 0 1 5 0c0 2-2.5 2-2.5 4M12 17h.01",
    settings: "M12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7ZM19 12l2-1.5-2-3.4-2.4 1a8 8 0 0 0-2.6-1.5L13.5 2h-4L9 5.1a8 8 0 0 0-2.6 1.5l-2.3-1-2 3.4 2 1.5a7 7 0 0 0 0 3l-2 1.5 2 3.4 2.3-1A8 8 0 0 0 9 18.9l.5 3.1h4l.5-3.1a8 8 0 0 0 2.6-1.5l2.4 1 2-3.4-2-1.5c.1-.5.2-1 .2-1.5Z",
    plus: "M12 5v14M5 12h14",
    collapse: "m14 7-5 5 5 5M20 4v16",
  };
  return <svg className="shell-icon" aria-hidden="true" viewBox="0 0 24 24"><path d={paths[name]} /></svg>;
}

function formatConversationTime(value: string | null) {
  if (!value) return "";
  const date = new Date(value);
  const today = new Date();
  if (date.toDateString() === today.toDateString()) return "刚刚";
  if (Date.now() - date.getTime() < 7 * 86400000) return `${Math.max(1, Math.floor((Date.now() - date.getTime()) / 86400000))}d`;
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

export function AppShell({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const chat = useChat();
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: ProjectSummary[] }>("/api/v1/projects") });
  const conversations = useQuery({ queryKey: ["conversations"], queryFn: () => api.get<{ items: ConversationItem[] }>("/api/v1/conversations") });
  const routeProjectId = location.pathname.startsWith("/p/") ? location.pathname.split("/")[2] : null;
  const currentId = routeProjectId ?? projects.data?.items[0]?.id ?? null;
  const currentProject = projects.data?.items.find((project) => project.id === currentId) ?? null;
  const detail = useQuery({
    queryKey: ["project", currentId],
    queryFn: () => api.get<ProjectDetail>(`/api/v1/projects/${currentId}`),
    enabled: Boolean(currentId),
  });
  const firstDocumentId = detail.data?.documents[0]?.id;
  const navItems = currentId ? [
    { to: `/p/${currentId}/overview`, label: "概览", icon: "document" as const },
    { to: `/p/${currentId}/matrix`, label: "观点矩阵", icon: "matrix" as const },
    { to: `/p/${currentId}/evidence`, label: "证据与笔记", icon: "link" as const },
    { to: `/p/${currentId}/questions`, label: "我的疑问", icon: "question" as const },
    ...(firstDocumentId ? [{ to: `/p/${currentId}/pdf/${firstDocumentId}`, label: "阅读", icon: "document" as const }] : []),
  ] : [];

  return (
    <div className={`app-shell-v2${collapsed ? " sidebar-collapsed" : ""}${mobileOpen ? " nav-open" : ""}`}>
      <a className="skip-link" href="#main">跳到主要内容</a>
      <aside className="app-sidebar" aria-label="主导航">
        <div className="sidebar-brand-row">
          <Link className="sidebar-brand" to="/home" aria-label="CoScience 首页"><span className="sidebar-brand-mark">C</span><span className="sidebar-brand-name">CoScience</span></Link>
          <button type="button" className="shell-icon-button sidebar-collapse" aria-label={collapsed ? "展开侧边栏" : "收起侧边栏"} onClick={() => setCollapsed((value) => !value)}><Icon name="collapse" /></button>
        </div>
        <button type="button" className="sidebar-new-task" onClick={async () => { await chat.newTask(); navigate("/home"); setMobileOpen(false); }}><Icon name="plus" /><span>新任务</span></button>

        <section className="sidebar-section">
          <div className="sidebar-section-label">工作空间</div>
          <NavLink className="sidebar-nav-item" to="/projects" aria-label="项目管理"><Icon name="folder" /><span className="sidebar-label">项目管理</span><span className="sidebar-meta">{projects.data?.items.length ?? 0}</span></NavLink>
        </section>

        {currentProject && currentId ? (
          <section className="sidebar-section">
            <div className="sidebar-section-label"><span>当前项目</span><span>{detail.data?.documents.length ?? 0} 篇</span></div>
            <div className="sidebar-project-name" title={currentProject.name}>{currentProject.name}</div>
            <nav className="sidebar-nav-list" aria-label="当前项目内容">
              {navItems.map((item) => (
                <NavLink key={item.to} className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`} to={item.to}><Icon name={item.icon} /><span className="sidebar-label">{item.label}</span></NavLink>
              ))}
            </nav>
            <details className="sidebar-more">
              <summary>更多研究工具</summary>
              <NavLink className="sidebar-nav-item" to={`/p/${currentId}/materials`}><span className="sidebar-label">研究材料</span></NavLink>
              <NavLink className="sidebar-nav-item" to={`/p/${currentId}/tasks`}><span className="sidebar-label">任务</span></NavLink>
              <NavLink className="sidebar-nav-item" to={`/p/${currentId}/settings`}><span className="sidebar-label">项目设置</span></NavLink>
            </details>
          </section>
        ) : null}

        <section className="sidebar-section sidebar-history">
          <div className="sidebar-section-label">项目</div>
          <div className="conversation-groups">
            {(projects.data?.items ?? []).map((project) => {
              const items = (conversations.data?.items ?? []).filter((item) => item.project_id === project.id && item.has_messages);
              if (!items.length) return null;
              return (
                <details className="conversation-group" open key={project.id}>
                  <summary><Icon name="folder" /><span>{project.name}</span></summary>
                  <div className="conversation-list">
                    {items.map((item) => (
                      <button
                        type="button"
                        className={`conversation-item${item.id === chat.conversationId ? " active" : ""}`}
                        key={item.id}
                        title={item.title}
                        aria-label={item.title}
                        onClick={async () => { await chat.open(item.id); navigate("/home"); setMobileOpen(false); }}
                      >
                        <span>{item.title}</span><small>{formatConversationTime(item.updated_at)}</small>
                      </button>
                    ))}
                  </div>
                </details>
              );
            })}
          </div>
        </section>

        <div className="sidebar-footer">
          <span className="sidebar-avatar" aria-hidden="true">研</span>
          <div className="sidebar-account-copy"><strong>本地用户</strong><small>数据保留在这台电脑</small></div>
          <Link className="shell-icon-button" to="/settings" state={{ from: location }} aria-label="设置" title="设置"><Icon name="settings" /></Link>
        </div>
      </aside>
      <button type="button" className="sidebar-backdrop" aria-label="关闭导航" onClick={() => setMobileOpen(false)} />
      <main className="app-main" id="main">
        <button type="button" className="shell-icon-button mobile-menu" aria-label="打开导航" onClick={() => setMobileOpen(true)}>☰</button>
        {children}
      </main>
    </div>
  );
}
