import { test, expect } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { authedRequest } from "./support";

const here = path.dirname(fileURLToPath(import.meta.url));
const paper = path.resolve(here, "../../../fixtures/open-papers/P2_generic_feedback_children.pdf");
const shots = path.resolve(here, "../../../artifacts/reader-qa");

test.use({ permissions: ["clipboard-read", "clipboard-write"] });

async function spaNavigate(page: import("@playwright/test").Page, url: string) {
  await page.evaluate((target) => {
    window.history.pushState({}, "", target);
    window.dispatchEvent(new PopStateEvent("popstate", { state: {} }));
  }, url);
}

test.describe.serial("连续阅读器", () => {
  let projectId = "";
  let documentId = "";
  let evidenceId = "";
  let evidencePage = 0;
  let evidenceQuote = "";
  let evidenceBlockId = "";

  test.beforeAll(async () => {
    fs.mkdirSync(shots, { recursive: true });
    const api = await authedRequest();
    const project = await api.post("/api/v1/projects", {
      data: { name: "连续阅读验证", research_direction: "反馈与学习", research_question: "反馈如何影响学习？" },
    });
    expect(project.ok()).toBeTruthy();
    projectId = (await project.json()).id;
    const fsPromises = await import("node:fs/promises");
    const imported = await api.post(`/api/v1/projects/${projectId}/imports`, {
      multipart: {
        files: {
          name: path.basename(paper),
          mimeType: "application/pdf",
          buffer: await fsPromises.readFile(paper),
        },
      },
    });
    expect(imported.status()).toBe(200);
    const documents = (await imported.json()).files;
    documentId = documents[0].document_id;
    const analyze = await api.post(`/api/v1/projects/${projectId}/analyze`, { data: { document_ids: [documentId] } });
    expect(analyze.ok()).toBeTruthy();
    const taskId = (await analyze.json()).task_id;
    await expect
      .poll(async () => (await (await api.get(`/api/v1/tasks/${taskId}`)).json()).state, { timeout: 150_000, intervals: [500, 1000, 2000] })
      .toBe("complete");

    for (let index = 0; index < 6 && !evidenceId; index += 1) {
      const response = await api.get(`/api/v1/documents/${documentId}/pages/${index}`);
      if (!response.ok()) continue;
      const payload = await response.json();
      const evidence = payload.evidence?.[0];
      if (evidence?.id) {
        evidenceId = evidence.id;
        evidencePage = index;
        evidenceQuote = evidence.quote;
        evidenceBlockId = evidence.block_id;
      }
    }
    await api.dispose();
  });

  test("原文页、fit-width、翻页、缩放、复制、证据高亮与重排辅助", async ({ page }) => {
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    await expect(page.locator('[data-view="original"]')).toBeVisible({ timeout: 60_000 });
    const first = page.locator('[data-page-index="0"]');
    await expect(first.locator("canvas")).toBeVisible({ timeout: 60_000 });
    await expect(first.locator(".pdf-text-layer span").first()).toBeVisible({ timeout: 60_000 });
    expect(await first.locator(".pdf-text-layer span").count()).toBeGreaterThan(20);

    const fitZoom = Number(await page.getByLabel("页面缩放").inputValue());
    expect(fitZoom).toBeGreaterThan(1);
    const viewerWidth = await page.locator(".reader-viewer").evaluate((element) => element.clientWidth);
    const horizontalPadding = await page.locator(".reader-viewer").evaluate((element) => {
      const style = getComputedStyle(element);
      return Number.parseFloat(style.paddingLeft) + Number.parseFloat(style.paddingRight);
    });
    const fitWidth = await first.locator("canvas").evaluate((element) => Number.parseFloat(getComputedStyle(element).width));
    expect(Math.abs(fitWidth - (viewerWidth - horizontalPadding))).toBeLessThanOrEqual(3);
    expect(await page.locator(".reader-viewer").evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await page.screenshot({ path: path.join(shots, "original.png") });

    const widthBefore = fitWidth;
    await page.getByLabel("页面缩放").evaluate((element) => {
      const input = element as HTMLInputElement;
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
      setter?.call(input, "2");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await expect
      .poll(() => first.locator("canvas").evaluate((element) => Number.parseFloat(getComputedStyle(element).width)))
      .toBeGreaterThan(widthBefore);
    await page.screenshot({ path: path.join(shots, "zoomed.png") });

    await page.getByRole("button", { name: "下一页" }).click();
    await expect(page).toHaveURL(/page=1/);
    await page.getByRole("button", { name: "上一页" }).click();
    await expect(page).toHaveURL(/page=0/);
    await first.scrollIntoViewIfNeeded();

    const spans = first.locator(".pdf-text-layer span");
    const boxes = [];
    for (let index = 0; index < Math.min(14, await spans.count()); index += 1) {
      const box = await spans.nth(index).boundingBox();
      if (box && box.width > 0 && box.height > 0 && box.y > 0) boxes.push(box);
    }
    expect(boxes.length).toBeGreaterThan(2);
    const start = boxes[0];
    const end = boxes[boxes.length - 1];
    await page.mouse.move(start.x + 2, start.y + start.height / 2);
    await page.mouse.down();
    await page.mouse.move(end.x + Math.max(2, end.width - 2), end.y + end.height / 2, { steps: 12 });
    await page.mouse.up();
    expect((await page.evaluate(() => window.getSelection()?.toString() ?? "")).trim().length).toBeGreaterThan(10);
    await page.screenshot({ path: path.join(shots, "selection.png") });
    await page.keyboard.press(process.platform === "darwin" ? "Meta+C" : "Control+C");
    expect((await page.evaluate(async () => navigator.clipboard.readText())).length).toBeGreaterThan(10);

    expect(evidenceId).toBeTruthy();
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=${evidencePage}&evidence=${evidenceId}`);
    await expect(page.getByTestId("evidence-highlight")).toBeVisible({ timeout: 60_000 });
    await page.screenshot({ path: path.join(shots, "evidence.png") });

    const reflowButton = page.getByRole("button", { name: /重排（辅助）/ });
    await reflowButton.click();
    const dialog = page.getByRole("dialog", { name: /重排（辅助，非原文）/ });
    await expect(dialog).toBeVisible();
    await expect(dialog.locator("[data-reflow-page]").first()).toBeVisible();
    const reflowBody = dialog.locator(".reader-reflow-body");
    await reflowBody.evaluate((element) => {
      element.scrollTop = element.scrollHeight;
    });
    await expect(dialog.locator('[data-reflow-page="5"] .reader-paragraph').first()).toBeVisible({ timeout: 60_000 });
    await page.screenshot({ path: path.join(shots, "reflow.png") });
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(reflowButton).toBeFocused();

    await reflowButton.click();
    await expect(dialog).toBeVisible();
    await page.getByRole("button", { name: "关闭重排" }).click();
    await expect(dialog).toHaveCount(0);
    await expect(reflowButton).toBeFocused();
  });

  test("侧聊加宽后批注重算 fit，手动缩放不被覆盖", async ({ page }) => {
    const api = await authedRequest();
    try {
      const created = await api.post(`/api/v1/documents/${documentId}/annotations`, {
        data: {
          evidence_id: evidenceId,
          kind: "support",
          comment: "复核样本与方法设计。",
          quote: evidenceQuote,
          locator: { page_index: evidencePage, block_id: evidenceBlockId, evidence_ids: [evidenceId] },
        },
      });
      expect(created.status()).toBe(201);
    } finally {
      await api.dispose();
    }

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=${evidencePage}&evidence=${evidenceId}`);
    await expect(page.locator(".pdf-margin-card").first()).toBeVisible({ timeout: 60_000 });
    await expect(page.getByTestId("evidence-highlight")).toBeVisible({ timeout: 60_000 });

    const viewer = page.locator(".reader-viewer");
    const overflowBefore = await viewer.evaluate((element) => element.scrollWidth - element.clientWidth);
    expect(overflowBefore).toBeLessThanOrEqual(1);

    const expectedFit = () =>
      page.evaluate((pageIndex) => {
        const viewer = document.querySelector(".reader-viewer")!;
        const container = document.querySelector(`[data-page-index="${pageIndex}"]`) as HTMLElement | null;
        const row = container?.closest(".pdf-page-row") ?? null;
        const style = getComputedStyle(viewer);
        const padding = Number.parseFloat(style.paddingLeft) + Number.parseFloat(style.paddingRight);
        const available = viewer.clientWidth - padding;
        const stacked = row ? getComputedStyle(row).flexDirection === "column" : false;
        const gutter = stacked ? 0 : (row?.querySelector(".pdf-margin-gutter")?.getBoundingClientRect().width ?? 0) + 22;
        return {
          available,
          expected: available - gutter,
          actual: container ? Number.parseFloat(getComputedStyle(container.querySelector("canvas")!).width) : 0,
        };
      }, evidencePage);

    const before = await expectedFit();
    expect(Math.abs(before.actual - before.expected)).toBeLessThanOrEqual(3);

    await page.getByRole("button", { name: "加宽侧边聊天" }).click();
    await expect(page.getByRole("button", { name: "恢复标准宽度" })).toBeVisible();
    await expect
      .poll(async () => viewer.evaluate((element) => element.scrollWidth - element.clientWidth))
      .toBeLessThanOrEqual(1);
    await expect
      .poll(async () => {
        const afterFit = await expectedFit();
        return Math.abs(afterFit.actual - afterFit.expected) <= 3 && afterFit.actual > 0;
      })
      .toBe(true);

    await page.getByLabel("页面缩放").evaluate((element) => {
      const input = element as HTMLInputElement;
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
      setter?.call(input, "2");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await expect.poll(() => page.getByLabel("页面缩放").inputValue()).toBe("2");

    await page.getByRole("button", { name: "恢复标准宽度" }).click();
    await page.waitForTimeout(300);
    expect(await page.getByLabel("页面缩放").inputValue()).toBe("2");
  });

  test("1024 批注阅读布局无溢出，笔记与证据仍可访问", async ({ page }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=${evidencePage}&evidence=${evidenceId}`);
    const card = page.locator(".pdf-margin-card").first();
    await expect(card).toBeVisible({ timeout: 60_000 });
    await expect(page.getByTestId("evidence-highlight")).toBeVisible({ timeout: 60_000 });
    await expect(
      page.locator(`[data-page-index="${evidencePage}"] .pdf-text-layer span`).first(),
    ).toBeVisible({ timeout: 60_000 });

    const viewer = page.locator(".reader-viewer");
    await expect
      .poll(async () => viewer.evaluate((element) => element.scrollWidth - element.clientWidth))
      .toBeLessThanOrEqual(1);

    await card.scrollIntoViewIfNeeded();
    const box = await card.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(1024);
    expect(box!.y).toBeGreaterThanOrEqual(0);
    expect(box!.y + box!.height).toBeLessThanOrEqual(768);
    await expect(card).toContainText("复核样本与方法设计");
  });

  test("翻页保存进度，无 page 参数重进恢复到该页", async ({ page }) => {
    const api = await authedRequest();
    try {
      await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
      await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });
      await page.getByRole("button", { name: "下一页" }).click();
      await expect(page).toHaveURL(/page=1/);
      await expect
        .poll(async () => (await (await api.get(`/api/v1/documents/${documentId}/progress`)).json()).last_page_index, {
          timeout: 20_000,
          intervals: [250, 500, 1000],
        })
        .toBe(1);

      await page.goto(`/p/${projectId}/pdf/${documentId}`);
      await expect(page.getByText("第 2 / 6 页")).toBeVisible({ timeout: 60_000 });
      await expect(page.locator('[data-page-index="1"] canvas')).toBeVisible({ timeout: 60_000 });
    } finally {
      await api.dispose();
    }
  });

  test("延迟 PUT 期间 SPA 重进不排队旧页", async ({ page }) => {
    const api = await authedRequest();
    const putPages: number[] = [];
    let delayed = false;
    const gate: { release: (() => void) | null } = { release: null };
    const putPattern = `**/api/v1/documents/${documentId}/progress`;
    await page.route(putPattern, async (route) => {
      if (route.request().method() === "PUT") {
        const body = route.request().postDataJSON() as { page_index: number };
        putPages.push(body.page_index);
        if (!delayed && body.page_index === 1) {
          delayed = true;
          await new Promise<void>((resolve) => {
            gate.release = resolve;
          });
        }
      }
      await route.continue();
    });
    try {
      await page.goto(`/p/${projectId}/overview`);
      await spaNavigate(page, `/p/${projectId}/pdf/${documentId}?page=0`);
      await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });
      await page.waitForTimeout(500);

      await page.getByRole("button", { name: "下一页" }).click();
      await expect(page).toHaveURL(/page=1/);
      await expect.poll(() => putPages.includes(1), { timeout: 20_000 }).toBe(true);

      await spaNavigate(page, `/p/${projectId}/overview`);
      await expect(page).toHaveURL(/\/overview$/);
      await spaNavigate(page, `/p/${projectId}/pdf/${documentId}`);
      await expect(page).toHaveURL(new RegExp(`/pdf/${documentId}$`));
      await page.waitForTimeout(600);
      expect(putPages.filter((page) => page === 0)).toHaveLength(1);

      gate.release?.();
      await expect(page.getByText("第 2 / 6 页")).toBeVisible({ timeout: 60_000 });
      await expect(page.locator('[data-page-index="1"] canvas')).toBeVisible({ timeout: 60_000 });
      await expect
        .poll(async () => (await (await api.get(`/api/v1/documents/${documentId}/progress`)).json()).last_page_index, {
          timeout: 20_000,
          intervals: [250, 500, 1000],
        })
        .toBe(1);
      await page.waitForTimeout(800);
      expect(putPages.filter((page) => page === 0)).toHaveLength(1);
      expect((await (await api.get(`/api/v1/documents/${documentId}/progress`)).json()).last_page_index).toBe(1);
    } finally {
      await page.unroute(putPattern);
      await api.dispose();
    }
  });

  test("SPA 无 page 重进不覆盖已保存进度", async ({ page }) => {
    const api = await authedRequest();
    try {
      await page.goto(`/p/${projectId}/overview`);
      await spaNavigate(page, `/p/${projectId}/pdf/${documentId}?page=0`);
      await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });
      await page.getByRole("button", { name: "下一页" }).click();
      await expect(page).toHaveURL(/page=1/);
      await expect
        .poll(async () => (await (await api.get(`/api/v1/documents/${documentId}/progress`)).json()).last_page_index, {
          timeout: 20_000,
          intervals: [250, 500, 1000],
        })
        .toBe(1);

      await spaNavigate(page, `/p/${projectId}/overview`);
      await expect(page).toHaveURL(/\/overview$/);
      await spaNavigate(page, `/p/${projectId}/pdf/${documentId}`);
      await expect(page).toHaveURL(new RegExp(`/pdf/${documentId}$`));
      await expect(page.getByText("第 2 / 6 页")).toBeVisible({ timeout: 60_000 });
      await expect(page.locator('[data-page-index="1"] canvas')).toBeVisible({ timeout: 60_000 });
      await page.waitForTimeout(800);
      expect((await (await api.get(`/api/v1/documents/${documentId}/progress`)).json()).last_page_index).toBe(1);
    } finally {
      await api.dispose();
    }
  });
});
