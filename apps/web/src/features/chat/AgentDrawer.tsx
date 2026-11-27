import { useNavigate } from "react-router-dom";
import { Composer } from "../../components/Composer";
import { useUiStore } from "../../stores/ui";
import { useHealthStore } from "../../stores/health";
import { useChat } from "./ChatContext";
import { Thread } from "./Thread";

export function AgentDrawer({ projectId }: { projectId: string }) {
  const open = useUiStore((state) => state.drawerOpen);
  const setOpen = useUiStore((state) => state.setDrawerOpen);
  const draft = useUiStore((state) => state.draft);
  const setDraft = useUiStore((state) => state.setDraft);
  const chat = useChat();
  const navigate = useNavigate();
  const degraded = useHealthStore((state) => state.degraded);
  const pushToast = useUiStore((state) => state.pushToast);

  if (!open) return null;

  return (
    <aside className="drawer" aria-label="Agent 会话">
      <div className="drawer-head">
        <strong>Agent</strong>
        <div className="row">
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => navigate(`/p/${projectId}/tasks`)}>
            任务
          </button>
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setOpen(false)} aria-label="收起 Agent">
            收起
          </button>
        </div>
      </div>
      <div className="drawer-body">
        {chat.messages.length ? <Thread messages={chat.messages} onBranch={(messageId) => void chat.branch(messageId)} /> : <p className="muted small">对话与首页共用同一会话与消息序列。</p>}
      </div>
      <div className="drawer-foot">
        <Composer
          compact
          value={draft}
          onChange={setDraft}
          onSend={async (value) => {
            try {
              await chat.ask(value, { projectId });
              setDraft("");
            } catch (error) {
              pushToast(error instanceof Error ? error.message : "发送失败", "error");
            }
          }}
          onStop={chat.stop}
          running={chat.running}
          disabled={degraded}
          hint="范围：当前项目 · Enter 发送"
        />
      </div>
    </aside>
  );
}
