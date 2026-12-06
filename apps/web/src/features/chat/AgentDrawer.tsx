import { useNavigate } from "react-router-dom";
import { Composer } from "../../components/Composer";
import { AiMatrixMark, Icon } from "../../components/Icon";
import { useUiStore } from "../../stores/ui";
import { useHealthStore } from "../../stores/health";
import { useChat } from "./ChatContext";
import { Thread } from "./Thread";
import { useThreadScrollAnchor } from "./useThreadScrollAnchor";

export function AgentDrawer({ projectId }: { projectId: string }) {
  const open = useUiStore((state) => state.drawerOpen);
  const setOpen = useUiStore((state) => state.setDrawerOpen);
  const draft = useUiStore((state) => state.draft);
  const setDraft = useUiStore((state) => state.setDraft);
  const chat = useChat();
  const navigate = useNavigate();
  const degraded = useHealthStore((state) => state.degraded);
  const pushToast = useUiStore((state) => state.pushToast);
  const threadAnchor = useThreadScrollAnchor<HTMLDivElement>(chat.messages);

  if (!open) return null;

  return (
    <aside className="drawer" aria-label="Agent 会话">
      <div className="drawer-head">
        <span className="drawer-title">
          <AiMatrixMark size={17} thinking={chat.running} />
          <span>Agent</span>
          {chat.messages.length ? (
            <span className="drawer-count">{chat.messages.length} 条记录</span>
          ) : null}
        </span>
        <div className="row" style={{ gap: 4 }}>
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => navigate(`/p/${projectId}/tasks`)}>
            <Icon name="tasks" size={13} />
            <span>任务</span>
          </button>
          <button type="button" className="btn btn-ghost btn-icon" onClick={() => setOpen(false)} aria-label="收起 Agent" title="收起 Agent">
            <Icon name="x" size={15} />
          </button>
        </div>
      </div>
      <div className="drawer-body aui-scroll-fade" ref={threadAnchor.scrollRef}>
        {chat.messages.length ? (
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
        ) : (
          <div className="empty-state" style={{ marginTop: 16 }}>
            对话与首页共用同一会话与消息序列，可直接针对当前项目文献提问。
          </div>
        )}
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
          sendIconOnly
          hint="当前项目 · Enter 发送"
        />
      </div>
    </aside>
  );
}
