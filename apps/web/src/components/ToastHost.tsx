import { useEffect } from "react";
import { useUiStore } from "../stores/ui";
import { Icon } from "./Icon";

export function ToastHost() {
  const toasts = useUiStore((state) => state.toasts);
  const dismiss = useUiStore((state) => state.dismissToast);

  useEffect(() => {
    if (!toasts.length) return;
    const timers = toasts.map((toast) => window.setTimeout(() => dismiss(toast.id), 4200));
    return () => timers.forEach((timer) => window.clearTimeout(timer));
  }, [toasts, dismiss]);

  return (
    <div className="toast-stack" role="status" aria-live="polite">
      {toasts.map((toast) => (
        <div key={toast.id} className={`toast toast-${toast.kind}`} onClick={() => dismiss(toast.id)}>
          <span className="toast-main">
            <Icon
              name={toast.kind === "success" ? "check-circle" : toast.kind === "error" ? "alert" : "info"}
              size={15}
            />
            <span>{toast.message}</span>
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
