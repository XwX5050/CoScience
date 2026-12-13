# CoScience 交接说明

日期：2026-12-14

## 最终验收：M47/M48/M49 整合与真实应用重解析（2026-12-14，main `dab6a2c`）

本节记录最终整合与真实应用验收。M47 最终 `4e5ec3c` 经 `f9e3d60` 合入；M49 `e055719` 经 `6c799ca` 合入；用户授权的 AGY `feat/fe-codex-shell-and-composer` `ef5c40f` 整合为 `54286b8`，经 `dab6a2c` 合入；M42/M44/M45/M46 在更早提交合入。以下数字均来自当前生成物/实测。

### G.1 启动、安全与前端整合

- M48 AGY：`ef5c40f` 整合为 `54286b8`（46 文件 + fit 回归），包含双栏 shell、模型选择、项目创建与归档、PDF 缩略图及批注；fit-width 按 computed padding 与批注 gutter 重算。前端 300 tests / 54 files、build 152 modules、Chromium E2E 35/35（独立 5174+8865，AGY 5173 保留）。
- M47：本地启动接受 `ready|degraded` 且 `database ok` + `writable=true`；Rust **49 passed**；安全脚本 **51 passed**；真实 cleanup、缺证据、空 `ps` 表均 fail-closed；异常 kill 后冻结/追踪并回收子进程。
- M49：canary consumer fixture 保留 cleanup 负例，避免测试夹具掩盖回收失败。
- 最终 `artifacts/security-canary.json`（2026-12-14T03:13:32Z）：`status=passed`、`scope=full`、`full_path_verified=true`、**15/15 legs / 69 checks / 0 problems**，`process_cleanup.remaining=[]`、`clean=true`、`app_exit_code=0`。首轮 timeout 报告 `artifacts/security-canary-timeout.json` 保留为诊断。

### G.2 最终测试

| 项目 | 结果 |
| --- | --- |
| 后端全量 | **2328 passed / 9 skipped / 0 failed**，466.87s |
| 安全相关 | **89 passed** |
| 前端单元 | **300 tests / 54 files** |
| 前端 build | 通过，**152 modules** |
| Chromium E2E | **35/35 passed（12 files）**，独立 5174+8865，AGY 5173 保留；固定快照 `artifacts/e2e-final-35.json`（start 2026-12-14T03:38:44.630Z） |
| AI runtime | typecheck 通过，**112 tests / 11 files** |
| Ruff | 通过 |
| Rust | **49 passed** |

### G.3 构建与安装

- `scripts/build_release.py` 与 `scripts/verify_bundle.py` 通过；`build_complete=true`，source fingerprint `56e16cb1…`（149 files），app **4,018,450,660 字节**；bundle 19 checks / 18 required 通过，`signed=false` 仅本地开发签名。
- `/Applications/CoScience.app` 已安装（0.1.0，`CoScience Local Development`），desktop/sidecar/runtime SHA 与 target bundle 一致：`e0ba1048…` / `1d49b5e9…` / `2f9a83dd…`。
- sidecar 超过 45s 启动阈值后仍健康（实测 `seconds_after_sidecar_start=265.504`），最终 `local_status=ready`、`ai_key_configured=true`。

### G.4 真实 19 页重解析

- 任务 `task_01M9S8X5JZNGZQH9981VVPNGA9`：`complete`。
- 新 ParseRun `pr_01M9S8X94DBK1SPAARZV1ENB9R`：`succeeded`，parser `4.2.3-adapter-6`。
- **19 页 / 286 块 / 214 active evidence**，`quality=good`、`text_layer_ratio=1.0`、`page19_author_boundaries_present=true`、`model_calls=0`。
- 旧 adapter-3 ParseRun `pr_01M8DMAT77CBM3533WF76XW046` 保留；193 条旧证据标 `superseded` 未删除；21 文献 / 44 消息 / 13 消息证据链接 / 3 疑问等旧行与 baseline 一致（`final-app-reprocess.json` 的 `preservation` 字段）。
- 详见 `artifacts/final-app-reprocess.json`、`artifacts/final-app-baseline.json`。

### G.5 最终保真聚合

