import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api } from "../../api/client";
import type { Bootstrap } from "../../api/types";
import { Composer } from "../../components/Composer";
import { useChat } from "../chat/ChatContext";
import { Thread } from "../chat/Thread";
import { ImportDialog } from "../projects/ImportDialog";
import { useUiStore } from "../../stores/ui";
import { detectWorkflowIntent } from "../../lib/intent";
import { useHealthStore } from "../../stores/health";
import { ModelSelector } from "../models/ModelSelector";

export function HomePage() {
  const navigate = useNavigate();
  const chat = useChat();
  const draft = useUiStore((state) => state.draft);
  const setDraft = useUiStore((state) => state.setDraft);
  const [importOpen, setImportOpen] = useState(false);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [activePrompt, setActivePrompt] = useState("");
  const bootstrap = useQuery({ queryKey: ["bootstrap"], queryFn: () => api.get<Bootstrap>("/api/v1/bootstrap") });
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.get<{ items: Bootstrap["recent_project"][] }>("/api/v1/projects") });
  const project = useMemo(() => {
    const items = (projects.data?.items ?? []).filter(Boolean) as NonNullable<Bootstrap["recent_project"]>[];
    return items.find((item) => item.id === selectedProjectId) ?? bootstrap.data?.recent_project ?? items[0] ?? null;
  }, [projects.data, selectedProjectId, bootstrap.data]);
  const pushToast = useUiStore((state) => state.pushToast);
  const degraded = useHealthStore((state) => state.degraded);
  const chatting = chat.messages.length > 0;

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
    <main className={`home-stage${chatting ? " is-chatting" : ""}`} id="main">
      <header className="home-hello">
        <div className="eyebrow">你的本地文献研究 Agent</div>
        <h1>今天想读懂什么？</h1>
        <p>在当前项目空间中精读文献、比较观点，或从论文原文中找到答案。</p>
      </header>

      {chatting ? (
        <section className="home-thread" aria-label="当前项目对话记录">
          <Thread messages={chat.messages} onBranch={(messageId) => void chat.branch(messageId)} />
        </section>
      ) : null}

      <div className="conversation-controls">
        <select
          className="workspace-switcher"
          aria-label="切换项目空间"
          value={project?.id ?? ""}
          onChange={(event) => setSelectedProjectId(event.target.value)}
        >
          {((projects.data?.items ?? []).filter(Boolean) as NonNullable<Bootstrap["recent_project"]>[]).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>

        {activePrompt ? <div className="prompt-chip-row"><button type="button" className="prompt-chip" onClick={() => setActivePrompt("")} aria-label="移除提炼研究材料指令">提炼研究材料<span aria-hidden="true"> ×</span></button></div> : null}
        {chat.error ? <div className="error-block" role="alert">{chat.error}</div> : null}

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
          leadingTools={
            <span className="composer-tool-wrap">
              <button type="button" className="tool-button" aria-label="更多功能" aria-expanded={toolsOpen} onClick={() => setToolsOpen((value) => !value)}>＋</button>
              {toolsOpen ? (
                <span className="composer-tool-menu" role="menu">
                  <button type="button" role="menuitem" onClick={() => {
                    const current = project;
                    setActivePrompt(`请根据当前项目“${current?.name ?? "当前研究"}”和我的研究方向“${current?.research_direction ?? "待明确"}”，结合我的研究问题“${current?.research_question ?? "待明确"}”，提炼我当前研究能直接使用的内容。请按核心观点、可用证据和适用边界组织，并标注论文与页码。`);
                    setToolsOpen(false);
                  }}>提炼研究材料</button>
                  <button type="button" role="menuitem" onClick={() => { setToolsOpen(false); setImportOpen(true); }}>上传 PDF</button>
                </span>
              ) : null}
            </span>
          }
          modelSelector={<ModelSelector />}
        />
      </div>

      <ImportDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        project={project}
        projects={(projects.data?.items ?? []).filter(Boolean) as NonNullable<Bootstrap["recent_project"]>[]}
        onImported={(projectId) => {
          setImportOpen(false);
          setSelectedProjectId(projectId);
          void bootstrap.refetch();
          navigate(`/p/${projectId}/overview`);
        }}
      />
    </main>
  );
}
