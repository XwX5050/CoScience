import { test, expect } from "@playwright/test";
import fsPromises from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { authedRequest } from "./support";

const here = path.dirname(fileURLToPath(import.meta.url));
const mixedPaper = path.resolve(here, "../../../fixtures/papers/P7_mixed_orientation.pdf");

test.describe.serial("READER50 批注、同级视图、自适应与独立侧聊", () => {
  let projectId = "";
  let documentId = "";
  let firstEvidenceId = "";
  let firstEvidencePage = 0;

  test.beforeAll(async () => {
    const api = await authedRequest();
    try {
      const projectResp = await api.post("/api/v1/projects", {
        data: {
          name: "READER50 验收项目",
          research_direction: "混合版式与批注",
          research_question: "阅读器适配与侧聊是否隔离？",
        },
      });
      expect(projectResp.ok()).toBeTruthy();
      projectId = (await projectResp.json()).id;

      const imported = await api.post(`/api/v1/projects/${projectId}/imports`, {
        multipart: {
          files: {
            name: path.basename(mixedPaper),
            mimeType: "application/pdf",
            buffer: await fsPromises.readFile(mixedPaper),
          },
        },
      });
      expect(imported.status()).toBe(200);
      documentId = (await imported.json()).files[0].document_id;

      const analyze = await api.post(`/api/v1/projects/${projectId}/analyze`, {
        data: { document_ids: [documentId] },
      });
      expect(analyze.ok()).toBeTruthy();
      const taskId = (await analyze.json()).task_id;
      await expect
        .poll(async () => (await (await api.get(`/api/v1/tasks/${taskId}`)).json()).state, {
          timeout: 150_000,
          intervals: [500, 1000, 2000],
        })
        .toBe("complete");

      for (let pageIndex = 0; pageIndex < 2 && !firstEvidenceId; pageIndex += 1) {
        const resp = await api.get(`/api/v1/documents/${documentId}/pages/${pageIndex}`);
        if (!resp.ok()) continue;
        const payload = await resp.json();
        if (payload.evidence?.[0]?.id) {
          firstEvidenceId = payload.evidence[0].id;
          firstEvidencePage = pageIndex;
        }
      }
    } finally {
      await api.dispose();
    }
  });

  test("A1-A4/A7/A10 批注解耦：自由引文、纯引文、页级无引文保存成功且不进入证据检索", async ({ page }) => {
    const api = await authedRequest();
    try {
      // A2: free / non-matching quote succeeds (201, no 422)
      const freeNote = await api.post(`/api/v1/documents/${documentId}/annotations`, {
        data: {
          kind: "support",
          comment: "自由引文批注_UNIQUE_NOTE_TOKEN",
          quote: "不存在于原文中的自由摘录片段",
          locator: { page_index: 0, rects: [[0.1, 0.2, 0.5, 0.28]] },
        },
      });
      expect(freeNote.status()).toBe(201);

      // A4: empty comment with non-empty quote succeeds
      const highlightOnly = await api.post(`/api/v1/documents/${documentId}/annotations`, {
        data: {
          kind: "support",
          comment: "",
          quote: "仅保留高亮摘录",
          locator: { page_index: 0, rects: [[0.12, 0.35, 0.45, 0.42]] },
        },
      });
      expect(highlightOnly.status()).toBe(201);

      // Confirm annotations appear via annotations API but NEVER enter AI evidence retrieval
      const notesResp = await api.get(`/api/v1/projects/${projectId}/annotations?document_id=${documentId}`);
      expect(notesResp.ok()).toBeTruthy();
      const notesJson = await notesResp.json();
      expect(notesJson.items.some((item: { comment: string }) => item.comment.includes("UNIQUE_NOTE_TOKEN"))).toBe(true);

      const evResp = await api.get(
        `/api/v1/evidence?project_id=${projectId}&document_id=${documentId}&query=${encodeURIComponent("UNIQUE_NOTE_TOKEN")}&limit=10`,
      );
      expect(evResp.ok()).toBeTruthy();
      const evJson = await evResp.json();
      expect(
        (evJson.results ?? []).some((item: { quote?: string }) => (item.quote ?? "").includes("UNIQUE_NOTE_TOKEN")),
      ).toBe(false);
    } finally {
      await api.dispose();
    }

    // UI: per-page "本页批注" button creates page-only note with empty quote
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });
    await page.getByRole("button", { name: "本页批注" }).first().click();
    const textarea = page.getByLabel("批注内容");
    await expect(textarea).toBeFocused();
    await textarea.fill("本页无引文 UI 批注");
    await page.getByRole("button", { name: "保存", exact: true }).click();
    await expect(page.locator(".pdf-margin-card", { hasText: "本页无引文 UI 批注" })).toBeVisible();
    await expect(page.locator(".pdf-margin-kind").first()).toContainText("我的批注");
  });

  test("B1-B8 原文与重排同级切换、证据定位回退与窄屏缩略图模态弹窗", async ({ page }) => {
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    await expect(page.locator('[data-view="original"]')).toBeVisible({ timeout: 60_000 });

    const originalBtn = page.getByRole("button", { name: "原文", exact: true });
    const reflowBtn = page.getByRole("button", { name: "重排", exact: true });
    await expect(originalBtn).toHaveAttribute("aria-pressed", "true");
    await expect(reflowBtn).toHaveAttribute("aria-pressed", "false");

    await reflowBtn.click();
    await expect(page).toHaveURL(/view=reflow/);
    await expect(reflowBtn).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator("dialog")).toHaveCount(0);
    await expect(page.locator('[aria-label="重排视图"]')).toBeVisible();

    await page.keyboard.press("Escape");
    await expect(page.locator('[aria-label="重排视图"]')).toBeVisible();

    await page.goBack();
    await expect(page.locator('[data-view="original"]')).toBeVisible();
    await expect(originalBtn).toHaveAttribute("aria-pressed", "true");

    // Deep link with nonexistent evidence in reflow shows fallback notice & "在原文中定位"
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=${firstEvidencePage}&view=reflow&evidence=EV-NONEXISTENT`);
    await expect(page.locator(".reader-reflow-notice")).toBeVisible({ timeout: 60_000 });
    await page.getByRole("button", { name: "在原文中定位" }).click();
    await expect(page.locator('[data-view="original"]')).toBeVisible();

    // Narrow 430x900 thumbnails modal opens without overflow and Escape restores focus
    await page.setViewportSize({ width: 430, height: 900 });
    const thumbBtn = page.getByRole("button", { name: "页面缩略图" });
    await thumbBtn.click();
    const dialog = page.getByRole("dialog", { name: "页面缩略图" });
    await expect(dialog).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow).toBeLessThanOrEqual(1);
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(thumbBtn).toBeFocused();
  });

  test("C1-C8 混合方向 PDF 逐页自适应、1920上限与 1024/760/430 零水平溢出", async ({ page }) => {
    const viewports = [
      { width: 1024, height: 768 },
      { width: 1440, height: 900 },
      { width: 1920, height: 1080 },
      { width: 760, height: 900 },
      { width: 430, height: 900 },
    ];

    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });
    await expect(page.locator('[data-page-index="1"] canvas')).toBeVisible({ timeout: 60_000 });

    for (const vp of viewports) {
      await page.setViewportSize(vp);
      await page.waitForTimeout(200);
      const metrics = await page.evaluate(() => {
        const viewer = document.querySelector(".reader-viewer") as HTMLElement;
        const viewerRect = viewer.getBoundingClientRect();
        const p0 = document.querySelector('[data-page-index="0"] canvas') as HTMLElement;
        const p1 = document.querySelector('[data-page-index="1"] canvas') as HTMLElement;
        const r0 = p0.getBoundingClientRect();
        const r1 = p1.getBoundingClientRect();
        const row0 = p0.closest(".pdf-page-row") as HTMLElement | null;
        return {
          docOverflow: document.documentElement.scrollWidth - window.innerWidth,
          viewerOverflow: viewer.scrollWidth - viewer.clientWidth,
          p0Width: r0.width,
          p1Width: r1.width,
          p0RightDelta: r0.right - viewerRect.right,
          p1RightDelta: r1.right - viewerRect.right,
          row0Direction: row0 ? getComputedStyle(row0).flexDirection : null,
        };
      });

      expect(metrics.docOverflow).toBeLessThanOrEqual(1);
      expect(metrics.viewerOverflow).toBeLessThanOrEqual(1);
      expect(metrics.p0RightDelta).toBeLessThanOrEqual(2);
      expect(metrics.p1RightDelta).toBeLessThanOrEqual(2);
      if (vp.width === 1920) {
        expect(metrics.p0Width).toBeLessThanOrEqual(1102);
        expect(metrics.p1Width).toBeLessThanOrEqual(1102);
      }
      if (vp.width <= 1024 && metrics.row0Direction) {
        expect(metrics.row0Direction).toBe("column");
      }
      if (vp.width >= 1440 && metrics.row0Direction) {
        expect(metrics.row0Direction).toBe("row");
      }
    }

    // Reflow at 430x900 also has zero page horizontal overflow
    await page.setViewportSize({ width: 430, height: 900 });
    await page.getByRole("button", { name: "重排", exact: true }).click();
    await expect(page.locator('[aria-label="重排视图"]')).toBeVisible();
    const reflowOverflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(reflowOverflow).toBeLessThanOrEqual(1);
  });

  test("D1-D6/D9-D13 独立侧聊标签页、句柄复用保留草稿、主会话隔离与拦截回退链接", async ({ context, page }) => {
    // Establish a main conversation first and capture localStorage id
    await page.goto("/home");
    await expect.poll(() => page.evaluate(() => localStorage.getItem("coscience.conversationId")), { timeout: 20_000 }).toBeTruthy();
    const mainConvId = await page.evaluate(() => localStorage.getItem("coscience.conversationId"));

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
    await expect(page.locator('[data-page-index="0"] canvas')).toBeVisible({ timeout: 60_000 });

    const sideChatBtn = page.getByRole("button", { name: "打开侧聊窗口" });
    const [popup] = await Promise.all([context.waitForEvent("page"), sideChatBtn.click()]);
    await popup.waitForLoadState("domcontentloaded");
    await expect(popup).toHaveURL(new RegExp(`side-chat=1.*document=${documentId}`));
    await expect(popup.getByTestId("side-chat-window")).toBeVisible({ timeout: 30_000 });
    await expect(popup.getByTestId("side-chat-ready")).toBeVisible({ timeout: 30_000 });
    // Side chat has no main navigation sidebar
    await expect(popup.locator(".app-sidebar")).toHaveCount(0);

    const sideConvId = await popup.getByTestId("side-chat-window").getAttribute("data-conversation-id");
    expect(sideConvId).toBeTruthy();
    expect(sideConvId).not.toBe(mainConvId);

    // Type an unsent draft, then click "侧聊" again in reader -> reuses handle without reload!
    const composer = popup.getByLabel("向当前文献提问");
    await composer.fill("未发送的侧聊草稿 KEEP_ME");
    const pageCountBefore = context.pages().length;
    await sideChatBtn.click();
    await page.waitForTimeout(300);
    expect(context.pages().length).toBe(pageCountBefore);
    await expect(composer).toHaveValue("未发送的侧聊草稿 KEEP_ME");

    // Check narrow 360x640 side-chat viewport has zero horizontal overflow
    await popup.setViewportSize({ width: 360, height: 640 });
    const popupOverflow = await popup.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(popupOverflow).toBeLessThanOrEqual(1);

    // Verify main conversation localStorage & main conversations list remain untouched
    const mainConvAfter = await page.evaluate(() => localStorage.getItem("coscience.conversationId"));
    expect(mainConvAfter).toBe(mainConvId);
    const api = await authedRequest();
    try {
      const convResp = await api.get("/api/v1/conversations");
      expect(convResp.ok()).toBeTruthy();
      const convList = (await convResp.json()).items ?? [];
      expect(convList.some((c: { id: string }) => c.id === sideConvId)).toBe(false);
    } finally {
      await api.dispose();
    }
    await popup.close();

    // Verify popup-blocked fallback link when window.open returns null
    await page.evaluate(() => {
      (window as unknown as { __origOpen?: typeof window.open }).__origOpen = window.open;
      window.open = () => null;
    });
    await sideChatBtn.click();
    const fallbackLink = page.getByRole("link", { name: "在新标签打开侧聊" });
    await expect(fallbackLink).toBeVisible();
    await expect(fallbackLink).toHaveAttribute("target", "_blank");
    await expect(fallbackLink).toHaveAttribute("rel", "noopener noreferrer");
    await expect(fallbackLink).toHaveAttribute("href", new RegExp(`side-chat=1.*document=${documentId}`));
  });
});