- `artifacts/original-fidelity-acceptance.json`（2026-12-14T03:39:51.501999Z）：`status=passed`、`failures=[]`、9 样本、1 篇 standard 回退、`recommend_standard_fallback=false`。
- 当前公开 `artifacts/original-fidelity-check.json` `generated_at_utc=2026-12-14T02:21:30.617151Z`、7/7 ok；E2E 输入固定为 `artifacts/e2e-final-35.json`（35/35，start 2026-12-14T03:38:44.630Z；acceptance JSON `inputs.e2e`：expected 35 / skipped 0 / unexpected 0 / flaky 0）。
- 复现顺序：完整运行 `corepack pnpm --dir apps/web test:e2e` → `cp apps/web/test-results/e2e-report.json artifacts/e2e-final-35.json` → `server/.venv/bin/python scripts/fidelity_acceptance.py --e2e artifacts/e2e-final-35.json`。不要在中间运行 `playwright test --list`，它会覆盖可变报告。
- 以上结论均从生成 JSON 读取，未手写 passed。

### G.6 边界

- 未做真实供应商生成 smoke；真实供应商成功率/回答质量仍未验证。
- 桌面剪贴板/侧栏联动的独立自动化证据仍未完全采集。
- Windows 构建/运行/签名未验证；Apple Developer ID 分发签名与公证未做，`signed=false` 仅本地开发签名。
- 旧 app 备份目录已清理；数据 sqlite 备份保留（`artifacts/coscience-before-final-20261214-090435.sqlite3`）。

### G.7 已知待修：真实用户矩阵冲突

- `task_01M9S9NMX7JQRVTB5NGKK6KYBE`（2026-12-14 03:31:19）为 `partial`；matrix 阶段 `MODEL_SCHEMA_VIOLATION`，violations 为 `cells[2]`、`cells[3]` 的 `not_reported_requires_empty`，`matrix_cells=0`。
- P1/P4/P5 `claims=0`；P2/P3 虽有 5 claims 但 `status_ok=false`，摘要缺失或旧版本不可复用。需处理 `not_reported` 与正文/证据冲突、补齐/更新卡片后重跑矩阵，**不能放宽校验**。
- 截图中的 XY12HXAR 等其余失败属历史；`1VVPNGA9` 已解析成功。不得据此写成真实供应商生成已全部成功。

## 阶段：FIDELITY37 原文优先解析与阅读器验收（2026-12-14）

以下为 FIDELITY37 阶段（`e1b2f58` → `c6ac105`）的实现与验收记录；最终整合、安装与真实 19 页重解析见上一节。

FIDELITY37 阶段基线 `e1b2f58`（阶段末 `c6ac105`）；M42/M45/M46 在该阶段已独立 clean 并合入，M44 早前合入 `e6cc862`。本节数字来自本机实际运行与生成物；下一节 RELEASE31（`2f407a1`，2026-12-13）是历史里程碑，其 2019/245/29 与 security canary 15/15/67 不能用作本阶段结论。

### F.1 本轮实现

本轮按已批准的方案 A 实施：保留现有 flash→basic→standard 分层，不恢复 pdfplumber；单篇快速结果不达标时同篇 standard 回退，只有失败/回退样本达到阈值才建议全局切 standard（方案 B）。

