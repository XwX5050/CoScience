import { describe, expect, it } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { isActiveTurnFinished, resolveActiveTurn } from "../src/lib/turns";

const message = (runId: string, status: string): ChatMessage =>
  ({
    id: `m-${runId}-${status}`,
    seq: 1,
    role: "assistant",
    status,
    run_id: runId,
    content: { text: "" },
    used_document_ids: [],
  }) as ChatMessage;

describe("active turn tracking", () => {
  it("recovers the running turn after reload", () => {
    const active = resolveActiveTurn([
      { id: "trn_old", run_id: "run_old", status: "complete" },
      { id: "trn_live", run_id: "run_live", status: "running" },
    ]);
    expect(active).toEqual({ turnId: "trn_live", runId: "run_live" });
    expect(resolveActiveTurn([{ id: "trn_1", run_id: "run_1", status: "complete" }])).toBeNull();
  });

  it("only the current run's own assistant message can clear it", () => {
    const active = { turnId: "trn_live", runId: "run_live" };
    const messages = [message("run_live", "streaming"), message("run_old", "complete")];
    expect(isActiveTurnFinished(messages, active)).toBe(false);
    expect(isActiveTurnFinished([message("run_live", "complete")], active)).toBe(true);
    expect(isActiveTurnFinished([message("run_old", "complete")], active)).toBe(false);
  });

  it("a cancelled current turn clears the spinner", () => {
    expect(isActiveTurnFinished([message("run_live", "cancelled")], { turnId: "trn", runId: "run_live" })).toBe(true);
  });
});
