import "./status.css";

const LABELS = {
  needs_review: { text: "待核验", tone: "danger", title: "确定性检查失败或证据冲突" },
  not_reported: { text: "未报告（已记录否定检索）", tone: "warn", title: "论文明确未报告该维度" },
  not_reported_conflict: {
    text: "待核验（否定检索命中）",
    tone: "danger",
    title: "模型称未报告，但正文检索到证据",
  },
  none: { text: "", tone: "", title: "" },
} as const;

export type StatusKind = keyof typeof LABELS;

/** Review labels only: a clean/verified status renders nothing, by design. */
export function StatusBadge({ kind, detail }: { kind: StatusKind; detail?: string | null }) {
  const spec = LABELS[kind];
  if (!spec.text) return null;
  return (
    <span
      className={spec.tone ? `badge badge-${spec.tone}` : "badge"}
      title={detail ? `${spec.title}：${detail}` : spec.title}
      data-status={kind}
    >
      {spec.text}
    </span>
  );
}