- **原文优先阅读器**：`PdfPage` 默认 `data-view="original"`，主区由 `OriginalPdfViewer` 连续渲染 PDF.js 原文页；仅当前页 ±2 页创建 canvas/textLayer，其余按真实页尺寸和旋转占位；首次按容器宽度 fit-width（`clamp((containerWidth - 32) / pageWidth, 0.5, 3)`），之后滑块值即实际 zoom。原文页有原生 textLayer，可划词复制；证据层按 `block_id` → 规范化 quote → bbox 中心包含（`evidenceBinding.ts`）映射并高亮/回跳。解析后的结构阅读保留为“重排（辅助，非原文）”对话框；reprocess、阅读进度、`?page=`/`?evidence=` 深链接、批注、取消/重试/错误提示继续可用，旧证据批注标“基于旧解析”。
- **解析与表格恢复**：`PARSER_VERSION=4.2.3-adapter-6`（`PARSER_MAJOR=3` 不变，Evidence ID 前缀不变）。表格图注下或明显呈表格的 `image_body`/`chart_body` 转为 `table_body`；HTML 表格按 `<tr>/<td>` 还原行/列，纯文本不把空格猜成列；普通图形正文不进入索引。表格图注门控检查 `text`/`image_caption`/`chart_caption` 中的 `Table/表 N`。
- **保真门禁与标准回退**：`server/app/parsing/fidelity.py` 逐页检查正文整词/字符召回（阈值 `word_boundary >= 0.98`、`text_recall >= 0.97`）、表格字符召回（`table_recall >= 0.98`）与表格行列（不低于 expected 的 80%，列只从 HTML 单元格统计）；公式块从正文对照中剔除，不整页跳过。常规 tiered 路径的快速结果 `failed` 时同篇 `force_standard=True` 重解析一次（旋转文档保留原路径）；只有标准候选排名更好且覆盖全部 fast 失败页才替换，否则保留 fast。最终仍 `failed`/`unverified` 时抛 `PARSE_FIDELITY_FAILED`，在持久化前拒绝，不写新 ParseRun/Page/Block/Evidence；旧 succeeded run 继续供页面读取，原 PDF 与批注可用。
- **证据过滤**：`server/app/services/page_filters.py` 按封面标记、显式章节标题、`block_type`/`kind`/section 与跨页 running furniture 过滤；先在候选上过滤再按 section 轮转和配额取数。检索先有界 overfetch（`min(400, max(limit*4, 48))`，最多再取一页 offset 回填），trace 记录 `excluded_by_reason`，负向检索语义不变。
- **数字核验**：`numeric.py` 只在 evidence 侧恢复粘连测量值（如 `10,000samples`），保护 DOI/URL/UUID/哈希/版本号；模型版本只在紧邻模型名或 `version` 时按标识符跳过；整数 ≥10、带单位（含中文 `分/组/项/个/条/种/类`）或有测量上下文的数字仍为关键数字；中文数字支持 `一..十` 与组/名/人/项/条/种/类/分。`999 vs 96`、`97 vs 96` 负向用例保留。
- **核验状态与标签**：干净 `not_reported`（无 note/conflict）不再标 `needs_review`；`chat._citation_block` 保留 `citation_state`/`verification_note` 兼容字段，新增 `verification={model_note, checks, needs_review}` 与消息级 `verification_summary={needs_review_count, model_notes, deterministic_checks}`；无证据句标 `uncited`。前端 Thread 只在消息底部显示一次“N 条引用需复核”，numeric/direction 失败就地显示“数字未对上/方向冲突”，默认不显示通过徽标；Overview 的核验说明按唯一文本展示一次。

### F.2 全量回归

| 项目 | 命令 | 结果 |
| --- | --- | --- |
| 后端单元 + 集成 | `cd server && .venv/bin/python -m pytest -q` | 阶段末 `c6ac105` 当时全量运行中，未预写；`e1b2f58` 基线 **2180 passed / 9 skipped / 0 failed**（历史） |
| 前端单元 | `corepack pnpm --dir apps/web test` | **285 passed** |
| 前端类型 + 构建 | `corepack pnpm --dir apps/web build` | 通过，**149 modules** |
| AI runtime | `typecheck` + `test` | typecheck 通过；**112 tests / 11 files passed** |
| Ruff | `server/.venv/bin/python -m ruff check server/app server/tests` | 通过 |
| Rust 单测（基线） | `cd apps/desktop/src-tauri && cargo test --lib` | **43 passed / 0 failed**（`e1b2f58` 基线） |
| M45 聚焦 Rust | `cd apps/desktop/src-tauri && cargo test --lib` | **44 passed / 0 failed**（已合入 `24a6552`） |
| 浏览器 E2E | `corepack pnpm --dir apps/web test:e2e` | **32/32 passed（12 files）**，真实 sidecar + Mock 模型 |
| 打包与包内验证（`e1b2f58` 构建） | `python3 scripts/build_release.py`、`python3 scripts/verify_bundle.py` | `build_complete=true`；18 项必需 bundle checks 通过；`signed=false` 为已知未签名边界 |

