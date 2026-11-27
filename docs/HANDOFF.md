# CoScience 交接说明

日期：2026-11-27

## 1. 当前产品形态

CoScience 是本地优先的桌面文献研究 Agent。桌面端仅展示和使用用户配置的真实 API 模型；Mock/Replay 只用于离线自动化测试，不会作为产品供应商或缺密钥回退。

近期完成：

- 单篇 PDF 默认解析上限为 600 秒，整轮任务默认预算为 1800 秒；显式预算和环境变量仍可覆盖。
- sidecar 从 PyInstaller onefile 改为 onedir，先暂存构建，成功后替换正式产物。
- 模型、供应商、协议、动态请求头和思考强度通过认证 loopback 热应用，不再因保存配置而重启 sidecar 或整页刷新。
- 每次模型调用使用独立 Settings 快照，避免在途请求混用新旧配置。
- 缺密钥时保留真实配置并提示，不回退 Mock；旧 Mock 设置迁移到真实供应商。
- 多个供应商的钥匙串状态并行读取，避免按供应商数量累加等待。

## 2. 已验证结果

- 后端完整回归：1134 passed。
- 前端：165 passed。
- Rust：30 passed。
- Chromium E2E：29 passed，包含连续滚动阅读与 PDF/AI 切换。
- Ruff：通过。
- onedir 包内真实工作流：passed。
- 最终 sidecar 直接启动实测约 0.49–0.59 秒，包含全新数据目录；旧单文件每次约 15 秒。
- 真实模型配置热应用：界面操作约 0.10 秒，接口约 8ms；操作前后 sidecar PID 不变，没有页面刷新。

这些是自动化与本地性能结果，不是真实供应商成功率证明。应用使用本地开发签名，未经 Apple 公证。

## 3. 尚未解决的问题

### P0：两篇论文在模板字段校验阶段失败

第三次真实项目测试包含五篇论文。P4《基于内容的遥感图像变化信息检索概念模型设计》和 P5《我国叶面积指数卫星遥感产品生产及验证》均满足：

- `parse` 阶段成功，PDF 质量为 `good`。
- 模型 HTTP 调用成功返回，JSON 可以解析。
- `card` 阶段因 `MODEL_SCHEMA_VIOLATION` 被拒绝写入，因此界面显示只有 3/5 篇完成精读。

当前模板包含 8 个 `body` 字段。可能原因包括模板外字段、字段类型错误、未知证据别名或证据来源不匹配，但现有证据不足以确定具体是哪一种，不能据此放宽校验。

相关代码：

- `server/app/services/paper_cards.py` 中的 `clean_template_phase_entries` 与 `_merge_template_fields`。
- `server/app/services/tasks.py` 中卡片失败记录路径。

### P0：详细违规信息没有持久化

两次失败只留下通用消息“模板字段提取校验失败，已拒绝写入”。`task_steps.detail_json` 为 `{}`，日志 `task.card_failed` 也只有错误码；异常中已有的 `detail.violations` 没有被记录。

因此，当前无法从历史记录判断具体是哪个字段、哪种结构或哪个证据别名触发拒绝。下一步必须先用脱敏后的违规详情补充可观测性，再针对真实原因修复，不能靠重试猜原因。

### P1：矩阵生成达到输出上限且没有恢复路径

同一轮任务的矩阵阶段另有 `MODEL_OUTPUT_TRUNCATED`：输出恰好达到 4000 tokens。论文卡片已有首轮截断后的分组恢复，但矩阵调用直接向 `ModelGateway.complete_json` 请求完整结果，没有相应的分组或有界恢复。

相关代码：`server/app/services/matrices.py` 中 `generate_matrix` 的模型调用路径。

顶部的 `VERIFICATION_FAILED` 是上述卡片与矩阵失败导致的验收结果，不是 PDF 解析失败。

## 4. 建议处理顺序

1. **先保存违规详情**：把经过白名单和长度裁剪的 `violations` 写入失败步骤 `detail_json` 和结构化日志，不保存原始模型响应、密钥或解析后的秘密请求头。先写失败测试验证这些详情可用且不泄密。
2. **定位两篇的真实原因**：用脱敏字段错误复现问题，区分 schema、别名和 source 白名单问题，再做最小修复；保留证据和模板校验，不降低正确性门槛。
3. **为矩阵增加有界恢复**：优先考虑按维度分组或输出预算规划，复用现有证据校验与任务取消/截止时间语义。恢复轮中的再次截断必须明确失败，不能无限重试。
4. **做真实五篇回归**：全部卡片与矩阵通过后才宣称该场景修复；同时记录成功率样本，不以单次成功外推“90%以上”。

## 5. 常用验证命令

```bash
cd server && .venv/bin/python -m pytest -q
cd .. && server/.venv/bin/python -m ruff check server/app server/tests
corepack pnpm --dir apps/web test
corepack pnpm --dir apps/web build
corepack pnpm --dir apps/web test:e2e
cd apps/desktop/src-tauri && cargo test --lib
cd ../../.. && python3 scripts/build_release.py
python3 scripts/verify_bundle.py
```

构建产物、模型权重、用户项目数据、钥匙串内容、日志和本地设置不得提交到公开仓库。
