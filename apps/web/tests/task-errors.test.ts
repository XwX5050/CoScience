import { describe, expect, it } from "vitest";
import {
  errorGuidance,
  isActionableFailureStep,
  safeErrorDetail,
  stepLabel,
  taskStateInfo,
} from "../src/features/tasks/taskStatus";

describe("task state semantics", () => {
  it("distinguishes partial results from a total failure and keeps completion visible", () => {
    const partial = taskStateInfo("partial");
    const failed = taskStateInfo("failed");
    const complete = taskStateInfo("complete");

    expect(partial.label).toBe("部分完成");
    expect(partial.canResume).toBe(true);
    expect(partial.nextStep).toContain("复用仍有效的检查点");
    expect(partial.nextStep).toContain("解析器");
    expect(partial.nextStep).toContain("模型");
    expect(partial.nextStep).toContain("研究画像");
    expect(partial.nextStep).toContain("显式 reprocess");
    expect(partial.nextStep).toContain("依赖阶段");
    expect(partial.nextStep).toContain("模型调用");
    expect(partial.retained).toContain("仍有效的检查点");
    expect(failed.label).toBe("失败");
    expect(failed.tone).toBe("danger");
    expect(failed.canResume).toBe(true);
    expect(failed.nextStep).toContain("查看");
    expect(failed.nextStep).toContain("复用仍有效的检查点");
    expect(failed.retained).toContain("仍有效的检查点");
    expect(complete.canResume).toBe(false);
    expect(complete.retained).toContain("全部结果");
  });

  it("does not offer automatic resume for cancelled tasks and explains the next step", () => {
    const cancelled = taskStateInfo("cancelled");
    expect(cancelled.canResume).toBe(false);
    expect(cancelled.nextStep).toContain("重新发起");
    expect(cancelled.retained).toContain("保留");
  });

  it("treats interrupted runs as resumable and preserves unknown labels", () => {
    const interrupted = taskStateInfo("interrupted");
    expect(interrupted.canResume).toBe(true);
    expect(interrupted.nextStep).toContain("仍有效的检查点");
    expect(taskStateInfo("succeeded").label).toBe("完成");
    expect(taskStateInfo("custom_state").label).toBe("custom_state");
  });

  it("uses the prominent failure panel only while the task itself is not user-cancelled", () => {
    expect(isActionableFailureStep("partial", { state: "cancelled", error_code: "DOCUMENT_DELETED" })).toBe(true);
    expect(isActionableFailureStep("failed", { state: "cancelled", error_code: "DOCUMENT_DELETED" })).toBe(true);
    expect(isActionableFailureStep("partial", { state: "failed", error_code: null })).toBe(true);
    expect(isActionableFailureStep("partial", { state: "interrupted", error_code: "SIDECAR_RESTARTED" })).toBe(true);
    expect(isActionableFailureStep("partial", { state: "succeeded", error_code: null })).toBe(false);
    expect(isActionableFailureStep("partial", { state: "cancelled", error_code: null })).toBe(false);
    expect(isActionableFailureStep("cancelled", { state: "cancelled", error_code: "DOCUMENT_DELETED" })).toBe(false);
    expect(isActionableFailureStep("cancelled", { state: "failed", error_code: "MODEL_SCHEMA_VIOLATION" })).toBe(false);
    expect(isActionableFailureStep("cancelled", { state: "interrupted", error_code: "SIDECAR_RESTARTED" })).toBe(false);
  });
});

