import type {
  AiErrorPayload,
  AiUsage,
  GenerateErrorCode,
  TransportErrorCode,
} from "./types.ts";
import { emptyUsage } from "./types.ts";

/** User-facing messages. Provider text is never used verbatim. */
export const ERROR_MESSAGES: Record<GenerateErrorCode, string> = {
  AUTH_FAILED: "模型鉴权失败，请检查 API Key。",
  NOT_CONFIGURED: "尚未配置模型密钥。",
  RATE_LIMITED: "模型接口触发限流，请稍后重试。",
  TIMEOUT: "模型响应超时，请稍后重试。",
  ABORTED: "生成已取消。",
  LENGTH: "模型输出达到长度上限。",
  PROVIDER_REJECTED: "模型服务拒绝了请求。",
  CONTEXT_TOO_LARGE: "输入超过模型上下文上限。",
  EMPTY_RESPONSE: "模型没有返回内容。",
  INVALID_JSON: "模型返回的 JSON 不合法。",
  TOOL_NOT_CALLED: "模型没有调用必需的工具。",
  TOOL_ARGUMENTS_INVALID: "模型提交的工具参数不合法。",
  TOOL_PROTOCOL_VIOLATION: "模型返回了无效的工具调用。",
  STRICT_SCHEMA_UNSUPPORTED: "当前模型不支持严格 JSON Schema。",
  DEFERRED_UNSUPPORTED: "当前模型不支持延迟响应。",
  OVERLOADED: "AI 内核忙，请稍后重试。",
  CONFIG_STALE: "AI 内核配置已更新，请重试。",
  CONFIG_CONFLICT: "AI 内核配置冲突。",
  INVALID_REQUEST: "AI 请求不合法。",
  INTERNAL: "AI 内核内部错误。",
};

export const RETRYABLE_CODES: Record<GenerateErrorCode, boolean> = {
  AUTH_FAILED: false,
  NOT_CONFIGURED: false,
  RATE_LIMITED: true,
  TIMEOUT: true,
  ABORTED: true,
  LENGTH: true,
  PROVIDER_REJECTED: false,
  CONTEXT_TOO_LARGE: false,
  EMPTY_RESPONSE: true,
  INVALID_JSON: true,
  TOOL_NOT_CALLED: true,
  TOOL_ARGUMENTS_INVALID: true,
  TOOL_PROTOCOL_VIOLATION: true,
  STRICT_SCHEMA_UNSUPPORTED: false,
  DEFERRED_UNSUPPORTED: false,
  OVERLOADED: true,
  CONFIG_STALE: true,
  CONFIG_CONFLICT: true,
  INVALID_REQUEST: false,
  INTERNAL: true,
};

export const TRANSPORT_HTTP_STATUS: Record<TransportErrorCode, number> = {
  UNAUTHORIZED: 401,
  FORBIDDEN: 403,
  REQUEST_NOT_FOUND: 404,
  REQUEST_IN_FLIGHT: 409,
  PAYLOAD_TOO_LARGE: 413,
  PROTOCOL_MISMATCH: 426,
  NOT_READY: 503,
  OVERLOADED: 429,
  CONFIG_STALE: 409,
  CONFIG_CONFLICT: 409,
  INVALID_REQUEST: 400,
};

const TRANSPORT_RETRYABLE: Record<TransportErrorCode, boolean> = {
  UNAUTHORIZED: false,
  FORBIDDEN: false,
  REQUEST_NOT_FOUND: true,
  REQUEST_IN_FLIGHT: true,
  PAYLOAD_TOO_LARGE: false,
  PROTOCOL_MISMATCH: false,
  NOT_READY: true,
  OVERLOADED: true,
  CONFIG_STALE: true,
  CONFIG_CONFLICT: true,
  INVALID_REQUEST: false,
};

export interface AiRuntimeErrorOptions {
  detail?: Record<string, unknown>;
  retryable?: boolean;
  requestAttempted?: boolean;
  providerStatus?: number | null;
  usage?: AiUsage;
  attempts?: number;
  latencyMs?: number;
  cause?: unknown;
}

