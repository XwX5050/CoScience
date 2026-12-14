import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { Bootstrap } from "../../api/types";
import { Composer } from "../../components/Composer";
import { Icon, type IconName } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { Thread } from "../chat/Thread";
import { useThreadScrollAnchor } from "../chat/useThreadScrollAnchor";
import { useProjectEvents } from "../workspace/useProjectEvents";
import { CreateProjectDialog } from "../projects/CreateProjectDialog";
import { ImportDialog } from "../projects/ImportDialog";
import { useUiStore } from "../../stores/ui";
import { detectWorkflowIntent } from "../../lib/intent";
import { useHealthStore } from "../../stores/health";
import { ModelSelector } from "../models/ModelSelector";

const QUICK_STARTERS: Array<{ icon: IconName; label: string; prompt: string }> = [
  {
    icon: "book",
    label: "精读并总结文献包",
    prompt: "请精读当前文献包，给出每篇的核心研究问题、方法与主要发现。",
  },
  {
    icon: "compare",
    label: "比较跨论文关键差异",
    prompt: "对比当前文献包中各篇论文在研究方法与样本设计上的核心差异，并标注原文页码。",
  },
  {
    icon: "target",
    label: "定位关键数据与样本量",
    prompt: "汇总当前项目中各篇论文的样本量、研究对象与关键效应量。",
  },
];

