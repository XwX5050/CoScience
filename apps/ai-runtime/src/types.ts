/**
 * Wire protocol types for CoScience AI runtime v1.
 * These types mirror docs/superpowers/specs/2026-12-11-ai-runtime-migration-design.md §5.
 * `apps/ai-runtime/src/types.ts` is the single source of truth for the loopback contract.
 */

export const PROTOCOL_VERSION = 1 as const;
export type ProtocolVersion = typeof PROTOCOL_VERSION;

export const RUNTIME_VERSION = "0.2.0";

/** Stable generation result error codes (§5.10). */
export const GENERATE_ERROR_CODES = [
  "AUTH_FAILED",
  "NOT_CONFIGURED",
  "RATE_LIMITED",
  "TIMEOUT",
  "ABORTED",
  "LENGTH",
  "PROVIDER_REJECTED",
  "CONTEXT_TOO_LARGE",
  "EMPTY_RESPONSE",
  "INVALID_JSON",
  "TOOL_NOT_CALLED",
  "TOOL_ARGUMENTS_INVALID",
  "TOOL_PROTOCOL_VIOLATION",
  "STRICT_SCHEMA_UNSUPPORTED",
  "DEFERRED_UNSUPPORTED",
  "OVERLOADED",
  "CONFIG_STALE",
  "CONFIG_CONFLICT",
  "INVALID_REQUEST",
  "INTERNAL",
] as const;

export type GenerateErrorCode = (typeof GENERATE_ERROR_CODES)[number];

/** Transport/auth errors are returned with HTTP 4xx/5xx and are not generation results. */
export const TRANSPORT_ERROR_CODES = [
  "UNAUTHORIZED",
  "FORBIDDEN",
  "REQUEST_NOT_FOUND",
  "REQUEST_IN_FLIGHT",
  "PAYLOAD_TOO_LARGE",
  "PROTOCOL_MISMATCH",
  "NOT_READY",
  "OVERLOADED",
  "CONFIG_STALE",
  "CONFIG_CONFLICT",
  "INVALID_REQUEST",
] as const;

export type TransportErrorCode = (typeof TRANSPORT_ERROR_CODES)[number];

export type RuntimeMode = "structured" | "agent" | "text" | "json_text";
export type ConfigProtocol = "openai-chat" | "openai-responses" | "anthropic";
export type StrictMode = "prefer" | "require";

export interface ModelCostDefinition {
  input: number;
  output: number;
  cache_read: number;
  cache_write: number;
}

export interface ModelDefinition {
  id: string;
  display_name: string;
  context_window: number;
  max_output_tokens: number;
  reasoning: boolean;
  supports_tools: boolean;
  supports_strict_schema: boolean;
  input: Array<"text" | "image">;
  cost?: ModelCostDefinition;
}

export interface TimeoutConfig {
  request_ms: number;
  idle_timeout_ms: number;
  max_retries: number;
  max_retry_delay_ms: number;
}

/** Body of PUT /v1/config (§5.4). */
export interface PutConfigRequest {
  protocol_version: ProtocolVersion;
  provider_profile_id: string;
  protocol: ConfigProtocol;
  base_url: string;
  model: string;
  models: ModelDefinition[];
  api_key?: string;
  headers?: Record<string, string>;
  reasoning_effort?: string;
  timeouts?: Partial<TimeoutConfig>;
  previous_revision?: string | null;
}

export interface RuntimeCapabilities {
  tools: boolean;
  strict_json_schema: boolean;
  reasoning: boolean;
  streaming: boolean;
  agent: boolean;
  max_concurrency: number;
}

export interface RuntimeLimits {
  context_window: number;
  max_output_tokens: number;
}

/** Public (secret-free) configuration view returned by GET /v1/config and /health. */
export interface PublicConfig {
  protocol_version: ProtocolVersion;
  revision: string;
  provider_profile_id: string;
  protocol: ConfigProtocol;
  base_url: string;
  model: string;
  models: ModelDefinition[];
  key_configured: boolean;
  headers: Record<string, string>;
  reasoning_effort: string;
  timeouts: TimeoutConfig;
  capabilities: Omit<RuntimeCapabilities, "max_concurrency">;
  limits: RuntimeLimits;
  created_at: number;
}

export interface ToolDefinition {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
  constrained_sampling?: false | { type: "json_schema"; strict: StrictMode } | null;
}

export interface AgentConfig {
  max_steps?: number;
  finish_tool: string;
  nudge?: string;
}

export interface ChatMessage {
  role: "user";
  content: string;
}