`artifacts/build-provenance.json` 记录本次构建的 source fingerprint `afe99cca…` 与构建哈希；app **4,018,448,500 字节**记录在 `artifacts/bundle-verification.json`，该文件的源码/模型/双 sidecar 指纹、嵌套签名、真实 P2 409→解析→5 句摘要和 `vector_ready=true` 均通过。

E2E 阶段当时记录为 2026-12-13T17:28:15.599Z（32/32，duration 41,576.282ms）；该可变路径 `apps/web/test-results/e2e-report.json` 后来被 `--list` 覆盖，不能再作为当前聚合输入。最终固定报告为 `artifacts/e2e-final-35.json`（start 2026-12-14T03:38:44.630Z，expected 35 / skipped 0 / unexpected 0 / flaky 0，35 specs ok）。测试环境保留 AGY 5173，测试副本仅使用 API 5174 + sidecar 8865，业务断言未改。

M44 已由主控独立验收并合入 `e6cc862`：相关 **116 passed**、Ruff 通过。M42 最终 `37aaa55` 经 `eb33e0c` 合入（**110 tests**）；M45 最终 `67e0257` 经 `24a6552` 合入（retry 安全 **15/15 legs / 68 checks**、聚焦 Rust **44**）；M46 最终 `b64eb61` 经 `c6ac105` 合入（fast/standard 均 19/19、**59 项 fidelity + 190 项相邻解析测试**）。四者均已独立 clean review；这些聚焦数字不并入上面的 `e1b2f58` 全量基线。

### F.3 保真验收（生成物）

| 样本 | 命令 | 结果与产物 |
| --- | --- | --- |
| 公开 7 个 fixture（P1–P6 + `spaced_two_tables.pdf`） | `MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/original_fidelity.py --check` | **7/7 ok**，`artifacts/original-fidelity-check.json`（阶段当时 `generated_at_utc=2026-12-13T23:55:48.496181Z`；当前实际 JSON 为 2026-12-14T02:21:30.617151Z，见 G.5） |
| 私有 2 篇（一篇英文论文、一篇中文期刊） | 同上 `--document-id ... --data-dir "$HOME/Library/Application Support/com.coscience.local"` | **2/2 passed**，`artifacts/original-fidelity-private.json`；两篇 `parser_version=4.2.3-adapter-6`，仅中文期刊 `fallback=standard` |
| 聚合（公开 + 私有 + E2E + bundle） | `server/.venv/bin/python scripts/fidelity_acceptance.py --e2e artifacts/e2e-final-35.json` | **status=passed / failures=[]**；阶段当时 `artifacts/original-fidelity-acceptance.json`（`generated_at_utc=2026-12-13T23:52:30.779515Z`），9 个样本、1 篇 standard 回退、`recommend_standard_fallback=false`；最终记录见 G.5 |

按聚合 JSON 的 A→B 口径，`sample_count=9`、`standard_fallback_documents=1`、`failed_or_fallback_samples=1`，小于阈值 2，**不推荐全局默认切 standard（方案 B）**。公开报告只记录每篇 ok/sha256/failures，不记录 fallback，不能从该 JSON 推断公开样本的回退篇数。上述结论均从生成 JSON 读取，未手写 passed。

### F.4 真实旧文献重解析：阶段失败但未覆盖旧数据

以下为 FIDELITY37 阶段（`e1b2f58`）的失败记录；最终在已安装的新 app 中已成功重解析，见最终验收 G.4。

在安装的 `/Applications/CoScience.app` 中对真实旧文档 `doc_01M8DM9KYT4DW1MXGYRXTSRZC3` 执行 reprocess（任务 `task_01M9R6AP7VVFRK4SRRXY12HXAR`，2026-12-13 17:13:39Z–17:14:14Z）：任务 `failed`、错误码 `PARSE_FIDELITY_FAILED`，未写入新解析。

