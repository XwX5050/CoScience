# CoScience 交接说明

日期：2026-12-12

## 1. 当前产品形态

CoScience 是本地优先的桌面文献研究 Agent。桌面端仅展示和使用用户配置的真实 API 模型；Mock/Replay 只用于离线自动化测试，不会作为产品供应商或缺密钥回退。

近期完成：

- 分层 PDF 解析（PDFSPEC14 / M18 / M23）：默认 `flash + txt` 走原生文本层，逐页探针路由，可疑页升级 `basic`/`standard`，旋转文档保留原路径；块新增 `block_type`，阅读器按结构渲染，旧解析继续可读。
- PDFBENCH30：新增 tiered golden、同机同进程 cold/warm `standard` vs tiered 基准和验收脚本，性能证据写入 `artifacts/parsing-benchmark.json`。
- 单篇 PDF 默认解析上限为 600 秒，整轮任务默认预算为 1800 秒；显式预算和环境变量仍可覆盖。
- sidecar 从 PyInstaller onefile 改为 onedir，先暂存构建，成功后替换正式产物。
- 模型、供应商、协议、动态请求头和思考强度通过认证 loopback 热应用，不再因保存配置而重启 sidecar 或整页刷新。
- 每次模型调用使用独立 Settings 快照，避免在途请求混用新旧配置。
- 缺密钥时保留真实配置并提示，不回退 Mock；旧 Mock 设置迁移到真实供应商。
- 多个供应商的钥匙串状态并行读取，避免按供应商数量累加等待。

## 2. 分层 PDF 解析（PDFBENCH30）

### 2.1 实现与契约

- 探针/路由/门禁：`server/app/parsing/pdf_probe.py`、`pdf_router.py`；探针只用 pypdfium2 读取文本层、图片面积、页尺寸和旋转，不加载模型；路由闭集 `native/structured/ocr/standard/rotated/unavailable`。
- 适配器：`server/app/parsing/mineru_adapter.py`；默认 `flash + txt`，结构/扫描页升级 `basic`，最后 `standard` 兜底；保留 MinerU 原生正文顺序，只允许把 `header` 移到页首、`footer`/`page_number` 移到页尾。
- 输出：`Page → Block → Evidence`；块保留 `kind`（`text`/`table`/`figure_caption`）并新增 `block_type`；字符偏移相对 `Page.text`；bbox 为 0–1 归一化、左上原点；references/acknowledgements 不进入索引，appendix/supplementary 可索引但不继承 references。
- 版本：`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-4`；旧 pdfplumber/adapter-3 结果保留可读，下一次分析/重解析按现有 supersede/Revision 机制迁移，不回填历史行。
- 持久化/阅读器：`Block.block_type` 可空列（迁移 `0008_add_block_type`）；页面 API 返回 `block_type`；前端仅对含 `block_type` 的新解析启用 furniture 隐藏、参考文献折叠和 OCR/升级徽标。旧行 `block_type=NULL` 继续走旧渲染。

### 2.2 Golden（人工核对）

`fixtures/expected/tiered_parsing_golden.json` 固化：

- P1–P6 真实开放论文；
- 合成中文双栏（左/右栏顺序与 bbox）；
- 混合扫描（P2 前 2 页文本 + 第 3 页栅格化，route `native/native/ocr`）；
- 旋转 90° 单页（route `rotated`，`text_source=mineru_rotation`）；
- legacy pdfplumber P2 基线（page/block 结构）。

golden 只记录路由/原因、`block_type`/`kind`、`reading_order`、`indexed`、`section`、`char_start`/`char_end`、3 位小数 bbox 摘要和标题/作者/DOI/年份，不记录块文本。人工核对点：

- P2 第 1/2 页左右栏不交错，header 在正文前、footer/page_number 在正文后；
- P1 第 10 页恢复 Table 2，第 11 页公式非空，References 之后 `indexed=True` 为 0；
- P4 标题含副标题；P5 第 10 页 4 个非空公式；P6 第 4/8/9/11 页恢复图片表格；
- 中文双栏、混合扫描、旋转页和 legacy P2 的结构摘要。

### 2.3 基准协议与结果

`scripts/parse_benchmark.py`：

- 同进程分别跑 tiered 与 `standard` 基线；基线把 `initial_plan()` 强制为每页 `standard/auto`，其余代码相同。
- 热进程：每变体一个进程，先丢弃 1 轮 warmup，再测 3 轮取中位数；冷进程：每篇/每变体独立新进程 1 次。
- 计时包含探针、路由、所有分档、合并、适配器修正和元数据；不含任务调度/LLM。
- 输出 `artifacts/parsing-benchmark.json`，包含每篇 cold/warm、路由分布、chunks、探针占比、正确性断言和目标判定。

实测（macOS arm64，2026-12-12，MinerU 4.2.3，`server/.venv`）：

| 文档 | 页数 | tiered warm | standard warm | warm 加速 | cold 加速 | 路由 | 质量 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| P1 | 15 | 5.01s | 11.08s | 2.21x | 1.40x | native 13 + structured 2 | partial |
| P2 | 6 | 0.71s | 5.60s | 7.85x | 6.53x | native 6 | good |
| P3 | 18 | 2.74s | 14.93s | 5.44x | 3.13x | native 18（1 页升级后保留） | partial |
| P4 | 11 | 0.71s | 6.06s | 8.57x | 7.02x | native 11 | good |
| P5 | 25 | 6.81s | 26.75s | 3.93x | 2.55x | native 23 + structured 2 | good |
| P6 | 16 | 16.47s | 50.20s | 3.05x | 2.91x | native 10 + structured 6 | good |

