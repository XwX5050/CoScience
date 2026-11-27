import { describe, expect, it } from "vitest";
import { detectWorkflowIntent } from "../src/lib/intent";

describe("workflow intent", () => {
  it("routes explicit review commands to the fixed workflow", () => {
    expect(detectWorkflowIntent("请精读当前文献包，给出5句摘要和矩阵")).toBe("review");
    expect(detectWorkflowIntent("给我观点矩阵")).toBe("review");
  });

  it("routes material extraction commands", () => {
    expect(detectWorkflowIntent("提炼研究材料，说明使用边界")).toBe("materials");
  });

  it("does not hijack ordinary questions", () => {
    expect(detectWorkflowIntent("P2 的样本量是多少？")).toBeNull();
    expect(detectWorkflowIntent("这些论文的结论是否一致？")).toBeNull();
  });
});
