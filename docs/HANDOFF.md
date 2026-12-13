# CoScience 交接说明

日期：2026-12-13

## 0. RELEASE31 最终构建与验收（2026-12-13）

在集成后的 main 顶端 `2f407a1`（M29 旧 AI 内核删除 + PERF32 P6 性能收官）执行完整构建与真实应用验收。本节数字全部来自本工作树 2026-12-13 的实际运行；原始日志、manifest、canary 与产物摘要见 `artifacts/`。

### 0.1 集成测试

| 项目 | 命令 | 结果 |
| --- | --- | --- |
| 后端静态检查 | `server/.venv/bin/python -m ruff check server/app server/tests` | 0 问题 |
| 后端单元 + 集成 | `cd server && .venv/bin/python -m pytest -q` | **2028 collected / 2019 passed / 9 skipped / 0 failed**，443.65s |
| 前端单元 | `corepack pnpm --dir apps/web test` | **47 files / 245 passed**，15.5s |
| 前端类型 + 构建 | `corepack pnpm --dir apps/web build` | tsc + vite 通过，141 modules |
| AI runtime 类型 | `corepack pnpm --dir apps/ai-runtime typecheck` | 通过 |
| AI runtime 契约 | `corepack pnpm --dir apps/ai-runtime test` | **112 passed / 11 files / 0 failed** |
| Rust 单测 | `cd apps/desktop/src-tauri && cargo test --lib` | **43 passed / 0 failed** |
| Rust 编译 | `cd apps/desktop/src-tauri && cargo check` | 通过 |
| 浏览器 E2E | `corepack pnpm --dir apps/web test:e2e` | **29 passed**（31.7s，真实 sidecar + Mock 模型） |

### 0.2 构建产物与签名

构建顺序为 AI runtime → sidecar → `.app`。等价的单命令是 `python3 scripts/build_release.py`；本轮为把 runtime / sidecar / app 三个阶段分别记录进 manifest，按相同顺序调用其阶段函数（`build_ai_runtime.py`、`build_release.build_sidecar()`、`sign_ai_runtime_dist()` + `build_release.build_app()` + `write_provenance()`），构建记录由同一 `write_provenance` 生成。

| 产物 | 结果 |
| --- | --- |
| AI runtime | `0.2.0` / protocol `1` / Bun `1.3.14` / `bun-darwin-arm64`；未签名 sha256 `6b8418d4…`，嵌套签名后二进制 `9c7fa66c…`，目录哈希 `4d4f14ce…` |
| sidecar（onedir） | 3.1G；目录哈希 `aa6f26d0…` |
| `CoScience.app` | 4,017,800,675 字节（约 3.8G）；GUI sha256 `ee618a37…`；内置 sidecar 目录哈希 `aa6f26d0…`、内置 runtime 目录哈希 `4d4f14ce…`，均与 dist 产物一致 |
| 构建记录 | `artifacts/build-provenance.json`：源码指纹 `3d6165c1…`（146 文件）、模型资产 85 文件哈希 `4eecf993…`、`build_complete=true` |
| 签名 | app 与嵌套 AI runtime 的 `codesign --verify --strict` 均通过，authority 同为 `CoScience Local Development`（本地开发签名，非 Apple Developer ID） |

### 0.3 包内真实工作流（`scripts/verify_bundle.py`）

全部非分发检查通过：

- 源码指纹、模型资产、dist 与 `.app` 内 sidecar/runtime 哈希一致；构建记录可复核。
- 嵌套 AI runtime 签名验证通过且 authority 与 app 相同；runtime `--self-check` 通过，loopback 配置安装、密钥/header 脱敏、admin token 隔离与日志无 canary 均通过。
- 随包 sidecar `/ready` 通过；真实 P2 论文：解析前页面 `409 NOT_PARSED` → 解析后页面 `200` 且含正文 → 任务 `complete` → 5 句摘要 → `vector_ready=true`。
- PyInstaller 子进程参数由 `freeze_support` 接管，无 `unrecognized arguments`。
- `signed=false` 表示未做 Apple 分发签名与公证，属于本轮明确的未验证边界。

