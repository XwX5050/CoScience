import { test, expect, request as playwrightRequest, type APIRequestContext } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const API = "http://localhost:5173";
const papersDir = path.resolve(here, "../../../fixtures/papers");
const FILES = ["P1_immediate_feedback.pdf", "P2_feedback_levels.pdf"];

let api: APIRequestContext;
let projectId = "";
let documentIds: string[] = [];
let altTemplateId = "";

async function waitMatrixComplete(expectedCells: number, excludeId?: string, timeoutMs = 240_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/v1/projects/${projectId}`);
    const project = await response.json();
    if (project.matrix && project.matrix.id !== excludeId) {
      const matrixResponse = await api.get(`/api/v1/matrices/${project.matrix.id}`);
      const matrix = await matrixResponse.json();
      if (matrix.status === "complete" && matrix.cells.length === expectedCells) {
        return matrix;
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`matrix did not complete with ${expectedCells} cells (excluding ${excludeId ?? "none"})`);
}

test.describe.serial("可编辑提取模板驱动提取与矩阵", () => {
  test.beforeAll(async () => {
    api = await playwrightRequest.newContext({ baseURL: API });
    const project = await api.post("/api/v1/projects", {
      data: {
        name: "模板闭环项目",
        research_direction: "教育技术中的反馈机制",
        research_question: "反馈层级如何影响学习效果？",
        purpose: "课程论文",
      },
    });
    expect(project.ok()).toBeTruthy();
    projectId = (await project.json()).id;
    const fs = await import("node:fs/promises");
    const form = new FormData();
    for (const name of FILES) {
      const buffer = await fs.readFile(path.join(papersDir, name));
      form.append("files", new Blob([buffer], { type: "application/pdf" }), name);
    }
    const response = await fetch(`${API}/api/v1/projects/${projectId}/imports`, { method: "POST", body: form });
    expect(response.status).toBe(200);
    const docs = await api.get(`/api/v1/projects/${projectId}/documents`);
    documentIds = (await docs.json()).items.map((item: { id: string }) => item.id);
    expect(documentIds.length).toBe(2);
    const analyse = await api.post(`/api/v1/projects/${projectId}/analyze`, { data: { document_ids: documentIds } });
    expect(analyse.status()).toBe(202);
    await waitMatrixComplete(2 * 8);
    // a second active template so the dropdown has a real alternative
    const alt = await api.post(`/api/v1/projects/${projectId}/templates`, {
      data: {
        name: "对照模板",
        fields: [
          { key: "research_question", label: "研究问题", source: "body", depends_on: [] },
          { key: "core_claim", label: "核心论点", source: "body", depends_on: [] },
          { key: "theory_method", label: "理论与方法", source: "body", depends_on: [] },
          { key: "sample_data", label: "样本与数据", source: "body", depends_on: [] },
          { key: "key_evidence", label: "关键证据", source: "body", depends_on: [] },
          { key: "main_conclusion", label: "主要结论", source: "body", depends_on: [] },
          { key: "applicability", label: "适用边界", source: "body", depends_on: [] },
          { key: "limitation", label: "局限", source: "body", depends_on: [] },
          { key: "intervention", label: "干预措施", source: "body", depends_on: ["sample_data"] },
        ],
      },
    });
    expect(alt.status()).toBe(201);
    altTemplateId = (await alt.json()).id;
  });

  test.afterAll(async () => {
    await api?.dispose();
  });

  test("新增 intervention 字段置顶保存并重跑后，矩阵出现该列且刷新后保持", async ({ page }) => {
    await page.goto(`/p/${projectId}/matrix`);
    await expect(page.getByRole("heading", { name: "跨文献观点矩阵" })).toBeVisible();
    const initialMatrix = await waitMatrixComplete(2 * 8);
    expect(initialMatrix.dimensions.map((dimension: { key: string }) => dimension.key)[0]).toBe("research_question");

    // open the template panel, add the custom field and move it to the first column
    await page.getByRole("button", { name: /提取模板（默认精读模板 v1）/ }).click();
    await page.getByRole("button", { name: "添加字段" }).click();
    await page.getByLabel("字段 9 key").fill("intervention");
    await page.getByLabel("字段 9 label").fill("干预措施");
    await page.getByRole("button", { name: "置顶 intervention" }).click();
    await page.getByRole("button", { name: "保存模板（不消耗模型额度）" }).click();
    await expect(page.getByText(/受影响字段：intervention/)).toBeVisible({ timeout: 10_000 });

    // rerun the affected part from the UI; the matrix gains the column first
    await page.getByRole("button", { name: "重跑受影响部分" }).click();
    const matrix = await waitMatrixComplete(2 * 9);
    expect(matrix.template_id).toBeTruthy();
    expect(matrix.template_version).toBe(2);
    expect(matrix.dimensions.map((dimension: { key: string }) => dimension.key)).toEqual([
      "intervention",
      "research_question",
      "core_claim",
      "theory_method",
      "sample_data",
      "key_evidence",
      "main_conclusion",
      "applicability",
      "limitation",
    ]);
    // paper cards carry the custom field with real evidence ids
    const document = await api.get(`/api/v1/documents/${documentIds[0]}`);
    const card = (await document.json()).card;
    expect(card.template_fields.intervention[0].evidence_ids.length).toBeGreaterThan(0);
    expect(card.template_fields.intervention[0].evidence_ids[0]).toMatch(/^EV-/);

    // reload: the matrix view still uses the template snapshot of this matrix
    await page.reload();
    await expect(page.getByRole("heading", { name: "跨文献观点矩阵" })).toBeVisible();
    await expect(page.locator(".matrix-table tbody tr").first().locator("th")).toHaveText("干预措施");
    await expect(page.getByText("9 个维度")).toBeVisible();
    const interventionRow = page.locator(".matrix-table tbody tr").first();
    await expect(interventionRow.locator("td").first()).toContainText("「干预措施」维度");
  });

  test("修改单个字段只影响对应列：已核验单元格与批注不受影响", async ({ page }) => {
    const current = await waitMatrixComplete(2 * 9);

    // the user verifies one cell in an unaffected column through the inspector
    await page.goto(`/p/${projectId}/matrix`);
    const researchRow = page.locator(".matrix-table tbody tr", { hasText: "研究问题" }).first();
    await researchRow.locator("td").first().click();
    await page.getByRole("button", { name: "人工核验" }).click();
    await expect(page.getByText("已记录人工核验")).toBeVisible({ timeout: 10_000 });
    const verifiedCell = current.cells.find(
      (cell: { dimension_key: string }) => cell.dimension_key === "research_question",
    );

    // change only the intervention label and rerun the affected part
    await page.getByRole("button", { name: /提取模板（干预模板|默认精读模板 v2）/ }).click();
    await page.getByLabel("字段 1 label").fill("干预方式");
    await page.getByRole("button", { name: "保存模板（不消耗模型额度）" }).click();
    await page.getByRole("button", { name: "重跑受影响部分" }).click();
    const next = await waitMatrixComplete(2 * 9, current.id);
    expect(next.id).not.toBe(current.id);

    // the unaffected column keeps the verified state and identical text
    const carried = next.cells.find(
      (cell: { document_id: string; dimension_key: string }) =>
        cell.document_id === verifiedCell.document_id && cell.dimension_key === "research_question",
    );
    expect(carried.review_state).toBe("verified");
    expect(carried.text).toBe(verifiedCell.text);

    // the affected column was regenerated with the new label
    for (const cell of next.cells.filter((item: { dimension_key: string }) => item.dimension_key === "intervention")) {
      if (cell.stance === "reported") {
        expect(cell.text).toContain("干预方式");
      }
    }

    await page.reload();
    await expect(page.locator(".matrix-table tbody tr").first().locator("th")).toHaveText("干预方式");
    const rowMeta = page.locator(".matrix-table tbody tr", { hasText: "研究问题" }).first().locator(".cell-stance").first();
    await expect(rowMeta).toContainText("verified");
  });

  test("模板下拉可在多个版本间切换，切换后编辑与重跑使用选中模板", async ({ page }) => {
    await page.goto(`/p/${projectId}/matrix`);
    await expect(page.getByRole("heading", { name: "跨文献观点矩阵" })).toBeVisible();
    await page.getByRole("button", { name: /提取模板（默认精读模板 v\d+）/ }).first().click();

    const selector = page.getByLabel("选择模板");
    const options = await selector.locator("option").allTextContents();
    expect(options.length).toBeGreaterThanOrEqual(1);

    // switch to the separately-created custom template
    await selector.selectOption(altTemplateId);
    await expect(page.getByText(/对照模板 v1 · 9 个字段/)).toBeVisible();

    // rerun must post the SELECTED template id, not the newest active one
    const [request] = await Promise.all([
      page.waitForRequest((req) => req.url().includes(`/api/v1/projects/${projectId}/analyze`)),
      page.getByRole("button", { name: "重跑受影响部分" }).click(),
    ]);
    const body = request.postDataJSON();
    expect(body.template_id).toBe(altTemplateId);
    // wait for the rerun to settle so afterAll teardown is stable
    await waitMatrixComplete(2 * 9, undefined, 120_000).catch(() => undefined);
  });
});
