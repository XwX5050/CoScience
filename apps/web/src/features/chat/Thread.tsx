import { useState } from "react";
import type { ChatMessage, MessageBlock } from "../../api/types";
import { EvidenceChip } from "../../components/EvidenceChip";
import { AiMatrixMark, Icon } from "../../components/Icon";
import { VerificationSummary } from "../status/VerificationSummary";
import { checkLabel, citationChecks } from "../status/verification";

const SCOPE_LABELS: Record<string, string> = {
  used_document_ids: "实际使用",
  retrieved_not_used_document_ids: "检索但未使用",
  not_retrieved_document_ids: "未检索",
};

function AssistantTrace({
  content,
  disableCitationNavigation = false,
}: {
  content: NonNullable<ChatMessage["content"]>;
  disableCitationNavigation?: boolean;
}) {
  const hasOmissions = Boolean(content.omissions?.length);
  const hasUncertainties = Boolean(content.uncertainties?.length);
  const hasScopeCaveat = Boolean(
    content.scope &&
      (content.scope.not_retrieved_document_ids.length || content.scope.retrieved_not_used_document_ids.length),
  );
  const hasTrace = hasOmissions || hasUncertainties || hasScopeCaveat;
  const [open, setOpen] = useState(hasOmissions || hasUncertainties);

  if (!hasTrace) return null;

  const isWarning = hasOmissions || hasUncertainties;
  const summaryLabel = isWarning ? "检索范围与补充提示" : "已核验本地检索范围";

  return (
    <div className="aui-trace">
      <button
        type="button"
        className="aui-trace-trigger"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <span className={`aui-trace-icon${isWarning ? " is-warn" : " is-ok"}`} aria-hidden="true">
          <Icon name={isWarning ? "info" : "check"} size={10} />
        </span>
        <span>{summaryLabel}</span>
        <Icon name="chevron-down" size={13} className="aui-trace-chevron" />
      </button>

      <div className={`aui-trace-panel${open ? " is-open" : ""}`}>
        <div className="aui-trace-panel-inner">
          <div className="aui-tree">
            {hasScopeCaveat && content.scope ? (
              <div className="aui-tree-item">
                <div className="msg-scope">
                  {Object.entries(SCOPE_LABELS).map(([key, label]) => {
                    const ids = (content.scope as unknown as Record<string, string[]>)[key] ?? [];
                    return ids.length ? (
                      <span key={key} className="badge">
                        {label}：{ids.length} 篇
                      </span>
                    ) : null;
                  })}
                </div>
              </div>
            ) : null}

            {(content.omissions ?? []).map((omission, index) => (
              <div key={`omission-${index}`} className="aui-tree-item">
                <div>
                  <strong>可能存在遗漏：</strong>
                  {omission.text}
                </div>
                {omission.evidence_ids.length ? (
                  <div className="citation-row" style={{ marginTop: 4 }}>
                    {omission.evidence_ids.map((evidenceId) => (
                      <EvidenceChip
                        key={evidenceId}
                        evidenceId={evidenceId}
                        disableNavigation={disableCitationNavigation}
                      />
                    ))}
                  </div>
                ) : null}
              </div>
            ))}

            {hasUncertainties ? (
              <div className="aui-tree-item">
                <strong>不确定：</strong>
                {content.uncertainties!.join("；")}
              </div>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
}

export function MessageBlocks({
  message,
  onBranch,
  disableCitationNavigation = false,
}: {
  message: ChatMessage;
  onBranch?: (messageId: string) => void;
  disableCitationNavigation?: boolean;
}) {
  const content = message.content ?? {};
  const blocks: MessageBlock[] = content.blocks ?? [{ type: "text", text: content.text ?? "" }];

  if (message.role === "user") {
    return (
      <div className="msg msg-user">
        <div className="msg-bubble">{content.text}</div>
        <span className="sr-only">你</span>
      </div>
    );
  }

  const streaming = message.status === "streaming";
  const streamingLabel =
    content.stream_label ??
    blocks.find((block) => block.type === "run_status" && block.label)?.label ??
    "正在检索本地证据并生成回答…";

  return (
    <div className="msg msg-assistant">
      <div className="msg-assistant-head">
        <AiMatrixMark size={18} thinking={streaming} />
        <span className="msg-assistant-name">CoScience</span>
        <span className="msg-head-meta">
          {content.provider_mode === "mock" ? "Mock 模式" : content.provider_mode ?? "本地"}
          {content.answer_status ? ` · ${content.answer_status}` : ""}
        </span>
      </div>
      <div className="msg-bubble stack">
        {streaming ? (
          <span className="run-status ai-shimmer" aria-live="polite">
            {streamingLabel}
          </span>
        ) : null}
        {blocks.map((block, index) => {
          if (streaming && block.type === "run_status") {
            // The waiting row above already shows the current phase.
            return null;
          }
          if (block.type === "error") {
            return (
              <div key={index} className="error-block" role="alert">
                <Icon name="alert" size={14} />
                <span>{block.text}</span>
                {block.code ? <span className="tiny mono">{block.code}</span> : null}
              </div>
            );
          }
          if (block.type === "run_status") {
            const cancelled = block.state === "cancelled";
            return (
              <span key={index} className={`run-status${cancelled ? " is-cancelled" : " ai-shimmer"}`}>
                {block.label ?? block.state}
              </span>
            );
          }
          if (block.type === "citation") {
            return (
              <div key={index} className="citation-block">
                <span>
                  {block.text}
                  {citationChecks(block).map((check) => (
                    <span
                      key={`${check.kind}-${check.detail}`}
                      className="badge badge-warn"
                      style={{ marginLeft: 6 }}
                      title={check.detail}
                    >
                      {checkLabel(check.kind)}
                    </span>
                  ))}
                </span>
                <div className="citation-row">
                  {(block.evidence_ids ?? []).map((evidenceId) => (
                    <EvidenceChip
                      key={evidenceId}
                      evidenceId={evidenceId}
                      disableNavigation={disableCitationNavigation}
                    />
                  ))}
                </div>
              </div>
            );
          }
          if (block.type === "text" && block.uncited) {
            return (
              <span key={index} className="citation-block">
                {block.text}
                <span className="badge" style={{ marginLeft: 6 }}>
                  无引用证据
                </span>
              </span>
            );
          }
          return <span key={index}>{block.text}</span>;
        })}

        <VerificationSummary content={content} />
        <AssistantTrace content={content} disableCitationNavigation={disableCitationNavigation} />
      </div>
      <div className="msg-footer">
        {content.provider_mode === "mock" ? (
          <span className="msg-meta">Mock 模式（非真实模型）</span>
        ) : null}
        {onBranch && message.status === "complete" ? (
          <button type="button" className="msg-branch-btn" onClick={() => onBranch(message.id)}>
            <Icon name="branch" size={12} />
            <span>从此回答分支</span>
          </button>
        ) : null}
      </div>
    </div>
  );
}

export interface ThreadPagination {
  hasMore: boolean;
  loading: boolean;
  onLoadOlder: () => void;
}

export function Thread({
  messages,
  onBranch,
  pagination,
  disableCitationNavigation = false,
}: {
  messages: ChatMessage[];
  onBranch?: (messageId: string) => void;
  pagination?: ThreadPagination;
  disableCitationNavigation?: boolean;
}) {
  return (
    <div className="stack" style={{ gap: 26 }} aria-live="polite" aria-label="对话记录">
      {pagination && (pagination.hasMore || pagination.loading) ? (
        <div className="row" style={{ justifyContent: "center" }}>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={pagination.loading}
            onClick={pagination.onLoadOlder}
          >
            {pagination.loading ? "正在加载更早消息…" : "加载更早消息"}
          </button>
        </div>
      ) : null}
      {messages.map((message) => (
        <MessageBlocks
          key={message.id}
          message={message}
          onBranch={onBranch}
          disableCitationNavigation={disableCitationNavigation}
        />
      ))}
    </div>
  );
}
