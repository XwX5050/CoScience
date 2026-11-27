export type Protocol = "openai-chat" | "openai-responses" | "anthropic";

export interface ProviderModel {
  id: string;
  context: number;
  display_name: string;
}

export interface ProviderProfile {
  id: string;
  name: string;
  protocol: Protocol;
  base_url: string;
  headers: string;
  reasoning_effort: "" | "low" | "high" | "max";
  models: ProviderModel[];
}

export interface ProviderView extends ProviderProfile {
  key_configured: boolean;
  active: boolean;
}

export interface ProviderSettingsView {
  providers: ProviderView[];
  active_provider_id: string;
  active_model_id: string;
  mode: string;
}

export interface SidecarStatus {
  ready: boolean;
  process_alive: boolean;
  error: string | null;
  warning: string | null;
  port: number | null;
  hot_applied?: boolean;
}

interface ProviderPreset {
  name: string;
  protocols: Protocol[];
  baseUrls: Partial<Record<Protocol, string>>;
  models: ProviderModel[];
  note: string;
}

const codingModels: ProviderModel[] = [
  { id: "k3.1-pro", context: 1048576, display_name: "Kimi K3.1 Pro" },
  { id: "k3.1-pro-highspeed", context: 1048576, display_name: "Kimi K3.1 Pro Highspeed" },
  { id: "k3", context: 262144, display_name: "Kimi K3" },
  { id: "k3-256k", context: 262144, display_name: "Kimi K3 256K" },
  { id: "kimi-for-coding", context: 262144, display_name: "Kimi for Coding" },
  { id: "kimi-for-coding-highspeed", context: 262144, display_name: "Kimi for Coding Highspeed" },
];

const deepseekModels: ProviderModel[] = [
  { id: "deepseek-flash", context: 1000000, display_name: "DeepSeek V4.1 Flash" },
  { id: "deepseek-v4-pro", context: 1000000, display_name: "DeepSeek V4 Pro" },
];

export const providerPresets: Record<string, ProviderPreset> = {
  "kimi-platform": {
    name: "Kimi 官方 API",
    protocols: ["openai-chat"],
    baseUrls: { "openai-chat": "https://api.moonshot.cn/v1" },
    models: [],
    note: "开放平台 API，按平台账号计费；模型 ID 以账号实际可用范围为准。",
  },
  "kimi-code": {
    name: "Kimi Coding Plan",
    protocols: ["openai-chat", "openai-responses", "anthropic"],
    baseUrls: {
      "openai-chat": "https://api.kimi.com/coding/v1",
      "openai-responses": "https://api.kimi.com/coding/v1",
      anthropic: "https://api.kimi.com/coding/",
    },
    models: codingModels,
    note: "Coding Plan 会员订阅接口，与开放平台 API 独立计费和配置。",
  },
  deepseek: {
    name: "DeepSeek 官方",
    protocols: ["openai-chat", "anthropic"],
    baseUrls: { "openai-chat": "https://api.deepseek.com", anthropic: "https://api.deepseek.com/anthropic" },
    models: deepseekModels,
    note: "DeepSeek 官方 OpenAI 或 Anthropic 兼容接口。",
  },
  "opencode-go": {
    name: "OpenCode Go",
    protocols: ["openai-chat"],
    baseUrls: { "openai-chat": "https://opencode.ai/inference/go/openai/v1" },
    models: [{ id: "deepseek-v4.1-flash", context: 1000000, display_name: "DeepSeek V4.1 Flash" }],
    note: "每段会话使用稳定的 x-opencode-session 请求头。",
  },
  openai: {
    name: "OpenAI 官方",
    protocols: ["openai-chat", "openai-responses"],
    baseUrls: { "openai-chat": "https://api.openai.com/v1", "openai-responses": "https://api.openai.com/v1" },
    models: [],
    note: "OpenAI 官方 Chat Completions 或 Responses API。",
  },
  ollama: {
    name: "Ollama 本地服务",
    protocols: ["openai-chat"],
    baseUrls: { "openai-chat": "http://127.0.0.1:11434/v1" },
    models: [],
    note: "本机 OpenAI 兼容服务，通常无需 API Key。",
  },
  custom: {
    name: "自定义供应商",
    protocols: ["openai-chat", "openai-responses", "anthropic"],
    baseUrls: { "openai-chat": "", "openai-responses": "", anthropic: "" },
    models: [],
    note: "填写兼容服务的真实协议、Base URL 和模型 ID。",
  },
};

export const protocolLabels: Record<Protocol, string> = {
  "openai-chat": "OpenAI",
  "openai-responses": "OpenAI Responses",
  anthropic: "Anthropic",
};

export function providerFromPreset(presetId: string, id = `provider-${crypto.randomUUID()}`): ProviderProfile {
  const preset = providerPresets[presetId] ?? providerPresets.custom;
  const protocol = preset.protocols[0];
  return {
    id,
    name: preset.name,
    protocol,
    base_url: preset.baseUrls[protocol] ?? "",
    headers: presetId === "opencode-go" ? '{"x-opencode-session":"{env:OPENCODE_SESSION_ID}"}' : "{}",
    reasoning_effort: "",
    models: structuredClone(preset.models),
  };
}

export function protocolsForProvider(provider: ProviderProfile): Protocol[] {
  return providerPresets[provider.id]?.protocols ?? ["openai-chat", "openai-responses", "anthropic"];
}

export function baseUrlForProtocol(provider: ProviderProfile, protocol: Protocol): string {
  return providerPresets[provider.id]?.baseUrls[protocol] ?? provider.base_url;
}
