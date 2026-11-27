import { test, expect } from "@playwright/test";

test("设置使用原生弹窗且只保留现有分类", async ({ page }) => {
  await page.goto("/settings");
  const dialog = page.getByRole("dialog", { name: "设置" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator(".settings-nav-item")).toHaveCount(5);
  await expect(dialog.getByText("浏览器开发模式不提供密钥输入")).toBeVisible();
  await dialog.getByRole("button", { name: "账户" }).click();
  await expect(dialog.getByText("无在线账户或 OAuth 登录")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();
  await expect(page).toHaveURL(/\/home$/);
});

test("操作反馈使用内联状态区而不是黑色底部浮层", async ({ page }) => {
  await page.goto("/home");
  const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
  await composer.fill("请精读当前文献包，给出每篇的 5 句摘要和完整观点矩阵。");
  await composer.press("Enter");
  const toast = page.locator(".toast").first();
  await expect(toast).toBeVisible();
  const stackStyle = await page.locator(".toast-stack").evaluate((node) => getComputedStyle(node).position);
  const toastBackground = await toast.evaluate((node) => getComputedStyle(node).backgroundColor);
  expect(stackStyle).not.toBe("fixed");
  expect(toastBackground).not.toBe("rgb(20, 23, 26)");
});

test("确认版侧边栏和项目对话树替代旧顶栏", async ({ page, request }) => {
  const project = await request.post("/api/v1/projects", {
    data: { name: "新外壳验收项目", research_direction: "反馈研究", research_question: "反馈如何影响学习", purpose: "验收" },
  }).then((response) => response.json());
  const conversation = await request.post("/api/v1/conversations", { data: { global: true, project_id: project.id } }).then((response) => response.json());
  const turn = await request.post(`/api/v1/conversations/${conversation.id}/turns`, {
    data: { question: "文献的研究范围是什么？", project_id: project.id, scope: {} },
  });
  expect(turn.status()).toBe(202);
  await page.goto("/home");
  const sidebar = page.locator("aside.app-sidebar");
  await expect(sidebar).toBeVisible();
  await expect(page.locator(".topbar")).toHaveCount(0);
  await expect(page.locator(".rail")).toHaveCount(0);
  await expect(sidebar.getByRole("button", { name: "新任务", exact: true })).toBeVisible();
  await expect(sidebar.getByRole("link", { name: "项目管理" })).toBeVisible();
  await expect(sidebar.locator(".conversation-group summary").filter({ hasText: "新外壳验收项目" })).toBeVisible();
  await sidebar.getByRole("link", { name: "项目管理" }).click();
  await expect(page).toHaveURL(/\/projects$/);
  await sidebar.getByRole("link", { name: "设置", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "设置" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/projects$/);
});
