# CoScience Complete Application Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 将已确认的模型供应商界面接入现有完整 CoScience 桌面应用，使多供应商、模型、协议、请求头与密钥配置真实可用，并重新通过文献工作流和桌面构建验收。

**Architecture:** 保留 FastAPI/SQLite 文献、证据、任务和导出链路。Tauri 在本地设置文件中保存多个非敏感供应商档案，在系统钥匙串中按供应商保存密钥；激活供应商与模型后重启 sidecar 并只注入当前配置。React 负责供应商列表和详情编辑，Python 适配器负责 OpenAI Chat、OpenAI Responses 与 Anthropic Messages 请求。

**Tech Stack:** React 18 + TypeScript + Vite、Tauri 2 + Rust、FastAPI + Pydantic + httpx、SQLite、Vitest + Playwright + pytest。

**Execution constraints:** 当前目录没有 `.git`，不创建 worktree、不执行提交；在本会话内逐项执行，不启动子代理。真实云端验收需要用户密钥，未取得密钥时只报告 Mock 与本地协议仿真结果。

---

### Task 1: 供应商档案、激活配置与密钥隔离

**Files:**
- Create: `apps/desktop/src-tauri/src/settings.rs`
- Modify: `apps/desktop/src-tauri/src/lib.rs`
- Test: `apps/desktop/src-tauri/src/settings.rs` 内 `#[cfg(test)]`

- [x] **Step 1: 写失败测试**

覆盖默认 Mock、四个独立 Kimi/DeepSeek/OpenCode 供应商、旧单配置迁移、0600 设置文件、密钥不进入 JSON、按供应商读取钥匙串、删除激活供应商回退 Mock、动态请求头 env/file 替换。

```rust
#[test]
fn profiles_have_independent_endpoints_and_no_secrets() {
    let path = temp_settings_path();
    let mut settings = AppSettings::default_providers();
    assert_eq!(provider(&settings, "kimi-platform").base_url, "https://api.moonshot.cn/v1");
    assert_eq!(provider(&settings, "kimi-code").base_url, "https://api.kimi.com/coding/v1");
    settings.active_provider_id = "kimi-code".into();
    write_settings_file(&path, &settings).unwrap();
    let json = std::fs::read_to_string(path).unwrap();
    assert!(!json.contains("api_key") && !json.contains("sk-"));
}
```

- [x] **Step 2: 验证测试先失败**

Run: `cd apps/desktop/src-tauri && cargo test settings::tests -- --nocapture`
Expected: `settings.rs` 或供应商类型不存在，编译失败。

- [x] **Step 3: 实现档案模型和持久化**

定义 `ProviderModel { id, context, display_name }`、`ProviderProfile { id, name, protocol, base_url, headers, reasoning_effort, models }`、`AppSettings { mode, base_url, model, providers, active_provider_id, active_model_id }`。保留旧字段用于迁移；空档案列表生成 Mock、Kimi 官方 API、Kimi Coding Plan、DeepSeek、OpenCode Go。新增命令：

```rust
get_model_providers() -> ProviderSettingsView
save_model_provider(payload: SaveProviderPayload) -> Result<SidecarStatus, String>
delete_model_provider(payload: DeleteProviderPayload) -> Result<SidecarStatus, String>
```

密钥账号使用 `llm-api-key-{provider_id}`，Mock 不存密钥；旧 `llm-api-key` 只迁移到旧自定义供应商。保存或删除当前激活项后调用现有 `launch()` 重启 sidecar。协议限定 `openai-chat/openai-responses/anthropic`，思考强度限定空值/`low/high/max`。

- [x] **Step 4: 验证档案测试**

Run: `cd apps/desktop/src-tauri && cargo test settings::tests -- --nocapture`
Expected: 全部供应商档案测试通过，设置 JSON 无密钥。

### Task 2: 三种模型协议与动态请求头