- 旧数据完整保留：19 页、282 个 block、193 条 active evidence、0 条批注；唯一 succeeded ParseRun 仍是 `pr_01M8DMAT77CBM3533WF76XW046`（parser `4.2.3-adapter-3`）。页面读取继续使用该旧 run，原 PDF 可读；本次没有新增 ParseRun/Page/Block/Evidence。
- 已确认根因（M46 只读复现）：19 页中 18 页通过，仅 `page_index=18` 因作者姓名与单位编号在 PDFium 源文本中无空格，MinerU 输出为带空格形式；`_missing_examples` 按 set token 成员判断，把源侧粘连 token 当作缺失，触发 `text_loss`。该页快速候选 `text_recall` 与 `word_boundary` 均为 1.0（标准候选 `text_recall=0.9977`），正文完整；修复前 fast 与 force_standard 均在同一页失败，标准候选未覆盖 fast 失败页，未替换 fast。**不是 PDF.js 排版错误，也不是正文缺失。**
- 旧失败脱敏证据：`artifacts/reprocess-fidelity-before-author-fix.json`（`failed_pages=[18]`、`reason_counts={"text_loss":1}`、score 0.9474、elapsed 18.086s）与 live DB 中的旧 `PARSE_FIDELITY_FAILED` task。当前 `artifacts/reprocess-fidelity-diagnostic.json` 已是 M46 通过报告（`status=passed`、score 1.0、`failed_pages=[]`、2.731s、quality good），不能再当作旧失败报告引用。
- M46 最终 `b64eb61` 已由 `c6ac105` 合入；`artifacts/reprocess-fidelity-both-candidates.json` 显示真实 19 页 fast **2.304s / 19 页 passed / score 1.0**、forced standard **18.176s / 19 页 passed / score 1.0**，`database_unchanged=true`；**59 项 fidelity + 190 项相邻解析测试 passed**；DB 仍为 19 页/282 块/193 证据/0 批注、1 个 succeeded ParseRun，parser 版本未变。M44 已合入 `e6cc862`（相关 116 passed / Ruff 通过），新失败会持久化 `failed_pages`/`reason_counts`；但这条既有 task step 仍只有 `status/stage/attempts`，不会回填。**已安装 `.app` 仍是 `e1b2f58` 构建，M44/M45/M46 后续改动尚未重装；在重新构建/安装并用安装包再次实测通过前，不宣称该文献已成功重解析或旧库迁移完成。**

### F.5 已安装应用实测

- `/Applications/CoScience.app` 已安装（`CFBundleShortVersionString=0.1.0`，本地开发签名 `CoScience Local Development`）；包内 `coscience-sidecar` 与 `coscience-ai-runtime` 的 sha256 分别为 `bc98577c…`/`5e7adf1b…`，与 `dist-sidecar`/`dist-ai` 一致，确认安装的是 FIDELITY37 的 `e1b2f58` 构建。
- 实测：PDF 原文页原生文字可选区复制；点击证据可回到对应页并显示 bbox 高亮；初始 fit-width 非 1 且与容器宽度一致；缩放、翻页、重排（辅助，非原文）对话框可用。
- 浏览器 E2E 32/32 覆盖原文默认视图、textLayer >20 span、复制非空、缩放宽度变化、证据高亮、重排抽屉、进度与批注；五张截图在 `artifacts/reader-qa/`（original/zoomed/selection/evidence/reflow）。
- 仍属边界：当前安装包为本轮 FIDELITY37 构建（`e1b2f58` 源码，见 `artifacts/build-provenance.json`）；M44/M45/M46 后续改动尚未进入该安装包，需重新构建/安装后验证，真实旧文献在安装应用中的成功重解析仍未验证。桌面 WKWebView 内的复制/侧栏联动的独立自动化证据未采集；真实供应商 smoke 未执行；Windows 构建/运行/签名与 Apple Developer ID 签名/公证未验证。

### F.6 可复现验收命令与产物

```bash
# 公开 7 个 fixture（默认 --check；不写 golden）
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/original_fidelity.py --check

# 私有 2 篇：从真实库 documents.stored_path 只读解析
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/original_fidelity.py \
  --data-dir "$HOME/Library/Application Support/com.coscience.local" \
  --document-id doc_01M87AX404R85P3ETCNZAYWC8R \
  --document-id doc_01M89MGCB98BSENHMM4AQYWY2H

# 全量 E2E（生成可变 JSON；随后复制为固定快照）
corepack pnpm --dir apps/web test:e2e
cp apps/web/test-results/e2e-report.json artifacts/e2e-final-35.json

# M42 聚合（固定 35/35 快照；避免 --list 覆盖）
server/.venv/bin/python scripts/fidelity_acceptance.py --e2e artifacts/e2e-final-35.json
```

