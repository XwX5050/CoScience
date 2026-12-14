export type TaskTone = "ok" | "warn" | "danger" | "neutral";

export interface TaskStateInfo {
  label: string;
  tone: TaskTone;
  summary: string;
  explanation: string;
  nextStep: string;
  retained: string;
  canResume: boolean;
}

const STATE_INFO: Record<string, TaskStateInfo> = {
  pending: {
    label: "排队中",
    tone: "neutral",
    summary: "任务已排队，等待本地服务开始执行。",
    explanation: "任务还没有开始运行，不会产生新的结果。",
    nextStep: "等待开始，或取消任务。",
    retained: "尚未产生新结果。",
    canResume: false,
  },
  running: {
    label: "运行中",
    tone: "neutral",
    summary: "任务正在按阶段执行。",
    explanation: "本地服务正在生成内容，已完成的阶段会保留。",
    nextStep: "等待完成；如不再需要，可取消任务。",
    retained: "已完成的阶段会实时保留。",
    canResume: false,
  },
  complete: {
    label: "完成",
    tone: "ok",
    summary: "全部阶段已完成。",
    explanation: "结果已保存，可以直接查看、导出或继续追问。",
    nextStep: "打开概述或观点矩阵继续使用结果。",
    retained: "全部结果已保存。",
    canResume: false,
  },
  succeeded: {
    label: "完成",
    tone: "ok",
    summary: "该阶段已完成。",
    explanation: "阶段结果已保存，可从检查点复用。",
    nextStep: "无需操作。",
    retained: "该阶段结果已保留。",
    canResume: false,
  },
  partial: {
    label: "部分完成",
    tone: "warn",
    summary: "部分结果已保留，但未通过完整验收。",
    explanation: "有些论文或阶段没有成功；已生成的卡片、矩阵或报告仍然保留。",
    nextStep:
      "从检查点恢复会复用仍有效的检查点，继续失败或未完成阶段；解析器、模型或研究画像变化、显式 reprocess、检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。",
    retained: "已完成阶段的结果会保留；恢复时只复用仍有效的检查点。",
    canResume: true,
  },
  failed: {
    label: "失败",
    tone: "danger",
    summary: "本轮没有完整结果，失败原因见下方。",
    explanation: "任务未能完成；已完成阶段不会因为失败而被删除。",
    nextStep:
      "查看失败阶段的中文原因后从检查点恢复；只复用仍有效的检查点，解析器、模型或研究画像变化、显式 reprocess、检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。若没有成功阶段，可重新发起任务。",
    retained: "已完成阶段的结果与产物仍保留；恢复时只复用仍有效的检查点。",
    canResume: true,
  },
  cancelled: {
    label: "已取消",
    tone: "neutral",
    summary: "任务已取消，已完成阶段保留。",
    explanation: "取消后的任务不会自动继续。",
    nextStep: "如需继续，请重新发起任务。",
    retained: "已完成阶段的结果仍保留。",
    canResume: false,
  },
  interrupted: {
    label: "已中断",
    tone: "warn",
    summary: "任务因本地服务重启或进程中断而停止。",
    explanation: "中断不会删除已完成的阶段。",
    nextStep:
      "从检查点恢复会复用仍有效的检查点，继续未完成阶段；解析器、模型或研究画像变化、显式 reprocess、检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。",
    retained: "已完成阶段的结果会保留；恢复时只复用仍有效的检查点。",
    canResume: true,
  },
};

const UNKNOWN_STATE: TaskStateInfo = {
  label: "未知状态",
  tone: "neutral",
  summary: "当前任务状态未识别。",
  explanation: "这个版本没有该状态的中文说明。",
  nextStep: "刷新任务列表；若状态持续异常，请反馈任务编号。",
  retained: "已完成阶段仍保留在项目中。",
  canResume: false,
};

export function taskStateInfo(state: string): TaskStateInfo {
  return STATE_INFO[state] ?? { ...UNKNOWN_STATE, label: state || UNKNOWN_STATE.label };
}

export interface ErrorGuidance {
  title: string;
  explanation: string;
  action: string;
  shortAction: string;
  retryable: boolean;
}