**Files:**
- Modify: `server/app/config.py`
- Modify: `server/app/llm/adapters.py`
- Modify: `server/app/llm/gateway.py`
- Test: `server/tests/test_model_protocols.py`

- [x] **Step 1: 写协议失败测试**

用本地 HTTP 仿真服务记录请求体与请求头，分别返回 Chat、Responses、Anthropic  envelopes：

```python
@pytest.mark.asyncio
async def test_anthropic_uses_messages_protocol_and_custom_headers(live_server):
    settings = Settings(
        mode="live", llm_protocol="anthropic",
        llm_base_url=live_server.url, llm_api_key="secret",
        llm_model="k3", llm_headers={"x-opencode-session": "conversation-7"},
    )
    response = await AnthropicAdapter(settings, "", mode="live", base_url=live_server.url).complete(
        messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        model="k3", temperature=0.0, max_tokens=1000, timeout=2,
    )
    assert live_server.last_request["headers"]["x-api-key"] == "secret"
    assert live_server.last_request["headers"]["anthropic-version"] == "2023-06-01"
    assert live_server.last_request["json"]["messages"] == [{"role": "user", "content": "u"}]
    assert response.content == '{"ok":true}'
```

另测 Chat `/chat/completions`、Responses `/responses` 的 `input/instructions/text.format`、Anthropic `/v1/messages`、usage/token 映射、429/401/超时保持现有错误码。

- [x] **Step 2: 验证测试先失败**

Run: `cd server && uv run pytest tests/test_model_protocols.py -q`
Expected: `llm_protocol`、`llm_headers` 或新适配器不存在。

- [x] **Step 3: 实现配置与适配器**

新增 `llm_protocol`、`llm_headers: dict[str,str]`、`llm_reasoning_effort`、`llm_provider`。共享 HTTP 错误处理，不新增依赖。OpenAI Responses 将 system 映射为 `instructions`，user/assistant 映射为 `input_text/output_text`；Anthropic 将 system 独立映射并发送 `x-api-key` 与 `anthropic-version`。请求头合并在鉴权之前，密钥鉴权最后写入，防止意外覆盖。

`ModelGateway._request` 按协议选择适配器，mock/replay 始终沿用原 OpenAI Chat 适配器；ledger provider 记录当前 provider/protocol，不把请求头或密钥写入日志。

- [x] **Step 4: 验证协议与旧回归**

Run: `cd server && uv run pytest tests/test_model_protocols.py tests/test_regressions_round2.py -q`
Expected: 新协议测试与既有 live/mock 隔离测试全部通过。

### Task 3: React 供应商列表、详情与激活

**Files:**
- Create: `apps/web/src/features/settings/providerCatalog.ts`
- Create: `apps/web/src/features/settings/ProviderDetail.tsx`
- Create: `apps/web/src/features/settings/SettingsDialog.tsx`
- Modify: `apps/web/src/features/settings/SettingsPage.tsx`
- Modify: `apps/web/src/styles/app.css`
- Test: `apps/web/tests/provider-settings.test.tsx`
- Modify: `apps/web/tests/settings.test.tsx`

- [x] **Step 1: 写组件失败测试**

Mock Tauri `invoke`，验证五个设置分类、单一平铺列表、Kimi 两个独立入口、OpenCode 详情、模型增删、协议切换地址、API Key 不回显、保存调用和两步删除：

```tsx
it("separates Kimi platform and Coding Plan", async () => {
  renderDesktopSettings();
  expect(await screen.findByText("Kimi 官方 API")).toBeInTheDocument();
  expect(screen.getByText("Kimi Coding Plan")).toBeInTheDocument();
  expect(screen.queryByText("OAuth")).not.toBeInTheDocument();
  expect(screen.getAllByTestId("provider-card")).toHaveLength(5);
});
```

- [x] **Step 2: 验证组件测试先失败**

Run: `corepack pnpm --dir apps/web test -- provider-settings`
Expected: 新组件或目录不存在。

- [x] **Step 3: 实现原生 dialog 与供应商编辑**

