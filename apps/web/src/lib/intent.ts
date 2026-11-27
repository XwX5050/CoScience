/** Explicit workflow intents from the home composer. */
export type WorkflowIntent = "review" | "materials" | null;

const REVIEW = /(精读|5\s*句|五句|摘要.*矩阵|矩阵.*摘要|观点矩阵)/;
const MATERIALS = /(研究材料|提炼.{0,6}材料|材料提炼)/;

export function detectWorkflowIntent(text: string): WorkflowIntent {
  if (MATERIALS.test(text)) return "materials";
  if (REVIEW.test(text)) return "review";
  return null;
}