const ERROR_GUIDANCE: Record<string, ErrorGuidance> = {
  MODEL_OUTPUT_TRUNCATED: {
    title: "模型输出被截断",
    explanation: "模型在给出完整结果前用完了输出预算，该阶段没有保存可用结果。",
    action: "从检查点重试该阶段；若再次发生，降低思考强度或增大输出预算。",
    shortAction: "可降低思考强度后重试",
    retryable: true,
  },
  MODEL_SCHEMA_VIOLATION: {
    title: "模型返回结构不符合要求",
    explanation: "模型返回的字段或工具调用不符合该阶段契约，结果已被拒绝写入。",
    action: "从检查点重试该阶段；连续失败时降低思考强度或更换模型配置。",
    shortAction: "可重试或更换模型配置",
    retryable: true,
  },
  MODEL_TIMEOUT: {
    title: "模型响应超时",
    explanation: "模型在等待时间内没有返回完整结果。",
    action: "稍后从检查点重试该阶段；频繁超时可改用更快的模型或缩小输入。",
    shortAction: "稍后重试失败阶段",
    retryable: true,
  },
  DEADLINE_EXCEEDED: {
    title: "本轮时间预算耗尽",
    explanation: "任务在截止时间前没有完成全部阶段，已生成的结果仍然保留。",
    action:
      "从检查点恢复会复用仍有效的检查点；解析器、模型或研究画像变化、显式 reprocess、检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。必要时减少论文数量或调高任务时间预算。",
    shortAction: "复用仍有效的检查点；解析器、模型或研究画像变化、显式 reprocess 或依赖阶段会重跑并可能产生模型调用",
    retryable: true,
  },
  SIDECAR_UNAVAILABLE: {
    title: "本地 AI 服务未就绪",
    explanation: "AI 内核未启动、正在切换配置或当前负载过高。",
    action: "等待本地服务恢复后，从检查点重试失败阶段。",
    shortAction: "等待服务恢复后重试",
    retryable: true,
  },
  SIDECAR_UNAUTHORIZED: {
    title: "本地服务握手失败",
    explanation: "当前窗口无法通过本地服务校验。",
    action: "从应用内重新打开窗口后再试。",
    shortAction: "从应用内重新打开",
    retryable: false,
  },
  MODEL_AUTH_FAILED: {
    title: "模型鉴权失败",
    explanation: "供应商拒绝了当前密钥，或本地没有配置密钥。",
    action: "到设置中检查供应商密钥与端点，保存后从检查点恢复。",
    shortAction: "检查模型密钥后重试",
    retryable: false,
  },
  MODEL_RATE_LIMITED: {
    title: "模型接口限流",
    explanation: "请求过于频繁，供应商暂时拒绝了本次调用。",
    action: "等待片刻后从检查点重试；多次限流时降低并发。",
    shortAction: "稍后重试失败阶段",
    retryable: true,
  },
  MODEL_REQUEST_REJECTED: {
    title: "模型接口拒绝了请求",
    explanation: "当前模型配置或请求内容不被供应商接受。",
    action: "检查模型名称、端点和参数后重试。",
    shortAction: "检查模型配置后重试",
    retryable: false,
  },
  CONTEXT_TOO_LARGE: {
    title: "超出模型上下文限制",
    explanation: "本次输入超过了模型可接受的长度。",
    action: "减少论文数量或缩小输入范围后重新发起。",
    shortAction: "缩小输入范围后重试",
    retryable: false,
  },
  PDF_ENCRYPTED: {
    title: "PDF 已加密",
    explanation: "该论文受密码保护，无法读取正文。",
    action: "解除密码后重新导入该论文；其他论文的任务结果不受影响。",
    shortAction: "解除密码后重新导入",
    retryable: false,
  },
  PDF_CORRUPTED: {
    title: "PDF 文件损坏",
    explanation: "该论文文件不完整或格式损坏。",
    action: "重新导出或导入该论文；其他论文的任务结果不受影响。",
    shortAction: "重新导入该论文",
    retryable: false,
  },
  PDF_NO_TEXT_LAYER: {
    title: "PDF 没有文本层",
    explanation: "该论文只能人工翻阅，不能自动提取证据。",
    action: "换用带文本层的 PDF，或继续人工阅读。",
    shortAction: "换用带文本层的 PDF",
    retryable: false,
  },
  NOT_PARSED: {
    title: "论文尚未解析",
    explanation: "该论文还没有可用的解析结果。",
    action: "先启动解析任务，再继续生成卡片或矩阵。",
    shortAction: "先启动解析任务",
    retryable: true,
  },
  PARTIAL: {
    title: "部分阶段未完成",
    explanation: "有论文或阶段被跳过或失败，结果不计为完整成功。",
    action: "查看阶段原因；从检查点恢复时只复用仍有效的检查点。",
    shortAction: "查看阶段原因",
    retryable: true,
  },
  MATRIX_INCOMPLETE: {
    title: "观点矩阵不完整",
    explanation: "矩阵没有覆盖全部论文与维度，结果不计为完整成功。",
    action: "从检查点恢复补齐缺失单元格；持续失败时减少论文或维度数量。",
    shortAction: "恢复补齐缺失单元格",
    retryable: true,
  },
  VERIFICATION_FAILED: {
    title: "完整验收未通过",
    explanation: "摘要结构、矩阵覆盖或引用完整性没有全部通过校验。",
    action: "查看校验详情，补齐缺失的摘要、矩阵或引用后从检查点恢复。",
    shortAction: "查看校验详情后恢复",
    retryable: true,
  },
  DIFFERENCE_ACCEPTANCE_UNMET: {
    title: "真实差异数量不足",
    explanation: "要求的真实差异组数没有达到，系统没有伪造冲突。",
    action: "补充有证据支持的真实差异，或调整验收要求后重试。",
    shortAction: "补充真实差异后重试",
    retryable: true,
  },
  VALIDATION_FAILED: {
    title: "输入不满足阶段要求",
    explanation: "当前项目内容不满足该阶段的必要条件。",
    action: "按提示补充论文或修正设置后重新发起。",
    shortAction: "修正输入后重新发起",
    retryable: false,
  },
  STEP_NOT_EXECUTED: {
    title: "阶段未执行",
    explanation: "任务在轮到该阶段前已经终止。",
    action: "从检查点恢复会优先执行该阶段；若检查点失效或依赖阶段变化，相关阶段会重新运行并可能产生模型调用。",
    shortAction: "恢复后执行该阶段",
    retryable: true,
  },
  TASK_INTERRUPTED: {
    title: "任务被中断",
    explanation: "任务在执行过程中被停止，已完成阶段保留。",
    action: "从检查点恢复会复用仍有效的检查点；检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。",
    shortAction: "从检查点恢复",
    retryable: true,
  },
  SIDECAR_RESTARTED: {
    title: "本地服务重启导致中断",
    explanation: "本地服务重启时任务正在运行，已完成阶段保留。",
    action: "从检查点恢复会复用仍有效的检查点；检查点失效或依赖阶段变化时，相关阶段会重新运行并可能产生模型调用。",
    shortAction: "从检查点恢复",
    retryable: true,
  },
  PROCESS_CRASHED: {
    title: "本地进程异常退出",
    explanation: "执行进程异常退出，已完成阶段保留。",
    action: "从检查点恢复；若重复发生，请导出任务详情反馈。",
    shortAction: "恢复后重试",
    retryable: true,
  },
  DOCUMENT_DELETED: {
    title: "论文已删除",
    explanation: "论文在任务执行期间被删除，该阶段被跳过。",
    action: "无需处理；如需分析该论文，请重新导入。",
    shortAction: "无需处理",
    retryable: false,
  },
  CANCELLED: {
    title: "任务已取消",
    explanation: "任务被取消，已完成阶段保留。",
    action: "已取消任务不会自动恢复，请重新发起。",
    shortAction: "重新发起任务",
    retryable: false,
  },
  INTERNAL_ERROR: {
    title: "本地处理发生内部错误",
    explanation: "本地服务记录了内部错误，供应商原始细节不会展示。",
    action: "从检查点重试该阶段；若重复出现，请导出任务详情反馈。",
    shortAction: "重试或反馈任务详情",
    retryable: true,
  },
  NOT_FOUND: {
    title: "任务不存在",
    explanation: "任务可能已被清理，或当前窗口打开的是旧项目。",
    action: "刷新任务列表；仍找不到时重新发起任务。",
    shortAction: "刷新任务列表",
    retryable: false,
  },
};

