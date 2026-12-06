import { useCallback, useEffect, useState, type CSSProperties, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectSummary } from "../../api/types";
import { BrandMark, Icon } from "../../components/Icon";
import { useThemeStore } from "../../stores/theme";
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

const SIDEBAR_WIDTH_KEY = "coscience.sidebarWidth";
const DEFAULT_SIDEBAR_WIDTH = 240;
const MIN_SIDEBAR_WIDTH = 208;
const MAX_SIDEBAR_WIDTH = 320;

function readSidebarWidth(): number {
  try {
    const raw = window.localStorage?.getItem(SIDEBAR_WIDTH_KEY);
    const parsed = raw ? Number(raw) : NaN;
    if (Number.isFinite(parsed)) {
      return Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, parsed));
    }
  } catch {
    /* ignore storage errors */
  }
  return DEFAULT_SIDEBAR_WIDTH;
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
  const resolvedTheme = useThemeStore((state) => state.resolvedTheme);
  const toggleTheme = useThemeStore((state) => state.toggleTheme);
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => readSidebarWidth());
  const [resizing, setResizing] = useState(false);

  useEffect(() => {
    try {
      window.localStorage?.setItem(SIDEBAR_WIDTH_KEY, String(sidebarWidth));
    } catch {
      /* ignore */
    }
  }, [sidebarWidth]);

  const startResize = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      if (collapsed) return;
      event.preventDefault();
      const startX = event.clientX;
      const startWidth = sidebarWidth;
      setResizing(true);

      const onMove = (moveEvent: PointerEvent) => {
        const next = Math.min(MAX_SIDEBAR_WIDTH, Math.max(MIN_SIDEBAR_WIDTH, startWidth + (moveEvent.clientX - startX)));
        setSidebarWidth(next);
      };
      const onUp = () => {
        setResizing(false);
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    },
    [collapsed, sidebarWidth],
  );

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
  const navItems = currentId
    ? [
        { to: `/p/${currentId}/overview`, label: "概览", icon: "file-text" as const },
        { to: `/p/${currentId}/matrix`, label: "观点矩阵", icon: "grid" as const },
        { to: `/p/${currentId}/evidence`, label: "证据与笔记", icon: "quote" as const },
        { to: `/p/${currentId}/questions`, label: "我的疑问", icon: "help" as const },
        ...(firstDocumentId ? [{ to: `/p/${currentId}/pdf/${firstDocumentId}`, label: "阅读", icon: "book" as const }] : []),
      ]
    : [];

  return (
    <div
      className={`app-shell-v2${collapsed ? " sidebar-collapsed" : ""}${mobileOpen ? " nav-open" : ""}${resizing ? " is-resizing" : ""}`}
      style={{ "--sidebar-width": `${sidebarWidth}px` } as CSSProperties}
    >
      <a className="skip-link" href="#main">跳到主要内容</a>
      <aside className="app-sidebar" aria-label="主导航">
        <div className="sidebar-brand-row">
          <Link className="sidebar-brand" to="/home" aria-label="CoScience 首页">
            <BrandMark size={22} />
            <span className="sidebar-brand-name">CoScience</span>
          </Link>
          <button
            type="button"
            className="shell-icon-button sidebar-collapse"
            aria-label={collapsed ? "展开侧边栏" : "收起侧边栏"}
            title={collapsed ? "展开侧边栏" : "收起侧边栏"}
            onClick={() => setCollapsed((value) => !value)}
          >
            <Icon name="panel-left" size={15} />
          </button>
        </div>

        <button
          type="button"
          className="sidebar-new-task"
          onClick={async () => {
            await chat.newTask();
            navigate("/home");
            setMobileOpen(false);
          }}
        >
          <Icon name="pen" size={14} />
          <span>新任务</span>
        </button>

        <section className="sidebar-section">
          <div className="sidebar-section-label">工作空间</div>
          <NavLink
            className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`}
            to="/projects"
            aria-label="项目管理"
            onClick={() => setMobileOpen(false)}
          >
            <Icon name="folder" size={15} />
            <span className="sidebar-label">项目管理</span>
            <span className="sidebar-meta">{projects.data?.items.length ?? 0}</span>
          </NavLink>
        </section>

        {currentProject && currentId ? (
          <section className="sidebar-section">
            <div className="sidebar-section-label">
              <span>当前项目</span>
              <span className="mono">{detail.data?.documents.length ?? 0} 篇</span>
            </div>
            <div className="sidebar-project-name" title={currentProject.name}>{currentProject.name}</div>
            <nav className="sidebar-nav-list" aria-label="当前项目内容">
              {navItems.map((item) => (
                <NavLink
                  key={item.to}
                  className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`}
                  to={item.to}
                  onClick={() => setMobileOpen(false)}
                >
                  <Icon name={item.icon} size={15} />
                  <span className="sidebar-label">{item.label}</span>
                </NavLink>
              ))}
            </nav>
            <details className="sidebar-more">
              <summary>
                <Icon name="chevron-right" size={12} className="sidebar-more-chevron" />
                <span>更多研究工具</span>
              </summary>
              <div className="sidebar-more-list">
                <NavLink className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`} to={`/p/${currentId}/materials`} onClick={() => setMobileOpen(false)}>
                  <Icon name="sparkles" size={14} />
                  <span className="sidebar-label">研究材料</span>
                </NavLink>
                <NavLink className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`} to={`/p/${currentId}/tasks`} onClick={() => setMobileOpen(false)}>
                  <Icon name="tasks" size={14} />
                  <span className="sidebar-label">任务</span>
                </NavLink>
                <NavLink className={({ isActive }) => `sidebar-nav-item${isActive ? " active" : ""}`} to={`/p/${currentId}/settings`} onClick={() => setMobileOpen(false)}>
                  <Icon name="sliders" size={14} />
                  <span className="sidebar-label">项目设置</span>
                </NavLink>
              </div>
            </details>
          </section>
        ) : null}

        <section className="sidebar-section sidebar-history">
          <div className="sidebar-section-label">最近对话</div>
          <div className="conversation-groups">
            {(projects.data?.items ?? []).map((project) => {
              const items = (conversations.data?.items ?? []).filter((item) => item.project_id === project.id && item.has_messages);
              if (!items.length) return null;
              return (
                <details className="conversation-group" open key={project.id}>
                  <summary>
                    <Icon name="folder-open" size={13} />
                    <span>{project.name}</span>
                  </summary>
                  <div className="conversation-list">
                    {items.map((item) => (
                      <button
                        type="button"
                        className={`conversation-item${item.id === chat.conversationId ? " active" : ""}`}
                        key={item.id}
                        title={item.title}
                        aria-label={item.title}
                        onClick={async () => {
                          await chat.open(item.id);
                          navigate("/home");
                          setMobileOpen(false);
                        }}
                      >
                        <span>{item.title}</span>
                        <small>{formatConversationTime(item.updated_at)}</small>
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
          <div className="sidebar-account-copy">
            <strong>本地工作区</strong>
            <small>数据保留在这台电脑</small>
          </div>
          <div className="sidebar-footer-actions">
            <button
              type="button"
              className="shell-icon-button"
              aria-label="切换主题"
              title={resolvedTheme === "dark" ? "切换到浅色模式" : "切换到深色模式"}
              onClick={toggleTheme}
            >
              <Icon name={resolvedTheme === "dark" ? "sun" : "moon"} size={14} />
            </button>
            <Link className="shell-icon-button" to="/settings" state={{ from: location }} aria-label="设置" title="设置">
              <Icon name="settings" size={14} />
            </Link>
          </div>
        </div>

        {!collapsed ? (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="调整侧栏宽度"
            className="sidebar-resizer"
            onPointerDown={startResize}
          />
        ) : null}
      </aside>
      <button type="button" className="sidebar-backdrop" aria-label="关闭导航" onClick={() => setMobileOpen(false)} />
      <main className="app-main" id="main">
        <button type="button" className="shell-icon-button mobile-menu" aria-label="打开导航" onClick={() => setMobileOpen(true)}>
          <Icon name="menu" size={17} />
        </button>
        {children}
      </main>
    </div>
  );
}
