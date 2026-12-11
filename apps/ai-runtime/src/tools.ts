import type { Tool } from "@earendil-works/pi-ai";
import type { RuntimeConfig } from "./config.ts";
import { AiRuntimeError, redact } from "./errors.ts";
import type { StrictMode, ToolDefinition } from "./types.ts";

export const MAX_TOOL_SCHEMA_BYTES = 64 * 1024;
export const MAX_CORRECTION_ERROR_CHARS = 2_000;

export type ToolFailureKind = "not_called" | "arguments" | "protocol";

export interface ToolFailure {
  kind: ToolFailureKind;
  message: string;
}

export function requestedStrict(tool: ToolDefinition): StrictMode {
  const sampling = tool.constrained_sampling;
  if (!sampling) return "prefer";
  return sampling.strict;
}

/**
 * Resolves a tool's strictness. `require` without provider capability fails
 * before any provider request is dispatched.
 */
export function resolveStrict(tool: ToolDefinition, config: RuntimeConfig): StrictMode {
  const requested = requestedStrict(tool);
  if (requested === "require" && !config.capabilities.strictJsonSchema) {
    throw new AiRuntimeError("STRICT_SCHEMA_UNSUPPORTED", undefined, {
      detail: {
        reason: "strict_require_without_capability",
        tool: tool.name,
      },
      requestAttempted: false,
    });
  }
  return requested;
}

export function toPiTool(tool: ToolDefinition, config: RuntimeConfig): Tool {
  const strict = resolveStrict(tool, config);
  return {
    name: tool.name,
    description: tool.description,
    parameters: tool.parameters,
    constrainedSampling:
      tool.constrained_sampling === false
        ? false
        : { type: "json_schema", strict },
  };
}

export function correctionMessage(toolName: string, error: string): string {
  const boundedError = error.slice(0, MAX_CORRECTION_ERROR_CHARS);
  return [
    `你刚才没有提交必需的 ${toolName} 工具调用，或参数未通过结构校验。`,
    `错误：${boundedError}`,
    `请立即调用 ${toolName} 且只调用一次，提交完整结果；不要输出解释、Markdown 或代码块。`,
  ].join("\n");
}

export function jsonTextCorrectionMessage(error: string): string {
  return [
    `上面的输出不是合法 JSON 对象。错误：${error.slice(0, MAX_CORRECTION_ERROR_CHARS)}`,
    "请只输出一个合法 JSON 对象，不要任何其他文字。",
  ].join("\n");
}

export function toolFailureError(failure: ToolFailure): AiRuntimeError {
  const message = redact(failure.message);
  switch (failure.kind) {
    case "not_called":
      return new AiRuntimeError("TOOL_NOT_CALLED", undefined, {
        detail: { reason: "tool_not_called", error: message },
      });
    case "arguments":
      return new AiRuntimeError("TOOL_ARGUMENTS_INVALID", undefined, {
        detail: { reason: "tool_arguments_invalid", error: message },
      });
    case "protocol":
      return new AiRuntimeError("TOOL_PROTOCOL_VIOLATION", undefined, {
        detail: { reason: "tool_protocol_violation", error: message },
      });
  }
}

export function jsonTextPromptSuffix(schema: Record<string, unknown>): string {
  return [
    "【输出格式】不要调用工具。只输出一个 JSON 对象，不要 Markdown 代码块、解释或前后缀。",
    `必须严格符合以下 JSON Schema：${JSON.stringify(schema)}`,
  ].join("\n");
}