describe("error recovery guidance", () => {
  it("maps truncation and schema failures to concrete recovery actions", () => {
    const truncated = errorGuidance("MODEL_OUTPUT_TRUNCATED");
    expect(truncated.title).toContain("截断");
    expect(truncated.action).toContain("降低思考强度");
    expect(truncated.action).toContain("输出预算");
    expect(truncated.retryable).toBe(true);

    const schema = errorGuidance("MODEL_SCHEMA_VIOLATION");
    expect(schema.title).toContain("结构");
    expect(schema.action).toContain("更换模型");
    expect(schema.action).toContain("重试");
  });

  it("maps timeouts and deadlines to checkpoint resume guidance", () => {
    const timeout = errorGuidance("MODEL_TIMEOUT");
    expect(timeout.title).toContain("超时");
    expect(timeout.action).toContain("重试");

    const deadline = errorGuidance("DEADLINE_EXCEEDED");
    expect(deadline.title).toContain("时间预算");
    expect(deadline.action).toContain("复用仍有效的检查点");
    expect(deadline.action).toContain("解析器");
    expect(deadline.action).toContain("模型");
    expect(deadline.action).toContain("研究画像");
    expect(deadline.action).toContain("显式 reprocess");
    expect(deadline.action).toContain("依赖阶段");
    expect(deadline.action).toContain("模型调用");
    expect(deadline.shortAction).toContain("复用仍有效的检查点");
    expect(deadline.shortAction).toContain("解析器");
    expect(deadline.shortAction).toContain("研究画像");
    expect(deadline.shortAction).toContain("reprocess");
    expect(deadline.shortAction).toContain("依赖阶段");
    expect(deadline.shortAction).not.toContain("只继续");
    expect(deadline.shortAction).toContain("模型调用");
  });

  it("points auth failures at settings without exposing provider details", () => {
    const auth = errorGuidance("MODEL_AUTH_FAILED");
    expect(auth.action).toContain("密钥");
    expect(auth.action).toContain("设置");
    expect(auth.retryable).toBe(false);
  });

  it("maps task-level partial and deleted-document reasons without a generic retry", () => {
    const partial = errorGuidance("PARTIAL");
    expect(partial.title).toBe("部分阶段未完成");
    expect(partial.action).toContain("仍有效的检查点");

    const deleted = errorGuidance("DOCUMENT_DELETED");
    expect(deleted.title).toBe("论文已删除");
    expect(deleted.action).toContain("重新导入");
    expect(deleted.action).not.toContain("从检查点重试");
  });

  it("falls back safely for unknown and missing codes", () => {
    expect(errorGuidance(null).title).toBe("任务未完成");
    expect(errorGuidance("NOT_A_REAL_CODE").title).toBe("未识别的任务错误");
    expect(errorGuidance("NOT_A_REAL_CODE").action).toContain("检查点");
  });
});

describe("bounded error detail", () => {
  it("keeps only whitelisted safe fields and drops provider payloads", () => {
    const entries = safeErrorDetail({
      stage: "paper_card",
      group_key: "summary",
      finish_reason: "length",
      attempts: 2,
      recovery_attempted: true,
      reason: "tool_not_called",
      provider_status: 504,
      tool_name: "submit_card",
      tool_calls: 1,
      has_reasoning_content: false,
      status: "partial",
      verified: false,
      summaries_ok: false,
      genuine_difference_groups: 1,
      required_genuine_differences: 2,
      violations: [{ path: "summary[0]", code: "missing" }, { path: "summary[1]", code: "missing" }],
      provider_message: "raw provider text sk-live-secret",
      api_key: "sk-live-secret",
      headers: { authorization: "Bearer sk-live-secret" },
      raw: { error: "payload" },
    });

    expect(entries.map((entry) => entry.key)).toEqual([
      "stage",
      "group_key",
      "finish_reason",
      "attempts",
      "recovery_attempted",
      "reason",
      "provider_status",
      "tool_name",
      "tool_calls",
      "has_reasoning_content",
      "violations",
      "status",
      "verified",
      "summaries_ok",
      "genuine_difference_groups",
      "required_genuine_differences",
    ]);
    expect(entries.find((entry) => entry.key === "attempts")?.value).toBe("2");
    expect(entries.find((entry) => entry.key === "recovery_attempted")?.value).toBe("是");
    expect(entries.find((entry) => entry.key === "verified")?.value).toBe("否");
    expect(entries.find((entry) => entry.key === "violations")?.value).toBe("2 项");
    expect(entries.find((entry) => entry.key === "violations")?.items).toEqual([
      "summary[0] · missing",
      "summary[1] · missing",
    ]);

    const rendered = JSON.stringify(entries);
    expect(rendered).not.toContain("sk-live-secret");
    expect(rendered).not.toContain("provider_message");
    expect(rendered).not.toContain("authorization");
    expect(rendered).not.toContain("payload");
  });

  it("drops unsafe values and bounds long diagnostic text", () => {
    const entries = safeErrorDetail({
      stage: `stage ${"x".repeat(300)}`,
      reason: "sk-live-secret",
      finish_reason: "length sk-live-secret",
      runtime_code: "not a code",
      tool_name: "submit_card",
      attempts: Number.POSITIVE_INFINITY,
      nested: { provider: "raw" },
    });

    expect(entries.map((entry) => entry.key)).toEqual(["stage", "finish_reason", "tool_name"]);
    const stage = entries.find((entry) => entry.key === "stage")?.value ?? "";
    expect(stage.length).toBeLessThanOrEqual(120);
    expect(stage.endsWith("…")).toBe(true);
    const finish = entries.find((entry) => entry.key === "finish_reason")?.value ?? "";
    expect(finish).toBe("length [已隐藏]");
    expect(JSON.stringify(entries)).not.toContain("sk-live-secret");
  });

  it("labels a failed step with its stage and paper", () => {
    expect(stepLabel({ stage_label: "单篇精读", paper_no: "P3" })).toBe("单篇精读 · 论文 P3");
    expect(stepLabel({ stage_label: "校验", paper_no: null })).toBe("校验");
    expect(safeErrorDetail(null)).toEqual([]);
    expect(safeErrorDetail([{ stage: "card" }])).toEqual([]);
  });
});

