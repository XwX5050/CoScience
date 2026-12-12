import type { Api, Model, Models } from "@earendil-works/pi-ai";
import {
  apiForProtocol,
  buildPiModels,
  type ModelsBundle,
  type ProviderCapabilities,
  type ProviderConfigFields,
} from "./providers.ts";
import { REDACTED_VALUE } from "./errors.ts";
import type {
  ConfigProtocol,
  ModelDefinition,
  ProtocolVersion,
  PublicConfig,
  PutConfigRequest,
  RuntimeLimits,
  TimeoutConfig,
} from "./types.ts";
import { PROTOCOL_VERSION } from "./types.ts";

export { redact } from "./errors.ts";

export const DEFAULT_TIMEOUTS: TimeoutConfig = {
  request_ms: 90_000,
  idle_timeout_ms: 30_000,
  max_retries: 1,
  max_retry_delay_ms: 2_000,
};

export const DEFAULT_RETENTION_MS = 10 * 60 * 1000;
export const DEFAULT_MAX_REVISIONS = 8;

const ALLOWED_PROTOCOLS: readonly ConfigProtocol[] = [
  "openai-chat",
  "openai-responses",
  "anthropic",
];
const ALLOWED_REASONING = new Set([
  "",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
]);

const BANNED_HEADER_NAMES = new Set([
  "authorization",
  "proxy-authorization",
  "x-api-key",
  "api-key",
  "cookie",
]);

export interface RuntimeConfig extends ProviderConfigFields {
  readonly revision: string;
  readonly apiKey?: string;
  readonly createdAt: number;
  readonly timeouts: {
    readonly requestMs: number;
    readonly idleTimeoutMs: number;
    readonly maxRetries: number;
    readonly maxRetryDelayMs: number;
  };
  readonly models: Models;
  readonly model: Model<Api>;
}

export interface InstalledConfig {
  revision: string;
  provider_profile_id: string;
  model: string;
  key_configured: boolean;
  capabilities: {
    tools: boolean;
    strict_json_schema: boolean;
    reasoning: boolean;
    streaming: boolean;
    agent: boolean;
  };
}

export class ConfigError extends Error {
  readonly code: "INVALID_CONFIG" | "CONFIG_CONFLICT";
  readonly status: number;
  readonly detail: Record<string, unknown>;

  constructor(
    code: "INVALID_CONFIG" | "CONFIG_CONFLICT",
    message: string,
    detail: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ConfigError";
    this.code = code;
    this.status = code === "CONFIG_CONFLICT" ? 409 : 400;
    this.detail = detail;
  }
}

export interface ConfigStoreOptions {
  /** Injectable model builder for tests (faux providers) and alternative hosts. */
  buildModels?: (fields: ProviderConfigFields) => ModelsBundle;
  now?: () => number;
  retentionMs?: number;
  maxRevisions?: number;
}

interface ConfigEntry {
  config: RuntimeConfig;
  installedAt: number;
  retiredAt: number | null;
  inFlight: number;
}

export class ConfigStore {
  private readonly entries = new Map<string, ConfigEntry>();
  private activeEntry: ConfigEntry | null = null;
  private counter = 0;
  private readonly buildModels: (fields: ProviderConfigFields) => ModelsBundle;
  private readonly now: () => number;
  private readonly retentionMs: number;
  private readonly maxRevisions: number;

  constructor(options: ConfigStoreOptions = {}) {
    this.buildModels = options.buildModels ?? buildPiModels;
    this.now = options.now ?? Date.now;
    this.retentionMs = options.retentionMs ?? DEFAULT_RETENTION_MS;
    this.maxRevisions = options.maxRevisions ?? DEFAULT_MAX_REVISIONS;
  }

  get activeRevision(): string | null {
    return this.activeEntry?.config.revision ?? null;
  }

  get active(): RuntimeConfig | null {
    return this.activeEntry?.config ?? null;
  }