### 0.4 真实应用场景

**Security canary**（`scripts/security_canary.py`，真实 Tauri 二进制 + 真实 Python 子进程环境 + dist runtime）：

- **15/15 required legs、67 checks、`status=passed`、`full_path_verified=true`、0 problems**。
- 覆盖：preflight；Tauri 启动/设置持久化/系统钥匙串；provider A→B→A 双向热切换；chat；paper card；matrix；materials；report；turn/task 取消；Python 崩溃恢复；runtime 崩溃重启；事件写入；Markdown/CSV/JSON 导出；SQLite/WAL/设置/日志/导出/artifacts 持久面扫描；真实 Python/runtime 子进程环境扫描。
- 两个 canary 密钥与 header 未出现在任何持久化面或子进程环境；canary 结束后钥匙串条目已清理。

**真实 `.app` WKWebView QA**：

- 初始未解析：canvas 734×949、非空白像素 70483，`hasNotParsed=true`、`hasBlocks=false`、无渲染错误。
- 自动点击“解析该文献”后：`hasNotParsed=false`、`hasBlocks=true`，canvas 734×949、非空白像素 30420、无渲染错误。
- 结果写入 `artifacts/desktop-qa.json`，`scripts/verify_desktop_qa.py` 全部检查 passed。

聊天、PDF 解析、卡片/矩阵分析、模型设置热切换、取消与重启场景均由 security canary 经真实桌面路径执行；PDF 自动刷新由上面的 WKWebView QA 单独取证。

### 0.5 检索与基准

- 关键词检索：**6/6 hit_at_12**，P1–P6 排名 1/3/5/2/1/9；Mock 查询重写，不代表真实模型回答质量。
- 可选向量：`COSCIENCE_VECTOR_SEARCH=1` 同样 **6/6**，6 个问题 `vector_ready=true`，排名同上。
- Mock 基准：3 轮总耗时 1.212s / 1.199s / 1.179s（中位 1.199s），每轮 48 矩阵单元格、40 次模型调用、任务 `complete`；合成语料 + Mock，不代表真实论文或真实模型性能。
- live 基准安全闸门：拒绝 Mock 端点，exit 2，`real_model_verified=false`。

### 0.6 清单与日志校验

- `artifacts/manifest.json`：**status=passed**，38 items，missing/failed 均为空。
- `artifacts/log-verification.json`：37 条原始记录 / **96 项校验 / 0 问题**，security canary 为全路径通过，密钥 canary 0。
- 历史红基线：在 PERF32 修复前提交 `3a2737d` 上运行本轮新增的 PERF32 回归测试，因缺少 `arbitrate_visual_sample` 在收集阶段失败（exit 2），记录为 `regression-tests-initial`。

### 0.7 未验证边界（不得外推）

- **Windows**：未构建、未运行、未生成安装包、未签名；本机为 macOS arm64，不能验证 Windows 执行或安装。不得声称 Windows 已完成。
- **Apple 分发签名 / 公证**：仅使用本地开发签名 `CoScience Local Development`，未做 Apple Developer ID 签名与公证，不能分发给外部用户。
- **DMG**：未生成；未在干净机器上安装验证。
- **真实供应商与真实模型**：无真实 API 密钥，未做真实模型 smoke，真实供应商成功率与回答质量 unverified；Mock/Replay 只用于自动化。
- **300 秒真实授权论文性能承诺**：未验证；本轮检索与基准使用开放论文/合成语料与 Mock。
- **GUI 全流程自动化**：security canary 驱动真实 Tauri 路径但窗口隐藏；QA probe 覆盖 PDF 渲染与解析自动刷新，不是人工点击级全 UI 脚本。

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
- 版本：`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-5`（2026-12-13 因 G2 仲裁行为变化提升；major 不变，Evidence ID 前缀不变）；旧 pdfplumber/adapter-3/adapter-4 结果保留可读，普通 analyze 因 parser version 不匹配不会复用旧 ParseRun，会重新解析并按现有 supersede/Revision 机制迁移，不回填历史行。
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
- P3 第 5 页参与者分组句完整落在单个 `indexed` body 块（flash 把续行误判为空公式，`basic` 恢复），`quality=good`；
- P4 标题含副标题；P5 第 10 页 4 个非空公式；P6 第 4/8/9/11 页恢复图片表格；
- 中文双栏、混合扫描、旋转页和 legacy P2 的结构摘要。

