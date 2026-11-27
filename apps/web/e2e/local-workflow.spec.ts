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
  await api?.dispose();
});

test("筛选缩小结果、选证据建笔记、笔记回 PDF、证据回笔记并在刷新后保留", async ({ page }) => {
  const project = await api
    .post("/api/v1/projects", {
      data: { name: "本地工作流E2E", research_direction: "反馈与学习", research_question: "反馈如何影响学习？", purpose: "综述" },
    })
    .then((response) => response.json());
  const fs = await import("node:fs/promises");
  const form = new FormData();
  for (const name of ["P1_immediate_feedback.pdf", "P2_feedback_levels.pdf"]) {
    const bytes = await fs.readFile(path.join(papersDir, name));
    form.append("files", new Blob([bytes], { type: "application/pdf" }), name);
  }
  const imported = await fetch(`${API}/api/v1/projects/${project.id}/imports`, { method: "POST", body: form }).then((response) => response.json());
  const documentIds: string[] = imported.files.map((item: { document_id: string }) => item.document_id);
  expect(documentIds).toHaveLength(2);
  for (const documentId of documentIds) {
    const task = await api.post(`/api/v1/documents/${documentId}/reprocess`, { data: { stage: "parse" } }).then((response) => response.json());
    await expect
      .poll(async () => (await api.get(`/api/v1/tasks/${task.task_id}`).then((response) => response.json())).state, { timeout: 90_000 })
      .toBe("complete");
  }

  // ---- filter narrows results server-side ----
  await page.goto(`/p/${project.id}/overview`);
  await expect(page.locator(".paper-tab")).toHaveCount(2);
  await page.goto(`/p/${project.id}/settings`);

  // title keyword via the documents endpoint (the workspace uses it implicitly;
  // assert the filtered list directly through the UI list)
  const documents = await api
    .get(`/api/v1/projects/${project.id}/documents`, { params: { query: "Immediate" } })
    .then((response) => response.json());
  expect(documents.items).toHaveLength(1);
  expect(documents.items[0].id).toBe(documentIds[0]);

  // reading status filter: mark the first document read via the API the UI would drive
  await page.goto(`/p/${project.id}/overview`);
  await page.locator(".paper-tab").first().click();
  await page.getByRole("link", { name: /继续阅读|打开 PDF/ }).first().click();
  await page.waitForTimeout(1500);
  await page.goto(`/p/${project.id}/overview`);
  // opening the PDF marks the first document as being read, so the unread
  // filter narrows EXACTLY to the other document (server-side, not UI hiding)
  const unread = await api
    .get(`/api/v1/projects/${project.id}/documents`, { params: { reading_status: "unread" } })
    .then((response) => response.json());
  expect(unread.items).toHaveLength(1);
  expect(unread.items[0].id).toBe(documentIds[1]);

  // ---- pick evidence, create a linked note ----
  await page.goto(`/p/${project.id}/evidence`);
  await page.getByLabel("检索证据").fill("反馈");
  await page.getByRole("button", { name: "检索" }).click();
  await expect(page.locator(".card", { hasText: "第 1 页" }).first()).toBeVisible({ timeout: 20_000 });
  const resultCount = await page.locator(".card").count();
  expect(resultCount).toBeGreaterThan(0);

  const evidence = await api
    .get(`/api/v1/evidence?project_id=${project.id}&query=${encodeURIComponent("反馈")}&limit=1`)
    .then((response) => response.json());
  const evidenceIdForNote = evidence.results[0].evidence_id;
  await api.post(`/api/v1/projects/${project.id}/notes`, {
    data: { title: "证据笔记", body: "样本量与结论的对应关系需要复核。", links: [{ type: "evidence", id: evidenceIdForNote }] },
  });
  await page.reload();

  // the note renders with an EvidenceChip back to the real PDF
  const chip = page.locator(".card-quiet", { hasText: "样本量与结论" }).first().locator("a.chip");
  await expect(chip).toBeVisible();
  const chipHref = await chip.getAttribute("href");
  expect(chipHref).toContain(`/p/${project.id}/pdf/`);

  // ---- evidence backlink locates the note; refresh keeps it ----
  if (!chipHref) throw new Error("笔记缺少原文证据链接");
  const evidenceId = new URL(chipHref, "http://localhost").searchParams.get("evidence");
  expect(evidenceId).toBeTruthy();
  const sourceCard = page.locator(".card").filter({ has: page.locator(`a[href*="${evidenceId}"]`) });
  await sourceCard.getByRole("button", { name: "查看反链" }).click();
  await expect(page.getByText("笔记", { exact: true })).toBeVisible({ timeout: 10_000 });
  await page.reload();
  await page.getByLabel("检索证据").fill("反馈");
  await page.getByRole("button", { name: "检索" }).click();
  const reloadedSourceCard = page.locator(".card").filter({ has: page.locator(`a[href*="${evidenceId}"]`) });
  await reloadedSourceCard.getByRole("button", { name: "查看反链" }).click();
  await expect(page.getByText("笔记", { exact: true })).toBeVisible({ timeout: 20_000 });
  const noteLink = page.getByRole("link", { name: "证据笔记" }).first();
  await expect(noteLink).toBeVisible();
  const notes = await api.get(`/api/v1/projects/${project.id}/notes`).then((response) => response.json());
  const note = notes.items.find((item: { body: string }) => item.body.includes("样本量与结论"));
  expect(note).toBeTruthy();
  await noteLink.click();
  await expect(page.locator(`#note-${note.id}`)).toBeFocused();
});