const UNKNOWN_GUIDANCE: ErrorGuidance = {
  title: "任务未完成",
  explanation: "该阶段没有完成，系统没有提供更具体的中文原因。",
  action: "从检查点恢复该阶段；若重复出现，请导出任务详情反馈。",
  shortAction: "从检查点恢复",
  retryable: true,
};

export function errorGuidance(code: string | null | undefined): ErrorGuidance {
  if (!code) return UNKNOWN_GUIDANCE;
  return (
    ERROR_GUIDANCE[code] ?? {
      ...UNKNOWN_GUIDANCE,
      title: "未识别的任务错误",
      explanation: "该阶段失败，但当前版本没有对应的中文说明。",
      action: "从检查点恢复；若重复出现，请反馈任务详情中的错误码。",
    }
  );
}

const DETAIL_LABELS = {
  stage: "阶段",
  group_key: "分组",
  finish_reason: "模型停止原因",
  runtime_stop_reason: "内核停止原因",
  attempts: "尝试次数",
  recovery_attempted: "已自动恢复重试",
  reason: "原因",
  runtime_code: "内核错误码",
  provider_status: "供应商状态码",
  retry_after_ms: "建议等待（毫秒）",
  cancel_reason: "取消原因",
  outcome: "结果",
  reconciliation: "对账状态",
  tool_name: "工具",
  tool_calls: "工具调用数",
  protocol_version: "协议版本",
  has_reasoning_content: "仅返回思考内容",
  violations: "违规项",
  errors: "错误项",
  status: "状态",
  verified: "完整验收通过",
  structure_ok: "结构校验通过",
  summaries_ok: "摘要完整",
  needs_review_count: "待人工核验数",
  matrix_complete: "矩阵覆盖完整",
  matrix_status: "矩阵状态",
  matrix_cells: "矩阵单元格数",
  documents: "论文数",
  dimensions: "维度数",
  genuine_difference_groups: "真实差异组数",
  required_genuine_differences: "要求真实差异组数",
  acceptance_requirement_met: "差异验收通过",
  reused: "复用检查点结果",
} as const;

