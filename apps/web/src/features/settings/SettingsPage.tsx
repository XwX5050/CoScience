import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getRuntimeStatus, reloadRuntime } from "../../api/runtime";
import { Icon } from "../../components/Icon";
import { useThemeStore, type ThemeMode } from "../../stores/theme";
import { ArchiveRestorePanel } from "./ArchiveRestorePanel";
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

async function invokeTauri<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

const THEME_OPTIONS: Array<{ value: ThemeMode; label: string; icon: "sun" | "moon" | "monitor" }> = [
  { value: "light", label: "浅色", icon: "sun" },
  { value: "dark", label: "深色", icon: "moon" },
  { value: "system", label: "跟随系统", icon: "monitor" },
];

export function SettingsPage({
  onClose,
  initialCategory = "model",
}: {
  onClose?: () => void;
  initialCategory?: SettingsCategory;
}) {
  const runtime = getRuntimeStatus();
  const queryClient = useQueryClient();
  const theme = useThemeStore((state) => state.theme);
  const setTheme = useThemeStore((state) => state.setTheme);
  const [category, setCategory] = useState<SettingsCategory>(initialCategory);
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
      </div>
    </div>
  );

  const shortcutsPanel = (
    <div className="settings-section">
      <h2>快捷键</h2>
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
      <div className="setting-card">
        <div className="setting-row">
          <span>CoScience</span>
          <span>桌面研究工作台</span>
        </div>
      </div>
    </div>
  );

  const browserModelPanel = (
    <div className="settings-section">
      <h2>模型供应商</h2>
      <div className="card-quiet">
        浏览器开发模式不提供密钥输入，请在桌面应用中管理供应商。
      </div>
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
      : category === "shortcuts"
        ? shortcutsPanel
        : category === "about"
          ? aboutPanel
          : category === "archive"
            ? <ArchiveRestorePanel onOpenProject={onClose} />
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
