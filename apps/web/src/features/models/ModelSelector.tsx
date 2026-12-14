import { useEffect, useMemo, useRef, useState } from "react";
import { getRuntimeStatus } from "../../api/runtime";
import { Icon } from "../../components/Icon";
import {
  providerPresets,
  type ProviderProfile,
  type ProviderSettingsView,
  type ProviderView,
  type SidecarStatus,
} from "../settings/providerCatalog";
import "./model-selector.css";

export interface ModelSelectorProps {
  onManageProviders?: () => void;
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

function buildBrowserPreviewProviders(): ProviderView[] {
  return [
    {
      id: "opencode-go",
      name: providerPresets["opencode-go"].name,
      protocol: "openai-chat",
      base_url: providerPresets["opencode-go"].baseUrls["openai-chat"] ?? "",
      headers: "{}",
      reasoning_effort: "low",
      models: structuredClone(providerPresets["opencode-go"].models),
      key_configured: true,
      active: true,
    },
    {
      id: "deepseek",
      name: providerPresets.deepseek.name,
      protocol: "openai-chat",
      base_url: providerPresets.deepseek.baseUrls["openai-chat"] ?? "",
      headers: "{}",
      reasoning_effort: "low",
      models: structuredClone(providerPresets.deepseek.models),
      key_configured: true,
      active: false,
    },
    {
      id: "kimi-code",
      name: providerPresets["kimi-code"].name,
      protocol: "openai-chat",
      base_url: providerPresets["kimi-code"].baseUrls["openai-chat"] ?? "",
      headers: "{}",
      reasoning_effort: "low",
      models: structuredClone(providerPresets["kimi-code"].models),
      key_configured: false,
      active: false,
    },
  ];
}

async function invokeTauri<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

export function ModelSelector({ onManageProviders }: ModelSelectorProps = {}) {
  const runtime = getRuntimeStatus();
  const [openMenu, setOpenMenu] = useState<"model" | "effort" | null>(null);
  const [providers, setProviders] = useState<ProviderView[]>(() =>
    runtime.desktop ? [] : buildBrowserPreviewProviders(),
  );
  const [activeModelId, setActiveModelId] = useState(() =>
    runtime.desktop ? "" : (providerPresets["opencode-go"].models[0]?.id ?? "deepseek-v4.1-flash"),
  );
  const [query, setQuery] = useState("");
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const wrapRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    if (!runtime.desktop) {
      setProviders(buildBrowserPreviewProviders());
      setActiveModelId(providerPresets["opencode-go"].models[0]?.id ?? "deepseek-v4.1-flash");
      return;
    }
    let cancelled = false;
    invokeTauri<ProviderSettingsView>("get_model_providers")
      .then((value) => {
        if (cancelled) return;
        setProviders(value.providers);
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
    () => providers.find((item) => item.active) ?? providers.find((item) => item.models.length > 0),
    [providers],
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
    if (!targetProvider || !targetModelId || savingKey) return;
    if (!runtime.desktop) {
      setError(null);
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
      return;
    }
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

  const modelLabel = activeModel?.display_name || activeModel?.id || activeProvider?.name || "选择模型";
  const currentEffort = normalizeEffort(activeProvider?.reasoning_effort);
  const effortDisabled = !activeProvider || activeProvider.id === "mock";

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
        title={activeProvider?.id === "mock" ? "Mock 模式不支持调整思考强度" : "选择思考强度"}
        onClick={() => {
          setError(null);
          setOpenMenu((prev) => (prev === "effort" ? null : "effort"));
        }}
      >
        <Icon name="gauge" size={12} />
        <span className="model-pill-text">{effortLabel(currentEffort)}</span>
        <Icon name="chevron-down" size={12} />
      </button>

      {openMenu === "model" ? (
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
      ) : null}

      {openMenu === "effort" && activeProvider ? (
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
