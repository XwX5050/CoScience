import { createModels, fauxProvider, type FauxProviderHandle } from "@earendil-works/pi-ai";
import { ConfigStore, type RuntimeConfig } from "../src/config.ts";
import type { ModelsBundle } from "../src/providers.ts";
import { RequestRegistry, RequestState, type RuntimeDeltaEvent } from "../src/requests.ts";
import { runGeneration } from "../src/runtime.ts";
import type {
  GenerateRequest,
  PutConfigRequest,
  ToolDefinition,
} from "../src/types.ts";

export const TEST_MODEL_ID = "faux-model";
export const TEST_PROVIDER_ID = "p1";

export function validConfig(overrides: Partial<PutConfigRequest> = {}): PutConfigRequest {
  return {
    protocol_version: 1,
    provider_profile_id: TEST_PROVIDER_ID,
    protocol: "openai-chat",
    base_url: "https://provider.example/v1",
    model: TEST_MODEL_ID,
    models: [
      {
        id: TEST_MODEL_ID,
        display_name: "Faux Model",
        context_window: 128_000,
        max_output_tokens: 8_192,
        reasoning: true,
        supports_tools: true,
        supports_strict_schema: true,
        input: ["text"],
        cost: { input: 0.1, output: 0.2, cache_read: 0, cache_write: 0 },
      },
    ],
    api_key: "sk-coscience-canary-config",
    headers: { "X-Secret": "header-canary" },
    reasoning_effort: "low",
    timeouts: {
      request_ms: 90_000,
      idle_timeout_ms: 30_000,
      max_retries: 1,
      max_retry_delay_ms: 2_000,
    },
    previous_revision: null,
    ...overrides,
  };
}

export interface TestStore {
  store: ConfigStore;
  faux: FauxProviderHandle;
  config: RuntimeConfig;
  revision: string;
}

export function createTestStore(options: {
  tokensPerSecond?: number;
  config?: Partial<PutConfigRequest>;
} = {}): TestStore {
  const faux = fauxProvider({
    models: [
      {
        id: TEST_MODEL_ID,
        name: "Faux Model",
        contextWindow: 128_000,
        maxTokens: 8_192,
        reasoning: true,
      },
    ],
    tokensPerSecond: options.tokensPerSecond ?? 0,
    tokenSize: { min: 1, max: 2 },
  });
  const buildModels = (): ModelsBundle => {
    const models = createModels();
    models.setProvider(faux.provider);
    const model = faux.getModel(TEST_MODEL_ID);
    if (!model) throw new Error("faux model missing");
    return { models, model };
  };
  const store = new ConfigStore({ buildModels });
  const installed = store.install(validConfig(options.config));
  const config = store.get(installed.revision);
  if (!config) throw new Error("config was not installed");
  return { store, faux, config, revision: installed.revision };
}

export function keywordsTool(
  overrides: Partial<ToolDefinition> = {},
): ToolDefinition {
  return {
    name: "submit_keywords",
    description: "提交检索关键词。",
    parameters: {
      type: "object",
      additionalProperties: false,
      required: ["keywords"],
      properties: {
        keywords: {
          type: "array",
          minItems: 2,
          maxItems: 6,
          items: { type: "string", minLength: 1, maxLength: 60 },
        },
      },
    },
    constrained_sampling: { type: "json_schema", strict: "prefer" },
    ...overrides,
  };
}

export function answerTool(): ToolDefinition {
  return {
    name: "submit_answer",
    description: "提交最终回答。",
    parameters: {
      type: "object",
      additionalProperties: false,
      required: ["answer_status", "statements", "uncertainties"],
      properties: {
        answer_status: {
          type: "string",
          enum: ["answered", "not_reported", "insufficient_evidence"],
        },
        statements: {
          type: "array",
          minItems: 0,
          maxItems: 12,
          items: {
            type: "object",
            additionalProperties: false,
            required: ["text", "evidence_ids", "statement_type", "verification_note"],
            properties: {
              text: { type: "string", minLength: 1, maxLength: 1200 },
              evidence_ids: {
                type: "array",
                minItems: 0,
                maxItems: 6,
                items: { type: "string" },
              },
              statement_type: {
                type: "string",
                enum: ["direct", "unverified", "not_reported"],
              },
              verification_note: { type: "string", maxLength: 300 },
            },
          },
        },
        uncertainties: {
          type: "array",
          minItems: 0,
          maxItems: 6,
          items: { type: "string", maxLength: 300 },
        },
      },
    },
    constrained_sampling: { type: "json_schema", strict: "prefer" },
  };
}