/** Body of POST /v1/generate (§5.5). */
export interface GenerateRequest {
  protocol_version: ProtocolVersion;
  request_id: string;
  stage: string;
  contract_version: string;
  mode: RuntimeMode;
  config_revision: string;
  provider_profile_id: string;
  model: string;
  stream?: boolean;
  system_prompt: string;
  messages: ChatMessage[];
  tools?: ToolDefinition[];
  json_schema?: Record<string, unknown> | null;
  max_tokens: number;
  temperature?: number;
  reasoning?: string;
  timeout_ms?: number;
  idle_timeout_ms?: number;
  max_retries?: number;
  max_retry_delay_ms?: number;
  length_recovery?: { enabled?: boolean } | null;
  repair?: { enabled?: boolean; max_attempts?: 0 | 1 } | null;
  agent?: AgentConfig | null;
  metadata?: Record<string, unknown>;
}

export interface AiUsage {
  input: number;
  output: number;
  cache_read: number;
  cache_write: number;
  reasoning: number;
  total_tokens: number;
  cost_usd: number | null;
}

export function emptyUsage(): AiUsage {
  return {
    input: 0,
    output: 0,
    cache_read: 0,
    cache_write: 0,
    reasoning: 0,
    total_tokens: 0,
    cost_usd: 0,
  };
}

export type ResultKind = "structured" | "text";

export interface AiResult {
  kind: ResultKind;
  arguments: Record<string, unknown> | null;
  text: string | null;
  degraded: "json_text" | null;
  json_valid: boolean | null;
  stop_reason: string;
  tool_name: string | null;
  tool_calls: number;
  agent_steps: number;
}

export interface AiErrorPayload {
  code: GenerateErrorCode;
  message: string;
  retryable: boolean;
  detail: Record<string, unknown>;
  request_attempted: boolean;
  provider_status: number | null;
  usage: AiUsage;
  attempts: number;
  latency_ms: number;
}

export interface GenerateSuccessResponse {
  protocol_version: ProtocolVersion;
  request_id: string;
  ok: true;
  result: AiResult;
  usage: AiUsage;
  model: string;
  provider: string;
  provider_request_id: string | null;
  provider_status: number | null;
  request_attempted: boolean;
  attempts: number;
  agent_steps: number;
  latency_ms: number;
  config_revision: string;
  finish_reason: string;
}

export interface GenerateFailureResponse {
  protocol_version: ProtocolVersion;
  request_id: string;
  ok: false;
  error: AiErrorPayload;
}

export type GenerateResponse = GenerateSuccessResponse | GenerateFailureResponse;

/** Data carried by the SSE `start` event (§5.7). */
export interface StartEventData {
  request_id: string;
  stage: string;
  mode: RuntimeMode;
  effective_mode: RuntimeMode;
  degraded: "json_text" | null;
  model: string;
  provider: string;
  config_revision: string;
  ts: number;
}

export interface TextDeltaEventData {
  request_id: string;
  delta: string;
  content_index: number;
}

export interface ThinkingDeltaEventData {
  request_id: string;
  delta: string;
  content_index: number;
}

export interface ToolCallStartEventData {
  request_id: string;
  tool_call_id: string;
  tool_name: string;
  content_index: number;
}

export interface ToolCallDeltaEventData extends ToolCallStartEventData {
  delta: string;
}

export interface ToolCallEndEventData {
  request_id: string;
  tool_call_id: string;
  tool_name: string;
  arguments: unknown;
  content_index: number;
}

export interface ResetEventData {
  request_id: string;
  reason: "correction" | "retry" | "repair";
}

export interface DoneEventData extends GenerateSuccessResponse {}

export interface ErrorEventData extends GenerateFailureResponse {}

export type SseEventName =
  | "start"
  | "text_delta"
  | "thinking_delta"
  | "tool_call_start"
  | "tool_call_delta"
  | "tool_call_end"
  | "reset"
  | "done"
  | "error";

export type CancelReason = "user" | "deadline" | "shutdown";

export interface CancelRequestBody {
  protocol_version: ProtocolVersion;
  reason?: CancelReason;
}

export type ReconciliationState =
  | "running"
  | "completed"
  | "completed_no_payload"
  | "failed"
  | "cancelled"
  | "unknown";

export interface ReconciliationResponse {
  state: ReconciliationState;
  result?: AiResult | null;
  usage?: AiUsage | null;
  error?: AiErrorPayload | null;
  created_at?: number;
  finished_at?: number | null;
}

export interface ProtocolErrorBody {
  ok: false;
  error: {
    code: TransportErrorCode;
    message: string;
    retryable?: boolean;
    detail?: Record<string, unknown>;
  };
}
