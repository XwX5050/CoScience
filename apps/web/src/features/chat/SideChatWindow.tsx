import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import type { DocumentDetail } from "../../api/types";
import { Icon } from "../../components/Icon";
import { shouldSendOnEnter } from "../../lib/ime";
import { ChatProvider, useChat } from "./ChatContext";
import { Thread } from "./Thread";
import { useThreadScrollAnchor } from "./useThreadScrollAnchor";
import "./side-chat.css";

const SIDE_CHAT_STARTERS = [
  { label: "总结这篇文献", prompt: "请总结这篇文献的研究问题、方法、核心发现与局限。" },
  { label: "研究方法", prompt: "请详细梳理这篇文章的研究设计、样本规模与关键测量指标。" },
  { label: "对照项目其他论文", prompt: "结合项目内其他论文，这篇文献的结论有哪些独特贡献或分歧？" },
];

function hasTauriBridge(): boolean {
  return Boolean((window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__);
}

async function closeCurrentSideWindow(): Promise<boolean> {
  if (hasTauriBridge()) {
    try {
      const { getCurrentWindow } = await import("@tauri-apps/api/window");
      await getCurrentWindow().close();
      return true;
    } catch {
      return false;
    }
  }
  try {
    window.close();
  } catch {
    return false;
  }
  return window.closed;
}

function SideChatInner({ documentId }: { documentId: string }) {
  const chat = useChat();
  const [draft, setDraft] = useState("");
  const [composing, setComposing] = useState(false);
  const [manualCloseHint, setManualCloseHint] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const threadAnchor = useThreadScrollAnchor<HTMLDivElement>(chat.messages);

  const documentInfo = useQuery({
    queryKey: ["side-chat-document", documentId],
    queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${encodeURIComponent(documentId)}`),
    retry: false,
  });

  useEffect(() => {
    if (documentInfo.data?.title) {
      document.title = `${documentInfo.data.paper_no ? `${documentInfo.data.paper_no} · ` : ""}${documentInfo.data.title} - CoScience 侧聊`;
    } else {
      document.title = "CoScience 侧聊";
    }
  }, [documentInfo.data]);

  const handleClose = async () => {
    const closed = await closeCurrentSideWindow();
    if (!closed) {
      setManualCloseHint(true);
    }
  };

  const handleSend = async (rawText: string) => {
    const trimmed = rawText.trim();
    if (!trimmed || chat.running || !chat.ready) return;
    try {
      setDraft("");
      await chat.ask(trimmed, { projectId: chat.projectId });
    } catch {
      // Error surfaced via ChatContext error state.
      setDraft(trimmed);
    }
  };

  const docNotFound =
    chat.errorStatus === 404 ||
    (documentInfo.error instanceof ApiError && documentInfo.error.status === 404);

  if (docNotFound) {
    return (
      <main className="side-chat-shell" data-testid="side-chat-window" data-conversation-id="">
        <header className="side-chat-window-head">
          <h1>无法打开该文献侧聊</h1>
          <button
            type="button"
            className="btn btn-sm"
            data-testid="side-chat-close"
            onClick={() => void handleClose()}
          >
            关闭
          </button>
        </header>
        <div className="side-chat-error-state" role="alert">
          <p>该文献不存在或已被删除，无法建立独立侧聊会话。</p>
          {manualCloseHint ? <p className="small muted">请手动关闭此标签页。</p> : null}
        </div>
      </main>
    );
  }

  return (
    <main
      className="side-chat-shell"
      data-testid="side-chat-window"
      data-conversation-id={chat.conversationId ?? ""}
    >
      <header className="side-chat-window-head">
        <div className="side-chat-window-title">
          {documentInfo.data?.paper_no ? <span className="badge mono">{documentInfo.data.paper_no}</span> : null}
          <h1 title={documentInfo.data?.title ?? "文献侧聊"}>
            {documentInfo.data?.title ?? "文献侧聊"}
          </h1>
        </div>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          data-testid="side-chat-close"
          onClick={() => void handleClose()}
        >
          <Icon name="x" size={14} />
          <span>关闭</span>
        </button>
      </header>

      {manualCloseHint ? (
        <div className="notice side-chat-close-hint" role="status">
          请手动关闭此标签页
        </div>
      ) : null}

      {chat.error && !chat.ready ? (
        <div className="side-chat-error-state" role="alert">
          <p>侧聊加载失败：{chat.error}</p>
          <button type="button" className="btn btn-primary btn-sm" onClick={chat.retryInit}>
            重试
          </button>
        </div>
      ) : !chat.ready ? (
        <div className="side-chat-loading" role="status">
          正在恢复文献侧聊历史…
        </div>
      ) : (
        <div
          className="side-chat-window-body aui-scroll-fade"
          ref={threadAnchor.scrollRef}
          data-testid="side-chat-ready"
        >
          {chat.error ? (
            <div className="error-block" role="alert">
              <span>{chat.error}</span>
            </div>
          ) : null}
          {chat.messages.length ? (
            <Thread
              messages={chat.messages}
              disableCitationNavigation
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
            <div className="side-chat-empty">
              <span className="side-chat-emblem" aria-hidden="true">
                <Icon name="message" size={20} />
              </span>
              <h2>文献独立侧聊</h2>
              <p className="small muted">仅保存当前文献的问答记录，可对照项目内其他论文。</p>
              <div className="side-chat-starters">
                {SIDE_CHAT_STARTERS.map((starter) => (
                  <button
                    key={starter.label}
                    type="button"
                    className="side-chat-starter"
                    onClick={() => void handleSend(starter.prompt)}
                  >
                    <span>{starter.label}</span>
                    <Icon name="arrow-right" size={12} />
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      <footer className="side-chat-window-foot">
        <div className="side-chat-composer">
          <textarea
            ref={inputRef}
            aria-label="向当前文献提问"
            placeholder="询问当前文献相关的问题…"
            rows={2}
            value={draft}
            disabled={!chat.ready || docNotFound}
            onChange={(event) => setDraft(event.target.value)}
            onCompositionStart={() => setComposing(true)}
            onCompositionEnd={() => setComposing(false)}
            onKeyDown={(event) => {
              if (shouldSendOnEnter({ ...event, isComposing: composing || event.nativeEvent.isComposing })) {
                event.preventDefault();
                void handleSend(draft);
              }
            }}
          />
          <div className="side-chat-composer-bar">
            <span className="side-chat-context">
              {documentInfo.data?.paper_no ?? "独立侧聊"}
            </span>
            <div className="row" style={{ gap: 6 }}>
              {chat.running ? (
                <button type="button" className="btn btn-sm" onClick={() => void chat.stop()}>
                  <Icon name="stop" size={12} />
                  <span>停止</span>
                </button>
              ) : null}
              <button
                type="button"
                className="send-button-icon"
                aria-label="发送"
                disabled={!chat.ready || !draft.trim() || chat.running}
                onClick={() => void handleSend(draft)}
              >
                <Icon name="arrow-up" size={14} />
              </button>
            </div>
          </div>
        </div>
      </footer>
    </main>
  );
}

export function SideChatWindow({ documentId }: { documentId: string | null }) {
  const [manualCloseHint, setManualCloseHint] = useState(false);

  if (!documentId) {
    return (
      <main className="side-chat-shell" data-testid="side-chat-window" data-conversation-id="">
        <header className="side-chat-window-head">
          <h1>侧聊配置缺少文献</h1>
          <button
            type="button"
            className="btn btn-sm"
            data-testid="side-chat-close"
            onClick={async () => {
              if (!(await closeCurrentSideWindow())) setManualCloseHint(true);
            }}
          >
            关闭
          </button>
        </header>
        <div className="side-chat-error-state" role="alert">
          <p>侧聊配置缺少文献标识，请从文献阅读器重新打开侧聊窗口。</p>
          {manualCloseHint ? <p className="small muted">请手动关闭此标签页。</p> : null}
        </div>
      </main>
    );
  }

  return (
    <ChatProvider session={{ kind: "side", documentId }}>
      <SideChatInner documentId={documentId} />
    </ChatProvider>
  );
}
