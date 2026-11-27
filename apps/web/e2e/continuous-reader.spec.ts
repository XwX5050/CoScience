import { test, expect, request as playwrightRequest } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const paper = path.resolve(here, "../../../fixtures/open-papers/P2_generic_feedback_children.pdf");
const API = "http://localhost:5173";

test.describe.serial("连续阅读器", () => {
  let projectId = "";
  let documentId = "";

  test.beforeAll(async () => {
    const api = await playwrightRequest.newContext({ baseURL: API });
    const project = await api.post("/api/v1/projects", {
      data: { name: "连续阅读验证", research_direction: "反馈与学习", research_question: "反馈如何影响学习？" },
    });
    expect(project.ok()).toBeTruthy();
    projectId = (await project.json()).id;
    const fs = await import("node:fs/promises");
    const form = new FormData();
    form.append("files", new Blob([await fs.readFile(paper)], { type: "application/pdf" }), path.basename(paper));
    const imported = await fetch(`${API}/api/v1/projects/${projectId}/imports`, { method: "POST", body: form });
    expect(imported.status).toBe(200);
    const documents = await (await imported.json()).files;
    documentId = documents[0].document_id;
    const analyze = await api.post(`/api/v1/projects/${projectId}/analyze`, { data: { document_ids: [documentId] } });
    expect(analyze.ok()).toBeTruthy();
    const taskId = (await analyze.json()).task_id;
    await expect.poll(async () => {
      const task = await api.get(`/api/v1/tasks/${taskId}`);
      return (await task.json()).state;
    }, { timeout: 150_000, intervals: [500, 1000, 2000] }).toBe("complete");
    await api.dispose();
  });

  test("滚轮连续翻页、辅助信息归末和 PDF 标签切换", async ({ page }) => {
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    const reader = page.locator(".reader-document");
    await expect(reader.locator('[data-page-index="0"] .reader-paragraph').first()).toBeVisible({ timeout: 60_000 });
    await expect(page.getByRole("button", { name: "上一页" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "下一页" })).toHaveCount(0);

    const before = await reader.evaluate((element) => element.scrollTop);
    await reader.hover();
    await page.mouse.wheel(0, 900);
    await expect.poll(() => reader.evaluate((element) => element.scrollTop)).toBeGreaterThan(before);
    await reader.locator('[data-page-index="1"]').scrollIntoViewIfNeeded();
    await expect(page.locator(".pdf-meta")).toHaveText("P2 / 6");

    await reader.locator('[data-page-index="2"]').scrollIntoViewIfNeeded();
    await expect(page.locator(".pdf-meta")).toHaveText("P3 / 6");

    const summary = page.locator(".reader-administrative > summary");
    await summary.scrollIntoViewIfNeeded();
    await expect(summary).toHaveText(/出版与作者信息/);
    await summary.click();
    const administrative = page.locator(".reader-administrative");
    await expect(administrative).toHaveAttribute("open", "");
    await expect(administrative).toContainText("Funding:");
    await expect(administrative).toContainText("Received");

    await page.getByRole("tab", { name: "AI", exact: true }).click();
    await page.getByRole("tab", { name: "PDF", exact: true }).click();
    const canvas = page.locator("canvas");
    await expect(canvas).toBeVisible();
    expect(await canvas.evaluate((element) => (element as HTMLCanvasElement).width)).toBeGreaterThan(0);
    expect(await canvas.evaluate((element) => (element as HTMLCanvasElement).toDataURL().length)).toBeGreaterThan(10_000);
  });
});
