import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { Bootstrap } from "../../api/types";
import { Composer } from "../../components/Composer";
import { Icon, type IconName } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { Thread } from "../chat/Thread";
import { useThreadScrollAnchor } from "../chat/useThreadScrollAnchor";
import { useProjectEvents } from "../workspace/useProjectEvents";
import { ImportDialog } from "../projects/ImportDialog";
import { useUiStore } from "../../stores/ui";
import { detectWorkflowIntent } from "../../lib/intent";
import { useHealthStore } from "../../stores/health";
import { ModelSelector } from "../models/ModelSelector";

const QUICK_STARTERS: Array<{ icon: IconName; label: string; hint: string; prompt: string }> = [
  {
    icon: "book",
    label: "精读并总结文献包",
    hint: "提取每篇研究问题、方法与主要发现",
    prompt: "请精读当前文献包，给出每篇的核心研究问题、方法与主要发现。",
  },
  {
    icon: "compare",
    label: "比较跨论文关键差异",
    hint: "对照研究设计与结论分歧并附页码",
    prompt: "对比当前文献包中各篇论文在研究方法与样本设计上的核心差异，并标注原文页码。",
  },
  {
    icon: "target",
    label: "定位关键数据与样本量",
    hint: "汇总样本规模、研究对象与效应量",
    prompt: "汇总当前项目中各篇论文的样本量、研究对象与关键效应量。",
  },
];

export function HomePage() {
  const navigate = useNavigate();
  const chat = useChat();
  const threadAnchor = useThreadScrollAnchor<HTMLElement>(chat.messages);
  // Project conversations get live deltas/completions; the global casual
  // conversation has no project stream and keeps the existing polling path.
  useProjectEvents(chat.projectId);
  const draft = useUiStore((state) => state.draft);
  const setDraft = useUiStore((state) => state.setDraft);
  const [importOpen, setImportOpen] = useState(false);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [activePrompt, setActivePrompt] = useState("");
  const toolsRef = useRef<HTMLSpanElement>(null);

  const bootstrap = useQuery({ queryKey: ["bootstrap"], queryFn: () => api.get<Bootstrap>("/api/v1/bootstrap") });
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: Bootstrap["recent_project"][] }>("/api/v1/projects") });
  const projectList = useMemo(
    () => (projects.data?.items ?? []).filter(Boolean) as NonNullable<Bootstrap["recent_project"]>[],
    [projects.data],
  );
  const project = useMemo(
    () => projectList.find((item) => item.id === selectedProjectId) ?? bootstrap.data?.recent_project ?? projectList[0] ?? null,
    [projectList, selectedProjectId, bootstrap.data],
  );
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);
  const chatting = chat.messages.length > 0;

  useEffect(() => {
    if (!toolsOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (toolsRef.current && !toolsRef.current.contains(event.target as Node)) setToolsOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setToolsOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [toolsOpen]);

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
        <p>本地文献研究工作台 · 所有提问与引用均锚定项目原文与页码。</p>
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
              <div className="workspace-pill">
                <Icon name="folder" size={13} />
                <select
                  className="workspace-switcher"
                  aria-label="切换项目空间"
                  value={project?.id ?? ""}
                  onChange={(event) => setSelectedProjectId(event.target.value)}
                >
                  {projectList.length === 0 ? <option value="">暂未创建项目</option> : null}
                  {projectList.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
                <Icon name="chevrons-up-down" size={11} />
              </div>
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
            hint="Enter 发送 · Shift+Enter 换行"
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
                  className="tool-button"
                  aria-label="更多功能"
                  aria-expanded={toolsOpen}
                  onClick={() => setToolsOpen((value) => !value)}
                >
                  <Icon name="plus" size={15} />
                </button>
                {toolsOpen ? (
                  <span className="composer-tool-menu" role="menu">
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const current = project;
                        setActivePrompt(
                          `请根据当前项目“${current?.name ?? "当前研究"}”和我的研究方向“${current?.research_direction ?? "待明确"}”，结合我的研究问题“${current?.research_question ?? "待明确"}”，提炼我当前研究能直接使用的内容。请按核心观点、可用证据和适用边界组织，并标注论文与页码。`,
                        );
                        setToolsOpen(false);
                      }}
                    >
                      <Icon name="sparkles" size={14} />
                      <span>提炼研究材料</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setToolsOpen(false);
                        setImportOpen(true);
                      }}
                    >
                      <Icon name="upload" size={14} />
                      <span>上传 PDF</span>
                    </button>
                  </span>
                ) : null}
              </span>
            }
            modelSelector={<ModelSelector />}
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
              <Icon name={item.icon} size={14} />
              <span className="home-starter-title">{item.label}</span>
              <span className="home-starter-hint">{item.hint}</span>
              <Icon name="arrow-right" size={13} className="home-starter-arrow" />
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
          setSelectedProjectId(projectId);
          void bootstrap.refetch();
          navigate(`/p/${projectId}/overview`);
        }}
      />
    </div>
  );
}
