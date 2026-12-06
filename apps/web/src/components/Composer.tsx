import { useEffect, useRef, useState, type ReactNode } from "react";
import { Icon } from "./Icon";
import { shouldSendOnEnter } from "../lib/ime";

interface Props {
  value: string;
  onChange: (value: string) => void;
  onSend: (value: string) => void | Promise<void>;
  onStop?: () => void;
  running?: boolean;
  placeholder?: string;
  autoFocus?: boolean;
  compact?: boolean;
  hint?: string;
  disabled?: boolean;
  allowEmpty?: boolean;
  topSlot?: ReactNode;
  leadingTools?: ReactNode;
  modelSelector?: ReactNode;
  sendIconOnly?: boolean;
}

export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  running,
  placeholder,
  autoFocus,
  compact,
  hint,
  disabled,
  allowEmpty,
  topSlot,
  leadingTools,
  modelSelector,
  sendIconOnly,
}: Props) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const [composing, setComposing] = useState(false);

  useEffect(() => {
    if (autoFocus && !disabled) ref.current?.focus();
  }, [autoFocus, disabled]);

  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, 200)}px`;
  }, [value]);

  const submit = () => {
    const trimmed = value.trim();
    if ((!trimmed && !allowEmpty) || running || disabled) return;
    void Promise.resolve(onSend(trimmed)).catch(() => undefined);
  };

  return (
    <div className={`composer${compact ? " composer-compact" : ""}`}>
      {topSlot ? <div className="composer-top">{topSlot}</div> : null}
      <label className="sr-only" htmlFor="composer-input">
        向 CoScience 提问或粘贴研究任务
      </label>
      <textarea
        id="composer-input"
        ref={ref}
        value={value}
        placeholder={disabled ? "本地服务未连接，恢复后即可继续提问" : (placeholder ?? "问点什么，或描述你要做的文献工作…")}
        rows={compact ? 2 : 2}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        onCompositionStart={() => setComposing(true)}
        onCompositionEnd={() => setComposing(false)}
        onKeyDown={(event) => {
          if (shouldSendOnEnter({ ...event, isComposing: composing || event.nativeEvent.isComposing })) {
            event.preventDefault();
            submit();
          }
        }}
      />
      <div className="composer-bar">
        <div className="composer-tools">
          {leadingTools}
          <span className="composer-hint">{hint ?? "Enter 发送 · Shift+Enter 换行 · 仅在本地解析与检索"}</span>
        </div>
        <div className="row" style={{ gap: 6 }}>
          {modelSelector}
          {running && onStop ? (
            <button type="button" className="btn btn-sm" onClick={onStop}>
              <Icon name="stop" size={12} />
              <span>停止</span>
            </button>
          ) : null}
          <button
            type="button"
            className={sendIconOnly ? "send-button-icon" : "btn btn-primary btn-sm"}
            aria-label={running ? "停止" : "发送"}
            onClick={submit}
            disabled={disabled || (!value.trim() && !allowEmpty) || Boolean(running)}
          >
            {sendIconOnly ? <Icon name="arrow-up" size={15} /> : running ? "思考中…" : "发送"}
          </button>
        </div>
      </div>
    </div>
  );
}