  /**
   * Fully validates and builds a new immutable revision, then atomically swaps
   * the active config. On any error the previous config stays untouched.
   */
  install(input: unknown): InstalledConfig {
    const request = parsePutConfig(input);
    const now = this.now();
    if (
      request.previous_revision !== null &&
      request.previous_revision !== this.activeRevision
    ) {
      throw new ConfigError("CONFIG_CONFLICT", "previous_revision does not match active revision", {
        reason: "previous_revision_mismatch",
        active_revision: this.activeRevision,
      });
    }
    this.prune(now);
    this.ensureCapacity();

    const modelDefinition = request.models.find((model) => model.id === request.model);
    if (!modelDefinition) {
      throw new ConfigError("INVALID_CONFIG", "model is not present in models[]", {
        field: "model",
      });
    }

    const protocol = request.protocol;
    const api = apiForProtocol(protocol);
    // One frozen snapshot per revision: every provider request of this config
    // forwards the same sanitized custom headers and can never mutate them.
    const headers = Object.freeze(sanitizeHeaders(request.headers ?? {}));
    const capabilities: ProviderCapabilities = {
      tools: modelDefinition.supports_tools,
      strictJsonSchema:
        modelDefinition.supports_tools && modelDefinition.supports_strict_schema,
      reasoning: modelDefinition.reasoning,
      streaming: true,
      agent: modelDefinition.supports_tools,
    };
    const fields: ProviderConfigFields = {
      providerProfileId: request.provider_profile_id,
      protocol,
      api,
      baseUrl: request.base_url,
      modelId: request.model,
      modelDefinitions: request.models,
      apiKey: request.api_key,
      headers,
      reasoningEffort: request.reasoning_effort ?? "",
      capabilities,
    };

    // Build before mutating any store state. A provider construction failure
    // must not retire or replace the currently active revision.
    const bundle = this.buildModels(fields);
    const nextCounter = this.counter + 1;
    const revision = `cfg_${nextCounter}_${randomSuffix()}`;
    const config: RuntimeConfig = {
      ...fields,
      revision,
      createdAt: now,
      timeouts: {
        requestMs: request.timeouts.request_ms,
        idleTimeoutMs: request.timeouts.idle_timeout_ms,
        maxRetries: request.timeouts.max_retries,
        maxRetryDelayMs: request.timeouts.max_retry_delay_ms,
      },
      models: bundle.models,
      model: bundle.model,
    };

    if (this.activeEntry) {
      this.activeEntry.retiredAt = now;
    }
    this.counter = nextCounter;
    const entry: ConfigEntry = {
      config,
      installedAt: now,
      retiredAt: null,
      inFlight: 0,
    };
    this.entries.set(revision, entry);
    this.activeEntry = entry;

    return {
      revision,
      provider_profile_id: config.providerProfileId,
      model: config.modelId,
      key_configured: Boolean(config.apiKey),
      capabilities: publicCapabilities(config.capabilities),
    };
  }

  /** Looks up a revision without changing its in-flight count. */
  get(revision: string): RuntimeConfig | undefined {
    return this.lookup(revision)?.config;
  }

  /** Pins a revision while a request is in flight. */
  acquire(revision: string): RuntimeConfig | undefined {
    const entry = this.lookup(revision);
    if (!entry) return undefined;
    entry.inFlight += 1;
    return entry.config;
  }

  release(revision: string): void {
    const entry = this.entries.get(revision);
    if (!entry) return;
    entry.inFlight = Math.max(0, entry.inFlight - 1);
    if (
      entry.retiredAt !== null &&
      entry.inFlight === 0 &&
      this.now() - entry.retiredAt > this.retentionMs
    ) {
      this.entries.delete(revision);
    }
  }

  publicConfig(): PublicConfig | null {
    const config = this.active;
    if (!config) return null;
    const activeModel = config.modelDefinitions.find((model) => model.id === config.modelId);
    if (!activeModel) return null;
    const limits: RuntimeLimits = {
      context_window: activeModel.context_window,
      max_output_tokens: activeModel.max_output_tokens,
    };
    return {
      protocol_version: PROTOCOL_VERSION as ProtocolVersion,
      revision: config.revision,
      provider_profile_id: config.providerProfileId,
      protocol: config.protocol,
      base_url: config.baseUrl,
      model: config.modelId,
      models: config.modelDefinitions.map(cloneModelDefinition),
      key_configured: Boolean(config.apiKey),
      headers: Object.fromEntries(
        Object.keys(config.headers).map((name) => [name, REDACTED_VALUE]),
      ),
      reasoning_effort: config.reasoningEffort,
      timeouts: {
        request_ms: config.timeouts.requestMs,
        idle_timeout_ms: config.timeouts.idleTimeoutMs,
        max_retries: config.timeouts.maxRetries,
        max_retry_delay_ms: config.timeouts.maxRetryDelayMs,
      },
      capabilities: publicCapabilities(config.capabilities),
      limits,
      created_at: config.createdAt,
    };
  }

