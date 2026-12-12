import { Agent } from "@earendil-works/pi-agent-core";
import type { AgentEvent, AgentTool } from "@earendil-works/pi-agent-core";
import type { AssistantMessage, AssistantMessageEvent, Message } from "@earendil-works/pi-ai";
import type { RuntimeConfig } from "./config.ts";
import { AiRuntimeError } from "./errors.ts";
import {
  assistantTextOf,
  buildUserMessages,
  canRecoverLength,
  classifyAssistant,
  classifyErrorText,
  classifyThrown,
  downgradeReasoning,
  emptyResponseError,
  hasThinking,
  lengthError,
  recoveredMaxTokens,
  resolveTimeouts,
  syntheticErrorMessage,
  toAgentThinking,
  toolCallsOf,
} from "./generation.ts";
import type { RequestState } from "./requests.ts";
import type { AiResult, GenerateRequest } from "./types.ts";
import { resolveStrict } from "./tools.ts";

interface AgentRunOutcome {
  submitted: Array<{ name: string; args: unknown }>;
  unexpectedToolCalls: number;
  consecutiveToolArgumentErrors: number;
  assistantMessages: AssistantMessage[];
  lastAssistant: AssistantMessage | null;
  agentErrorMessage: string | null;
}

const DEFAULT_MAX_STEPS = 3;
const MAX_MAX_STEPS = 5;

/**
 * Runs chat/understanding through pi-agent-core's Agent. There is no manual
 * turn loop here: Agent.prompt/finishTurn/prepareNextTurn/abort own the
 * multi-turn model-tool scheduling.
 */
export async function runAgent(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
): Promise<AiResult> {
  const agentConfig = req.agent;
  const toolDefinition = req.tools?.[0];
  if (!agentConfig || !toolDefinition || !req.tools || req.tools.length !== 1) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: { reason: "agent_requires_one_finish_tool" },
    });
  }
  if (agentConfig.finish_tool !== toolDefinition.name) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: {
        reason: "finish_tool_mismatch",
        finish_tool: agentConfig.finish_tool,
        tool: toolDefinition.name,
      },
    });
  }

  const maxSteps = clampSteps(agentConfig.max_steps);
  let outcome = await runAgentOnce(req, config, state, {
    maxTokens: req.max_tokens,
    reasoning: req.reasoning ?? "",
    maxSteps,
  });

  if (
    outcome.lastAssistant?.stopReason === "length" &&
    outcome.submitted.length === 0 &&
    canRecoverLength(req, state)
  ) {
    outcome = await runAgentOnce(req, config, state, {
      maxTokens: recoveredMaxTokens(req.max_tokens),
      reasoning: downgradeReasoning(req.reasoning),
      maxSteps,
    });
  }

  if (state.cancelReason !== null) {
    throw state.abortError();
  }

  const aborted = outcome.assistantMessages.find((message) => message.stopReason === "aborted");
  if (aborted) {
    throw state.decorateError(
      new AiRuntimeError("ABORTED", undefined, {
        detail: { reason: "provider_aborted", ...state.partialDetail() },
      }),
    );
  }

  const errored = [...outcome.assistantMessages]
    .reverse()
    .find((message) => message.stopReason === "error");
  if (errored) {
    throw classifyAssistant(errored, config, state);
  }
  if (outcome.agentErrorMessage) {
    if (outcome.assistantMessages.length === 0) {
      throw classifyAssistant(
        syntheticErrorMessage(config, outcome.agentErrorMessage),
        config,
        state,
      );
    }
    const textError = classifyErrorText(outcome.agentErrorMessage, state);
    if (textError && !outcome.submitted.length) throw textError;
  }

  if (outcome.submitted.length > 1 || outcome.unexpectedToolCalls > 0) {
    throw state.decorateError(
      new AiRuntimeError("TOOL_PROTOCOL_VIOLATION", undefined, {
        detail: {
          reason: "tool_protocol_violation",
          submit_calls: outcome.submitted.length,
          unexpected_tool_calls: outcome.unexpectedToolCalls,
        },
      }),
    );
  }

  if (outcome.consecutiveToolArgumentErrors >= 2) {
    throw state.decorateError(
      new AiRuntimeError("TOOL_ARGUMENTS_INVALID", undefined, {
        detail: {
          reason: "tool_arguments_invalid",
          consecutive_errors: outcome.consecutiveToolArgumentErrors,
        },
      }),
    );
  }

  if (outcome.lastAssistant?.stopReason === "length") {
    throw lengthError(state);
  }

  if (outcome.submitted.length === 1) {
    const submission = outcome.submitted[0];
    if (!submission) {
      throw state.decorateError(
        new AiRuntimeError("TOOL_NOT_CALLED", undefined, {
          detail: { reason: "tool_not_called" },
        }),
      );
    }
    state.captureToolArgs(submission.args);
    return {
      kind: "structured",
      arguments: submission.args as Record<string, unknown>,
      text: null,
      degraded: null,
      json_valid: null,
      stop_reason: "toolUse",
      tool_name: submission.name,
      tool_calls: 1,
      agent_steps: state.agentSteps,
    };
  }

  if (
    outcome.lastAssistant &&
    hasThinking(outcome.lastAssistant) &&
    assistantTextOf(outcome.lastAssistant).length === 0
  ) {
    throw emptyResponseError(state, true);
  }

  throw state.decorateError(
    new AiRuntimeError("TOOL_NOT_CALLED", undefined, {
      detail: {
        reason: "tool_not_called",
        agent_steps: state.agentSteps,
        ...state.partialDetail(),
      },
    }),
  );
}

