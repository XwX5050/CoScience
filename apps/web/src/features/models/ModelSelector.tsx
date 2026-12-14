import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../../api/client";
import { getRuntimeStatus } from "../../api/runtime";
import { Icon } from "../../components/Icon";
import {
  type ProviderProfile,
  type ProviderSettingsView,
  type ProviderView,
  type SidecarStatus,
} from "../settings/providerCatalog";
import "./model-selector.css";

export interface ModelSelectorProps {
  onManageProviders?: () => void;
}

interface BrowserSettingsView {
  mode: string;
  llm_model?: string;
  model_id?: string;
  llm_base_url?: string;
  base_url_host?: string;
  key_configured?: boolean;
}

const EFFORT_OPTIONS: Array<{
  value: "low" | "high" | "max";
  label: string;
}> = [
  { value: "low", label: "Low" },
  { value: "high", label: "High" },
  { value: "max", label: "Max" },
];

function normalizeEffort(effort: ProviderProfile["reasoning_effort"] | undefined): "low" | "high" | "max" {
  if (effort === "max") return "max";
  if (effort === "high") return "high";
  return "low";
}

function effortLabel(effort: ProviderProfile["reasoning_effort"] | undefined): string {
  const normalized = normalizeEffort(effort);
  if (normalized === "max") return "Max";
  if (normalized === "high") return "High";
  return "Low";
}

function formatContext(context: number): string {
  if (!Number.isFinite(context) || context <= 0) return "";
  if (context >= 1_000_000) {
    const millions = Math.round(context / 100_000) / 10;
    return `${Number.isInteger(millions) ? millions : millions.toFixed(1)}M`;
  }
  if (context >= 1_000) {
    return `${Math.round(context / 1_000)}K`;
  }
  return String(context);
}

function browserModeLabel(mode: string): string {
  if (mode === "mock") return "Mock";
  if (mode === "live") return "Live";
  if (mode === "replay") return "Replay";
  return mode || "本地";
}

async function invokeTauri<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