汇总：warm 中位加速 **4.69x**，最低 **2.21x**，native 文档中位 **7.85x**，探针开销最大 **2.21%**；cold 进程因首次 basic 模型装载，P1 为 1.40x、其余 2.55–7.02x。所有 P1–P6 的正确性断言（偏移、bbox、索引、references、Table 2/公式/图片表格）通过；P1/P3 的 `quality=partial` 来自下列门禁误报。

### 2.4 已知问题与未验证项

- P1 第 6 页 G1 文本召回 0.837（图片页误报），升级 basic+standard 未改善，`quality=partial`；已通过 `.tower` finding 上报。
- P3 第 5 页空公式门禁误报，basic/standard 未填，`quality=partial`；已通过 `.tower` finding 上报。
- P1 冷进程首次 basic 模型装载使 cold 加速 1.40x（低于 1.5x）；warm 为 2.21x。冷/热必须分开解读。
- P3 warm 2.74s 超过 “native ≤20 页 ≤2s” 目标，原因是第 5 页空公式误报触发了 basic+standard；warm 加速仍为 5.44x。
- P6 warm 16.47s 超过 15s 目标（basic 页段 3.87s + 10.89s，standard 0.75s）；按“性能未达标、功能正确”记录，不修改正确性阈值。
- P3 检索验收失败：`Participants were randomly assigned ... II-deferred (N = 24).` 被切成两个 indexed body 块，没有单条 Evidence 包含完整 expected fragment，导致 `test_regressions_round7.py::test_real_papers_are_retrievable_for_all_detail_questions` 失败（已上报 high finding）。
- 首次全量回归还出现 `test_build_provenance.py::test_sidecar_fingerprint_includes_model_files`，仅因当前工作树没有 `server/runtime/models`；软链模型后该用例通过，最终只剩 P3 检索失败。
- `unverified`：真实中文期刊双栏、100+ 页书籍/报告、旋转性能、ACL BERT 参考语料；不得用合成样本冒充。
- OpenAPI 页面响应仍是无模型 dict，`block_type` 由 `apps/web/src/api/types.ts` 维护；`artifacts/openapi.json` 是生成物且被 `.gitignore` 忽略。

### 2.5 复现命令

```bash
# golden（人工核对后重建；需要本地 MinerU 模型）
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/parse_benchmark.py --write-golden
cd server && MINERU_HOME=runtime/models/mineru .venv/bin/python -m pytest -q tests/test_tiered_parsing_golden.py tests/test_tiered_parsing_real.py

# 性能（手动/发布前；不进普通 CI）
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/parse_benchmark.py --cold --output artifacts/parsing-benchmark.json

# 真实应用解析/检索验收（Mock 重写，不代表真实模型回答质量）
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/retrieval_acceptance.py --out artifacts/retrieval-acceptance.json
```

## 3. 已验证结果

- 分层 golden：6 passed（P1–P6、中文双栏、混合扫描、旋转、legacy）。
- 后端完整回归：2072 passed，9 skipped，1 failed（失败为 P3 检索验收，详见下方）。
- 前端单元测试：47 files / 240 tests passed；`pnpm --dir apps/web build` 通过。
- Rust：未在本包重新运行（本包未改 Rust；上一轮 30 passed）。
- Chromium E2E：29 passed（真实 sidecar + Mock 模型，31.5s）。
- 真实应用检索验收：`scripts/retrieval_acceptance.py` 5/6 hit_at_12；P3 的参与者数量问题未命中，原因是句块切分，已上报 high finding。
- Ruff：通过。
- onedir 包内真实工作流：passed（沿用上一轮）。
- 最终 sidecar 直接启动实测约 0.49–0.59 秒，包含全新数据目录；旧单文件每次约 15 秒。
- 真实模型配置热应用：界面操作约 0.10 秒，接口约 8ms；操作前后 sidecar PID 不变，没有页面刷新。

这些是自动化与本地性能结果，不是真实供应商成功率证明。应用使用本地开发签名，未经 Apple 公证。

## 4. 尚未解决的问题

以下问题来自 2026-11-27 的真实项目测试记录；若后续任务已修复，应以对应任务的验收报告为准。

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

## 5. 建议处理顺序

1. **先保存违规详情**：把经过白名单和长度裁剪的 `violations` 写入失败步骤 `detail_json` 和结构化日志，不保存原始模型响应、密钥或解析后的秘密请求头。先写失败测试验证这些详情可用且不泄密。
2. **定位两篇的真实原因**：用脱敏字段错误复现问题，区分 schema、别名和 source 白名单问题，再做最小修复；保留证据和模板校验，不降低正确性门槛。
3. **为矩阵增加有界恢复**：优先考虑按维度分组或输出预算规划，复用现有证据校验与任务取消/截止时间语义。恢复轮中的再次截断必须明确失败，不能无限重试。
4. **做真实五篇回归**：全部卡片与矩阵通过后才宣称该场景修复；同时记录成功率样本，不以单次成功外推“90%以上”。

## 6. 常用验证命令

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
