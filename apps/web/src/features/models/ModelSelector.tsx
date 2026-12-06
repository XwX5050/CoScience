import { useEffect, useMemo, useRef, useState } from "react";
import { getRuntimeStatus } from "../../api/runtime";
import { Icon } from "../../components/Icon";
import type { ProviderProfile, ProviderSettingsView, SidecarStatus } from "../settings/providerCatalog";
import "./model-selector.css";

async function invokeTauri<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

export function ModelSelector() {
  const runtime = getRuntimeStatus();
  const [open, setOpen] = useState(false);
  const [providers, setProviders] = useState<ProviderProfile[]>([]);
  const [activeModelId, setActiveModelId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [modelId, setModelId] = useState("");
  const [effort, setEffort] = useState<ProviderProfile["reasoning_effort"]>("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const wrapRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    if (!runtime.desktop) return;
    let cancelled = false;
    invokeTauri<ProviderSettingsView>("get_model_providers")
      .then((value) => {
        if (cancelled) return;
        setProviders(value.providers);
        setProviderId(value.active_provider_id);
        setModelId(value.active_model_id);
        setActiveModelId(value.active_model_id);
        setEffort(value.providers.find((provider) => provider.id === value.active_provider_id)?.reasoning_effort ?? "");
      })
      .catch((cause) => setError(cause instanceof Error ? cause.message : String(cause)));
    return () => {
      cancelled = true;
    };
  }, [runtime.desktop]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const provider = providers.find((item) => item.id === providerId);
  const activeProvider = providers.find((item) => "active" in item && item.active);
  const activeModel = activeProvider?.models.find((model) => model.id === activeModelId) ?? activeProvider?.models[0];
  const label = activeProvider
    ? `${activeModel?.display_name || activeModel?.id || activeProvider.name} · ${activeProvider.reasoning_effort === "max" ? "Max" : activeProvider.reasoning_effort === "high" ? "高" : activeProvider.reasoning_effort === "low" ? "低" : "默认"}`
    : "选择模型";
  const availableModels = useMemo(() => provider?.models ?? [], [provider]);

  const apply = async () => {
    if (!provider || !modelId) return;
    setSaving(true);
    setError(null);
    try {
      const status = await invokeTauri<SidecarStatus>("save_model_provider", {
        payload: { provider: { ...provider, reasoning_effort: effort }, active_model_id: modelId, api_key: null },
      });
      if (!status.ready) throw new Error(status.error ?? "模型配置应用失败");
      setActiveModelId(modelId);
      setProviders((items) =>
        items.map((item) => ({
          ...item,
          reasoning_effort: item.id === provider.id ? effort : item.reasoning_effort,
          active: item.id === provider.id,
        })),
      );
      setOpen(false);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSaving(false);
    }
  };

  if (!runtime.desktop) {
    return (
      <span className="model-selector-label">
        <Icon name="cpu" size={12} />
        <span>Mock 模式</span>
      </span>
    );
  }

  return (
    <span className="model-selector-wrap" ref={wrapRef}>
      <button
        type="button"
        className="model-selector"
        aria-label="选择模型与思考强度"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <span>{label}</span>
        <Icon name="chevron-down" size={13} />
      </button>
      {open ? (
        <span className="model-menu" role="group" aria-label="模型与思考强度">
          <strong>模型与思考强度</strong>
          <label>
            供应商
            <select
              className="select select-sm"
              value={providerId}
              onChange={(event) => {
                const nextId = event.target.value;
                const nextProvider = providers.find((item) => item.id === nextId);
                setProviderId(nextId);
                setModelId(nextProvider?.models[0]?.id ?? "");
              }}
            >
              {providers
                .filter((item) => item.models.length > 0)
                .map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
            </select>
          </label>
          <label>
            模型
            <select className="select select-sm" value={modelId} onChange={(event) => setModelId(event.target.value)}>
              {availableModels.map((model) => (
                <option key={model.id} value={model.id}>
                  {model.display_name || model.id}
                </option>
              ))}
            </select>
          </label>
          <label>
            思考强度
            <select
              className="select select-sm"
              value={effort}
              disabled={providerId === "mock"}
              onChange={(event) => setEffort(event.target.value as ProviderProfile["reasoning_effort"])}
            >
              <option value="">服务端默认</option>
              <option value="low">低</option>
              <option value="high">高</option>
              <option value="max">Max</option>
            </select>
          </label>
          {error ? (
            <span className="error-block" role="alert">
              {error}
            </span>
          ) : null}
          <button type="button" className="btn btn-primary btn-sm" disabled={saving || !modelId} onClick={() => void apply()}>
            {saving ? "应用中…" : "应用"}
          </button>
        </span>
      ) : null}
    </span>
  );
}