- 聚合输入：`artifacts/original-fidelity-check.json`、`artifacts/original-fidelity-private.json`、`artifacts/e2e-final-35.json`、`artifacts/bundle-verification.json`。
- 聚合输出：`artifacts/original-fidelity-acceptance.json`，阶段当时于 2026-12-13T23:52:30.779515Z 生成（当前最终为 2026-12-14T03:39:51.501999Z，见 G.5），`status=passed`、`failures=[]`、9 个样本、1 篇 standard 回退、`recommend_standard_fallback=false`。上面的命令即该产物生成入口，可重跑复核。
- 注意：`apps/web/test-results/e2e-report.json` 是可变路径；2026-12-13T17:28:15.599Z 的 32/32 仅作阶段历史，后来已被 `--list` 覆盖，不能直接作为当前聚合输入。最终固定快照为 `artifacts/e2e-final-35.json`（35/35，start 2026-12-14T03:38:44.630Z）；复现时必须先完整跑 `test:e2e`，立即复制到该固定文件，再运行带 `--e2e` 的聚合命令，避免中间 `--list`。

### F.7 本轮未完成与边界

- **合入与独立审查**：M42 最终 `37aaa55` 经 `eb33e0c` 合入（110 tests，聚合 passed）；M45 最终 `67e0257` 经 `24a6552` 合入（retry 15/15/68、聚焦 Rust 44）；M46 最终 `b64eb61` 经 `c6ac105` 合入（fast/standard 19/19、59+190 tests）；M44 已合入 `e6cc862`（116 tests）。四者均已独立 clean review。
- **安全诊断历史**：首轮 `artifacts/security-canary.json` 的 `failed/partial` 由 stale debug QA 二进制缺 canary harness、且 `single_instance` 先于 setup 引起（`switched_b` 420s 超时）；修复后的 retry 报告 `artifacts/security-canary-retry.json` 为 passed/full/15 legs/68 checks/0 problems。RELEASE31 的 15/15/67 是历史结果。
- **早期复审配额**：agent-122 曾因默认复审模型 5 小时额度用尽未启动；配额恢复后已完成独立 review（M42/M45/M46 均 clean），当前不再等待 DeepSeek 许可。
- **未验证边界**：阶段末 `c6ac105` 的后端全量当时仍在运行，未预写通过数；阶段安装包 `/Applications/CoScience.app` 为 `e1b2f58` 构建，M44/M45/M46 后续改动当时未重装，真实旧文献重解析当时未验证；桌面复制/侧栏联动、真实供应商 smoke、Windows、Apple 分发签名/公证、DMG 干净机安装仍未验证。

## 0. 历史里程碑：RELEASE31 最终构建与验收（2026-12-13）

以下为 2026-12-13 RELEASE31 的历史记录，保留当时数字；当前版本与验收见上一节 FIDELITY37。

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

最终状态（2026-12-14，main `dab6a2c`）：默认原文阅读（PDF.js 原始页、fit-width、原生 textLayer、证据 bbox 高亮、重排辅助对话框），并已整合 AGY 双栏 shell、模型选择、项目创建/归档、PDF 缩略图与批注；解析器 `4.2.3-adapter-6`。`/Applications/CoScience.app` 已安装，且已用真实旧文献完成 19 页 adapter-6 重解析（旧 adapter-3 解析与 193 条旧证据保留，193 条标 superseded）。RELEASE31 及更早的数字保留为历史记录，不与最终验收混用。

近期完成：

