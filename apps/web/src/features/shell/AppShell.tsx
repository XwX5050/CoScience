import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { ProjectSummary } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useThemeStore } from "../../stores/theme";
import { useUiStore } from "../../stores/ui";
import { useChat } from "../chat/ChatContext";
import { CreateProjectDialog } from "../projects/CreateProjectDialog";
import "./shell.css";

interface ConversationItem {
  id: string;
  title: string;
  project_id: string | null;
  updated_at: string | null;
  has_messages: boolean;
  archived?: boolean;
  archived_at?: string | null;
  status?: string;
}

function isActiveConversation(item: ConversationItem): boolean {
  return Boolean(item.has_messages) && !item.archived && !item.archived_at && item.status !== "archived";
}

interface ProjectDetail extends ProjectSummary {
  documents: Array<{ id: string }>;
}

const SIDEBAR_WIDTH_KEY = "coscience.sidebarWidth";
const DEFAULT_SIDEBAR_WIDTH = 240;
const MIN_SIDEBAR_WIDTH = 208;
const MAX_SIDEBAR_WIDTH = 320;
const DEFAULT_VISIBLE_THREADS = 5;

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
  const activeProjectId = useUiStore((state) => state.activeProjectId);
  const setActiveProjectId = useUiStore((state) => state.setActiveProjectId);
  const pushToast = useUiStore((state) => state.pushToast);

  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => readSidebarWidth());
  const [resizing, setResizing] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [expandedProjects, setExpandedProjects] = useState<Record<string, boolean>>({});
  const moreRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    try {
      window.localStorage?.setItem(SIDEBAR_WIDTH_KEY, String(sidebarWidth));
    } catch {
      /* ignore */
    }
  }, [sidebarWidth]);

  useEffect(() => {
    if (!moreOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (moreRef.current && !moreRef.current.contains(event.target as Node)) setMoreOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setMoreOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [moreOpen]);

  useEffect(() => {
    if (searchOpen) searchInputRef.current?.focus();
  }, [searchOpen]);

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

  useEffect(() => {
    if (routeProjectId) setActiveProjectId(routeProjectId);
  }, [routeProjectId, setActiveProjectId]);

  const currentId = routeProjectId ?? activeProjectId ?? chat.projectId ?? projects.data?.items[0]?.id ?? null;
  const detail = useQuery({
    queryKey: ["project", currentId],
    queryFn: () => api.get<ProjectDetail>(`/api/v1/projects/${currentId}`),
    enabled: Boolean(currentId),
  });
  const firstDocumentId = detail.data?.documents[0]?.id;

  const navItems: Array<{
    key: string;
    label: string;
    icon: "file-text" | "grid" | "quote" | "help" | "book";
    to: string | null;
  }> = [
    { key: "overview", label: "概览", icon: "file-text", to: currentId ? `/p/${currentId}/overview` : null },
    { key: "matrix", label: "观点矩阵", icon: "grid", to: currentId ? `/p/${currentId}/matrix` : null },
    { key: "evidence", label: "证据与笔记", icon: "quote", to: currentId ? `/p/${currentId}/evidence` : null },
    { key: "questions", label: "我的疑问", icon: "help", to: currentId ? `/p/${currentId}/questions` : null },
    { key: "pdf", label: "阅读", icon: "book", to: currentId && firstDocumentId ? `/p/${currentId}/pdf/${firstDocumentId}` : null },
  ];

  const moreItems: Array<{
    key: string;
    label: string;
    icon: "sparkles" | "tasks" | "sliders";
    to: string | null;
  }> = [
    { key: "materials", label: "研究材料", icon: "sparkles", to: currentId ? `/p/${currentId}/materials` : null },
    { key: "tasks", label: "任务", icon: "tasks", to: currentId ? `/p/${currentId}/tasks` : null },
    { key: "settings", label: "项目设置", icon: "sliders", to: currentId ? `/p/${currentId}/settings` : null },
  ];

  const moreActive = moreItems.some(
    (item) => item.to && (location.pathname === item.to || location.pathname.startsWith(`${item.to}/`)),
  );

  const normalizedQuery = searchQuery.trim().toLowerCase();
  const projectList = projects.data?.items ?? [];
  const allConversations = conversations.data?.items ?? [];

  const globalConversations = useMemo(
    () =>
      allConversations.filter((item) => {
        if (item.project_id !== null || !isActiveConversation(item)) return false;
        return !normalizedQuery || item.title.toLowerCase().includes(normalizedQuery);
      }),
    [allConversations, normalizedQuery],
  );

  const activeProjectThreads = useMemo(() => {
    const grouped = new Map<string, ConversationItem[]>();
    allConversations.forEach((item) => {
      if (!item.project_id || !isActiveConversation(item)) return;
      const list = grouped.get(item.project_id) ?? [];
      list.push(item);
      grouped.set(item.project_id, list);
    });
    return grouped;
  }, [allConversations]);

  const visibleProjects = useMemo(
    () =>
      projectList.filter((project) => {
        const threads = activeProjectThreads.get(project.id) ?? [];
        if (threads.length === 0) return false;
        if (!normalizedQuery) return true;
        return (
          project.name.toLowerCase().includes(normalizedQuery) ||
          threads.some((item) => item.title.toLowerCase().includes(normalizedQuery))
        );
      }),
    [projectList, activeProjectThreads, normalizedQuery],
  );

  const closeOverlays = () => {
    setMobileOpen(false);
    setMoreOpen(false);
  };

  const handlePendingNav = (label: string, kind: "project" | "pdf") => {
    closeOverlays();
    if (kind === "pdf" && currentId) {
      pushToast("当前项目尚未导入 PDF，请先导入文献", "info");
      navigate(`/p/${currentId}/overview`);
      return;
    }
    pushToast(`请先创建或选择一个项目，再进入「${label}」`, "info");
    navigate("/projects");
  };

  return (
    <div
      className={`app-shell-v2${collapsed ? " sidebar-collapsed" : ""}${mobileOpen ? " nav-open" : ""}${resizing ? " is-resizing" : ""}`}
      style={{ "--sidebar-width": `${sidebarWidth}px` } as CSSProperties}
    >
      <a className="skip-link" href="#main">跳到主要内容</a>
      <aside className="app-sidebar" aria-label="主导航">
        <nav className="sidebar-activity-bar" aria-label="二级界面与工具">
          <div className="activity-group">
            <button
              type="button"
              className="activity-btn activity-toggle-btn"
              aria-label={collapsed ? "展开侧边栏" : "收起侧边栏"}
              aria-expanded={!collapsed}
              data-tooltip={collapsed ? "展开侧边栏" : "收起侧边栏"}
              onClick={() => setCollapsed((value) => !value)}
            >
              <Icon name="panel-left" size={17} />
            </button>
            <NavLink
              className={({ isActive }) => `activity-btn${isActive ? " active" : ""}`}
              to="/home"
              aria-label="对话首页"
              data-tooltip="对话首页"
              onClick={closeOverlays}
            >
              <Icon name="home" size={17} />
            </NavLink>
            <NavLink
              className={({ isActive }) => `activity-btn${isActive ? " active" : ""}`}
              to="/projects"
              aria-label="项目管理"
              data-tooltip={`项目管理 (${projectList.length})`}
              onClick={closeOverlays}
            >
              <Icon name="folder" size={17} />
              {projectList.length > 0 ? <span className="activity-count">{projectList.length}</span> : null}
            </NavLink>
          </div>

          <span className="activity-divider" aria-hidden="true" />
          <div className="activity-group" role="group" aria-label="当前项目二级界面">
            {navItems.map((item) =>
              item.to ? (
                <NavLink
                  key={item.key}
                  className={({ isActive }) => `activity-btn${isActive ? " active" : ""}`}
                  to={item.to}
                  aria-label={item.label}
                  data-tooltip={item.label}
                  onClick={closeOverlays}
                >
                  <Icon name={item.icon} size={17} />
                </NavLink>
              ) : (
                <button
                  key={item.key}
                  type="button"
                  className="activity-btn is-pending"
                  aria-label={item.label}
                  data-tooltip={!currentId ? `${item.label}（请先创建项目）` : "阅读（请先导入 PDF）"}
                  onClick={() => handlePendingNav(item.label, item.key === "pdf" ? "pdf" : "project")}
                >
                  <Icon name={item.icon} size={17} />
                </button>
              ),
            )}

            <div className="activity-more-wrap" ref={moreRef}>
              <button
                type="button"
                className={`activity-btn${moreActive || moreOpen ? " active" : ""}`}
                aria-label="更多研究工具"
                aria-haspopup="menu"
                aria-expanded={moreOpen}
                data-tooltip="更多研究工具"
                onClick={() => setMoreOpen((value) => !value)}
              >
                <Icon name="more" size={17} />
              </button>
              {moreOpen ? (
                <div className="codex-popover activity-more-menu" role="menu" aria-label="更多研究工具">
                  <div className="codex-popover-head">
                    <span>更多研究工具</span>
                  </div>
                  {moreItems.map((item) =>
                    item.to ? (
                      <NavLink
                        key={item.key}
                        role="menuitem"
                        className={({ isActive }) => `codex-menu-item${isActive ? " is-active" : ""}`}
                        to={item.to}
                        onClick={closeOverlays}
                      >
                        <span className="codex-menu-leading">
                          <Icon name={item.icon} size={14} />
                          <span>{item.label}</span>
                        </span>
                      </NavLink>
                    ) : (
                      <button
                        key={item.key}
                        type="button"
                        role="menuitem"
                        className="codex-menu-item is-pending"
                        onClick={() => handlePendingNav(item.label, "project")}
                      >
                        <span className="codex-menu-leading">
                          <Icon name={item.icon} size={14} />
                          <span>{item.label}</span>
                        </span>
                      </button>
                    ),
                  )}
                </div>
              ) : null}
            </div>
          </div>

          <div className="activity-bottom">
            <button
              type="button"
              className="activity-btn"
              aria-label="切换主题"
              data-tooltip={resolvedTheme === "dark" ? "切换到浅色模式" : "切换到深色模式"}
              onClick={toggleTheme}
            >
              <Icon name={resolvedTheme === "dark" ? "sun" : "moon"} size={17} />
            </button>
            <Link
              className="activity-btn"
              to="/settings"
              state={{ from: location }}
              aria-label="设置"
              data-tooltip="设置"
              onClick={closeOverlays}
            >
              <Icon name="settings" size={17} />
            </Link>
          </div>
        </nav>

        <div className="sidebar-panel">
          <div className="sidebar-brand-row">
            <Link className="sidebar-brand" to="/home" aria-label="CoScience 首页" onClick={closeOverlays}>
              <span className="sidebar-brand-name">CoScience</span>
            </Link>
            <div className="sidebar-header-actions">
              <button
                type="button"
                className={`shell-icon-button${searchOpen ? " is-active" : ""}`}
                aria-label="筛选对话与项目"
                aria-pressed={searchOpen}
                title="筛选对话与项目"
                onClick={() => {
                  setSearchOpen((prev) => {
                    if (prev) setSearchQuery("");
                    return !prev;
                  });
                }}
              >
                <Icon name="search" size={14} />
              </button>
            </div>
          </div>

          <button
            type="button"
            className="sidebar-new-task"
            onClick={async () => {
              await chat.newTask();
              navigate("/home");
              closeOverlays();
            }}
          >
            <Icon name="pen" size={14} />
            <span>新任务</span>
          </button>

          {searchOpen ? (
            <div className="sidebar-search-box">
              <Icon name="search" size={13} />
              <input
                ref={searchInputRef}
                type="search"
                aria-label="筛选对话与项目"
                placeholder="筛选项目或对话…"
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Escape") {
                    setSearchQuery("");
                    setSearchOpen(false);
                  }
                }}
              />
            </div>
          ) : null}

          <section className="sidebar-section sidebar-history">
            <div className="sidebar-section-label">
              <span>项目</span>
              <span className="sidebar-section-meta">
                <span className="mono">{visibleProjects.length}</span>
                <button
                  type="button"
                  className="sidebar-section-add"
                  aria-label="新建项目"
                  title="新建项目"
                  onClick={() => setCreateOpen(true)}
                >
                  <Icon name="plus" size={12} />
                </button>
              </span>
            </div>
            <div className="conversation-groups">
              {visibleProjects.map((project) => {
                const projectThreads = activeProjectThreads.get(project.id) ?? [];
                const matchingThreads = normalizedQuery
                  ? projectThreads.filter((item) => item.title.toLowerCase().includes(normalizedQuery))
                  : projectThreads;

                const isExpanded = Boolean(expandedProjects[project.id]) || Boolean(normalizedQuery);
                const visibleThreads = isExpanded
                  ? matchingThreads
                  : matchingThreads.slice(0, DEFAULT_VISIBLE_THREADS);
                const isCurrent = project.id === currentId;

                return (
                  <details className="conversation-group" open key={project.id}>
                    <summary
                      title={project.name}
                      className={isCurrent ? "is-current" : undefined}
                      onClick={() => setActiveProjectId(project.id)}
                    >
                      <Icon name="folder-open" size={13} />
                      <span>{project.name}</span>
                      {isCurrent && detail.data ? (
                        <small className="project-doc-count">{detail.data.documents.length} 篇</small>
                      ) : null}
                    </summary>
                    <div className="conversation-list">
                      {visibleThreads.map((item) => (
                        <button
                          type="button"
                          className={`conversation-item${item.id === chat.conversationId ? " active" : ""}`}
                          key={item.id}
                          title={item.title}
                          aria-label={item.title}
                          onClick={async () => {
                            setActiveProjectId(item.project_id);
                            await chat.open(item.id);
                            navigate("/home");
                            closeOverlays();
                          }}
                        >
                          <span>{item.title}</span>
                          <small>{formatConversationTime(item.updated_at)}</small>
                        </button>
                      ))}
                      {matchingThreads.length > DEFAULT_VISIBLE_THREADS && !normalizedQuery ? (
                        <button
                          type="button"
                          className="conversation-expand-btn"
                          onClick={() =>
                            setExpandedProjects((prev) => ({ ...prev, [project.id]: !prev[project.id] }))
                          }
                        >
                          {isExpanded ? "收起" : `展开显示（共 ${matchingThreads.length} 条）`}
                        </button>
                      ) : null}
                    </div>
                  </details>
                );
              })}

              {visibleProjects.length === 0 && globalConversations.length === 0 ? (
                <div className="conversation-empty" style={{ paddingLeft: 10 }}>暂无对话</div>
              ) : null}

              {globalConversations.length > 0 ? (
                <details className="conversation-group" open key="__global">
                  <summary>
                    <Icon name="message" size={13} />
                    <span>其他对话</span>
                  </summary>
                  <div className="conversation-list">
                    {globalConversations.map((item) => (
                      <button
                        type="button"
                        className={`conversation-item${item.id === chat.conversationId ? " active" : ""}`}
                        key={item.id}
                        title={item.title}
                        aria-label={item.title}
                        onClick={async () => {
                          await chat.open(item.id);
                          navigate("/home");
                          closeOverlays();
                        }}
                      >
                        <span>{item.title}</span>
                        <small>{formatConversationTime(item.updated_at)}</small>
                      </button>
                    ))}
                  </div>
                </details>
              ) : null}
            </div>
          </section>

          {!collapsed ? (
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="调整侧栏宽度"
              className="sidebar-resizer"
              onPointerDown={startResize}
            />
          ) : null}
        </div>
      </aside>
      <button type="button" className="sidebar-backdrop" aria-label="关闭导航" onClick={closeOverlays} />
      <main className="app-main" id="main">
        <button type="button" className="shell-icon-button mobile-menu" aria-label="打开导航" onClick={() => setMobileOpen(true)}>
          <Icon name="menu" size={17} />
        </button>
        {children}
      </main>
      {createOpen ? (
        <CreateProjectDialog
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          onCreated={(created) => {
            setCreateOpen(false);
            setActiveProjectId(created.id);
            closeOverlays();
            navigate(`/p/${created.id}/overview`);
          }}
        />
      ) : null}
    </div>
  );
}
