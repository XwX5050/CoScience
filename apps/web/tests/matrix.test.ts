import { describe, expect, it } from "vitest";
import { filterDimensions } from "../src/lib/matrix";

const dimensions = [
  { key: "research_question", label: "研究问题" },
  { key: "core_claim", label: "核心论点" },
  { key: "limitation", label: "局限" },
];

describe("matrix dimension filter", () => {
  it("shows all dimensions when nothing is selected", () => {
    expect(filterDimensions(dimensions, [])).toHaveLength(3);
  });

  it("reports the visible subset for the counter", () => {
    expect(filterDimensions(dimensions, ["limitation"]).map((d) => d.key)).toEqual(["limitation"]);
  });

  it("keeps stable document-independent keys", () => {
    expect(filterDimensions(dimensions, ["core_claim", "limitation"]).map((d) => d.label)).toEqual(["核心论点", "局限"]);
  });
});