  private lookup(revision: string): ConfigEntry | undefined {
    const entry = this.entries.get(revision);
    if (!entry) return undefined;
    if (
      entry.retiredAt !== null &&
      this.now() - entry.retiredAt > this.retentionMs
    ) {
      if (entry.inFlight > 0) return entry;
      this.entries.delete(revision);
      return undefined;
    }
    return entry;
  }

  private prune(now: number): void {
    for (const [revision, entry] of this.entries) {
      if (
        entry.retiredAt !== null &&
        entry.inFlight === 0 &&
        now - entry.retiredAt > this.retentionMs
      ) {
        this.entries.delete(revision);
      }
    }
  }

  private ensureCapacity(): void {
    if (this.entries.size < this.maxRevisions) return;
    const retired = [...this.entries.entries()]
      .filter(([, entry]) => entry.retiredAt !== null && entry.inFlight === 0)
      .sort((a, b) => (a[1].retiredAt ?? 0) - (b[1].retiredAt ?? 0));
    while (this.entries.size >= this.maxRevisions && retired.length > 0) {
      const candidate = retired.shift();
      if (candidate) this.entries.delete(candidate[0]);
    }
    if (this.entries.size >= this.maxRevisions) {
      throw new ConfigError(
        "CONFIG_CONFLICT",
        "too many config revisions with in-flight requests",
        { reason: "too_many_revisions" },
      );
    }
  }
}

export function publicCapabilities(capabilities: ProviderCapabilities): {
  tools: boolean;
  strict_json_schema: boolean;
  reasoning: boolean;
  streaming: boolean;
  agent: boolean;
} {
  return {
    tools: capabilities.tools,
    strict_json_schema: capabilities.strictJsonSchema,
    reasoning: capabilities.reasoning,
    streaming: capabilities.streaming,
    agent: capabilities.agent,
  };
}

function randomSuffix(): string {
  return crypto.randomUUID().replace(/[^a-z0-9]/gi, "").slice(0, 4).padEnd(4, "0");
}

function cloneModelDefinition(model: ModelDefinition): ModelDefinition {
  return {
    id: model.id,
    display_name: model.display_name,
    context_window: model.context_window,
    max_output_tokens: model.max_output_tokens,
    reasoning: model.reasoning,
    supports_tools: model.supports_tools,
    supports_strict_schema: model.supports_strict_schema,
    input: [...model.input],
    ...(model.cost
      ? {
          cost: {
            input: model.cost.input,
            output: model.cost.output,
            cache_read: model.cost.cache_read,
            cache_write: model.cost.cache_write,
          },
        }
      : {}),
  };
}

export function sanitizeHeaders(headers: Record<string, string>): Record<string, string> {
  const sanitized: Record<string, string> = {};
  for (const [name, value] of Object.entries(headers)) {
    const normalized = name.trim().toLowerCase();
    if (BANNED_HEADER_NAMES.has(normalized)) continue;
    if (normalized.startsWith("x-coscience-")) continue;
    sanitized[name] = value;
  }
  return sanitized;
}

