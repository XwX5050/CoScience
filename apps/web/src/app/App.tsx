import { useEffect, useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { getRuntimeStatus, retrySidecar, type RuntimeStatus } from "../api/runtime";
import { useHealthMonitor, retryService } from "../features/health/useHealthMonitor";
import { useHealthStore } from "../stores/health";
 import { ToastHost } from "../components/ToastHost";
import { ChatProvider } from "../features/chat/ChatContext";
import { SideChatWindow } from "../features/chat/SideChatWindow";
import { isNativeSideChatWindow, parseSideChatEntry, type SideChatEntry } from "../features/chat/sideChatBridge";
import { AppShell } from "../features/shell/AppShell";
import { HomePage } from "../features/home/HomePage";
import { MatrixPage } from "../features/matrix/MatrixPage";
import { MaterialsPage } from "../features/materials/MaterialsPage";
import { OverviewPage } from "../features/papers/OverviewPage";
import { PdfPage } from "../features/pdf/PdfPage";
import { ProjectListPage } from "../features/projects/ProjectListPage";
import { ProjectSettingsPage } from "../features/projects/ProjectSettingsPage";
import { QuestionsPage } from "../features/questions/QuestionsPage";
import { EvidencePage } from "../features/evidence/EvidencePage";
import { SettingsPage } from "../features/settings/SettingsPage";
import { TasksPage } from "../features/tasks/TasksPage";
import { WorkspaceLayout } from "../features/workspace/WorkspaceLayout";
import { ErrorBoundary } from "./ErrorBoundary";

export function SidecarBanner({ onRuntimeChange }: { onRuntimeChange?: (runtime: RuntimeStatus) => void }) {
  const [runtime, setRuntime] = useState<RuntimeStatus>(() => getRuntimeStatus());
  const [retrying, setRetrying] = useState(false);

  useEffect(() => {
    if (!runtime.desktop || runtime.ready) return;
    const sync = () => {
      const next = getRuntimeStatus();
      setRuntime(next);
      onRuntimeChange?.(next);
    };
    sync();
    const timer = window.setInterval(sync, 500);
    return () => window.clearInterval(timer);
  }, [runtime.desktop, runtime.ready, onRuntimeChange]);

  if (!runtime.desktop) return null;
  if (runtime.ready && runtime.warning) {
    return (
      <div className="sidecar-banner sidecar-warning" role="status" data-testid="sidecar-warning">
        <span>{runtime.warning}</span>
      </div>
    );
  }
  if (runtime.ready) return null;
  if (runtime.starting) {
    return (
      <div className="sidecar-banner" role="status" data-testid="sidecar-banner">
        <span>本地服务正在启动，请稍候…</span>
      </div>
    );
  }
  return (
    <div className="sidecar-banner" role="alert" data-testid="sidecar-banner">
      <span>
        本地服务未就绪：{runtime.error ?? "未知错误"}。PDF 解析与检索均在本机执行，服务恢复后才能继续。
      </span>
      <button
        type="button"
        className="btn btn-sm"
        disabled={retrying}
        onClick={async () => {
          setRetrying(true);
          try {
            const next = await retrySidecar();
            setRuntime(next);
            onRuntimeChange?.(next);
          } finally {
            setRetrying(false);
          }
        }}
      >
        {retrying ? "重试中…" : "重试启动"}
      </button>
    </div>
  );
}

function ServiceBanner() {
  const degraded = useHealthStore((state) => state.degraded);
  const reason = useHealthStore((state) => state.reason);
  if (!degraded) return null;
  return (
    <div className="sidecar-banner" role="alert" data-testid="service-degraded">
      <span>本地服务已断开：{reason ?? "无法连接"}。当前显示缓存内容，写操作已禁用。</span>
      <button type="button" className="btn btn-sm" onClick={() => void retryService()}>重试连接</button>
    </div>
  );
}

function SettingsRoute() {
  const navigate = useNavigate();
  const location = useLocation();
  const from = location.state?.from as { pathname?: string; search?: string } | undefined;
  return <SettingsPage onClose={() => navigate(from?.pathname ? `${from.pathname}${from.search ?? ""}` : "/home")} />;
}

function NotFound() {
  return (
    <main className="home" id="main">
      <div className="empty-state stack" style={{ alignItems: "center" }}>
        <p>页面不存在。</p>
        <a className="btn btn-primary" href="/home">
          返回对话首页
        </a>
      </div>
    </main>
  );
}

export function App() {
  useHealthMonitor();
  const [runtime, setRuntime] = useState<RuntimeStatus>(() => getRuntimeStatus());
  const [sideEntry, setSideEntry] = useState<SideChatEntry | null>(() => parseSideChatEntry());
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 5_000 },
        },
      }),
  );

  useEffect(() => {
    if (sideEntry) return;
    let cancelled = false;
    void isNativeSideChatWindow().then((nativeSide) => {
      if (!cancelled && nativeSide) {
        setSideEntry(parseSideChatEntry() ?? { kind: "side-chat", documentId: null });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [sideEntry]);

  const blockedByRuntime = runtime.desktop && !runtime.ready;

  if (sideEntry) {
    return (
      <QueryClientProvider client={queryClient}>
        <ErrorBoundary>
          <ToastHost />
          {blockedByRuntime ? (
            <SidecarBanner onRuntimeChange={setRuntime} />
          ) : (
            <SideChatWindow documentId={sideEntry.documentId} />
          )}
        </ErrorBoundary>
      </QueryClientProvider>
    );
  }

  return (
    <QueryClientProvider client={queryClient}>
      <ErrorBoundary>
        {blockedByRuntime ? (
          <SidecarBanner onRuntimeChange={setRuntime} />
        ) : (
          <ChatProvider>
            <AppShell>
              <SidecarBanner onRuntimeChange={setRuntime} />
              <ServiceBanner />
              <ToastHost />
              <Routes>
                <Route path="/" element={<Navigate to="/home" replace />} />
                <Route path="/home" element={<HomePage />} />
                <Route path="/projects" element={<ProjectListPage />} />
                <Route path="/settings" element={<SettingsRoute />} />
                <Route path="/p/:projectId" element={<WorkspaceLayout />}>
                  <Route index element={<Navigate to="overview" replace />} />
                  <Route path="overview" element={<OverviewPage />} />
                  <Route path="matrix" element={<MatrixPage />} />
                  <Route path="materials" element={<MaterialsPage />} />
                  <Route path="evidence" element={<EvidencePage />} />
                  <Route path="questions" element={<QuestionsPage />} />
                  <Route path="tasks" element={<TasksPage />} />
                  <Route path="settings" element={<ProjectSettingsPage />} />
                  <Route path="pdf/:paperId" element={<PdfPage />} />
                </Route>
                <Route path="*" element={<NotFound />} />
              </Routes>
            </AppShell>
          </ChatProvider>
        )}
      </ErrorBoundary>
    </QueryClientProvider>
  );
}