export function structuredRequest(
  config: RuntimeConfig,
  overrides: Partial<GenerateRequest> = {},
): GenerateRequest {
  return {
    protocol_version: 1,
    request_id: "air_structured",
    stage: "query_rewrite",
    contract_version: "query_rewrite.tool_v1",
    mode: "structured",
    config_revision: config.revision,
    provider_profile_id: config.providerProfileId,
    model: config.modelId,
    stream: false,
    system_prompt: "只输出检索关键词。必须调用 submit_keywords，且只调用一次。",
    messages: [{ role: "user", content: '{"question":"测试问题"}' }],
    tools: [keywordsTool()],
    json_schema: null,
    max_tokens: 400,
    temperature: 0,
    reasoning: "",
    timeout_ms: 5_000,
    idle_timeout_ms: 5_000,
    max_retries: 0,
    max_retry_delay_ms: 100,
    length_recovery: { enabled: false },
    repair: { enabled: true, max_attempts: 1 },
    agent: null,
    ...overrides,
  };
}

export function agentRequest(
  config: RuntimeConfig,
  overrides: Partial<GenerateRequest> = {},
): GenerateRequest {
  return {
    protocol_version: 1,
    request_id: "air_agent",
    stage: "chat",
    contract_version: "chat.agent_v1",
    mode: "agent",
    config_revision: config.revision,
    provider_profile_id: config.providerProfileId,
    model: config.modelId,
    stream: true,
    system_prompt: "你是文献分析助手。必须调用 submit_answer。",
    messages: [{ role: "user", content: '{"question":"测试问题"}' }],
    tools: [answerTool()],
    json_schema: null,
    max_tokens: 4_000,
    temperature: 0,
    reasoning: "low",
    timeout_ms: 5_000,
    idle_timeout_ms: 5_000,
    max_retries: 0,
    max_retry_delay_ms: 100,
    length_recovery: { enabled: true },
    repair: { enabled: true, max_attempts: 1 },
    agent: {
      max_steps: 3,
      finish_tool: "submit_answer",
      nudge: "请调用 submit_answer 提交最终结果。",
    },
    ...overrides,
  };
}

export function textRequest(
  config: RuntimeConfig,
  overrides: Partial<GenerateRequest> = {},
): GenerateRequest {
  return {
    protocol_version: 1,
    request_id: "air_text",
    stage: "chat_text",
    contract_version: "chat_text.text_v1",
    mode: "text",
    config_revision: config.revision,
    provider_profile_id: config.providerProfileId,
    model: config.modelId,
    stream: false,
    system_prompt: "你是简洁的助手。",
    messages: [{ role: "user", content: "你好" }],
    tools: [],
    json_schema: null,
    max_tokens: 400,
    temperature: 0,
    reasoning: "",
    timeout_ms: 5_000,
    idle_timeout_ms: 5_000,
    max_retries: 0,
    max_retry_delay_ms: 100,
    length_recovery: { enabled: true },
    repair: { enabled: false, max_attempts: 0 },
    agent: null,
    ...overrides,
  };
}

export function jsonTextRequest(
  config: RuntimeConfig,
  overrides: Partial<GenerateRequest> = {},
): GenerateRequest {
  return {
    ...textRequest(config),
    request_id: "air_json_text",
    stage: "query_rewrite",
    contract_version: "query_rewrite.tool_v1",
    mode: "json_text",
    json_schema: {
      type: "object",
      additionalProperties: false,
      required: ["keywords"],
      properties: {
        keywords: { type: "array", items: { type: "string" } },
      },
    },
    repair: { enabled: true, max_attempts: 1 },
    ...overrides,
  };
}

export function makeState(
  request: GenerateRequest,
  emit?: (event: RuntimeDeltaEvent) => void,
): RequestState {
  return new RequestState({
    requestId: request.request_id,
    stage: request.stage,
    mode: request.mode,
    timeoutMs: request.timeout_ms ?? 5_000,
    idleTimeoutMs: request.idle_timeout_ms ?? 5_000,
    emit,
  });
}

export function makeRegistry(): RequestRegistry {
  return new RequestRegistry();
}

export function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export interface RunOutcome {
  result?: import("../src/types.ts").AiResult;
  error?: import("../src/errors.ts").AiRuntimeError;
  state: RequestState;
  events: RuntimeDeltaEvent[];
}

export async function runWithResponses(
  store: TestStore,
  faux: FauxProviderHandle,
  request: GenerateRequest,
  responses: Parameters<FauxProviderHandle["setResponses"]>[0],
): Promise<RunOutcome> {
  faux.setResponses(responses);
  const events: RuntimeDeltaEvent[] = [];
  const state = makeState(request, (event) => events.push(event));
  state.startTimers();
  try {
    const result = await runGeneration(request, store.config, state);
    return { result, state, events };
  } catch (error) {
    return {
      error: error as import("../src/errors.ts").AiRuntimeError,
      state,
      events,
    };
  } finally {
    state.clearTimers();
  }
}
