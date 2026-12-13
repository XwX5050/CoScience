import { describe, expect, it } from "vitest";
import type { PagePayload } from "../src/api/types";
import { evidenceBlockId, evidenceHitsForRects, evidenceMapForBlocks } from "../src/features/pdf/evidenceBinding";

const blocks = [
  { id: "blk_a", text: "Shared running header", bbox: [0.1, 0.05, 0.9, 0.08] },
  { id: "blk_b", text: "Shared running header", bbox: [0.1, 0.2, 0.9, 0.23] },
];

describe("evidenceBinding", () => {
  it("prefers block_id over a duplicate quote", () => {
    expect(evidenceBlockId({ id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "Shared running header" }, blocks)).toBe("blk_b");
  });

  it("falls back to a unique normalized quote and then bbox", () => {
    expect(evidenceBlockId({ id: "ev_q", bbox: [0.1, 0.2, 0.9, 0.23], quote: "shared   running header" }, [blocks[1]])).toBe("blk_b");
    expect(evidenceBlockId({ id: "ev_x", bbox: [0.1, 0.201, 0.89, 0.229], quote: "different" }, blocks)).toBe("blk_b");
  });

  it("returns every intersecting evidence for a selection", () => {
    const page = {
      evidence: [
        { id: "ev_top", block_id: "blk_a", bbox: [0.1, 0.05, 0.9, 0.08], quote: "top" },
        { id: "ev_bottom", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "bottom" },
      ],
    } as PagePayload;
    const hits = evidenceHitsForRects({ left: 0, top: 0, width: 600, height: 800 }, [{ left: 50, top: 30, right: 550, bottom: 200 }], page.evidence);
    expect(hits.map((hit) => hit.evidenceId)).toEqual(["ev_top", "ev_bottom"]);
  });

  it("builds a single map for the reflow view", () => {
    const page = { evidence: [{ id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "x" }] } as PagePayload;
    expect(evidenceMapForBlocks(page, blocks).get("blk_b")).toBe("ev_b");
  });
});
