import type { ChatMessage } from "../api/types";

export interface ActiveTurn {
  turnId: string;
  runId: string;
}

export interface TurnRow {
  id: string;
  run_id: string;
  status: string;
}

/** Pick the most recent server-side running turn (used after reload). */
export function resolveActiveTurn(turns: TurnRow[]): ActiveTurn | null {
  const running = turns.find((turn) => turn.status === "running");
  return running ? { turnId: running.id, runId: running.run_id } : null;
}

/** Only the current turn's own assistant message may finish it. */
export function isActiveTurnFinished(messages: ChatMessage[], active: ActiveTurn | null): boolean {
  if (!active) return false;
  const message = messages.find((item) => item.run_id === active.runId && item.role === "assistant");
  return Boolean(message && message.status !== "streaming");
}