async function runAgentOnce(
  req: GenerateRequest,
  config: RuntimeConfig,
  state: RequestState,
  options: { maxTokens: number; reasoning: string; maxSteps: number },
): Promise<AgentRunOutcome> {
  const agentConfig = req.agent;
  const toolDefinition = req.tools?.[0];
  if (!agentConfig || !toolDefinition) {
    throw new AiRuntimeError("INVALID_REQUEST", undefined, {
      detail: { reason: "agent_requires_one_finish_tool" },
    });
  }

  const finishToolName = agentConfig.finish_tool;
  const timeouts = resolveTimeouts(req, config);
  const streamToClient = req.stream === true;
  const submitted: Array<{ name: string; args: unknown }> = [];
  const unexpectedIds = new Set<string>();
  const assistantMessages: AssistantMessage[] = [];
  let lastAssistant: AssistantMessage | null = null;
  let consecutiveToolArgumentErrors = 0;
  let nudged = false;

  const strict = resolveStrict(toolDefinition, config);
  const submitTool: AgentTool = {
    name: finishToolName,
    label: "提交最终回答",
    description: "提交最终结构化结果。必须且只能调用一次。",
    parameters: toolDefinition.parameters,
    constrainedSampling: { type: "json_schema", strict },
    execute: async (_toolCallId, params) => {
      submitted.push({ name: finishToolName, args: params });
      return {
        content: [{ type: "text" as const, text: "accepted" }],
        details: {},
        terminate: true,
      };
    },
  };

  const agent = new Agent({
    initialState: {
      systemPrompt: req.system_prompt,
      model: config.model,
      thinkingLevel: toAgentThinking(options.reasoning),
      tools: [submitTool],
      messages: [],
    },
    streamFn: (model, context, streamOptions) => {
      state.recordDispatch();
      return config.models.streamSimple(model, context, {
        ...streamOptions,
        maxTokens: Math.max(1, Math.min(options.maxTokens, config.model.maxTokens)),
        temperature: typeof req.temperature === "number" ? req.temperature : 0,
        headers: config.headers,
        fetch: state.fetch,
        maxRetries: timeouts.maxRetries,
        maxRetryDelayMs: timeouts.maxRetryDelayMs,
        timeoutMs: Math.max(1, state.remainingMs()),
        signal: state.signal,
      });
    },
    toolExecution: "sequential",
    maxRetryDelayMs: timeouts.maxRetryDelayMs,
    onPayload: () => {
      state.recordAttempt();
    },
    onResponse: (response) => {
      state.recordStatus(response.status);
    },
    finishTurn: (turn) => {
      if (submitted.length > 0) return { action: "end" };
      if (turn.message.role === "assistant") {
        const stopReason = turn.message.stopReason;
        if (stopReason === "error" || stopReason === "aborted" || stopReason === "length") {
          return { action: "end" };
        }
      }
      if (consecutiveToolArgumentErrors >= 2) return { action: "end" };
      if (state.agentSteps >= options.maxSteps) return { action: "end" };
      return { action: "continue" };
    },
    prepareNextTurn: () => {
      if (!nudged && submitted.length === 0) {
        nudged = true;
        const nudge = agentConfig.nudge?.trim() || "请提交最终结果。";
        return {
          messages: [
            {
              role: "user" as const,
              content: `${nudge}\n你还没有调用 ${finishToolName}。`,
              timestamp: Date.now(),
            },
          ],
        };
      }
      return undefined;
    },
  });

  state.attachAgent(agent);

  const unsubscribe = agent.subscribe((event: AgentEvent) => {
    state.touch();
    switch (event.type) {
      case "turn_start":
        state.agentSteps += 1;
        break;
      case "message_end":
        if (event.message.role === "assistant") {
          const message = event.message as AssistantMessage;
          assistantMessages.push(message);
          lastAssistant = message;
          state.recordAssistant(message);
          for (const call of toolCallsOf(message)) {
            if (call.name !== finishToolName) {
              unexpectedIds.add(call.id);
            }
          }
        }
        break;
      case "message_update":
        mapAssistantEvent(event.assistantMessageEvent, state, streamToClient);
        break;
      case "tool_execution_start":
        if (event.toolName !== finishToolName) {
          unexpectedIds.add(event.toolCallId);
        }
        break;
      case "tool_execution_end":
        if (event.toolName === finishToolName) {
          if (event.isError) {
            consecutiveToolArgumentErrors += 1;
          } else {
            consecutiveToolArgumentErrors = 0;
          }
        }
        break;
      default:
        break;
    }
  });

  try {
    const promptMessages: Message[] = buildUserMessages(req);
    await agent.prompt(promptMessages);
    await agent.waitForIdle();
  } catch (error) {
    throw classifyThrown(error, config, state);
  } finally {
    unsubscribe();
  }

  return {
    submitted,
    unexpectedToolCalls: unexpectedIds.size,
    consecutiveToolArgumentErrors,
    assistantMessages,
    lastAssistant,
    agentErrorMessage: agent.state.errorMessage ?? null,
  };
}