export function HomePage() {
  const location = useLocation();
  const navigate = useNavigate();
  const chat = useChat();
  const threadAnchor = useThreadScrollAnchor<HTMLElement>(chat.messages);
  // Project conversations get live deltas/completions; the global casual
  // conversation has no project stream and keeps the existing polling path.
  useProjectEvents(chat.projectId);
  const draft = useUiStore((state) => state.draft);
  const setDraft = useUiStore((state) => state.setDraft);
  const activeProjectId = useUiStore((state) => state.activeProjectId);
  const setActiveProjectId = useUiStore((state) => state.setActiveProjectId);
  const [importOpen, setImportOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);
  const [activePrompt, setActivePrompt] = useState("");
  const toolsRef = useRef<HTMLSpanElement>(null);
  const projectMenuRef = useRef<HTMLDivElement>(null);

  const bootstrap = useQuery({ queryKey: ["bootstrap"], queryFn: () => api.get<Bootstrap>("/api/v1/bootstrap") });
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: Bootstrap["recent_project"][] }>("/api/v1/projects") });
  const projectList = useMemo(
    () => (projects.data?.items ?? []).filter(Boolean) as NonNullable<Bootstrap["recent_project"]>[],
    [projects.data],
  );
  const project = useMemo(
    () => projectList.find((item) => item.id === activeProjectId) ?? bootstrap.data?.recent_project ?? projectList[0] ?? null,
    [projectList, activeProjectId, bootstrap.data],
  );
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);
  const chatting = chat.messages.length > 0;

  useEffect(() => {
    if (!toolsOpen && !projectMenuOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (toolsOpen && toolsRef.current && !toolsRef.current.contains(target)) setToolsOpen(false);
      if (projectMenuOpen && projectMenuRef.current && !projectMenuRef.current.contains(target)) setProjectMenuOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setToolsOpen(false);
        setProjectMenuOpen(false);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [toolsOpen, projectMenuOpen]);

  const send = async (value: string) => {
    try {
      await sendInner(value);
    } catch (error) {
      pushToast(error instanceof Error ? error.message : "发送失败", "error");
    }
  };

  const sendInner = async (raw: string) => {
    if (degraded) {
      pushToast("本地服务已断开，写操作暂不可用。", "error");
      return;
    }
    const value = raw.trim() || activePrompt;
    if (!value) return;
    const intent = detectWorkflowIntent(value);
    if (intent) {
      if (!project) {
        pushToast("请先添加 PDF 文献，再启动精读或材料提炼。", "info");
        setImportOpen(true);
        return;
      }
      const documents = await api.get<{ items: Array<{ id: string }> }>(`/api/v1/projects/${project.id}/documents`);
      if (!documents.items.length) {
        pushToast("当前项目还没有文献，请先添加 PDF。", "info");
        setImportOpen(true);
        return;
      }
      if (intent === "materials") {
        navigate(`/p/${project.id}/materials?run=1`);
      } else {
        await api.post(
          `/api/v1/projects/${project.id}/analyze`,
          { document_ids: documents.items.map((item) => item.id) },
          { headers: { "Idempotency-Key": crypto.randomUUID() } },
        );
        navigate(`/p/${project.id}/overview`);
        pushToast("已启动精读工作流，进度显示在任务状态栏。", "success");
      }
      setDraft("");
      setActivePrompt("");
      return;
    }
    if (project && /(论文|文章|文献|作者|样本|方法|结果|结论|研究|实验|数据|理论|证据|引用|页码|原文|观点|局限|反馈|这段|这句|文中)/.test(value)) {
      const existing = await api.get<{ items: Array<{ body: string }> }>(`/api/v1/projects/${project.id}/questions`);
      if (!existing.items.some((item) => item.body === value)) {
        await api.post(`/api/v1/projects/${project.id}/questions`, { body: value });
      }
    }
    await chat.ask(value, { projectId: project?.id ?? null });
    setDraft("");
    setActivePrompt("");
  };

  return (
    <div className={`home-stage${chatting ? " is-chatting" : ""}`}>
      <header className="home-hello">
        <h1>今天想读懂什么？</h1>
      </header>

      {chatting ? (
        <section
          className="home-thread aui-scroll-fade"
          aria-label="当前项目对话记录"
          ref={threadAnchor.scrollRef}
        >
          <Thread
            messages={chat.messages}
            onBranch={(messageId) => void chat.branch(messageId)}
            pagination={{
              hasMore: chat.hasMoreHistory,
              loading: chat.loadingOlder,
              onLoadOlder: () => {
                threadAnchor.begin();
                void chat.loadOlder().then((applied) => {
                  if (!applied) threadAnchor.cancel();
                });
              },
            }}
          />
        </section>
      ) : null}

      <div className="conversation-controls">
        {chat.error ? (
          <div className="error-block" role="alert" style={{ marginBottom: 10 }}>
            <Icon name="alert" size={14} />
            <span>{chat.error}</span>
          </div>
        ) : null}

        <div className="composer-dock">
          <div className="composer-context-strip">
            <div className="composer-strip-actions">
              <div className="workspace-picker-wrap" ref={projectMenuRef}>
                <button
                  type="button"
                  className={`workspace-pill${projectMenuOpen ? " is-open" : ""}`}
                  aria-label="切换项目空间"
                  aria-haspopup="menu"
                  aria-expanded={projectMenuOpen}
                  onClick={() => setProjectMenuOpen((value) => !value)}
                >
                  <Icon name="folder" size={13} />
                  <span className="workspace-pill-name">{project?.name ?? "暂未创建项目"}</span>
                  <Icon name="chevrons-up-down" size={11} />
                </button>
                {projectMenuOpen ? (
                  <div className="codex-popover project-popover" role="menu" aria-label="切换项目空间">
                    <div className="codex-popover-head">
                      <span>切换项目空间</span>
                    </div>
                    <div className="codex-popover-list">
                      {projectList.length === 0 ? (
                        <div className="codex-popover-empty">暂无项目</div>
                      ) : (
                        projectList.map((item) => {
                          const isActive = item.id === project?.id;
                          return (
                            <button
                              key={item.id}
                              type="button"
                              role="menuitemradio"
                              aria-checked={isActive}
                              className={`codex-menu-item${isActive ? " is-active" : ""}`}
                              onClick={() => {
                                setActiveProjectId(item.id);
                                setProjectMenuOpen(false);
                              }}
                            >
                              <span className="codex-menu-leading">
                                <Icon name="folder" size={13} />
                                <span className="codex-menu-title">{item.name}</span>
                              </span>
                              {isActive ? <Icon name="check" size={14} className="codex-menu-check" /> : null}
                            </button>
                          );
                        })
                      )}
                    </div>
                    <div className="codex-popover-footer">
                      <button
                        type="button"
                        role="menuitem"
                        className="codex-menu-item"
                        onClick={() => {
                          setProjectMenuOpen(false);
                          setCreateOpen(true);
                        }}
                      >
                        <span className="codex-menu-leading">
                          <Icon name="plus" size={13} />
                          <span>新建项目</span>
                        </span>
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        className="codex-menu-item"
                        onClick={() => {
                          setProjectMenuOpen(false);
                          navigate("/projects");
                        }}
                      >
                        <span className="codex-menu-leading">
                          <Icon name="sliders" size={13} />
                          <span>管理全部项目</span>
                        </span>
                        <Icon name="arrow-right" size={12} className="codex-menu-arrow" />
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
              <span className="composer-strip-divider" aria-hidden="true" />
              <button
                type="button"
                className="strip-ghost-btn"
                onClick={() => setImportOpen(true)}
                disabled={degraded}
              >
                <Icon name="upload" size={12} />
                <span>导入 PDF</span>
              </button>
            </div>
            {project ? (
              <button
                type="button"
                className="strip-ghost-btn"
                onClick={() => navigate(`/p/${project.id}/overview`)}
              >
                <span>进入工作区</span>
                <Icon name="arrow-right" size={12} />
              </button>
            ) : null}
          </div>

          <Composer
            value={draft}
            onChange={setDraft}
            onSend={send}
            onStop={chat.stop}
            running={chat.running}
            disabled={degraded || !chat.ready}
            allowEmpty={Boolean(activePrompt)}
            autoFocus
            sendIconOnly
            placeholder="在当前项目中提问，或描述要完成的文献任务…"
            topSlot={
              activePrompt ? (
                <button
                  type="button"
                  className="prompt-chip"
                  onClick={() => setActivePrompt("")}
                  aria-label="移除提炼研究材料指令"
                >
                  <Icon name="sparkles" size={12} />
                  <span>提炼研究材料</span>
                  <Icon name="x" size={12} />
                </button>
              ) : undefined
            }
            leadingTools={
              <span className="composer-tool-wrap" ref={toolsRef}>
                <button
                  type="button"
                  className={`tool-button${toolsOpen ? " is-open" : ""}`}
                  aria-label="更多功能"
                  aria-haspopup="menu"
                  aria-expanded={toolsOpen}
                  onClick={() => setToolsOpen((value) => !value)}
                >
                  <Icon name="plus" size={15} />
                </button>
                {toolsOpen ? (
                  <div className="codex-popover composer-tool-menu" role="menu" aria-label="更多功能">
                    <button
                      type="button"
                      role="menuitem"
                      className="codex-menu-item"
                      onClick={() => {
                        const current = project;
                        setActivePrompt(
                          `请根据当前项目“${current?.name ?? "当前研究"}”和我的研究方向“${current?.research_direction ?? "待明确"}”，结合我的研究问题“${current?.research_question ?? "待明确"}”，提炼我当前研究能直接使用的内容。请按核心观点、可用证据和适用边界组织，并标注论文与页码。`,
                        );
                        setToolsOpen(false);
                      }}
                    >
                      <span className="codex-menu-leading">
                        <Icon name="sparkles" size={14} />
                        <span className="codex-menu-title">提炼研究材料</span>
                      </span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="codex-menu-item"
                      onClick={() => {
                        setToolsOpen(false);
                        setImportOpen(true);
                      }}
                    >
                      <span className="codex-menu-leading">
                        <Icon name="upload" size={14} />
                        <span className="codex-menu-title">上传 PDF</span>
                      </span>
                    </button>
                  </div>
                ) : null}
              </span>
            }
            modelSelector={<ModelSelector onManageProviders={() => navigate("/settings", { state: { from: location } })} />}
          />
        </div>
      </div>

      {!chatting ? (
        <div className="home-starters" aria-label="快捷研究建议">
          {QUICK_STARTERS.map((item) => (
            <button
              key={item.label}
              type="button"
              className="home-starter"
              onClick={() => {
                setDraft(item.prompt);
                document.getElementById("composer-input")?.focus();
              }}
            >
              <Icon name={item.icon} size={14} className="home-starter-icon" />
              <span className="home-starter-title">{item.label}</span>
            </button>
          ))}
        </div>
      ) : null}

      <ImportDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        project={project}
        projects={projectList}
        onImported={(projectId) => {
          setImportOpen(false);
          setActiveProjectId(projectId);
          void bootstrap.refetch();
          navigate(`/p/${projectId}/overview`);
        }}
      />

      {createOpen ? (
        <CreateProjectDialog
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          onCreated={(created) => {
            setCreateOpen(false);
            setActiveProjectId(created.id);
            navigate(`/p/${created.id}/overview`);
          }}
        />
      ) : null}
    </div>
  );
}
