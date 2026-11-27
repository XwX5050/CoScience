import { test, expect, request as playwrightRequest, type APIRequestContext } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));

const API = "http://localhost:5173";
const papersDir = path.resolve(here, "../../../fixtures/papers");
const FILES = [
  "P1_immediate_feedback.pdf",
  "P2_feedback_levels.pdf",
  "P3_peer_assessment.pdf",
  "P4_retrieval_practice.pdf",
  "P5_rubric_grading.pdf",
  "P6_generative_feedback.pdf",
];

let api: APIRequestContext;
let projectId = "";
let documentIds: string[] = [];

test.describe.serial("CoScience 端到端（真实 sidecar + Mock 模型）", () => {
  test.beforeAll(async () => {
    api = await playwrightRequest.newContext({ baseURL: API });
    const project = await api.post("/api/v1/projects", {
      data: {
        name: "反馈机制文献综述",
        research_direction: "教育技术中的反馈机制",
        research_question: "不同反馈层级如何影响学习效果？",
        purpose: "课程论文",
      },
    });
    expect(project.ok()).toBeTruthy();
    projectId = (await project.json()).id;
    const fs = await import("node:fs/promises");
    const form = new FormData();
    for (const name of FILES.slice(0, 5)) {
      const buffer = await fs.readFile(path.join(papersDir, name));
      form.append("files", new Blob([buffer], { type: "application/pdf" }), name);
    }
    const response = await fetch(`${API}/api/v1/projects/${projectId}/imports`, { method: "POST", body: form });
    expect(response.status).toBe(200);
    const docs = await api.get(`/api/v1/projects/${projectId}/documents`);
    documentIds = (await docs.json()).items.map((item: { id: string }) => item.id);
    expect(documentIds.length).toBe(5);
  });

  test.afterAll(async () => {
    await api?.dispose();
  });

  test("冷启动首屏是对话首页，输入框自动聚焦且没有矩阵或指标", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/home$/);
    await expect(page.getByRole("heading", { name: "今天想读懂什么？" })).toBeVisible();
    const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
    await expect(composer).toBeVisible();
    await expect(composer).toBeFocused();
    await expect(page.locator("table.matrix-table")).toHaveCount(0);
    await expect(page.getByText("严格 5 句摘要")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "新任务" })).toBeVisible();
  });

  test("中文输入法确认不会误发送，第二次 Enter 才发送", async ({ page }) => {
    await page.goto("/home");
    const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
    await composer.click();
    await composer.fill("这是输入法中的候选词");
    await composer.dispatchEvent("compositionstart");
    await page.waitForTimeout(150);
    await composer.press("Enter");
    await expect(page.locator(".msg-user")).toHaveCount(0);
    await composer.dispatchEvent("compositionend");
    await page.waitForTimeout(150);
    await composer.press("Enter");
    await expect(page.locator(".msg-user")).toHaveCount(1);
    await expect(page.locator(".msg-user .msg-bubble").first()).toHaveText("这是输入法中的候选词");
    await expect(page.locator(".msg-assistant .msg-bubble").first()).toBeVisible({ timeout: 20_000 });
  });

  test("通过首页对话框导入第 6 篇 PDF 并显示逐文件结果", async ({ page }) => {
    await page.goto("/home");
    await page.getByRole("button", { name: "更多功能" }).click();
    await page.getByRole("menuitem", { name: "上传 PDF" }).click();
    await page.locator("#pdf-input").setInputFiles(path.join(papersDir, FILES[5]));
    await page.getByRole("button", { name: /导入 1 篇/ }).click();
    await expect(page.getByText("已导入", { exact: false }).first()).toBeVisible({ timeout: 30_000 });
    const docs = await api.get(`/api/v1/projects/${projectId}/documents`);
    const items = (await docs.json()).items;
    expect(items.length).toBe(6);
    documentIds = items.map((item: { id: string }) => item.id);
  });

  test("首轮精读生成 30 句摘要与完整矩阵", async ({ page }) => {
    await page.goto(`/p/${projectId}/overview`);
    await page.getByRole("button", { name: /开始六篇精读|继续未完成部分/ }).click();
    await expect(page.getByText("严格 5 句摘要")).toBeVisible({ timeout: 150_000 });
    await expect(page.locator(".summary-row")).toHaveCount(5);
    await expect(page.locator(".paper-tab")).toHaveCount(6);
    await expect(page.locator(".paper-tabs")).toHaveCSS("display", "flex");

    const detail = await api.get(`/api/v1/projects/${projectId}`);
    const project = await detail.json();
    expect(project.matrix).not.toBeNull();
    const matrix = await api.get(`/api/v1/matrices/${project.matrix.id}`);
    const payload = await matrix.json();
    expect(payload.status).toBe("complete");
    expect(payload.cells.length).toBe(48);
    expect(payload.difference_groups.length).toBeGreaterThanOrEqual(2);
  });

  test("矩阵筛选、单元格检查器与 Esc 返回原格", async ({ page }) => {
    await page.goto(`/p/${projectId}/matrix`);
    await expect(page.locator("table.matrix-table")).toBeVisible();
    await expect(page.getByText("当前显示 8/8 个维度")).toBeVisible();
    await page.getByRole("button", { name: "局限", exact: true }).click();
    await expect(page.getByText("当前显示 1/8 个维度")).toBeVisible();
    const cell = page.locator("td.matrix-cell").first();
    await cell.click();
    const inspector = page.getByRole("region", { name: "单元格证据检查器" });
    await expect(inspector).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(inspector).toHaveCount(0);
    await expect(cell).toBeFocused();
  });

  test("引用 chip 打开 PDF 并高亮，返回恢复工作区", async ({ page }) => {
    await page.goto(`/p/${projectId}/overview`);
    const chip = page.locator(".chip").first();
    await expect(chip).toBeVisible({ timeout: 30_000 });
    await expect(chip).toHaveText(/P\d/);
    await chip.click();
    await expect(page).toHaveURL(/\/pdf\//);
    await expect(page.getByTestId("evidence-highlight").first()).toBeVisible({ timeout: 30_000 });
    await expect(page.locator(".workspace-v2 > .ws-head")).toHaveCount(0);
    const paperSelect = page.getByLabel("切换当前阅读文章");
    await expect(paperSelect.locator("option")).toHaveCount(6);
    await paperSelect.selectOption({ index: 1 });
    await expect(page).toHaveURL(new RegExp(`/pdf/${documentIds[1]}`));
    await page.getByRole("button", { name: "阅读上一篇" }).click();
    await expect(page).toHaveURL(new RegExp(`/pdf/${documentIds[0]}`));
    await page.getByRole("link", { name: /返回/ }).click();
    await expect(page).toHaveURL(/\/overview$/);
  });

  test("PDF 选区存为证据卡，并在证据页可见", async ({ page }) => {
    await page.goto(`/p/${projectId}/pdf/${documentIds[0]}?page=0`);
    const block = page.locator(".selectable-block").nth(1);
    await expect(block).toBeVisible();
    await block.click();
    await page.evaluate(() => {
      const element = document.querySelectorAll(".selectable-block")[1];
      const node = element.firstChild;
      if (!node) return;
      const range = document.createRange();
      range.selectNodeContents(node);
      const selection = window.getSelection();
      selection?.removeAllRanges();
      selection?.addRange(range);
      element.closest(".pdf-stage")?.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    });
    const readerParagraph = page.locator("[data-paragraph-key] .reader-paragraph").filter({ hasText: /[\p{L}\p{N}][\s\S]{20,}/u }).first();
    await expect(readerParagraph).toBeVisible();
    const paragraphBounds = await readerParagraph.boundingBox();
    expect(paragraphBounds).not.toBeNull();
    const textStart = { x: paragraphBounds!.x + 4, y: paragraphBounds!.y + 12 };
    await page.mouse.move(textStart.x, textStart.y);
    await page.mouse.down();
    await page.mouse.move(textStart.x + 180, textStart.y, { steps: 8 });
    await page.mouse.up();
    await expect.poll(() => page.evaluate(() => window.getSelection()?.toString().trim().length ?? 0)).toBeGreaterThan(0);
    await page.mouse.click(textStart.x + 100, textStart.y, { button: "right" });
    await expect(page.getByRole("menuitem", { name: "加批注" })).toBeVisible();
    await page.getByRole("menuitem", { name: "加批注" }).click();
    await page.getByLabel("添加批注").fill("需要复核这段方法与样本设计。");
    await page.getByRole("button", { name: "保存", exact: true }).click();
    await page.goto(`/p/${projectId}/evidence`);
    await expect(page.getByRole("heading", { name: "我的批注与证据卡" })).toBeVisible();
    await expect(page.locator("table.table tbody tr").first()).toBeVisible();
  });

  test("Agent 抽屉跨文献问答，引用可回跳", async ({ page }) => {
    await page.goto(`/p/${projectId}/overview`);
    await page.getByRole("button", { name: "问 Agent" }).click();
    const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
    await composer.fill("P2 的样本量是多少？");
    await page.getByRole("button", { name: "发送" }).click();
    const drawer = page.getByRole("complementary", { name: "Agent 会话" });
    await expect(drawer.getByText("96", { exact: false })).toBeVisible({ timeout: 60_000 });
    const citation = drawer.locator(".chip").first();
    await expect(citation).toBeVisible();
    await citation.click();
    await expect(page).toHaveURL(/\/pdf\//);
  });

  test("按需生成精读报告，Esc 关闭且不自动生成", async ({ page }) => {
    await page.goto(`/p/${projectId}/overview`);
    const response = await api.get(`/api/v1/documents/${documentIds[0]}/reports/current`);
    expect(response.status()).toBe(404);
    await page.getByRole("button", { name: /生成精读报告/ }).click();
    const dialog = page.getByRole("dialog", { name: "精读报告" });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("heading", { name: "研究问题" })).toBeVisible({ timeout: 30_000 });
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    const after = await api.get(`/api/v1/documents/${documentIds[0]}/reports/current`);
    expect(after.status()).toBe(200);
  });

  test("自动疑问分类与状态更新", async ({ page }) => {
    await page.goto("/home");
    const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
    await expect(composer).toBeEnabled();
    let allowCreate!: () => void;
    const createAllowed = new Promise<void>((resolve) => { allowCreate = resolve; });
    await page.route("**/api/v1/conversations", async (route) => {
      if (route.request().method() === "POST") await createAllowed;
      await route.continue();
    });
    await page.getByRole("button", { name: "新任务", exact: true }).click();
    await expect(composer).toBeDisabled();
    allowCreate();
    await expect(composer).toBeEnabled();
    await expect(page.locator(".msg-user")).toHaveCount(0);
    await composer.fill("样本是否足以支持迁移结论？");
    await composer.press("Enter");
    await expect(page.locator(".msg-user")).toHaveCount(1);
    await page.goto(`/p/${projectId}/questions`);
    const row = page.locator(".card", { hasText: "样本是否足以支持迁移结论？" }).first();
    await expect(row).toBeVisible();
    await row.getByRole("button", { name: "标记为已解决" }).click();
    await expect(row.getByText("已解决")).toBeVisible();
    await expect(page.getByLabel("新疑问")).toHaveCount(0);
  });

  test("三种视口无水平溢出", async ({ page }) => {
    for (const viewport of [
      { width: 1440, height: 900 },
      { width: 1024, height: 640 },
      { width: 390, height: 844 },
    ]) {
      await page.setViewportSize(viewport);
      await page.goto(`/p/${projectId}/matrix`);
      await expect(page.locator("table.matrix-table")).toBeVisible();
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow).toBeLessThanOrEqual(1);
    }
  });

  test("设置页展示本地数据目录与错误码，不暴露密钥", async ({ page }) => {
    await page.goto("/settings");
    await expect(page.getByText("运行模式")).toBeVisible();
    await expect(page.getByText("传输范围", { exact: false })).toBeVisible();
    await page.getByText("错误码与恢复动作").click();
    await expect(page.getByText("EVIDENCE_QUOTE_NOT_FOUND")).toBeVisible();
    const body = await page.locator("body").innerText();
    expect(body).not.toMatch(/sk-[A-Za-z0-9]{10,}/);
  });
});