function mapAssistantEvent(
  event: AssistantMessageEvent,
  state: RequestState,
  streamToClient: boolean,
): void {
  if (!streamToClient) return;
  switch (event.type) {
    case "text_delta":
      state.emitText(event.delta, event.contentIndex);
      break;
    case "thinking_delta":
      state.emitThinking(event.delta, event.contentIndex);
      break;
    case "toolcall_start": {
      const block = event.partial.content[event.contentIndex];
      if (block?.type === "toolCall") {
        state.emitToolStart(block.id, block.name, event.contentIndex);
      }
      break;
    }
    case "toolcall_delta": {
      const block = event.partial.content[event.contentIndex];
      if (block?.type === "toolCall") {
        state.emitToolDelta(
          block.id,
          block.name,
          event.delta,
          event.contentIndex,
        );
      }
      break;
    }
    case "toolcall_end":
      state.emitToolEnd(
        event.toolCall.id,
        event.toolCall.name,
        event.toolCall.arguments,
        event.contentIndex,
      );
      break;
    default:
      break;
  }
}

function clampSteps(value: number | undefined): number {
  if (value === undefined || !Number.isFinite(value)) return DEFAULT_MAX_STEPS;
  return Math.max(1, Math.min(MAX_MAX_STEPS, Math.trunc(value)));
}
