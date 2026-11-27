import type { ChatMessage } from "../../api/types";
import { EvidenceChip } from "../../components/EvidenceChip";

const SCOPE_LABELS: Record<string, string> = {
  used_document_ids: "实际使用",
  retrieved_not_used_document_ids: "检索但未使用",
  not_retrieved_document_ids: "未检索",
};

export function MessageBlocks({ message, onBranch }: { message: ChatMessage; onBranch?: (messageId: string) => void }) {
  const content = message.content ?? {};
  const blocks = content.blocks ?? [{ type: "text" as const, text: content.text ?? "" }];

  if (message.role === "user") {
    return (
      <div className="msg msg-user">
        <div className="msg-bubble">{content.text}</div>
        <span className="msg-meta">你</span>
      </div>
    );
  }

  return (
    <div className="msg msg-assistant">
      <div className="msg-bubble stack">
        {message.status === "streaming" ? (
          <span className="run-status" aria-live="polite">
            <span className="spinner" aria-hidden="true" />
            正在检索本地证据并生成回答…
          </span>
        ) : null}
        {blocks.map((block, index) => {
          if (block.type === "error") {
            return (
              <div key={index} className="error-block" role="alert">
                {block.text}
                {block.code ? <span className="tiny mono"> {block.code}</span> : null}
              </div>
            );
          }
          if (block.type === "run_status") {
            return (
              <span key={index} className="run-status">
                {block.label ?? block.state}
              </span>
            );
          }
          if (block.type === "citation") {
            return (
              <div key={index} className="citation-block">
                <span>
                  {block.text}
                  {block.citation_state === "unverified" ? <span className="badge badge-danger" style={{ marginLeft: 6 }}>待核验</span> : null}
                </span>
                <div className="citation-row">
                  {(block.evidence_ids ?? []).map((evidenceId) => (
                    <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                  ))}
                </div>
              </div>
            );
          }
          return <span key={index}>{block.text}</span>;
        })}

        {content.omissions?.length ? (
          <div className="notice">
            <strong>可能存在遗漏：</strong>
            {content.omissions.map((omission, index) => (
              <div key={index}>
                {omission.text}
                <div className="citation-row" style={{ marginTop: 4 }}>
                  {omission.evidence_ids.map((evidenceId) => (
                    <EvidenceChip key={evidenceId} evidenceId={evidenceId} />
                  ))}
                </div>
              </div>
            ))}
          </div>
        ) : null}

        {content.uncertainties?.length ? (
          <div className="notice">
            <strong>不确定：</strong>
            {content.uncertainties.join("；")}
          </div>
        ) : null}

        {content.scope && (content.scope.not_retrieved_document_ids.length || content.scope.retrieved_not_used_document_ids.length) ? (
          <div className="msg-scope tiny muted">
            {Object.entries(SCOPE_LABELS).map(([key, label]) => {
              const ids = (content.scope as unknown as Record<string, string[]>)[key] ?? [];
              return ids.length ? (
                <span key={key} style={{ marginRight: 12 }}>
                  {label}：{ids.length} 篇
                </span>
              ) : null;
            })}
          </div>
        ) : null}
      </div>
      <div className="row" style={{ gap: 8 }}>
        <span className="msg-meta">
          CoScience · {content.provider_mode === "mock" ? "Mock 模式（非真实模型）" : content.provider_mode ?? "本地"}
          {content.answer_status ? ` · ${content.answer_status}` : ""}
        </span>
        {onBranch && message.status === "complete" ? (
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => onBranch(message.id)}>
            从此回答分支
          </button>
        ) : null}
      </div>
    </div>
  );
}

export function Thread({ messages, onBranch }: { messages: ChatMessage[]; onBranch?: (messageId: string) => void }) {
  return (
    <div className="stack" aria-live="polite" aria-label="对话记录">
      {messages.map((message) => (
        <MessageBlocks key={message.id} message={message} onBranch={onBranch} />
      ))}
    </div>
  );
}