`SettingsDialog` 使用 `showModal()`、可见关闭按钮、Esc、`closedby="any"` 与外部点击回退。导航只保留通用、账户、模型供应商、快捷键、关于。列表仅一个 `.provider-card-list`，无内置/OAuth/自定义分组。Kimi 官方 API 使用 `https://api.moonshot.cn/v1`，Coding Plan 使用 `https://api.kimi.com/coding/v1`，Anthropic 切换为 `https://api.kimi.com/coding/`。

`ProviderDetail` 实现名称、协议、密钥显隐、Base URL、OpenCode headers JSON、模型 ID/上下文/显示名增删、当前模型和思考强度选择。保存时提交 `active_model_id`，激活后刷新 runtime 和页面；密钥仅当次交给 Tauri，不进入 React 持久状态、localStorage、URL 或日志。浏览器开发模式保留环境变量说明，不显示密钥输入。

- [x] **Step 4: 验证组件与既有单测**

Run: `corepack pnpm --dir apps/web test`
Expected: 新供应商测试及原有 66 项测试全部通过。

### Task 4: 应用反馈内联化与真实浏览器回归

**Files:**
- Modify: `apps/web/src/app/App.tsx`
- Modify: `apps/web/src/components/ToastHost.tsx`
- Modify: `apps/web/src/styles/app.css`
- Create: `apps/web/e2e/provider-settings.spec.ts`
- Modify: `apps/web/e2e/flow.spec.ts`

- [x] **Step 1: 写浏览器失败检查**

验证设置弹窗、单一列表、Esc/外部关闭、无浮动黑色 Toast、原六篇摘要/矩阵/证据回跳仍可操作。浏览器模式不注入假 Tauri 密钥；桌面命令交互由组件和 Rust 测试覆盖。

- [x] **Step 2: 实现内联状态区**

将 ToastHost 移到路由前的普通文档流，改为浅色内联状态区，取消底部固定黑色浮层；保留错误和成功文本供既有工作流断言。顶栏显示当前模型 ID/模式，live 重启后重新拉取。

- [x] **Step 3: 跑真实 sidecar 浏览器 E2E**

Run: `corepack pnpm --dir apps/web test:e2e`
Expected: 新设置检查与既有全部 E2E 通过。

### Task 5: 全量验收、桌面构建与现场 smoke

**Files:**
- Modify only when verification exposes a regression in the files above.

- [x] **Step 1: 全量静态与单元检查**

Run: `cd server && uv run ruff check app tests && uv run pytest -q`
Run: `corepack pnpm --dir apps/web build && corepack pnpm --dir apps/web test`
Run: `cd apps/desktop/src-tauri && cargo test --lib && cargo check`
Expected: 全部退出码 0。

- [x] **Step 2: 六篇真实 PDF + Mock 工作流**

使用既有 fixtures 和 E2E 验证六篇 PDF、30 条摘要、48 个矩阵单元格、证据回跳、笔记、问答和导出；记录耗时但不用 Mock 数字承诺真实模型 300 秒。

- [x] **Step 3: 重建 sidecar 与桌面包**

Run: `python3 scripts/build_release.py`
Expected: 生成新的 `dist-sidecar/coscience-sidecar` 与 `apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app`，构建日志退出码 0。

- [x] **Step 4: 桌面现场 smoke**

启动新 `.app`，验证 sidecar ready、Mock 首屏、设置弹窗、供应商编辑、密钥只写钥匙串、六篇 Mock 主流程和 PDF 非空渲染。真实 API smoke 仅在用户显式提供密钥后执行，不能把仿真或 Mock 结果写成真实云端验收。

- [x] **Step 5: 清理测试临时产物并报告边界**

保留项目标准 `artifacts` 和构建产物；删除本次临时脚本输出、测试截图和日志中不需要交付的部分。报告应用路径、启动方式、已通过命令、未执行的真实模型/签名/公证/干净机器验证。
