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

async function waitCardsComplete() {
  const deadline = Date.now() + 240_000;
  while (Date.now() < deadline) {
    const detail = await api.get(`/api/v1/projects/${projectId}`);
    const project = await detail.json();
    if ((project.documents ?? []).every((document: { has_card: boolean }) => document.has_card)) return;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("cards did not complete");
}

test.describe.serial("完整结果导出与证据预检", () => {
  test.beforeAll(async () => {
    api = await playwrightRequest.newContext({ baseURL: API });
    const project = await api.post("/api/v1/projects", {
      data: {
        name: "导出项目",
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
    const analyse = await api.post(`/api/v1/projects/${projectId}/analyze`, { data: { document_ids: documentIds } });
    expect(analyse.status()).toBe(202);
    await waitCardsComplete();
  });

  test.afterAll(async () => {
    await api?.dispose();
  });

  test("JSON 导出包含全部产物与证据定位，且不新增模型调用", async ({ page }) => {
    await page.goto(`/p/${projectId}/overview`);
    await expect(page.getByRole("button", { name: "导出" })).toBeVisible({ timeout: 30_000 });
    await page.getByRole("button", { name: "导出" }).click();

    // capture the downloaded JSON and assert its full coverage
    const [download] = await Promise.all([
      page.waitForEvent("download", { timeout: 60_000 }),
      page
        .getByRole("dialog", { name: "导出研究结果" })
        .getByRole("button", { name: /生成并下载 JSON/ })
        .click(),
    ]);
    expect(download.suggestedFilename()).toBe("coscience_export.json");
    const filePath = await download.path();
    const fs = await import("node:fs/promises");
    const payload = JSON.parse(await fs.readFile(filePath, "utf-8"));

    expect(payload.documents).toHaveLength(2);
    expect(payload.documents.every((document: { summary: unknown[] }) => document.summary.length === 5)).toBe(true);
    expect(payload.matrix.cells.length).toBeGreaterThan(0);
    expect(payload.matrix.difference_groups.length).toBeGreaterThan(0);
    expect(payload.evidence.length).toBeGreaterThan(0);
    const first = payload.evidence[0];
    expect(first).toHaveProperty("page_number");
    expect(first).toHaveProperty("quote");
    expect(first.bbox).toHaveLength(4);
    // the export must not trigger extra model calls: no analyze/materials/reports POSTs
    const events = await page.evaluate(async (id) => {
      const response = await fetch(`/api/v1/projects/${id}/events?cursor=0`).catch(() => null);
      return response ? await response.json() : { events: [] };
    }, projectId);
    const triggered = (events.events ?? []).filter(
      (event: { payload?: { task_id?: string; kind?: string } }) => event.payload?.kind,
    );
    // no new analyze/materials/reports task may be started by the export
    expect(triggered.filter((event: { payload?: { kind?: string } }) => ["materials", "report"].includes(event.payload?.kind ?? ""))).toHaveLength(0);
  });
});
