import { test, expect } from "@playwright/test";

test("设置使用原生弹窗且只保留精简分类", async ({ page }) => {
  await page.goto("/settings");
  const dialog = page.getByRole("dialog", { name: "设置" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator(".settings-nav-item")).toHaveCount(5);
  await expect(dialog.getByText("浏览器开发模式不提供密钥输入")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "归档与恢复" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "账户" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();
  await expect(page).toHaveURL(/\/home$/);
});

test("操作反馈使用顶部悬浮 HUD 提示而不是底部黑条", async ({ page }) => {
  await page.goto("/home");
  const composer = page.getByLabel("向 CoScience 提问或粘贴研究任务");
  await composer.fill("请精读当前文献包，给出每篇的 5 句摘要和完整观点矩阵。");
  await composer.press("Enter");
  const toast = page.locator(".toast").first();
  await expect(toast).toBeVisible();
  const stackStyle = await page.locator(".toast-stack").evaluate((node) => getComputedStyle(node).position);
  expect(stackStyle).toBe("fixed");
});

test("浏览器模型标签绑定真实 sidecar Mock 配置且菜单只读", async ({ page }) => {
  await page.goto("/home");
  const trigger = page.getByRole("button", { name: "选择模型" });
  await expect(trigger).toContainText("Mock");
  await expect(trigger).toContainText("coscience-mock-1");
  await expect(trigger).not.toContainText("DeepSeek V4.1 Flash");
  await expect(page.getByRole("button", { name: "选择思考强度" })).toBeDisabled();

  await trigger.click();
  const menu = page.getByRole("menu", { name: "当前模型（只读）" });
  await expect(menu).toBeVisible();
  await expect(menu.getByText("浏览器只读")).toBeVisible();
  await expect(menu.getByText("coscience-mock-1")).toBeVisible();
  await expect(menu.getByRole("menuitemradio")).toHaveCount(0);
  await expect(page.getByText("DeepSeek V4.1 Flash")).toHaveCount(0);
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