export function ModelSelector({ onManageProviders }: ModelSelectorProps = {}) {
  const runtime = getRuntimeStatus();
  const [openMenu, setOpenMenu] = useState<"model" | "effort" | null>(null);
  const [providers, setProviders] = useState<ProviderView[]>([]);
  const [activeProviderId, setActiveProviderId] = useState("");
  const [activeModelId, setActiveModelId] = useState("");
  const [browserSettings, setBrowserSettings] = useState<BrowserSettingsView | null>(null);
  const [browserSettingsLoading, setBrowserSettingsLoading] = useState(!runtime.desktop);
  const [browserSettingsError, setBrowserSettingsError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const wrapRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    if (!runtime.desktop) {
      let cancelled = false;
      setBrowserSettingsLoading(true);
      setBrowserSettingsError(null);
      api
        .get<BrowserSettingsView>("/api/v1/settings")
        .then((value) => {
          if (cancelled) return;
          setBrowserSettings(value);
          setBrowserSettingsLoading(false);
        })
        .catch((cause) => {
          if (cancelled) return;
          setBrowserSettingsError(cause instanceof Error ? cause.message : String(cause));
          setBrowserSettingsLoading(false);
        });
      return () => {
        cancelled = true;
      };
    }
    let cancelled = false;
    invokeTauri<ProviderSettingsView>("get_model_providers")
      .then((value) => {
        if (cancelled) return;
        setProviders(value.providers);
        setActiveProviderId(value.active_provider_id);
        setActiveModelId(value.active_model_id);
      })
      .catch((cause) => {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause));
      });
    return () => {
      cancelled = true;
    };
  }, [runtime.desktop]);

  useEffect(() => {
    if (!openMenu) return;
    const onPointerDown = (event: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setOpenMenu(null);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpenMenu(null);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [openMenu]);

  const activeProvider = useMemo(
    () =>
      providers.find((item) => item.id === activeProviderId) ??
      providers.find((item) => item.active) ??
      providers.find((item) => item.models.length > 0),
    [providers, activeProviderId],
  );
  const activeModel = useMemo(
    () => activeProvider?.models.find((model) => model.id === activeModelId) ?? activeProvider?.models[0],
    [activeProvider, activeModelId],
  );

  const populatedProviders = useMemo(
    () => providers.filter((item) => item.models.length > 0),
    [providers],
  );

  const totalModels = useMemo(
    () => populatedProviders.reduce((sum, item) => sum + item.models.length, 0),
    [populatedProviders],
  );

  const filteredGroups = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    if (!keyword) return populatedProviders;
    return populatedProviders
      .map((provider) => {
        const providerMatches = provider.name.toLowerCase().includes(keyword);
        const models = providerMatches
          ? provider.models
          : provider.models.filter(
              (model) =>
                model.display_name.toLowerCase().includes(keyword) || model.id.toLowerCase().includes(keyword),
            );
        return { ...provider, models };
      })
      .filter((provider) => provider.models.length > 0);
  }, [populatedProviders, query]);

  const applySelection = async (
    targetProvider: ProviderView,
    targetModelId: string,
    targetEffort: ProviderProfile["reasoning_effort"],
    key: string,
  ) => {
    if (!runtime.desktop || !targetProvider || !targetModelId || savingKey) return;
    setSavingKey(key);
    setError(null);
    try {
      const status = await invokeTauri<SidecarStatus>("save_model_provider", {
        payload: {
          provider: { ...targetProvider, reasoning_effort: targetEffort },
          active_model_id: targetModelId,
          api_key: null,
        },
      });
      if (!status.ready) throw new Error(status.error ?? "模型配置应用失败");
      setActiveProviderId(targetProvider.id);
      setActiveModelId(targetModelId);
      setProviders((items) =>
        items.map((item) => ({
          ...item,
          reasoning_effort: item.id === targetProvider.id ? targetEffort : item.reasoning_effort,
          active: item.id === targetProvider.id,
        })),
      );
      setOpenMenu(null);
      setQuery("");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSavingKey(null);
    }
  };

  const browserModel = browserSettings?.llm_model || browserSettings?.model_id || "";
  const browserLabel = browserSettings
    ? `${browserModeLabel(browserSettings.mode)} · ${browserModel || "未配置模型"}`
    : browserSettingsLoading
      ? "正在读取模型配置…"
      : "本地模型配置不可用";
  const modelLabel = runtime.desktop
    ? activeModel?.display_name || activeModel?.id || activeProvider?.name || "选择模型"
    : browserLabel;
  const currentEffort = normalizeEffort(activeProvider?.reasoning_effort);
  const effortDisabled = !runtime.desktop || !activeProvider || activeProvider.id === "mock";

  return (
    <span className="model-selector-group" ref={wrapRef}>
      <button
        type="button"
        className={`model-pill-trigger${openMenu === "model" ? " is-open" : ""}`}
        aria-label="选择模型"
        aria-haspopup="menu"
        aria-expanded={openMenu === "model"}
        onClick={() => {
          setError(null);
          setOpenMenu((prev) => (prev === "model" ? null : "model"));
        }}
      >
        <span className="model-pill-text">{modelLabel}</span>
        <Icon name="chevron-down" size={12} />
      </button>

      <button
        type="button"
        className={`model-pill-trigger effort-pill-trigger${openMenu === "effort" ? " is-open" : ""}`}
        aria-label="选择思考强度"
        aria-haspopup="menu"
        aria-expanded={openMenu === "effort"}
        disabled={effortDisabled}
        title={
          !runtime.desktop
            ? "浏览器模式只读；请在桌面应用中调整思考强度"
            : activeProvider?.id === "mock"
              ? "Mock 模式不支持调整思考强度"
              : "选择思考强度"
        }
        onClick={() => {
          setError(null);
          setOpenMenu((prev) => (prev === "effort" ? null : "effort"));
        }}
      >
        <Icon name="gauge" size={12} />
        <span className="model-pill-text">{runtime.desktop ? effortLabel(currentEffort) : "只读"}</span>
        <Icon name="chevron-down" size={12} />
      </button>

      {openMenu === "model" ? (
        runtime.desktop ? (
          <div className="codex-popover model-popover" role="menu" aria-label="选择模型">
            <div className="codex-popover-head">
              <span>选择模型</span>
              {activeProvider ? <small className="codex-popover-sub">{activeProvider.name}</small> : null}
            </div>

            {totalModels >= 7 ? (
              <div className="codex-popover-search-wrap">
                <Icon name="search" size={13} />
                <input
                  type="search"
                  className="codex-popover-search"
                  placeholder="筛选模型…"
                  aria-label="筛选模型"
                  value={query}
                  onChange={(event) => setQuery(event.target.value)}
                />
              </div>
            ) : null}

            <div className="codex-popover-scroll">
              {filteredGroups.length === 0 ? (
                <div className="codex-popover-empty">未找到匹配的模型</div>
              ) : (
                filteredGroups.map((provider) => {
                  const missingKey = !provider.key_configured && provider.id !== "mock" && provider.id !== "ollama";
                  return (
                    <div className="codex-popover-group" key={provider.id}>
                      <div className="codex-popover-group-label">
                        <span>{provider.name}</span>
                        {missingKey ? <span className="codex-menu-badge">未配置密钥</span> : null}
                      </div>
                      {provider.models.map((model) => {
                        const isActive = Boolean(activeProvider?.id === provider.id && activeModel?.id === model.id);
                        const rowKey = `model:${provider.id}:${model.id}`;
                        const isSaving = savingKey === rowKey;
                        const contextText = formatContext(model.context);
                        const nextEffort = provider.id === "mock" ? "" : normalizeEffort(provider.reasoning_effort);
                        return (
                          <button
                            key={rowKey}
                            type="button"
                            role="menuitemradio"
                            aria-checked={isActive}
                            className={`codex-menu-item${isActive ? " is-active" : ""}`}
                            disabled={Boolean(savingKey)}
                            onClick={() => void applySelection(provider, model.id, nextEffort, rowKey)}
                          >
                            <span className="codex-menu-title">{model.display_name || model.id}</span>
                            <span className="codex-menu-right">
                              {isSaving ? (
                                <span className="codex-menu-saving">应用中…</span>
                              ) : contextText ? (
                                <span className="codex-menu-meta">{contextText}</span>
                              ) : null}
                              {isActive ? <Icon name="check" size={14} className="codex-menu-check" /> : null}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  );
                })
              )}
            </div>

            {error ? (
              <div className="codex-popover-error" role="alert">
                {error}
              </div>
            ) : null}

            {onManageProviders ? (
              <div className="codex-popover-footer">
                <button
                  type="button"
                  className="codex-menu-item"
                  role="menuitem"
                  onClick={() => {
                    setOpenMenu(null);
                    onManageProviders();
                  }}
                >
                  <span className="codex-menu-leading">
                    <Icon name="sliders" size={13} />
                    <span>管理供应商与模型</span>
                  </span>
                  <Icon name="arrow-right" size={12} className="codex-menu-arrow" />
                </button>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="codex-popover model-popover" role="menu" aria-label="当前模型（只读）">
            <div className="codex-popover-head">
              <span>当前模型</span>
              <small className="codex-popover-sub">浏览器只读</small>
            </div>
            <div className="browser-model-readonly">
              {browserSettings ? (
                <>
                  <div className="browser-model-row">
                    <span>运行模式</span>
                    <strong>{browserSettings.mode || "unknown"}</strong>
                  </div>
                  <div className="browser-model-row">
                    <span>模型</span>
                    <strong>{browserModel || "未配置"}</strong>
                  </div>
                  <div className="browser-model-row">
                    <span>端点</span>
                    <code>{browserSettings.base_url_host || browserSettings.llm_base_url || "本地"}</code>
                  </div>
                  <p className="browser-model-note">
                    浏览器模式只读取本地 sidecar 当前配置；切换供应商、模型与思考强度请在桌面应用中操作。
                  </p>
                </>
              ) : browserSettingsError ? (
                <div className="codex-popover-error" role="alert">
                  无法读取本地模型配置：{browserSettingsError}
                </div>
              ) : (
                <div className="codex-popover-empty">正在读取本地模型配置…</div>
              )}
            </div>
            {onManageProviders ? (
              <div className="codex-popover-footer">
                <button
                  type="button"
                  className="codex-menu-item"
                  role="menuitem"
                  onClick={() => {
                    setOpenMenu(null);
                    onManageProviders();
                  }}
                >
                  <span className="codex-menu-leading">
                    <Icon name="sliders" size={13} />
                    <span>查看供应商设置</span>
                  </span>
                  <Icon name="arrow-right" size={12} className="codex-menu-arrow" />
                </button>
              </div>
            ) : null}
          </div>
        )
      ) : null}

      {openMenu === "effort" && activeProvider && runtime.desktop ? (
        <div className="codex-popover effort-popover" role="menu" aria-label="思考强度">
          <div className="codex-popover-head">
            <span>思考强度</span>
          </div>
          <div className="codex-popover-list">
            {EFFORT_OPTIONS.map((option) => {
              const isActive = currentEffort === option.value;
              const rowKey = `effort:${option.value}`;
              const isSaving = savingKey === rowKey;
              const targetModel = activeModelId || activeModel?.id || activeProvider.models[0]?.id || "";
              return (
                <button
                  key={rowKey}
                  type="button"
                  role="menuitemradio"
                  aria-checked={isActive}
                  className={`codex-menu-item${isActive ? " is-active" : ""}`}
                  disabled={Boolean(savingKey) || !targetModel}
                  onClick={() => void applySelection(activeProvider, targetModel, option.value, rowKey)}
                >
                  <span className="codex-menu-title">{option.label}</span>
                  <span className="codex-menu-right">
                    {isSaving ? <span className="codex-menu-saving">应用中…</span> : null}
                    {isActive ? <Icon name="check" size={14} className="codex-menu-check" /> : null}
                  </span>
                </button>
              );
            })}
          </div>
          {error ? (
            <div className="codex-popover-error" role="alert">
              {error}
            </div>
          ) : null}
        </div>
      ) : null}
    </span>
  );
}
