import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { getRuntimeStatus, reloadRuntime } from "../../api/runtime";
import { Icon } from "../../components/Icon";
import { useThemeStore, type ThemeMode } from "../../stores/theme";
import { ProviderDetail } from "./ProviderDetail";
import { SettingsDialog, type SettingsCategory } from "./SettingsDialog";
import {
  protocolLabels,
  providerFromPreset,
  type ProviderProfile,
  type ProviderSettingsView,
  type ProviderView,
  type SidecarStatus,
} from "./providerCatalog";

interface SettingsView {
  mode: string;
  live_configured: boolean;
  key_configured: boolean;
  model_id: string;
  llm_model: string;
  llm_base_url: string;
  base_url_host: string;
  max_concurrency: number;
  data_dir: string;
  parser: string;
  transmission: string;
}

async function invokeTauri<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

const THEME_OPTIONS: Array<{ value: ThemeMode; label: string; icon: "sun" | "moon" | "monitor" }> = [
  { value: "light", label: "浅色", icon: "sun" },
  { value: "dark", label: "深色", icon: "moon" },
  { value: "system", label: "跟随系统", icon: "monitor" },
];

export function SettingsPage({ onClose }: { onClose?: () => void }) {
  const runtime = getRuntimeStatus();
  const queryClient = useQueryClient();
  const theme = useThemeStore((state) => state.theme);
  const setTheme = useThemeStore((state) => state.setTheme);
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api.get<SettingsView>("/api/v1/settings") });
  const bootstrap = useQuery({
    queryKey: ["bootstrap"],
    queryFn: () => api.get<{ errors: Record<string, { message: string }> }>("/api/v1/bootstrap"),
  });
  const [category, setCategory] = useState<SettingsCategory>("model");
  const [providers, setProviders] = useState<ProviderView[]>([]);
  const [activeModelId, setActiveModelId] = useState("");
  const [selected, setSelected] = useState<{ provider: ProviderProfile | ProviderView; isNew: boolean } | null>(null);
  const [loading, setLoading] = useState(runtime.desktop);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!runtime.desktop) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    invokeTauri<ProviderSettingsView>("get_model_providers")
      .then((value) => {
        if (cancelled) return;
        setProviders(value.providers);
        setActiveModelId(value.active_model_id);
        setLoading(false);
      })
      .catch((cause) => {
        if (!cancelled) {
          setError(cause instanceof Error ? cause.message : String(cause));
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [runtime.desktop]);

  const saveProvider = async (provider: ProviderProfile, modelId: string, apiKey: string | null) => {
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const status = await invokeTauri<SidecarStatus>("save_model_provider", {
        payload: { provider, active_model_id: modelId, api_key: apiKey },
      });
      if (!status.ready) throw new Error(status.error ?? "模型配置应用失败");
      setActiveModelId(modelId);
      setProviders((items) =>
        items.map((item) =>
          item.id === provider.id
            ? { ...provider, key_configured: item.key_configured || Boolean(apiKey), active: true }
            : { ...item, active: false },
        ),
      );
      setMessage(
        status.warning ??
          (status.hot_applied ? "供应商已保存并激活，模型配置已热应用，无需重启。" : "供应商已保存并激活，本地服务已重启。"),
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["settings"] }),
        queryClient.invalidateQueries({ queryKey: ["bootstrap"] }),
      ]);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSaving(false);
    }
  };

  const deleteProvider = async (providerId: string) => {
    setSaving(true);
    setError(null);
    try {
      const status = await invokeTauri<SidecarStatus>("delete_model_provider", { payload: { provider_id: providerId } });
      if (!status.ready) throw new Error(status.error ?? "本地服务重启失败");
      setMessage("供应商已删除，已切换到其他真实模型。");
      await reloadRuntime();
      window.setTimeout(() => window.location.reload(), 600);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSaving(false);
    }
  };

  const generalPanel = (
    <div className="settings-section">
      <h2>通用</h2>
      <p className="settings-intro">外观主题、本地解析、推理并发与传输边界。</p>
      <div className="setting-card">
        <div className="setting-row">
          <span>外观主题</span>
          <div className="segmented-control" role="group" aria-label="外观主题">
            {THEME_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                className={`segmented-item${theme === option.value ? " active" : ""}`}
                aria-pressed={theme === option.value}
                onClick={() => setTheme(option.value)}
              >
                <Icon name={option.icon} size={13} />
                <span>{option.label}</span>
              </button>
            ))}
          </div>
        </div>
        <div className="setting-row">
          <span>PDF 解析器</span>
          <strong>{settings.data?.parser ?? "…"}</strong>
        </div>
        <div className="setting-row">
          <span>模型并发上限</span>
          <strong className="mono">{settings.data?.max_concurrency ?? "…"}</strong>
        </div>
        <div className="setting-row">
          <span>传输范围</span>
          <span>{settings.data?.transmission ?? "…"}</span>
        </div>
      </div>
    </div>
  );

  const accountPanel = (
    <div className="settings-section">
      <h2>账户</h2>
      <p className="settings-intro">单用户本地工作区，无在线账户或 OAuth 登录。</p>
      <div className="setting-card">
        <div className="setting-row">
          <span>本地用户</span>
          <span className="badge badge-ok">本地账户</span>
        </div>
        <div className="setting-row">
          <span>数据目录</span>
          <code>{settings.data?.data_dir ?? "…"}</code>
        </div>
        <div className="setting-row">
          <span>密钥保护</span>
          <span>系统钥匙串，按供应商独立保存</span>
        </div>
      </div>
    </div>
  );

  const shortcutsPanel = (
    <div className="settings-section">
      <h2>快捷键</h2>
      <p className="settings-intro">常用输入与导航操作。</p>
      <div className="table-wrap">
        <table className="table">
          <tbody>
            <tr>
              <td>发送当前问题</td>
              <td><kbd>Enter</kbd></td>
            </tr>
            <tr>
              <td>输入换行</td>
              <td><kbd>Shift + Enter</kbd></td>
            </tr>
            <tr>
              <td>关闭导航或对话框</td>
              <td><kbd>Esc</kbd></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  );

  const aboutPanel = (
    <div className="settings-section">
      <h2>关于</h2>
      <p className="settings-intro">本地优先的文献研究 Agent。</p>
      <div className="setting-card">
        <div className="setting-row">
          <span>CoScience</span>
          <span>桌面研究工作台</span>
        </div>
        <div className="setting-row">
          <span>运行平台</span>
          <span>React · FastAPI · Tauri</span>
        </div>
      </div>
      <details className="card">
        <summary className="small" style={{ cursor: "pointer", fontWeight: 550 }}>错误码与恢复动作</summary>
        <div className="table-wrap" style={{ marginTop: 12 }}>
          <table className="table">
            <tbody>
              {Object.entries(bootstrap.data?.errors ?? {}).map(([code, info]) => (
                <tr key={code}>
                  <td className="mono">{code}</td>
                  <td>{info.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );

  const browserModelPanel = (
    <div className="settings-section">
      <h2>模型供应商</h2>
      <p className="settings-intro">浏览器开发模式只读；请在桌面应用中管理供应商和密钥。</p>
      <div className="card-quiet">
        浏览器开发模式不提供密钥输入。请通过环境变量配置并重启开发服务：
        <pre className="mono settings-env">{`export COSCIENCE_MODE=live
export COSCIENCE_LLM_BASE_URL=https://your-endpoint.example/v1
export COSCIENCE_LLM_MODEL=your-model-id
export COSCIENCE_LLM_API_KEY=...   # 不要写入项目文件
corepack pnpm dev`}</pre>
        桌面安装包内可在本页直接保存到系统钥匙串。
      </div>
      <div className="setting-card">
        <div className="setting-row">
          <span>运行模式</span>
          <span className="badge badge-accent">{settings.data?.mode ?? "…"}</span>
        </div>
        <div className="setting-row">
          <span>模型</span>
          <code>{settings.data?.llm_model ?? ""}</code>
        </div>
        <div className="setting-row">
          <span>端点</span>
          <code>{settings.data?.llm_base_url ?? ""}</code>
        </div>
        <div className="setting-row">
          <span>传输范围</span>
          <span>{settings.data?.transmission ?? ""}</span>
        </div>
      </div>
      <details className="card">
        <summary className="small" style={{ cursor: "pointer", fontWeight: 550 }}>错误码与恢复动作</summary>
        <div className="table-wrap" style={{ marginTop: 12 }}>
          <table className="table">
            <tbody>
              {Object.entries(bootstrap.data?.errors ?? {}).map(([code, info]) => (
                <tr key={code}>
                  <td className="mono">{code}</td>
                  <td>{info.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );

  const desktopModelPanel = selected ? (
    <ProviderDetail
      provider={selected.provider}
      activeModelId={"active" in selected.provider && selected.provider.active ? activeModelId : undefined}
      isNew={selected.isNew}
      saving={saving}
      onCancel={() => setSelected(null)}
      onSave={saveProvider}
      onDelete={deleteProvider}
    />
  ) : (
    <div className="settings-section">
      <div className="provider-list-header">
        <h2>模型供应商</h2>
        <button
          type="button"
          className="btn btn-sm"
          aria-label="添加供应商"
          onClick={() => setSelected({ provider: providerFromPreset("deepseek"), isNew: true })}
        >
          <Icon name="plus" size={14} />
          <span>添加供应商</span>
        </button>
      </div>
      {loading ? <p className="muted">正在读取本地供应商配置…</p> : null}
      {!loading ? (
        <div className="provider-card-list">
          {providers.map((provider) => (
            <button
              type="button"
              className="provider-card"
              data-testid={`provider-card-${provider.id}`}
              key={provider.id}
              onClick={() => setSelected({ provider, isNew: false })}
            >
              <span className="provider-avatar" aria-hidden="true">
                {provider.name.slice(0, 1).toUpperCase()}
              </span>
              <span className="provider-card-main">
                <span className="provider-card-name">{provider.name}</span>
                <span className="badge">{protocolLabels[provider.protocol]}</span>
                {provider.active ? <span className="badge badge-ok">当前使用</span> : null}
              </span>
              <span className="provider-card-meta">
                <span>{provider.models.length} 个模型</span>
                <Icon name="chevron-right" size={14} />
              </span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );

  const content =
    category === "general"
      ? generalPanel
      : category === "account"
        ? accountPanel
        : category === "shortcuts"
          ? shortcutsPanel
          : category === "about"
            ? aboutPanel
            : runtime.desktop
              ? desktopModelPanel
              : browserModelPanel;

  return (
    <SettingsDialog category={category} onCategoryChange={setCategory} onClose={onClose ?? (() => window.location.assign("/home"))}>
      {error ? (
        <div className="error-block settings-error" role="alert">
          {error}
        </div>
      ) : null}
      {message ? (
        <div className="card-quiet settings-message" role="status">
          {message}
        </div>
      ) : null}
      {content}
    </SettingsDialog>
  );
}