### 2.3 基准协议与结果

`scripts/parse_benchmark.py`：

- 同进程分别跑 tiered 与 `standard` 基线；基线把 `initial_plan()` 强制为每页 `standard/auto`，其余代码相同。
- 热进程：每变体一个进程，先丢弃 1 轮 warmup，再测 3 轮取中位数；冷进程：每篇/每变体独立新进程 1 次。
- 计时包含探针、路由、所有分档、合并、适配器修正和元数据；不含任务调度/LLM。
- 正确性断言包含“同一 tier/parse_mode 不得重复解析同一页”，防止 G4b 样本页或回退批次重复解析。
- 输出 `artifacts/parsing-benchmark.json`，包含每篇 cold/warm、路由分布、chunks、探针占比、正确性断言和目标判定。

实测（macOS arm64，2026-12-13，MinerU 4.2.3，`server/.venv`）：

| 文档 | 页数 | tiered warm | standard warm | warm 加速 | cold 加速 | 路由 | 质量 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| P1 | 15 | 4.75s | 10.33s | 2.17x | 1.35x | native 13 + structured 2 | partial |
| P2 | 6 | 0.69s | 5.32s | 7.67x | 6.43x | native 6 | good |
| P3 | 18 | 1.92s | 13.94s | 7.27x | 3.75x | native 17 + structured 1 | good |
| P4 | 11 | 0.68s | 5.76s | 8.42x | 6.95x | native 11 | good |
| P5 | 25 | 6.51s | 24.45s | 3.75x | 2.47x | native 23 + structured 2 | good |
| P6 | 16 | 14.36s | 46.75s | 3.26x | 2.88x | native 10 + structured 6 | good |

汇总：warm 中位加速 **5.51x**，最低 **2.17x**，native 文档中位 **8.04x**，探针开销最大 **1.96%**；cold 进程因首次 basic 模型装载，P1 为 1.35x、其余 2.47–6.95x（P6 2.88x）。所有 P1–P6 的正确性断言（偏移、bbox、索引、references、Table 2/公式/图片表格/P3 单块参与者句）通过；P1 的 `quality=partial` 来自下列 G1 门禁误报。P3 含 1 个 `structured` 页，因此不计入 benchmark 的“全 native”集合；其 1.92s 低于 spec 对 P3 的 ≤3.0s 目标。P6 warm **14.36s ≤ 15s**，benchmark 目标列表全部通过。

本轮 PERF32 定位到 P6 的两处无效开销：G4b 样本固定先解析 2 页，且样本批次中“无表格收益”的页被记为 `escalation_failed`，又触发一次 0.7–1.2s 的 standard 回退。现在样本页按页序逐个校准、首个确认页即停止，未解析的样本页并入同一 basic 批次（P6 为 1 页样本 + 6 页批量，共 7 个大图页且不重复解析）；只有 `visual_sample_table` 触发、无页面门禁的页在没有表格收益时按 `kept_lower` 保留 flash，不再进入 standard。P6 warm 分块从 `flash 0.92s + basic 2 页 4.78s + basic 5 页 10.93s + standard 0.71s` 变为 `flash 0.79s + basic 1 页 1.88s + basic 6 页 11.39s`，中位 **17.61s → 14.36s**；表格、引用、路由、bbox 与质量不变。

### 2.4 已知问题与未验证项