describe("bounded violation and error lists", () => {
  it("summarizes schema violations and string errors without expanding nested objects", () => {
    const entries = safeErrorDetail({
      violations: [
        { field: "methods", reason: "unknown_evidence_alias", alias: "E9" },
        { code: "MODEL_SCHEMA_MISSING_FIELD", field: "summary.text" },
        { nested: { provider: "raw payload sk-live-secret" } },
        "template_fields 引用了模板外字段: 'outside'",
      ],
      errors: ["字段 methods 引用了未提供的证据别名: E9", "cells[0] 必须是对象。"],
    });

    const violations = entries.find((entry) => entry.key === "violations");
    expect(violations?.value).toBe("4 项");
    expect(violations?.items).toEqual([
      "methods · unknown_evidence_alias · E9",
      "summary.text · MODEL_SCHEMA_MISSING_FIELD",
      "template_fields 引用了模板外字段: 'outside'",
    ]);
    expect(violations?.remaining).toBe(1);

    const errors = entries.find((entry) => entry.key === "errors");
    expect(errors?.value).toBe("2 项");
    expect(errors?.items).toEqual(["字段 methods 引用了未提供的证据别名: E9", "cells[0] 必须是对象。"]);
    expect(errors?.remaining).toBeUndefined();

    const rendered = JSON.stringify(entries);
    expect(rendered).not.toContain("raw payload");
    expect(rendered).not.toContain("nested");
  });

  it("shows at most three summaries and bounds each summary", () => {
    const long = "x".repeat(400);
    const entries = safeErrorDetail({
      violations: Array.from({ length: 20 }, (_, index) => ({ field: `field_${index}`, reason: long })),
      errors: ["e1", "e2", "e3", "e4"],
    });

    const violations = entries.find((entry) => entry.key === "violations");
    expect(violations?.value).toBe("20 项");
    expect(violations?.items).toHaveLength(3);
    expect(violations?.remaining).toBe(17);
    for (const item of violations?.items ?? []) {
      expect(item.length).toBeLessThanOrEqual(120);
      expect(item.endsWith("…")).toBe(true);
    }

    const errors = entries.find((entry) => entry.key === "errors");
    expect(errors?.value).toBe("4 项");
    expect(errors?.items).toEqual(["e1", "e2", "e3"]);
    expect(errors?.remaining).toBe(1);
  });

  it("omits empty and malformed lists", () => {
    expect(safeErrorDetail({ violations: [], errors: [], stage: "card" }).map((entry) => entry.key)).toEqual(["stage"]);
    expect(safeErrorDetail({ violations: "two", errors: { message: "raw" } })).toEqual([]);
  });

  it("redacts secret-like text inside list summaries", () => {
    const entries = safeErrorDetail({
      violations: [
        { field: "methods", reason: "api_key=sk-live-secret" },
        "Authorization: Bearer sk-live-secret",
        "plain sk-live-secret",
      ],
      errors: ["模型返回 sk-live-secret"],
    });

    const rendered = JSON.stringify(entries);
    expect(rendered).not.toContain("sk-live-secret");
    expect(rendered).not.toContain("Bearer sk-live");
    expect(rendered).toContain("[已隐藏]");
  });
});