/** Generation-layer error. Always rendered as HTTP 200 `ok:false` or an SSE `error` event. */
export class AiRuntimeError extends Error {
  readonly code: GenerateErrorCode;
  readonly retryable: boolean;
  readonly detail: Record<string, unknown>;
  requestAttempted: boolean;
  providerStatus: number | null;
  usage: AiUsage;
  attempts: number;
  latencyMs: number;
  override readonly cause?: unknown;

  constructor(code: GenerateErrorCode, message?: string, options: AiRuntimeErrorOptions = {}) {
    super(message ?? ERROR_MESSAGES[code]);
    this.name = "AiRuntimeError";
    this.code = code;
    this.retryable = options.retryable ?? RETRYABLE_CODES[code];
    this.detail = options.detail ?? {};
    this.requestAttempted = options.requestAttempted ?? false;
    this.providerStatus = options.providerStatus ?? null;
    this.usage = options.usage ?? emptyUsage();
    this.attempts = options.attempts ?? 0;
    this.latencyMs = options.latencyMs ?? 0;
    this.cause = options.cause;
  }

  toPayload(): AiErrorPayload {
    return {
      code: this.code,
      message: this.message,
      retryable: this.retryable,
      detail: sanitizeDetailValue(this.detail) as Record<string, unknown>,
      request_attempted: this.requestAttempted,
      provider_status: this.providerStatus,
      usage: this.usage,
      attempts: this.attempts,
      latency_ms: this.latencyMs,
    };
  }
}

/** Transport/auth/protocol errors keep their HTTP status. */
export class TransportError extends Error {
  readonly code: TransportErrorCode;
  readonly status: number;
  readonly detail: Record<string, unknown>;

  constructor(code: TransportErrorCode, detail: Record<string, unknown> = {}) {
    super(transportMessage(code));
    this.name = "TransportError";
    this.code = code;
    this.status = TRANSPORT_HTTP_STATUS[code];
    this.detail = detail;
  }

  toBody(): {
    ok: false;
    error: {
      code: TransportErrorCode;
      message: string;
      retryable: boolean;
      detail: Record<string, unknown>;
    };
  } {
    return {
      ok: false,
      error: {
        code: this.code,
        message: this.message,
        retryable: TRANSPORT_RETRYABLE[this.code],
        detail: sanitizeDetailValue(this.detail) as Record<string, unknown>,
      },
    };
  }
}

function transportMessage(code: TransportErrorCode): string {
  switch (code) {
    case "UNAUTHORIZED":
      return "缺少或错误的 AI runtime token。";
    case "FORBIDDEN":
      return "请求来源或 token 角色不被允许。";
    case "REQUEST_NOT_FOUND":
      return "未知的 request_id。";
    case "REQUEST_IN_FLIGHT":
      return "相同 request_id 的请求仍在进行中。";
    case "PAYLOAD_TOO_LARGE":
      return "请求或响应超过大小限制。";
    case "PROTOCOL_MISMATCH":
      return "AI runtime 协议版本不兼容。";
    case "NOT_READY":
      return "AI 内核尚未就绪或正在关闭。";
    case "OVERLOADED":
      return "AI 内核并发已满。";
    case "CONFIG_STALE":
      return "配置 revision 已过期。";
    case "CONFIG_CONFLICT":
      return "配置 revision 冲突。";
    case "INVALID_REQUEST":
      return "AI 请求不合法。";
  }
}

/** Raised when an SSE frame or accumulated output exceeds protocol limits. */
export class PayloadLimitError extends Error {
  readonly code: GenerateErrorCode;
  readonly detail: Record<string, unknown>;

  constructor(code: GenerateErrorCode, message: string, detail: Record<string, unknown>) {
    super(message);
    this.name = "PayloadLimitError";
    this.code = code;
    this.detail = detail;
  }
}

const MAX_REDACTED_TEXT = 500;
const REDACTED = "[redacted]";

const SECRET_KEY_NAMES = new Set([
  "apikey",
  "xapikey",
  "authorization",
  "xcosciencetoken",
  "xcoscienceadmintoken",
  "xcoscienceaitoken",
]);