type DetailKey = keyof typeof DETAIL_LABELS;

const SAFE_REASONS = new Set([
  "empty_response",
  "invalid_json",
  "tool_not_called",
  "tool_arguments_invalid",
  "tool_protocol_violation",
  "runtime_error",
  "stream_encoding",
  "stream_frame_too_large",
  "stream_too_large",
  "envelope",
  "sse_data",
  "contract_schema_too_large",
  "contract_missing_document_ids",
  "request_id_mismatch",
  "ai_group_detail_too_large",
  "fake_missing_script",
  "fake_empty_script",
  "model",
  "usage",
  "content",
  "stream_frame",
  "contract_without_tool",
]);

const SAFE_CANCEL_REASONS = new Set(["user", "deadline", "shutdown"]);
const SAFE_OUTCOMES = new Set(["unknown", "cancelled"]);
const SAFE_RECONCILIATION = new Set([
  "running",
  "unknown",
  "completed_no_payload",
  "completed",
  "failed",
  "cancelled",
  "http_error",
  "state_lost",
]);

const MAX_DETAIL_CHARS = 120;
const MAX_LIST_SUMMARIES = 3;
const MAX_LIST_SCAN = 16;
const MAX_LIST_COUNT = 99;

// Structural keys that make a schema violation readable. Values are only
// accepted when they are scalars, so nested provider payloads are never
// expanded in the UI.
const LIST_ITEM_KEYS = ["field", "path", "code", "reason", "alias", "expected", "actual", "type"] as const;

