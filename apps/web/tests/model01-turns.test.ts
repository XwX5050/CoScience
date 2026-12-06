import { describe, expect, it } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { isActiveTurnFinished, resolveActiveTurn } from "../src/lib/turns";

const assistant = (runId: string, status: string): ChatMessage => ({
  id: `msg_${runId}_${status}`,
  seq: 2,
  role: "assistant",
  status,
  run_id: runId,
  content: { text: "" },
  used_document_ids: [],
});

describe("MODEL01 turn lifecycle states", () => {
  it("clears the spinner when the current run fails, not only when it completes", () => {
    const active = { turnId: "trn_live", runId: "run_live" };
    expect(isActiveTurnFinished([assistant("run_live", "failed")], active)).toBe(true);
  });

  it("clears the spinner when the current run is cancelled", () => {
    const active = { turnId: "trn_live", runId: "run_live" };
    expect(isActiveTurnFinished([assistant("run_live", "cancelled")], active)).toBe(true);
  });

  it("keeps waiting while the current run is still streaming", () => {
    const active = { turnId: "trn_live", runId: "run_live" };
    expect(isActiveTurnFinished([assistant("run_live", "streaming")], active)).toBe(false);
  });

  it("does not let a failed older run clear the current run", () => {
    const active = { turnId: "trn_live", runId: "run_live" };
    const messages = [assistant("run_old", "failed"), assistant("run_live", "streaming")];
    expect(isActiveTurnFinished(messages, active)).toBe(false);
  });

  it("recovers a running turn after reload so timeout failures remain stoppable", () => {
    const active = resolveActiveTurn([
      { id: "trn_done", run_id: "run_done", status: "complete" },
      { id: "trn_running", run_id: "run_running", status: "running" },
    ]);
    expect(active).toEqual({ turnId: "trn_running", runId: "run_running" });
  });
});