function parsePutConfig(input: unknown): {
  provider_profile_id: string;
  protocol: ConfigProtocol;
  base_url: string;
  model: string;
  models: ModelDefinition[];
  api_key?: string;
  headers: Record<string, string>;
  reasoning_effort: string;
  timeouts: TimeoutConfig;
  previous_revision: string | null;
} {
  const body = asRecord(input, "config");
  if (body.protocol_version !== PROTOCOL_VERSION) {
    throw new ConfigError("INVALID_CONFIG", "protocol_version must be 1", {
      field: "protocol_version",
    });
  }

  const providerProfileId = requiredString(body.provider_profile_id, "provider_profile_id", 1, 128);
  const protocol = requiredString(body.protocol, "protocol", 1, 64);
  if (!ALLOWED_PROTOCOLS.includes(protocol as ConfigProtocol)) {
    throw new ConfigError("INVALID_CONFIG", "unsupported protocol", {
      field: "protocol",
      allowed: ALLOWED_PROTOCOLS,
    });
  }
  const baseUrl = validateBaseUrl(requiredString(body.base_url, "base_url", 1, 2048));
  const modelId = requiredString(body.model, "model", 1, 120);
  const models = parseModels(body.models);
  if (!models.some((model) => model.id === modelId)) {
    throw new ConfigError("INVALID_CONFIG", "model is not present in models[]", {
      field: "model",
    });
  }

  let apiKey: string | undefined;
  if (body.api_key !== undefined && body.api_key !== null) {
    apiKey = requiredString(body.api_key, "api_key", 0, 8192);
    if (apiKey.length === 0) apiKey = undefined;
  }

  let headers: Record<string, string> = {};
  if (body.headers !== undefined && body.headers !== null) {
    const record = asRecord(body.headers, "headers");
    const entries = Object.entries(record);
    if (entries.length > 64) {
      throw new ConfigError("INVALID_CONFIG", "too many headers", { field: "headers" });
    }
    for (const [name, value] of entries) {
      if (typeof value !== "string") {
        throw new ConfigError("INVALID_CONFIG", "header values must be strings", {
          field: "headers",
        });
      }
      if (name.trim().length === 0 || name.length > 200 || value.length > 8192) {
        throw new ConfigError("INVALID_CONFIG", "invalid header name or value", {
          field: "headers",
        });
      }
      headers[name] = value;
    }
  }

  let reasoningEffort = "";
  if (body.reasoning_effort !== undefined && body.reasoning_effort !== null) {
    reasoningEffort = requiredString(body.reasoning_effort, "reasoning_effort", 0, 32);
    if (!ALLOWED_REASONING.has(reasoningEffort)) {
      throw new ConfigError("INVALID_CONFIG", "unsupported reasoning_effort", {
        field: "reasoning_effort",
      });
    }
  }

  const timeouts = parseTimeouts(body.timeouts);
  let previousRevision: string | null = null;
  if (body.previous_revision !== undefined && body.previous_revision !== null) {
    previousRevision = requiredString(body.previous_revision, "previous_revision", 1, 64);
  }
  return {
    provider_profile_id: providerProfileId,
    protocol: protocol as ConfigProtocol,
    base_url: baseUrl,
    model: modelId,
    models,
    api_key: apiKey,
    headers,
    reasoning_effort: reasoningEffort,
    timeouts,
    previous_revision: previousRevision,
  };
}

function parseModels(value: unknown): ModelDefinition[] {
  if (!Array.isArray(value) || value.length === 0 || value.length > 64) {
    throw new ConfigError("INVALID_CONFIG", "models must be a non-empty array", {
      field: "models",
    });
  }
  const seen = new Set<string>();
  const models: ModelDefinition[] = [];
  for (const [index, raw] of value.entries()) {
    const model = asRecord(raw, `models[${index}]`);
    const id = requiredString(model.id, `models[${index}].id`, 1, 120);
    if (seen.has(id)) {
      throw new ConfigError("INVALID_CONFIG", "duplicate model id", {
        field: "models",
        id,
      });
    }
    seen.add(id);
    const displayName =
      model.display_name === undefined || model.display_name === null
        ? id
        : requiredString(model.display_name, `models[${index}].display_name`, 1, 200);
    const input = parseModelInput(model.input, index);
    models.push({
      id,
      display_name: displayName,
      context_window: requiredInt(model.context_window, `models[${index}].context_window`, 1, 2_000_000),
      max_output_tokens: requiredInt(
        model.max_output_tokens,
        `models[${index}].max_output_tokens`,
        1,
        1_000_000,
      ),
      reasoning: requiredBool(model.reasoning, `models[${index}].reasoning`),
      supports_tools: requiredBool(model.supports_tools, `models[${index}].supports_tools`),
      supports_strict_schema: requiredBool(
        model.supports_strict_schema,
        `models[${index}].supports_strict_schema`,
      ),
      input,
      ...(model.cost !== undefined && model.cost !== null
        ? { cost: parseCost(model.cost, index) }
        : {}),
    });
  }
  return models;
}