export interface SafeDetailEntry {
  key: string;
  label: string;
  value: string;
  items?: string[];
  remaining?: number;
}

function boundedText(value: string): string {
  const cleaned = redactSensitive(value.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim());
  if (cleaned.length <= MAX_DETAIL_CHARS) return cleaned;
  return `${cleaned.slice(0, MAX_DETAIL_CHARS - 1)}…`;
}

function redactSensitive(text: string): string {
  return text
    .replace(/\bsk-[A-Za-z0-9_-]{4,}/g, "[已隐藏]")
    .replace(/\b(bearer)\s+[^\s,;]+/gi, "$1 [已隐藏]")
    .replace(/\b(api[_-]?key|authorization|secret)\b\s*[:=]\s*[^\s,;]+/gi, "$1=[已隐藏]");
}

function detailScalar(key: DetailKey, raw: unknown): string | null {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "boolean") return raw ? "是" : "否";
  if (typeof raw === "number") return Number.isFinite(raw) ? String(raw) : null;
  if (typeof raw !== "string") return null;
  const text = boundedText(raw);
  if (!text) return null;
  if (key === "reason" && !SAFE_REASONS.has(text)) return null;
  if (key === "cancel_reason" && !SAFE_CANCEL_REASONS.has(text)) return null;
  if (key === "outcome" && !SAFE_OUTCOMES.has(text)) return null;
  if (key === "reconciliation" && !SAFE_RECONCILIATION.has(text)) return null;
  if (key === "runtime_code" && !/^[A-Z][A-Z0-9_]{2,40}$/.test(text)) return null;
  return redactSensitive(text);
}

function boundedListItem(text: string): string | null {
  const cleaned = boundedText(text);
  if (!cleaned || cleaned === "[redacted]") return null;
  return cleaned;
}

function listItemSummary(raw: unknown): string | null {
  if (typeof raw === "string") return boundedListItem(raw);
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const parts: string[] = [];
  for (const key of LIST_ITEM_KEYS) {
    const value = record[key];
    if (typeof value === "string") {
      if (value.trim()) parts.push(value);
    } else if (typeof value === "number" || typeof value === "boolean") {
      parts.push(String(value));
    }
    if (parts.length >= 4) break;
  }
  return parts.length ? boundedListItem(parts.join(" · ")) : null;
}

function safeListEntry(key: "violations" | "errors", label: string, raw: unknown): SafeDetailEntry | null {
  if (!Array.isArray(raw) || raw.length === 0) return null;
  const total = Math.min(raw.length, MAX_LIST_COUNT);
  const items: string[] = [];
  for (const item of raw.slice(0, MAX_LIST_SCAN)) {
    const summary = listItemSummary(item);
    if (!summary || items.includes(summary)) continue;
    items.push(summary);
    if (items.length >= MAX_LIST_SUMMARIES) break;
  }
  const entry: SafeDetailEntry = { key, label, value: `${total} 项`, items };
  if (total > items.length) entry.remaining = total - items.length;
  return entry;
}

export function safeErrorDetail(detail: unknown): SafeDetailEntry[] {
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) return [];
  const source = detail as Record<string, unknown>;
  const entries: SafeDetailEntry[] = [];
  for (const [key, label] of Object.entries(DETAIL_LABELS) as Array<[DetailKey, string]>) {
    if (key === "violations" || key === "errors") {
      const entry = safeListEntry(key, label, source[key]);
      if (entry) entries.push(entry);
      continue;
    }
    const value = detailScalar(key, source[key]);
    if (value !== null) entries.push({ key, label, value });
  }
  return entries;
}

export function isActionableFailureStep(
  taskState: string,
  step: { state: string; error_code: string | null },
): boolean {
  if (taskState === "cancelled") return false;
  if (step.state === "failed" || step.state === "interrupted") return true;
  return step.state === "cancelled" && Boolean(step.error_code);
}

export function stepLabel(step: { stage_label: string; paper_no: string | null }): string {
  return step.paper_no ? `${step.stage_label} · 论文 ${step.paper_no}` : step.stage_label;
}
