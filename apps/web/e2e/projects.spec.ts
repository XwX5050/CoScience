import { test, expect } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const papersDir = path.resolve(here, "../../../fixtures/papers");

test.describe.serial("项目生命周期", () => {
  test("创建项目、编辑研究输入、导入 PDF、归档与恢复", async ({ page }) => {
    await page.goto("/projects");
    await expect(page.getByRole("heading", { name: "文献项目" })).toBeVisible();

    await page.getByRole("button", { name: "新建项目" }).click();
    const createDialog = page.getByRole("dialog", { name: "新建项目" });
    await createDialog.getByLabel("项目名称", { exact: true }).fill("第四轮项目交互");
    await createDialog.getByLabel("研究方向", { exact: true }).fill("反馈与学习");
    await createDialog.getByLabel("研究问题", { exact: true }).fill("反馈层级如何影响学习？");
    await createDialog.getByLabel("用途", { exact: true }).fill("课程论文");
    await createDialog.getByRole("button", { name: "下一步：导入 PDF" }).click();
    await createDialog.getByRole("button", { name: "创建并打开" }).click();
    await expect(page).toHaveURL(/\/p\/[^/]+\/overview/);
    await expect(page.getByRole("heading", { name: "反馈层级如何影响学习？" })).toBeVisible();

    await page.getByRole("button", { name: "更多研究工具" }).click();
    await page.getByRole("menuitem", { name: "项目设置" }).click();
    await expect(page.getByRole("heading", { name: "项目设置" })).toBeVisible();
    await page.getByRole("region", { name: "项目信息" }).getByLabel("研究方向", { exact: true }).fill("反馈时机与迁移");
    await page.getByRole("button", { name: "保存项目信息" }).click();
    await expect(page.getByText("已保存。", { exact: true }).first()).toBeVisible();

    await page.goto("/projects");
    const row = page.locator(".card", { hasText: "第四轮项目交互" }).first();
    await row.getByRole("button", { name: "添加 PDF" }).click();
    await page.locator("#pdf-input").setInputFiles(path.join(papersDir, "P1_immediate_feedback.pdf"));
    await page.getByRole("button", { name: /导入 1 篇/ }).click();
    await expect(page.getByText("已导入", { exact: false }).first()).toBeVisible({ timeout: 30_000 });
    await expect(page).toHaveURL(/\/p\/[^/]+\/overview/);

    await page.getByRole("button", { name: "归档" }).click();
    await page.goto(page.url().replace("/overview", "/settings"));
    await expect(page.getByRole("heading", { name: "已归档文献" })).toBeVisible();
    await page.getByRole("button", { name: "恢复" }).click();
    await expect(page.getByText("文献已恢复")).toBeVisible();
  });
});