- 最终整合（M47/M48/M49）：启动接受 `ready|degraded` + database ok/writable；cleanup/缺证据/空 `ps` fail-closed；AGY 双栏 shell、模型选择、项目创建/归档、PDF 缩略图与批注；最终 canary 15/15 legs、69 checks、0 problems、`process_cleanup.remaining=[]`。
- 真实应用重解析：`task_01M9S8X5JZNGZQH9981VVPNGA9` complete；adapter-6 ParseRun `pr_01M9S8X94DBK1SPAARZV1ENB9R` succeeded；19 页/286 块/214 active evidence，quality good、text ratio 1、page19 作者单位编号边界保留、model_calls=0。
- 原文优先阅读（FIDELITY37）：默认 PDF.js 原文页、fit-width、原生 textLayer 选区/复制、证据 `block_id`/quote/bbox 回跳、重排辅助对话框；保留 reprocess、进度、深链接、批注与取消/重试。
- 解析保真（FIDELITY37）：图片内表格恢复、表格图注门控、逐页正文/表格/结构门禁与 fast 失败后的 standard 回退；最终失败抛 `PARSE_FIDELITY_FAILED` 且不写新解析。
- 分层 PDF 解析（PDFSPEC14 / M18 / M23）：默认 `flash + txt` 走原生文本层，逐页探针路由，可疑页升级 `basic`/`standard`，旋转文档保留原路径；块新增 `block_type`，阅读器按结构渲染，旧解析继续可读。
- PDFBENCH30：新增 tiered golden、同机同进程 cold/warm `standard` vs tiered 基准和验收脚本，性能证据写入 `artifacts/parsing-benchmark.json`。
- 单篇 PDF 默认解析上限为 600 秒，整轮任务默认预算为 1800 秒；显式预算和环境变量仍可覆盖。
- sidecar 从 PyInstaller onefile 改为 onedir，先暂存构建，成功后替换正式产物。
- 模型、供应商、协议、动态请求头和思考强度通过认证 loopback 热应用，不再因保存配置而重启 sidecar 或整页刷新。
- 每次模型调用使用独立 Settings 快照，避免在途请求混用新旧配置。
- 缺密钥时保留真实配置并提示，不回退 Mock；旧 Mock 设置迁移到真实供应商。
- 多个供应商的钥匙串状态并行读取，避免按供应商数量累加等待。

## 2. 分层 PDF 解析（PDFBENCH30 历史基准）

本节记录 PDFBENCH30/M38 的分层解析与基准；性能数字是 adapter-5 时代的历史测量，当前解析器为 adapter-6，FIDELITY37 保真验收见顶部最新节。

### 2.1 实现与契约

- 探针/路由/门禁：`server/app/parsing/pdf_probe.py`、`pdf_router.py`；探针只用 pypdfium2 读取文本层、图片面积、页尺寸和旋转，不加载模型；路由闭集 `native/structured/ocr/standard/rotated/unavailable`。
- 适配器：`server/app/parsing/mineru_adapter.py`；默认 `flash + txt`，结构/扫描页升级 `basic`，最后 `standard` 兜底；保留 MinerU 原生正文顺序，只允许把 `header` 移到页首、`footer`/`page_number` 移到页尾。
- 输出：`Page → Block → Evidence`；块保留 `kind`（`text`/`table`/`figure_caption`）并新增 `block_type`；字符偏移相对 `Page.text`；bbox 为 0–1 归一化、左上原点；references/acknowledgements 不进入索引，appendix/supplementary 可索引但不继承 references。
- 版本：`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-6`（FIDELITY37 提升；相对 adapter-5 增加图片内表格保留、表格图注门控与保真回退；major 不变，Evidence ID 前缀不变）。adapter-5 是 PDFBENCH30/RELEASE31 的历史版本。旧 pdfplumber/adapter-3/adapter-4 结果保留可读，普通 analyze 因 parser version 不匹配不会复用旧 ParseRun，会重新解析并按现有 supersede/Revision 机制迁移，不回填历史行。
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

# FIDELITY37 原文保真（公开；默认 --check，不写 golden）
MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/original_fidelity.py --check

# FIDELITY37 聚合（固定 35/35 快照；M42 最终 37aaa55 已合入 eb33e0c）
server/.venv/bin/python scripts/fidelity_acceptance.py --e2e artifacts/e2e-final-35.json
```

## 3. 已验证结果

以下为 PDFBENCH30/M38 阶段（2026-12-13）的历史结果，不是 FIDELITY37 本轮全量数字；本轮见顶部最新节。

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
