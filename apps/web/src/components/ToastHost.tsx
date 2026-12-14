import { useEffect, useState } from "react";
import { useUiStore } from "../stores/ui";
import { Icon } from "./Icon";

export function ToastHost() {
  const toasts = useUiStore((state) => state.toasts);
  const dismiss = useUiStore((state) => state.dismissToast);
  const [paused, setPaused] = useState(false);

  useEffect(() => {
    if (!toasts.length || paused) return;
    const timers = toasts.map((toast) =>
      window.setTimeout(() => dismiss(toast.id), toast.kind === "error" ? 5200 : 3400),
    );
    return () => timers.forEach((timer) => window.clearTimeout(timer));
  }, [toasts, paused, dismiss]);

  return (
    <div
      className="toast-stack"
      role="status"
      aria-live="polite"
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
    >
      {toasts.map((toast) => (
        <div key={toast.id} className={`toast toast-${toast.kind}`} onClick={() => dismiss(toast.id)}>
          <span className="toast-main">
            <span className="toast-icon-badge" aria-hidden="true">
              <Icon
                name={toast.kind === "success" ? "check" : toast.kind === "error" ? "alert" : "info"}
                size={13}
              />
            </span>
            <span className="toast-message">{toast.message}</span>
          </span>
          <button
            type="button"
            className="toast-close"
            aria-label="关闭提示"
            onClick={(event) => {
              event.stopPropagation();
              dismiss(toast.id);
            }}
          >
            <Icon name="x" size={13} />
          </button>
        </div>
      ))}
    </div>
  );
}