function parseModelInput(value: unknown, index: number): Array<"text" | "image"> {
  if (!Array.isArray(value) || value.length === 0 || value.length > 4) {
    throw new ConfigError("INVALID_CONFIG", "model.input must be a non-empty array", {
      field: `models[${index}].input`,
    });
  }
  const result: Array<"text" | "image"> = [];
  for (const item of value) {
    if (item !== "text" && item !== "image") {
      throw new ConfigError("INVALID_CONFIG", "unsupported model input", {
        field: `models[${index}].input`,
      });
    }
    result.push(item);
  }
  return result;
}

function parseCost(value: unknown, index: number): ModelDefinition["cost"] {
  const cost = asRecord(value, `models[${index}].cost`);
  return {
    input: nonNegativeNumber(cost.input, `models[${index}].cost.input`),
    output: nonNegativeNumber(cost.output, `models[${index}].cost.output`),
    cache_read: nonNegativeNumber(cost.cache_read, `models[${index}].cost.cache_read`),
    cache_write: nonNegativeNumber(cost.cache_write, `models[${index}].cost.cache_write`),
  };
}

function parseTimeouts(value: unknown): TimeoutConfig {
  const record = value === undefined || value === null ? {} : asRecord(value, "timeouts");
  return {
    request_ms: optionalInt(record.request_ms, "timeouts.request_ms", 100, 900_000, DEFAULT_TIMEOUTS.request_ms),
    idle_timeout_ms: optionalInt(
      record.idle_timeout_ms,
      "timeouts.idle_timeout_ms",
      1_000,
      300_000,
      DEFAULT_TIMEOUTS.idle_timeout_ms,
    ),
    max_retries: optionalInt(record.max_retries, "timeouts.max_retries", 0, 5, DEFAULT_TIMEOUTS.max_retries),
    max_retry_delay_ms: optionalInt(
      record.max_retry_delay_ms,
      "timeouts.max_retry_delay_ms",
      0,
      60_000,
      DEFAULT_TIMEOUTS.max_retry_delay_ms,
    ),
  };
}

function validateBaseUrl(value: string): string {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new ConfigError("INVALID_CONFIG", "base_url is not a valid URL", {
      field: "base_url",
    });
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new ConfigError("INVALID_CONFIG", "base_url must be http(s)", {
      field: "base_url",
    });
  }
  if (url.username !== "" || url.password !== "") {
    throw new ConfigError("INVALID_CONFIG", "base_url must not contain credentials", {
      field: "base_url",
    });
  }
  const path = url.pathname.toLowerCase();
  if (path.includes("/mock/") || path.endsWith("/mock")) {
    throw new ConfigError("INVALID_CONFIG", "base_url must not point at a mock endpoint", {
      field: "base_url",
    });
  }
  return value;
}

function asRecord(value: unknown, field: string): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new ConfigError("INVALID_CONFIG", `${field} must be an object`, { field });
  }
  return value as Record<string, unknown>;
}

function requiredString(
  value: unknown,
  field: string,
  minLength: number,
  maxLength: number,
): string {
  if (typeof value !== "string" || value.length < minLength || value.length > maxLength) {
    throw new ConfigError("INVALID_CONFIG", `${field} must be a string`, { field });
  }
  return value;
}

function requiredBool(value: unknown, field: string): boolean {
  if (typeof value !== "boolean") {
    throw new ConfigError("INVALID_CONFIG", `${field} must be a boolean`, { field });
  }
  return value;
}

function requiredInt(value: unknown, field: string, min: number, max: number): number {
  if (!Number.isInteger(value) || (value as number) < min || (value as number) > max) {
    throw new ConfigError("INVALID_CONFIG", `${field} must be an integer`, { field, min, max });
  }
  return value as number;
}

function optionalInt(
  value: unknown,
  field: string,
  min: number,
  max: number,
  fallback: number,
): number {
  if (value === undefined || value === null) return fallback;
  return requiredInt(value, field, min, max);
}

function nonNegativeNumber(value: unknown, field: string): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    throw new ConfigError("INVALID_CONFIG", `${field} must be a non-negative number`, { field });
  }
  return value;
}
