# 模型热切换与桌面启动优化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用 onedir 消除重复解包，用认证本地热应用消除模型切换重启和整页刷新，同时保持配置一致性与秘密边界。

**Architecture:** Tauri 继续拥有钥匙串和 sidecar 生命周期；正常保存通过 loopback 完整应用运行配置，只有未就绪或传输失败才重启。FastAPI 原地更新共享 Settings，ModelGateway 为每次调用创建深拷贝。PyInstaller onedir 目录作为 Tauri resource 整体分发并按目录内容验收。

**Tech Stack:** Python 3.12、FastAPI、Pydantic、pytest、Rust、Tauri 2、React、Vitest、PyInstaller onedir。

**版本控制:** 当前工作区没有 `.git`，不执行提交或 worktree 操作。用户已选择在当前会话直接实施，不使用子代理。

---

### Task 1: 后端热应用与配置快照

**Files:**
- Create: `server/tests/test_runtime_provider_switch.py`
- Modify: `server/app/services/settings_store.py`
- Modify: `server/app/api/v1/userdata.py`
- Modify: `server/app/llm/gateway.py`

- [ ] **Step 1: 写热应用失败测试**

创建测试，使用 `create_app(settings, token="review-token")` 和带 `X-CoScience-Token` 的 `httpx.AsyncClient`：

```python
async def test_provider_hot_apply_updates_full_runtime_without_persisting_secrets(tmp_path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    app = create_app(settings, token="review-token")
    payload = {
        "provider_id": "opencode-go", "mode": "live", "protocol": "openai-responses",
        "base_url": "https://opencode.ai/inference/go/openai/v1", "model": "deepseek-v4.1-flash",
        "headers": {"x-opencode-session": "resolved-session"}, "reasoning_effort": "max",
        "api_key": "canary-secret-key",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"X-CoScience-Token": "review-token"}) as http:
        response = await http.put("/api/v1/settings/provider", json=payload)
    assert response.status_code == 200, response.text
    assert "canary-secret-key" not in response.text and "resolved-session" not in response.text
    assert app.state.gateway.settings.llm_protocol == "openai-responses"
    assert app.state.gateway.settings.llm_headers == {"x-opencode-session": "resolved-session"}
    assert app.state.gateway.settings.llm_reasoning_effort == "max"
    assert app.state.gateway.settings.llm_api_key == "canary-secret-key"
    with app.state.db.session() as session:
        stored = session.get(Setting, KEY).value_json
    assert stored == {"mode": "live", "base_url": payload["base_url"], "model": payload["model"]}
    assert "canary-secret-key" not in str(stored) and "resolved-session" not in str(stored)
```

另写非法 headers/effort 的 422 测试，并断言原 Settings 不变。

- [ ] **Step 2: 写在途调用不混用配置的失败测试**

用 `ModelGateway` 和临时 SQLite 项目，monkeypatch `OpenAICompatAdapter`：构造函数保存传入 Settings 并把共享 Settings 改为 `new-model`；`complete` 捕获其 `model` 参数并返回 `AdapterResponse(content='{"ok": true}', model_id=model)`。旧实现会在构造后读取共享的新模型。

```python
assert captured["adapter_settings"].llm_model == "old-model"
assert captured["adapter_settings"].llm_api_key == "old-secret"
assert captured["request_model"] == "old-model"
```

- [ ] **Step 3: 运行 RED**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_runtime_provider_switch.py`

Expected: 热应用路由 404；配置快照测试捕获到 `new-model`。

- [ ] **Step 4: 实现完整热应用与快照**

在 `settings_store.py` 增加 `save_provider_runtime`，先规范并验证 provider、mode、protocol、base URL、model、headers、effort 和 key，再一次性更新 Settings；SQLite 仍只写 `mode/base_url/model`。在 `userdata.py` 增加 `PUT /settings/provider`，日志只写 mode 与 host。

`complete_json` 开头使用：

```python
settings = self.settings.model_copy(deep=True)
```

将该快照传给目标解析、超时和 `_request`；辅助方法增加可选 `settings` 参数以保持既有测试调用兼容。`_request` 的协议适配器、模型、headers 与 reasoning effort 均只读该快照。

- [ ] **Step 5: 运行 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_runtime_provider_switch.py tests/test_refactor_projects_settings.py tests/test_quality_llm.py`

Expected: 全部通过。

### Task 2: 桌面壳热应用与前端无刷新

