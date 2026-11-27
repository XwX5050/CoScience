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

test.describe.serial("研究材料恢复与按需报告复用", () => {
  test.beforeAll(async () => {
    api = await playwrightRequest.newContext({ baseURL: API });
    const project = await api.post("/api/v1/projects", {
      data: {
        name: "材料与报告持久化项目",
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
    await waitCardsComplete();
  });

  test.afterAll(async () => {
    await api?.dispose();
  });

  test("材料页打开只恢复本地，不触发 POST；明确点击才生成一次且可复用", async ({ page }) => {
    let materialsPosts = 0;
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().includes("/materials")) materialsPosts += 1;
    });

    // open with no cached materials: empty state, zero POST
    await page.goto(`/p/${projectId}/materials`);
    await expect(page.getByRole("heading", { name: "研究导向提炼" })).toBeVisible();
    await expect(page.getByText(/研究材料尚未生成/)).toBeVisible({ timeout: 15_000 });
    expect(materialsPosts).toBe(0);

    // explicit click generates exactly once
    await page.getByRole("button", { name: "生成研究材料" }).click();
    await expect(page.locator(".field-card").first()).toBeVisible({ timeout: 60_000 });
    await expect(page.getByText("Mock 产物")).toBeVisible();
    expect(materialsPosts).toBe(1);

    // reload: restored from local via GET; no NEW materials POST happens
    const postsBeforeReload = materialsPosts;
    await page.reload();
    await expect(page.locator(".field-card").first()).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText(/已从本地恢复/)).toBeVisible();
    expect(materialsPosts).toBe(postsBeforeReload);

    // clicking again re-uses the same artifact without a new model call
    const reuse = await page.evaluate(async (id) => {
      const response = await fetch(`/api/v1/projects/${id}/materials/current`);
      return (await response.json()).artifact_id;
    }, projectId);
    await page.getByRole("button", { name: "生成研究材料" }).click();
    await expect(page.locator(".field-card").first()).toBeVisible({ timeout: 60_000 });
    const reused = await page.evaluate(async (id) => {
      const response = await fetch(`/api/v1/projects/${id}/materials/current`);
      return (await response.json()).artifact_id;
    }, projectId);
    expect(reused).toBe(reuse);
  });

  test("报告已有内容只读恢复；无内容时明确点击才生成一次；focus 不同不复用", async ({ page }) => {
    let reportPosts = 0;
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().includes("/reports")) reportPosts += 1;
    });

    await page.goto(`/p/${projectId}/overview?doc=${documentIds[0]}`);
    await expect(page.getByRole("button", { name: "打开精读报告" })).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText("P1").first()).toBeVisible();

    // no cached report yet: opening the dialog never POSTs
    await page.getByRole("button", { name: "打开精读报告" }).click();
    await expect(page.getByLabel("报告焦点")).toBeVisible({ timeout: 10_000 });
    await page.waitForTimeout(500);
    expect(reportPosts).toBe(0);

    // with the dialog already open, generate explicitly with a typed focus
    await page.getByLabel("报告焦点").fill("方法与局限");
    await page.getByRole("button", { name: "生成精读报告（按需）" }).click();
    await expect(page.getByText("方法与数据")).toBeVisible({ timeout: 60_000 });
    expect(reportPosts).toBe(1);

    // reload: the saved report for this focus is restored without a NEW POST
    const postsBeforeReload = reportPosts;
    await page.reload();
    await page.getByRole("button", { name: "打开精读报告" }).click();
    await expect(page.getByText("方法与数据")).toBeVisible({ timeout: 60_000 });
    expect(reportPosts).toBe(postsBeforeReload);

    // a different focus is NOT reused: it triggers a new generation
    const postsBeforeOtherFocus = reportPosts;
    await page.getByLabel("报告焦点").fill("实验结果");
    await page.getByRole("button", { name: "生成精读报告（按需）" }).click();
    await expect(page.getByText("方法与数据").first()).toBeVisible({ timeout: 60_000 });
    await expect.poll(() => reportPosts, { timeout: 60_000 }).toBe(postsBeforeOtherFocus + 1);
  });
});

async function waitCardsComplete() {
  const deadline = Date.now() + 240_000;
  while (Date.now() < deadline) {
    const detail = await api.get(`/api/v1/projects/${projectId}`);
    const project = await detail.json();
    if ((project.documents ?? []).every((document: { has_card: boolean }) => document.has_card)) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("cards did not complete");
}
