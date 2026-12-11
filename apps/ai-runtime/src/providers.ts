import { createModels, createProvider } from "@earendil-works/pi-ai/models";
import type { Api, Model, Models, ProviderHeaders } from "@earendil-works/pi-ai";
import { openAICompletionsApi } from "@earendil-works/pi-ai/api/openai-completions.lazy";
import { openAIResponsesApi } from "@earendil-works/pi-ai/api/openai-responses.lazy";
import { anthropicMessagesApi } from "@earendil-works/pi-ai/api/anthropic-messages.lazy";
import type { ConfigProtocol, ModelDefinition } from "./types.ts";

export interface ProviderCapabilities {
  tools: boolean;
  strictJsonSchema: boolean;
  reasoning: boolean;
  streaming: boolean;
  agent: boolean;
}

/** Everything a Pi provider needs; revision and bookkeeping live in RuntimeConfig. */
export interface ProviderConfigFields {
  readonly providerProfileId: string;
  readonly protocol: ConfigProtocol;
  readonly api: Api;
  readonly baseUrl: string;
  readonly modelId: string;
  readonly modelDefinitions: ModelDefinition[];
  readonly apiKey?: string;
  readonly headers: Record<string, string>;
  readonly reasoningEffort: string;
  readonly capabilities: ProviderCapabilities;
}

export interface ModelsBundle {
  models: Models;
  model: Model<Api>;
}

export function apiForProtocol(protocol: ConfigProtocol): Api {
  switch (protocol) {
    case "openai-chat":
      return "openai-completions";
    case "openai-responses":
      return "openai-responses";
    case "anthropic":
      return "anthropic-messages";
  }
}

function lazyApiFor(api: Api) {
  switch (api) {
    case "openai-completions":
      return openAICompletionsApi();
    case "openai-responses":
      return openAIResponsesApi();
    case "anthropic-messages":
      return anthropicMessagesApi();
    default:
      throw new Error(`unsupported api: ${api}`);
  }
}

/**
 * Builds an isolated Models collection for one immutable config revision.
 * No network access happens here; only provider/model construction.
 */
export function buildPiModels(fields: ProviderConfigFields): ModelsBundle {
  const providerModels: Model<Api>[] = fields.modelDefinitions.map((definition) => {
    const model = {
      id: definition.id,
      name: definition.display_name,
      api: fields.api,
      provider: fields.providerProfileId,
      baseUrl: fields.baseUrl,
      input: definition.input.length > 0 ? definition.input : ["text"],
      reasoning: definition.reasoning,
      contextWindow: definition.context_window,
      maxTokens: definition.max_output_tokens,
      cost: {
        input: definition.cost?.input ?? 0,
        output: definition.cost?.output ?? 0,
        cacheRead: definition.cost?.cache_read ?? 0,
        cacheWrite: definition.cost?.cache_write ?? 0,
      },
      ...(fields.api === "openai-completions" || fields.api === "openai-responses"
        ? { compat: { supportsStrictMode: fields.capabilities.strictJsonSchema } }
        : {}),
    };
    return model as unknown as Model<Api>;
  });

  const models = createModels();
  models.setProvider(
    createProvider({
      id: fields.providerProfileId,
      name: fields.providerProfileId,
      baseUrl: fields.baseUrl,
      headers: fields.headers as ProviderHeaders,
      auth: {
        apiKey: {
          name: "CoScience provider key",
          resolve: async () => ({ auth: { apiKey: fields.apiKey } }),
        },
      },
      models: providerModels,
      api: lazyApiFor(fields.api),
    }),
  );

  const model = models.getModel(fields.providerProfileId, fields.modelId);
  if (!model) {
    throw new Error(`configured model not found: ${fields.providerProfileId}/${fields.modelId}`);
  }
  return { models, model };
}
