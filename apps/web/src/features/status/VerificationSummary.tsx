import type { ChatMessage } from "../../api/types";
import { checkLabel, reviewDisclosure } from "./verification";
import "./status.css";

export function VerificationSummary({ content }: { content: ChatMessage["content"] }) {
  const disclosure = reviewDisclosure(content);
  if (!disclosure) return null;

  const label = `${disclosure.count} 条引用需复核`;
  const reasons = [
    ...disclosure.notes.map((note) => ({ key: `note:${note}`, text: `模型自述：${note}` })),
    ...disclosure.checks.map((check) => ({
      key: `check:${check.kind}:${check.detail}`,
      text: `${checkLabel(check.kind)}：${check.detail}`,
    })),
  ];

  if (!reasons.length) {
    return (
      <span className="badge badge-warn verification-summary" title="后端标记了需人工复核的引用">
        {label}
      </span>
    );
  }

  return (
    <details className="verification-summary">
      <summary>{label}</summary>
      <ul className="verification-reasons">
        {reasons.map((reason) => (
          <li key={reason.key}>{reason.text}</li>
        ))}
      </ul>
    </details>
  );
}