- P1 第 6 页 G1 文本召回 0.837（图片页误报），升级 basic+standard 未改善，`quality=partial`；已通过 `.tower` finding 上报。
- P3 第 5 页原先是 flash 把参与者分组续行误判为 `equation` 且 `content` 为空；G2 触发后 `basic` 已把该行恢复为正文，但旧仲裁只认可“非空公式数/公式字符增加”，把这次恢复判为 `escalation_failed` 并回退到丢字的 flash。现已在 G2 仲裁中增加“升级后无空公式且页面内容增加”的判定：`basic` 结果被接受，第 5 页恢复完整句 `Participants were randomly assigned ... II-deferred (N = 24).` 且该句位于单个 `indexed` body 块，`quality` 由 `partial` 变为 `good`，golden 仅此页发生变化。
- P1 冷进程首次 basic 模型装载使 cold 加速 1.35x（低于 1.5x）；warm 为 2.17x。冷/热必须分开解读。
- P3 本次重跑 warm **1.92s**，低于 spec 对 P3 的 ≤3.0s 目标；它含 1 个 `structured` 页，不计入 benchmark 的“全 native”集合。P3 warm 加速 7.27x，满足 P2/P3 ≥5x。
- P6 warm **14.36s（≤15s）**：G4b 样本改为按页序逐个校准、首个确认页即停止，剩余样本页并入同一 basic 批次；无表格收益的视觉样本页不再触发无效 standard 回退。7 个大图页仍全部升级 basic，图片表格（第 4/8/9/11 页）、参考文献不索引、路由和 bbox 不变。样本页单独解析使 P6 第 4 页 header 的 OCR 合并从 `PLOS.one` 变为 `PLOS. one`（多 1 个空格，header 不索引），golden 已按此重建（仅该页 `text_length`/字符偏移和生成时间变化）。
- P3 检索验收：修复前 `test_regressions_round7.py::test_real_papers_are_retrievable_for_all_detail_questions` 因第 5 页正文丢失而未命中；修复后该用例通过，`scripts/retrieval_acceptance.py` 为 **6/6 hit_at_12**（P3 排名第 5），见 §3。
- `scripts/retrieval_acceptance.py` 增加了与 `server/tests/conftest.py` 相同的 `NO_PROXY=127.0.0.1,localhost` 回环绕过；否则本机系统 HTTP 代理会把 sidecar 请求变成 502 空响应。
- 首次全量回归还出现 `test_build_provenance.py::test_sidecar_fingerprint_includes_model_files`，仅因当前工作树没有 `server/runtime/models`；软链模型后该用例通过。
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
- 版本迁移：`PARSER_VERSION=4.2.3-adapter-5`（G2 仲裁行为变化；major 保持 3）；新增回归验证紧邻的 adapter-4 `ParseRun`/`Evidence` 不再被普通 analyze 复用，而是重新解析（`test_refactor_tasks.py::test_immediately_previous_parser_run_is_not_reused_on_next_analyze`）。
- 性能（本轮重建，`--cold`）：warm 中位 **5.51x**、最低 **2.17x**、native 中位 **8.04x**、探针最大 **1.96%**；P6 warm **14.36s / 3.26x**（≤15s 目标，分块 1 页样本 + 6 页批量，无 standard 回退），P3 warm **1.92s / 7.27x** 且 `quality=good`；benchmark 目标 6/6 passed，正确性断言全部通过；P1 cold **1.35x** 单独记录（首次 basic 模型装载）。
- 后端完整回归：**2123 passed，9 skipped，0 failed**（含新增的 visual-sample 仲裁单元测试与 P6 分块回归）。
- 前端单元测试：47 files / **245 tests passed**；`pnpm --dir apps/web build` 通过。
- Rust：未在本包重新运行（本包未改 Rust；上一轮 30 passed）。
- Chromium E2E：29 passed（真实 sidecar + Mock 模型，30.9s）。
- 真实应用检索验收：`scripts/retrieval_acceptance.py` **6/6 hit_at_12**（P3 排名第 5、P6 排名第 9）；`test_regressions_round7.py::test_real_papers_are_retrievable_for_all_detail_questions` 通过。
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
