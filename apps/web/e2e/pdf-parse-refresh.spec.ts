import { test, expect } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const paper = path.resolve(here, "../../../fixtures/papers/P1_immediate_feedback.pdf");

test("解析完成后当前 PDF 页自动刷新，无需手动重载", async ({ page, request }) => {
  const project = await request.post("/api/v1/projects", { data: { name: "解析自动刷新" } });
  const { id: projectId } = await project.json();
  const imported = await request.post(`/api/v1/projects/${projectId}/imports`, {
    multipart: {
      files: { name: "P1.pdf", mimeType: "application/pdf", buffer: await (await import("node:fs/promises")).readFile(paper) },
    },
  });
  const documentId = (await imported.json()).files[0].document_id;

  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
  await expect(page.getByText("尚未解析", { exact: true }).first()).toBeVisible({ timeout: 20_000 });
  await page.getByRole("button", { name: "解析该文献" }).click();

  // No reload: the open page query is invalidated by document.parsed/task.finished.
  await expect(page.locator(".reader-document-meta h1")).toContainText("Immediate Feedback and Learning Outcomes in Undergraduate Courses", {
    timeout: 45_000,
  });
  await expect(page.getByText("尚未解析", { exact: true })).toHaveCount(0);
  await expect(page.getByText("PDF 渲染失败")).toHaveCount(0);
});
