import { test, expect } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const paper = path.resolve(here, "../../../fixtures/papers/P1_immediate_feedback.pdf");

test("未解析文献仍可阅读 PDF，但页内文本明确提示尚未解析", async ({ page, request }) => {
  const project = await request.post("/api/v1/projects", { data: { name: "未解析 PDF 页面" } });
  const { id: projectId } = await project.json();
  const imported = await request.post(`/api/v1/projects/${projectId}/imports`, {
    multipart: {
      files: { name: "P1.pdf", mimeType: "application/pdf", buffer: await (await import("node:fs/promises")).readFile(paper) },
    },
  });
  const { files } = await imported.json();
  const documentId = files[0].document_id;

  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
  await expect(page.getByText("尚未解析", { exact: true }).first()).toBeVisible({ timeout: 20_000 });
  await expect(page.getByRole("button", { name: "解析该文献" })).toBeVisible();
  await expect(page.getByText("正在读取页面…")).toHaveCount(0);
  await expect(page.getByText("PDF 已损坏")).toHaveCount(0);

  await page.waitForFunction(() => {
    const element = document.querySelector('[data-page-index="0"] canvas') as HTMLCanvasElement | null;
    return Boolean(element && element.width > 300);
  }, undefined, { timeout: 20_000 });
});
