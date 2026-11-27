import { test, expect, request as playwrightRequest, type APIRequestContext } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const API = "http://localhost:5173";
const papersDir = path.resolve(here, "../../../fixtures/papers");
let api: APIRequestContext;

test.beforeEach(async () => {
  api = await playwrightRequest.newContext({ baseURL: API });
});

test.afterEach(async () => {
  await api.dispose();
});

async function newProject(name: string) {
  const response = await api.post("/api/v1/projects", { data: { name, research_direction: "反馈研究" } });
  expect(response.status()).toBe(201);
  return (await response.json()).id as string;
}

async function importPdf(projectId: string, filename: string) {
  const fs = await import("node:fs/promises");
  const form = new FormData();
  const bytes = await fs.readFile(path.join(papersDir, filename));
  form.append("files", new Blob([bytes], { type: "application/pdf" }), filename);
  const response = await fetch(`${API}/api/v1/projects/${projectId}/imports`, { method: "POST", body: form });
  expect(response.status).toBe(200);
  return (await response.json()).files[0];
}

async function waitTask(taskId: string) {
  await expect
    .poll(async () => {
      const response = await api.get(`/api/v1/tasks/${taskId}`);
      return (await response.json()).state;
    }, { timeout: 90_000 })
    .toBe("complete");
}

test("用户选择主版本后可以合并并完整撤销", async ({ page }) => {
  const projectId = await newProject("版本合并界面");
  const first = await importPdf(projectId, "P1_immediate_feedback.pdf");
  expect((await api.delete(`/api/v1/documents/${first.document_id}`)).ok()).toBeTruthy();
  const second = await importPdf(projectId, "P1_immediate_feedback.pdf");
  expect(second.document_id).not.toBe(first.document_id);
  expect((await api.post(`/api/v1/documents/${first.document_id}/restore`)).ok()).toBeTruthy();

  await page.goto(`/p/${projectId}/overview`);
  await expect(page.locator(".paper-tab")).toHaveCount(2);
  await page.getByRole("button", { name: "管理重复文献" }).click();
  const dialog = page.getByRole("dialog", { name: "重复文献与版本" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText(/文件 SHA-256 相同/)).toBeVisible();
  const confirm = dialog.getByRole("button", { name: "合并到所选主版本" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("radio", { name: /P1/ }).check();
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect(dialog.getByText(/合并完成/)).toBeVisible();
  await expect(page.locator(".paper-tab")).toHaveCount(1);

  await dialog.getByRole("button", { name: "撤销合并" }).click();
  await expect(page.locator(".paper-tab")).toHaveCount(2);
  const documents = await api.get(`/api/v1/projects/${projectId}/documents`);
  expect((await documents.json()).items).toHaveLength(2);
});

test("疑问从新会话回到原回答，刷新后保持且不重复生成", async ({ page }) => {
  const projectId = await newProject("疑问续接界面");
  const imported = await importPdf(projectId, "P2_feedback_levels.pdf");
  const task = await api.post(`/api/v1/documents/${imported.document_id}/reprocess`, { data: { stage: "parse" } });
  expect(task.status()).toBe(202);
  await waitTask((await task.json()).task_id);

  await api.post(`/api/v1/projects/${projectId}/questions`, { data: { body: "这篇论文的样本量是多少？" } });
  await page.goto(`/p/${projectId}/questions`);
  await page.getByRole("button", { name: "向文献包提问" }).click();
  await expect(page.locator(".msg-assistant").last().getByText(/原文指出/).first()).toBeVisible({ timeout: 45_000 });
  const stored = await api.get(`/api/v1/projects/${projectId}/questions`);
  const question = (await stored.json()).items[0];
  expect(question.conversation_id).toBeTruthy();
  expect(question.answer_message_id).toBeTruthy();
  expect(question.evidence_ids.length).toBeGreaterThan(0);

  await page.goto("/home");
  await page.getByRole("button", { name: "新任务" }).click();
  await page.goto(`/p/${projectId}/questions`);
  await page.getByRole("button", { name: "继续追问" }).click();
  await expect(page.locator(".msg-user")).toHaveCount(1);
  await expect(page.locator(".msg-assistant")).toHaveCount(1);
  expect(await page.evaluate(() => localStorage.getItem("coscience.conversationId"))).toBe(question.conversation_id);

  await page.reload();
  await expect(page.locator(".msg-user")).toHaveCount(1);
  await expect(page.locator(".msg-assistant")).toHaveCount(1);
  expect(await page.evaluate(() => localStorage.getItem("coscience.conversationId"))).toBe(question.conversation_id);
  const messages = await api.get(`/api/v1/conversations/${question.conversation_id}/messages`);
  expect((await messages.json()).items).toHaveLength(2);
  await page.goto(`/p/${projectId}/questions`);
  await page.getByRole("button", { name: "继续追问" }).click();
  await expect(page.locator(".msg-user")).toHaveCount(1);
  await expect(page.locator(".msg-assistant")).toHaveCount(1);
});