function normalizeKey(key: string): string {
  return key.toLowerCase().replace(/[-_\s.]/g, "");
}

function isSecretKey(key: string): boolean {
  return SECRET_KEY_NAMES.has(normalizeKey(key));
}

/**
 * Matches a JSON key/value pair for a secret-looking key, including quoted
 * and escaped-quoted keys (`"api_key"`, `\"x_api_key\"`) and custom
 * separators (`x-api-key`, `x.api.key`, `API-KEY`). The key prefix is
 * preserved; the value is replaced.
 */
const SECRET_KEY_PAIR_PATTERN =
  /(\\?"(?:api[._-]?key|x[._-]?api[._-]?key|authorization|x[._-]?coscience[._-]?(?:ai[._-]?token|admin[._-]?token|token))\\?"\s*:\s*)(\\?"(?:[^"\\]|\\.)*\\?"|[^,}\]]+)/gi;

function redactJsonSecretPairs(value: string): string {
  return value.replace(
    SECRET_KEY_PAIR_PATTERN,
    (_match, keyPrefix: string) => {
      const quote = keyPrefix.startsWith('\\"') ? '\\"' : '"';
      return `${keyPrefix}${quote}${REDACTED}${quote}`;
    },
  );
}

function redactWholeJsonDocument(value: string): string {
  const trimmed = value.trim();
  const isObject = trimmed.startsWith("{") && trimmed.endsWith("}");
  const isArray = trimmed.startsWith("[") && trimmed.endsWith("]");
  if (!isObject && !isArray) return value;
  try {
    return JSON.stringify(redactSecretsInJson(JSON.parse(trimmed)));
  } catch {
    return value;
  }
}

/**
 * Redacts provider text before it can reach a log line or a protocol response.
 * Handles plain-text bearer/authorization/api-key patterns, JSON keys with
 * custom separators (api_key, x_api_key, x-api-key, x.api.key, authorization)
 * and escaped JSON-in-JSON strings, and truncates to 500 characters.
 */
export function redact(text: string): string {
  let value = redactWholeJsonDocument(String(text));
  value = redactJsonSecretPairs(value);
  // Consume an optional Bearer scheme together with the token so
  // `Authorization: Bearer <token>` cannot leave the token behind. The
  // optional second token also covers other schemes (for example Basic).
  value = value.replace(
    /(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+(?:\s+[^\s,;]+)?/gi,
    `$1${REDACTED}`,
  );
  value = value.replace(/(bearer\s+)[A-Za-z0-9._~+/=-]+/gi, `$1${REDACTED}`);
  value = value.replace(/(x-api-key\s*[:=]\s*)([^\s,;]+)/gi, `$1${REDACTED}`);
  value = value.replace(/(api[_-]?key\s*[:=]\s*)(["']?)([^\s"',;]+)/gi, `$1$2${REDACTED}`);
  value = value.replace(/sk-[A-Za-z0-9_-]{3,}/g, REDACTED);
  return value.slice(0, MAX_REDACTED_TEXT);
}

/** Recursively replaces values whose key looks like a credential. */
export function redactSecretsInJson(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map((item) => redactSecretsInJson(item));
  }
  if (value && typeof value === "object") {
    const result: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      result[key] = isSecretKey(key)
        ? REDACTED
        : redactSecretsInJson(item);
    }
    return result;
  }
  return value;
}

/**
 * JSON-aware recursive sanitizer for error detail objects and log fields.
 * Secret-looking keys are replaced and every string value passes through
 * `redact()` so JSON-embedded or plain-text provider secrets cannot escape.
 */
export function sanitizeDetailValue(value: unknown): unknown {
  if (typeof value === "string") return redact(value);
  if (Array.isArray(value)) return value.map((item) => sanitizeDetailValue(item));
  if (value && typeof value === "object") {
    const redacted = redactSecretsInJson(value) as Record<string, unknown>;
    const result: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(redacted)) {
      result[key] = sanitizeDetailValue(item);
    }
    return result;
  }
  return value;
}

export const REDACTED_VALUE = REDACTED;