**Files:**
- Modify: `apps/desktop/src-tauri/src/lib.rs`
- Modify: `apps/web/src/features/models/ModelSelector.tsx`
- Modify: `apps/web/src/features/settings/SettingsPage.tsx`
- Modify: `apps/web/tests/provider-settings.test.tsx`
- Create: `apps/web/tests/model-selector.test.tsx`

- [ ] **Step 1: 写 Rust 与前端失败测试**

Rust 测试用 `TcpListener` 接收一次 `apply_provider_runtime` 请求，断言方法、路径、握手和完整 JSON，返回 200；另一个 422 响应必须映射为拒绝而非传输失败。旧代码因函数不存在而 RED。

前端测试保存模型后断言活动标签更新、`reloadRuntime` 未调用、`window.location.reload` 未调用，按钮不再显示“重启中…”。旧实现因调用 `reloadRuntime` 而 RED。

- [ ] **Step 2: 实现 Tauri 热应用**

使用当前 `BootstrapConfig` 和 `TcpStream` 发送 `PUT /api/v1/settings/provider`。分离 `Unavailable` 与 `Rejected`：前者允许现有重启回退，后者直接显示错误。保存时只读取一次钥匙串，并将解析后的 headers 与内存 key 传给 sidecar。

- [ ] **Step 3: 实现前端局部更新**

保存成功后更新本地 providers、activeModelId，并使 `settings`/`bootstrap` 查询失效。删除模型切换路径中的 `reloadRuntime()`、`window.location.reload()` 和 600ms 定时器，文案改为热应用。

- [ ] **Step 4: 运行 GREEN**

Run: `cd apps/desktop/src-tauri && cargo test --lib && cd ../../web && pnpm test`

Expected: Rust 与前端全部通过。

### Task 3: onedir 构建、路径与目录完整性

**Files:**
- Modify: `scripts/build_release.py`
- Modify: `scripts/provenance.py`
- Modify: `scripts/verify_bundle.py`
- Modify: `scripts/manifest.py`
- Modify: `apps/desktop/src-tauri/tauri.conf.json`
- Modify: `apps/desktop/src-tauri/src/lib.rs`
- Modify: `server/tests/test_build_provenance.py`

- [ ] **Step 1: 写目录哈希与 onedir 路径失败测试**

```python
def test_directory_artifact_hash_is_location_independent_and_covers_libraries(tmp_path):
    module = _module()
    for name in ("dist", "bundled"):
        root = tmp_path / name / "coscience-sidecar"
        (root / "_internal").mkdir(parents=True)
        (root / "coscience-sidecar").write_bytes(b"launcher")
        (root / "_internal/libpython.dylib").write_bytes(b"library")
    first = module.sha256_artifact(tmp_path / "dist/coscience-sidecar")
    second = module.sha256_artifact(tmp_path / "bundled/coscience-sidecar")
    assert first == second
    (tmp_path / "bundled/coscience-sidecar/_internal/libpython.dylib").write_bytes(b"changed")
    assert module.sha256_artifact(tmp_path / "bundled/coscience-sidecar") != first
```

另断言构建脚本含 `--onedir` 且不含 `--onefile`，Tauri 和桌面壳都指向 `coscience-sidecar/coscience-sidecar`。

- [ ] **Step 2: 实现 onedir 与位置无关目录哈希**

`sha256_artifact` 对文件沿用 `sha256_file`，对目录按目录内相对路径和每个文件 SHA-256 计算整体哈希。构建、跳过阶段检查及包验收统一使用该函数。

- [ ] **Step 3: 运行 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_build_provenance.py && cd ../apps/desktop/src-tauri && cargo test --lib`

Expected: 全部通过。

### Task 4: 全量回归与真实性能验收

- [ ] **Step 1: 运行时间预算及全量测试**

Run: `cd server && .venv/bin/python -m pytest -q && cd .. && pnpm --dir apps/web test && pnpm --dir apps/web test:e2e && cd apps/desktop/src-tauri && cargo test --lib`

Expected: 全部通过。

- [ ] **Step 2: 完整重建和包内工作流**

Run: `pnpm --dir apps/web build && python3 scripts/build_release.py && python3 scripts/verify_bundle.py`

Expected: onedir 内置成功，`status=passed`、`workflow=true`。

- [ ] **Step 3: 实测最终应用**

重新打开 `.app`，记录 `/ready` 就绪时间；应用同一模型和另一可用模型时确认 sidecar PID、端口和握手不变，阅读位置不重置。检查日志无 `api_key` 或解析后的秘密。报告实测值，不把本地性能测量表述为真实供应商成功率。
