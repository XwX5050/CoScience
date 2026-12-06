import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Icon } from "../../components/Icon";
import {
  baseUrlForProtocol,
  protocolLabels,
  protocolsForProvider,
  providerFromPreset,
  providerPresets,
  type Protocol,
  type ProviderModel,
  type ProviderProfile,
  type ProviderView,
} from "./providerCatalog";

interface Props {
  provider: ProviderProfile | ProviderView;
  activeModelId?: string;
  isNew?: boolean;
  saving?: boolean;
  onCancel: () => void;
  onSave: (provider: ProviderProfile, activeModelId: string, apiKey: string | null) => Promise<void>;
  onDelete: (providerId: string) => Promise<void>;
}

export function ProviderDetail({ provider, activeModelId, isNew = false, saving = false, onCancel, onSave, onDelete }: Props) {
  const [draft, setDraft] = useState<ProviderProfile>(() => structuredClone(provider));
  const [presetId, setPresetId] = useState(provider.id);
  const [selectedModel, setSelectedModel] = useState(activeModelId || provider.models[0]?.id || "");
  const [apiKey, setApiKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [deleteArmed, setDeleteArmed] = useState(false);

  useEffect(() => {
    setDraft(structuredClone(provider));
    setPresetId(provider.id);
    setSelectedModel(activeModelId || provider.models[0]?.id || "");
    setApiKey("");
    setShowKey(false);
    setError("");
    setNotice("");
    setDeleteArmed(false);
  }, [provider, activeModelId]);

  const isMock = draft.id === "mock";
  const protocols = useMemo(
    () => (isMock ? ["openai-chat" as const] : providerPresets[presetId]?.protocols ?? protocolsForProvider(draft)),
    [draft, isMock, presetId],
  );
  const keyConfigured = "key_configured" in provider && provider.key_configured;
  const providerActive = "active" in provider && provider.active;

  const update = <K extends keyof ProviderProfile>(key: K, value: ProviderProfile[K]) => {
    setDraft((current) => ({ ...current, [key]: value }));
    setDeleteArmed(false);
    setError("");
  };

  const updateModel = (index: number, key: keyof ProviderModel, value: string | number) => {
    setDraft((current) => ({
      ...current,
      models: current.models.map((model, modelIndex) => (modelIndex === index ? { ...model, [key]: value } : model)),
    }));
    setError("");
  };

  const applyPreset = (nextPreset: string) => {
    const next = providerFromPreset(nextPreset, draft.id);
    setPresetId(nextPreset);
    setDraft(next);
    setSelectedModel(next.models[0]?.id || "");
    setApiKey("");
    setNotice("");
    setError("");
  };

  const applyProtocol = (protocol: Protocol) => {
    const baseUrl = providerPresets[presetId]?.baseUrls[protocol] ?? baseUrlForProtocol(draft, protocol);
    setDraft((current) => ({ ...current, protocol, base_url: baseUrl }));
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError("");
    if (!draft.models.length) {
      setError("至少需要添加一个模型。OpenAI 兼容服务请填写真实模型 ID。");
      return;
    }
    if (!selectedModel || !draft.models.some((model) => model.id === selectedModel)) {
      setError("请选择要激活的模型。");
      return;
    }
    try {
      const headers = JSON.parse(draft.headers || "{}") as Record<string, unknown>;
      if (!headers || Array.isArray(headers) || typeof headers !== "object" || Object.values(headers).some((value) => typeof value !== "string")) {
        throw new Error();
      }
    } catch {
      setError('请求头必须是字符串值 JSON 对象，例如 {"X-Team":"{env:TEAM_ID}"}。');
      return;
    }
    await onSave(draft, selectedModel, isMock || !apiKey.trim() ? null : apiKey);
  };

  return (
    <div className="provider-detail">
      <div className="provider-detail-header">
        <button type="button" className="btn btn-ghost btn-icon" onClick={onCancel} aria-label="返回供应商列表">
          <Icon name="arrow-left" size={16} />
        </button>
        <span className="provider-avatar" aria-hidden="true">
          {draft.name.slice(0, 1).toUpperCase()}
        </span>
        <div className="provider-detail-title">
          <h2>{draft.name}</h2>
          <span className="badge">{protocolLabels[draft.protocol]}</span>
          {providerActive ? <span className="badge badge-ok">当前使用</span> : null}
        </div>
      </div>

      <form className="provider-form" onSubmit={(event) => void submit(event)}>
        {isNew ? (
          <>
            <div className="provider-preset-note">{providerPresets[presetId]?.note}</div>
            <label className="provider-field">
              <span>服务预设</span>
              <select className="select" value={presetId} onChange={(event) => applyPreset(event.target.value)}>
                {Object.entries(providerPresets).map(([id, preset]) => (
                  <option key={id} value={id}>
                    {preset.name}
                  </option>
                ))}
              </select>
            </label>
          </>
        ) : null}

        <label className="provider-field">
          <span>
            名称 <b className="required">*</b>
          </span>
          <input className="input" value={draft.name} readOnly={isMock} required autoComplete="off" onChange={(event) => update("name", event.target.value)} />
        </label>

        <label className="provider-field">
          <span>
            API 协议 <b className="required">*</b>
          </span>
          <select className="select" value={draft.protocol} disabled={isMock} onChange={(event) => applyProtocol(event.target.value as Protocol)}>
            {protocols.map((protocol) => (
              <option key={protocol} value={protocol}>
                {protocolLabels[protocol]}
              </option>
            ))}
          </select>
        </label>

        <label className="provider-field">
          <span>思考强度</span>
          <select
            className="select"
            value={draft.reasoning_effort}
            disabled={isMock}
            onChange={(event) => update("reasoning_effort", event.target.value as ProviderProfile["reasoning_effort"])}
          >
            <option value="">服务端默认</option>
            <option value="low">低</option>
            <option value="high">高</option>
            <option value="max">Max</option>
          </select>
        </label>

        {!isMock ? (
          <label className="provider-field">
            <span>
              API Key <b className="required">*</b>
            </span>
            <span className="provider-secret">
              <input
                className="input"
                type={showKey ? "text" : "password"}
                value={apiKey}
                required={draft.id !== "ollama" && !keyConfigured}
                autoComplete="new-password"
                placeholder={keyConfigured ? "留空保留钥匙串中的密钥" : "输入 API Key"}
                onChange={(event) => setApiKey(event.target.value)}
              />
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                aria-label={showKey ? "隐藏 API Key" : "显示 API Key"}
                aria-pressed={showKey}
                onClick={() => setShowKey((value) => !value)}
              >
                {showKey ? "隐藏" : "显示"}
              </button>
            </span>
          </label>
        ) : null}

        <label className="provider-field">
          <span>
            Base URL <b className="required">*</b>
          </span>
          <input
            className="input"
            type="url"
            value={draft.base_url}
            readOnly={isMock}
            required
            autoComplete="url"
            spellCheck={false}
            onChange={(event) => update("base_url", event.target.value)}
          />
        </label>

        {!isMock ? (
          <details className="provider-advanced">
            <summary>OpenCode 请求头与动态值</summary>
            <div className="stack">
              <p className="small muted">
                采用 OpenCode headers JSON 对象，支持 {"{env:VARIABLE_NAME}"} 和 {"{file:path/to/file}"}。
                {draft.id === "opencode-go" ? "OpenCode Go 使用稳定的 x-opencode-session 标识每段会话。" : ""}
              </p>
              <label className="provider-field">
                <span>Provider 请求头（JSON）</span>
                <textarea className="textarea mono" value={draft.headers} spellCheck={false} onChange={(event) => update("headers", event.target.value)} />
              </label>
              <p className="tiny muted">动态值由本地运行时解析；密钥不写入供应商 JSON、日志或导出。</p>
            </div>
          </details>
        ) : null}

        <div className="provider-models-heading">
          <h3>
            模型 <b className="required">*</b>
            <span className="provider-model-count">{draft.models.length} 个模型</span>
          </h3>
          <div className="row">
            <label className="small muted" htmlFor="active-model">
              当前模型
            </label>
            <select id="active-model" className="select" value={selectedModel} onChange={(event) => setSelectedModel(event.target.value)}>
              {draft.models.map((model) => (
                <option key={model.id} value={model.id}>
                  {model.display_name || model.id}
                </option>
              ))}
            </select>
            {!isMock ? (
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  const preset = providerPresets[presetId];
                  if (!preset?.models.length) {
                    setNotice("当前服务没有可离线载入的预设模型，请手动添加；未发起网络请求。");
                    return;
                  }
                  update("models", structuredClone(preset.models));
                  setSelectedModel(preset.models[0].id);
                  setNotice(`已从本地预设载入 ${preset.models.length} 个模型，未发起网络请求。`);
                }}
              >
                获取模型列表
              </button>
            ) : null}
          </div>
        </div>

        <div className="provider-model-labels" aria-hidden="true">
          <span>模型 ID *</span>
          <span>上下文 *</span>
          <span>显示名</span>
          <span />
        </div>
        <div className="provider-model-list">
          {draft.models.map((model, index) => (
            <div className="provider-model-row" data-model-row key={index}>
              <label className="sr-only" htmlFor={`model-id-${index}`}>
                模型 ID
              </label>
              <input
                id={`model-id-${index}`}
                type="text"
                aria-label="模型 ID"
                className="input"
                value={model.id}
                readOnly={isMock}
                required
                autoComplete="off"
                placeholder="模型 ID"
                onChange={(event) => updateModel(index, "id", event.target.value)}
              />
              <label className="sr-only" htmlFor={`model-context-${index}`}>
                上下文长度
              </label>
              <input
                id={`model-context-${index}`}
                type="text"
                aria-label="上下文长度"
                className="input"
                value={model.context}
                readOnly={isMock}
                required
                inputMode="numeric"
                pattern="[1-9][0-9]*"
                placeholder="上下文"
                onChange={(event) => updateModel(index, "context", Number(event.target.value))}
              />
              <label className="sr-only" htmlFor={`model-name-${index}`}>
                显示名
              </label>
              <input
                id={`model-name-${index}`}
                type="text"
                aria-label="显示名"
                className="input"
                value={model.display_name}
                readOnly={isMock}
                autoComplete="off"
                placeholder="显示名"
                onChange={(event) => updateModel(index, "display_name", event.target.value)}
              />
              {!isMock ? (
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  aria-label={`删除模型 ${model.id || "未命名"}`}
                  onClick={() => {
                    const models = draft.models.filter((_, modelIndex) => modelIndex !== index);
                    update("models", models);
                    if (selectedModel === model.id) setSelectedModel(models[0]?.id || "");
                  }}
                >
                  <Icon name="x" size={14} />
                </button>
              ) : (
                <span />
              )}
            </div>
          ))}
        </div>

        {!isMock ? (
          <button
            type="button"
            className="btn btn-ghost btn-sm provider-add-model"
            aria-label="添加模型"
            onClick={() => update("models", [...draft.models, { id: "", context: 0, display_name: "" }])}
          >
            <Icon name="plus" size={14} />
            <span>添加模型</span>
          </button>
        ) : null}
        {notice ? (
          <p className="small muted" role="status">
            {notice}
          </p>
        ) : null}
        {error ? (
          <p className="error-block" role="alert">
            {error}
          </p>
        ) : null}

        <div className="provider-detail-footer">
          {!isNew && !isMock ? (
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => {
                if (!deleteArmed) {
                  setDeleteArmed(true);
                  setNotice("再次点击“确认删除”将移除供应商及其钥匙串密钥。");
                  return;
                }
                void onDelete(draft.id);
              }}
            >
              {deleteArmed ? "确认删除" : "删除供应商"}
            </button>
          ) : null}
          <div className="provider-footer-actions">
            <button type="button" className="btn btn-ghost" onClick={onCancel}>
              取消
            </button>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "保存并重启…" : "保存并使用"}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
