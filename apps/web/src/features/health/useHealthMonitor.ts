import { useEffect } from "react";
import { getRuntimeStatus, retrySidecar } from "../../api/runtime";
import { useHealthStore } from "../../stores/health";

interface SidecarStatus {
  ready: boolean;
  process_alive: boolean;
  starting?: boolean;
  error: string | null;
}

/** Detect sidecar/API outages after startup, including child-process exit. */
export function useHealthMonitor(): void {
  const markDegraded = useHealthStore((state) => state.markDegraded);
  const clear = useHealthStore((state) => state.clear);

  useEffect(() => {
    let cancelled = false;
    const check = async () => {
      const runtime = getRuntimeStatus();
      try {
        if (runtime.desktop) {
          const { invoke } = await import("@tauri-apps/api/core");
          const status = await invoke<SidecarStatus>("get_sidecar_status");
          if (cancelled) return;
          if (status.starting && !status.ready) return;
          if (!status.ready || !status.process_alive) {
            markDegraded(status.error ?? "本地服务已退出，当前为只读缓存。");
            return;
          }
          clear();
          return;
        }
        const response = await fetch("/health", { cache: "no-store" });
        if (cancelled) return;
        if (!response.ok) markDegraded(`本地服务健康检查失败（${response.status}）`);
        else clear();
      } catch (error) {
        if (!cancelled) markDegraded(error instanceof Error ? error.message : "无法连接本地服务");
      }
    };
    void check();
    const timer = window.setInterval(() => void check(), 5000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [markDegraded, clear]);
}

export async function retryService(): Promise<void> {
  const runtime = getRuntimeStatus();
  if (runtime.desktop) {
    const status = await retrySidecar();
    if (status.ready) window.location.reload();
    return;
  }
  window.location.reload();
}
