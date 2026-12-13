import type { ChatMessage, MessageBlock, VerificationCheck } from "../../api/types";

export interface ReviewDisclosure {
  count: number;
  notes: string[];
  checks: VerificationCheck[];
}

export function checkLabel(kind: VerificationCheck["kind"]): string {
  return kind === "numeric" ? "数字未对上" : "方向冲突";
}

function uniqueStrings(values: Iterable<unknown>): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const value of values) {
    if (typeof value !== "string") continue;
    const text = value.trim();
    if (!text || seen.has(text)) continue;
    seen.add(text);
    result.push(text);
  }
  return result;
}

export function normalizeChecks(values: unknown): VerificationCheck[] {
  if (!Array.isArray(values)) return [];
  const seen = new Set<string>();
  const result: VerificationCheck[] = [];
  for (const value of values) {
    if (!value || typeof value !== "object") continue;
    const { kind, detail } = value as { kind?: unknown; detail?: unknown };
    if ((kind !== "numeric" && kind !== "direction") || typeof detail !== "string") continue;
    const text = detail.trim();
    if (!text) continue;
    const key = `${kind}:${text}`;
    if (seen.has(key)) continue;
    seen.add(key);
    result.push({ kind, detail: text });
  }
  return result;
}

export function citationChecks(block: MessageBlock): VerificationCheck[] {
  return normalizeChecks(block.verification?.checks);
}

function blocksNeedingReview(blocks: MessageBlock[]): number {
  return blocks.reduce((total, block) => {
    if (block.uncited) return total + 1;
    if (block.type !== "citation") return total;
    return total + (block.citation_state === "unverified" || block.verification?.needs_review ? 1 : 0);
  }, 0);
}

/**
 * One message-level disclosure source.
 *
 * `verification_summary` is authoritative whenever it is present — including
 * its empty arrays. Deterministic-only messages ship `model_notes: []`, and
 * the compatibility `verification_notes` field mirrors details already carried
 * by the check entries (or by the legacy inline text prefix), so it is never
 * rendered as a model note here.
 */
export function reviewDisclosure(content: ChatMessage["content"]): ReviewDisclosure | null {
  const blocks: MessageBlock[] = content.blocks ?? [];
  const summary = content.verification_summary;
  const notes = summary
    ? uniqueStrings(Array.isArray(summary.model_notes) ? summary.model_notes : [])
    : [];
  const checks = summary
    ? normalizeChecks(summary.deterministic_checks)
    : normalizeChecks(blocks.flatMap((block) => block.verification?.checks ?? []));
  const reported = summary?.needs_review_count;
  const count =
    typeof reported === "number" && Number.isFinite(reported) && reported > 0
      ? reported
      : blocksNeedingReview(blocks) || notes.length || checks.length;
  if (!count && !notes.length && !checks.length) return null;
  return { count, notes, checks };
}

/**
 * Unique card-level verification notes, in row order.
 *
 * Persisted cards can carry malformed collections (`{}` instead of an array,
 * null or array rows), so the input is treated as unknown and only non-empty
 * string notes survive.
 */
export function uniqueVerificationNotes(sentences: unknown): string[] {
  if (!Array.isArray(sentences)) return [];
  return uniqueStrings(
    sentences.map((sentence) => {
      if (!sentence || typeof sentence !== "object" || Array.isArray(sentence)) return null;
      return (sentence as { verification_note?: unknown }).verification_note;
    }),
  );
}
