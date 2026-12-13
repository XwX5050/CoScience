# CoScience

单用户、本地优先的桌面文献研究 Agent。以文献项目为单位导入 PDF，用对话驱动本地工具完成精读、跨文献比较、证据问答、研究材料提炼、用户主导的理解诊断与按需精读报告。

- **首屏是对话**：冷启动只显示首页与输入框，不先展示摘要、矩阵或指标。
- **本地处理**：PDF 解析、证据锚定、全文检索、任务调度、缓存、笔记与日志都在本机。
- **云端边界**：云端只做模型推理；产品端仅使用用户配置的真实 API 模型，Mock/Replay 仅用于自动化测试。
- **模型不碰引用**：模型只能返回本次调用白名单内的证据别名（E1…），页码与原文由本地证据库渲染；模型输出的 `quote/page/url` 一律被剥离并记违规。

> 当前验证状态（2026-12-14 最终验收，main `dab6a2c`）：后端 **2328 passed / 9 skipped / 0 failed**（466.87s；安全相关 89 passed）、前端 **300 tests / 54 files** 且 build **152 modules**、AI runtime typecheck + **112 tests / 11 files**、Ruff 通过、Rust **49 passed**、Chromium E2E **35/35**（固定快照 `artifacts/e2e-final-35.json`；独立 5174+8865，AGY 5173 保留）；安全 canary **15/15 legs / 69 checks / 0 problems / `process_cleanup.remaining=[]`**；保真聚合 **passed / failures=[]**（9 样本、1 篇 standard 回退、不推荐 B），真实 19 页重解析 **complete**（adapter-6，19 页/286 块/214 active evidence，quality good，`model_calls=0`）。`/Applications/CoScience.app` 已安装，desktop/sidecar/runtime SHA 与 target bundle 一致；**仅本地开发签名、未公证**。**未做真实供应商生成 smoke；桌面剪贴板/侧栏联动、Windows、Apple 分发签名/公证仍未完全验证。** 详见 `docs/HANDOFF.md` 最终验收节。
>
> M47 `4e5ec3c`/merge `f9e3d60`、M49 `e055719`/merge `6c799ca`、M48 AGY `ef5c40f`→`54286b8`/merge `dab6a2c` 均已合入；M44/M42/M45/M46 在更早提交合入。

## 1. 目录

```text
apps/web                 React + TypeScript + Vite 前端（对话首页 / 工作区 / PDF.js 原文阅读器）
apps/desktop/src-tauri   Tauri 2 桌面壳（sidecar 生命周期、握手 token、钥匙串）
server                   FastAPI + SQLAlchemy + SQLite(WAL/FTS5) sidecar
  app/api/v1             域路由按资源拆分；router.py 汇总，common.py 共享依赖与 payload
                         projects（项目/导入/分析/矩阵）、documents（阅读/进度/批注/报告）、
                         evidence（检索/核验）、conversations（会话/消息/turn）、
                         userdata（疑问/笔记/设置）、tasks（任务/导出/SSE）、materials、
                         templates、tags、merge
  app/services           领域服务；兼容入口保留旧导入路径：
                         projects、documents（导入/生命周期）→ documents_query / documents_persist
                         paper_cards、matrices、analysis / analysis_shared
                         materials（facade）→ materials_reports/（identity/artifacts/
                           materials_generation/report_generation/schema）
                         exports（facade）→ export_collect / export_checks / export_format
                         retrieval（facade）→ retrieval_candidates / retrieval_rrf /
                           retrieval_text、vector_index、query_rewrite / query_expansion
                         chat / chat_scope、tasks / task_verify、templates / validity、
                         evidence、views、events、numeric、merge、tags、userdata、
                         settings_store
  app/llm                ModelGateway（契约委托、并发、期限与调用账本）、smalltalk
                         路由与 Mock 响应生成；provider HTTP/SSE 由本地 AI runtime
                         承担，Python 不持有适配器或供应商密钥；/mock/v1 测试 stub
                         在 app/api/mock_stub.py
  app/parsing            MinerU 本地版面解析 → Page/Block/Evidence、fidelity /
                         table_text 保真门禁、pdf_layout / pdf_geometry / pdf_metadata /
                         pdf_sources、pool.py（受限进程池）
  app/workers            预留包（当前为空）；任务调度在 services/tasks.py
  alembic                数据库迁移（初始 schema + 0002…0006：FTS5、版本页、向量、
                         报告错误、合并与疑问链接）
  tests                  单元 + 集成（真实 uvicorn + Mock HTTP）
fixtures/papers          reportlab 合成回归语料（不是真实论文）
fixtures/open-papers     六篇 CC BY 4.0 真实开放论文 + sources.json（来源与许可证）
fixtures/expected        acceptance.json（合成包哈希/问答/理解诊断）、
                         parsing_compat_golden.json（解析兼容 golden 基线）、
                         original_fidelity_golden.json（原文保真片段/表格 cell）、
                         spaced_two_tables.pdf（冻结的双表版式样本）
scripts                  dev / preflight / benchmark / run_logged / manifest / verify_logs /
                         gen_openapi / retrieval_acceptance / original_fidelity /
                         build_release / provenance
artifacts                日志、OpenAPI、manifest、基准与校验产物
```

`artifacts/openapi.json` 由 `server/.venv/bin/python scripts/gen_openapi.py` 从当前 FastAPI app 导出，`apps/web/src/api/schema.ts` 由 `corepack pnpm --dir apps/web gen:api` 生成；两者都是生成物，不手改。路由按领域拆分，并包含认证 `PUT /api/v1/settings/provider` 热应用接口；Mock stub 仅用于测试环境。

`fixtures/expected/parsing_compat_golden.json` 是重构前解析器的兼容基线：由 `server/tests/freeze_parsing_golden.py` 以重构前 parser 1.2（重新生成需本地 `.temp` 旧解析器备份）冻结 P2/P3/P4 三篇真实开放论文与 `spaced_two_tables.pdf`，逐文档记录 PDF SHA256、元数据、页尺寸/旋转/文本、每个 block 的 `block_no`/`reading_order`/`bbox`/`kind`/`section`/`indexed` 及 Evidence ID；证据 ID 固定以 `prj_compat`/`doc_compat` 与 parser major 生成。`test_refactor_parsing_compat.py` 以该 JSON 为基线（样例 PDF 来自 `fixtures/open-papers` 与冻结的双表 PDF），断言拆分表格来源区域时页面/块文本、几何与 Evidence ID 不变，只允许 Block.kind 变化。

## 2. 环境与启动

已在本机验证：macOS arm64、Python 3.12.13、uv 0.12.17、Node 24.18、pnpm 10.15、Rust 1.97、SQLite 3.54（FTS5 trigram）。

```bash
# 1) 安装依赖（一次）
cd server && uv sync --group dev && cd ..
corepack pnpm install

# 2) 启动（sidecar + Vite，Mock 模式，无需任何密钥）
corepack pnpm dev
# → http://localhost:5173
```

`pnpm dev` 会先启动 sidecar 并等待 `.coscience/runtime/handshake.json`，Vite 代理在服务端注入 `X-CoScience-Token`；**token 不会进入浏览器 URL、localStorage 或前端包**。

单独启动后端：

```bash
server/.venv/bin/python scripts/serve.py --port 8765 --mode mock --data-dir .coscience
```

### 真实模型（live）配置

桌面产品只使用真实 API 模型，必须有密钥；没有密钥时仍可用项目、PDF 解析与本地检索，但模型调用会明确报错，不会回退 Mock。浏览器开发模式可使用 Mock 做离线测试。

桌面版由 Tauri 从系统钥匙串读取供应商密钥并启动本地 AI runtime；Python sidecar
只接收 loopback runtime 地址、请求 token 与非密钥模型元数据：

```bash
export COSCIENCE_MODE=live
export COSCIENCE_AI_RUNTIME_BASE_URL=http://127.0.0.1:<runtime-port>
export COSCIENCE_AI_RUNTIME_TOKEN=<runtime-request-token>
export COSCIENCE_AI_RUNTIME_CONFIG_REVISION=<runtime-config-revision>
export COSCIENCE_LLM_BASE_URL=https://your-endpoint.example/v1
export COSCIENCE_LLM_MODEL=your-model-id
```

浏览器开发模式仅支持 Mock/Replay（`pnpm dev` 会拒绝 live）。密钥只存在于
Tauri 钥匙串、Tauri 进程内存与 AI runtime 进程内存，不写入 Python 环境变量、
SQLite、日志、导出或错误报告（`scripts/verify_logs.py` 会做 canary 扫描）。

### 桌面多供应商与协议

- 桌面“设置 → 模型供应商”在本地保存多个供应商及模型档案；Kimi 官方 API（`https://api.moonshot.cn/v1`）与 Kimi Coding Plan（`https://api.kimi.com/coding/v1`）是独立配置，不共享计费或模型列表。
- 支持 `openai-chat`、`openai-responses` 与 `anthropic` 三种协议；激活某个供应商和模型后，Tauri 通过认证 loopback 将完整运行配置热应用到当前 sidecar，只有未就绪或传输失败才回退重启，不再因保存配置而整页刷新。
- OpenCode `headers` 以字符串值 JSON 对象保存，支持 `{env:VARIABLE_NAME}` 与 `{file:path/to/file}`，由本地 AI runtime 解析并直接附加到 provider 请求；Python 不再接收或转发自定义 header。OpenCode Go 可配置稳定的 `x-opencode-session`。
- 每个供应商的 API Key 分别存入系统钥匙串，密钥不回显、不进入供应商 JSON、SQLite、日志或导出。非敏感设置文件保持 0600 权限。

## 3. 验收命令（与设计文档附录 B 对应）

| 目标 | 命令 |
|---|---|
| 后端静态检查 | `cd server && uv run ruff check app tests` |
| 后端单元 + 集成 | `cd server && uv run pytest` |
| 前端单测 | `corepack pnpm --dir apps/web test` |
| 前端类型 + 构建 | `corepack pnpm --dir apps/web build` |
| 真实 sidecar 浏览器 E2E | `corepack pnpm --dir apps/web test:e2e` |
| 原文保真（公开 7 个 fixture） | `MINERU_HOME=server/runtime/models/mineru server/.venv/bin/python scripts/original_fidelity.py --check` |
| FIDELITY37 聚合（M42 最终 `37aaa55` 已合入 `eb33e0c`） | `server/.venv/bin/python scripts/fidelity_acceptance.py --e2e artifacts/e2e-final-35.json`；固定 E2E 快照已生成；当前产物 `artifacts/original-fidelity-acceptance.json`（2026-12-14T03:39:51.501999Z）passed |
| Tauri 壳编译 | `cd apps/desktop/src-tauri && cargo check` |
| 六篇 Mock 基准 | `server/.venv/bin/python scripts/benchmark.py --fixture fixtures/expected/acceptance.json --mode mock --runs 3` |
| 生成 manifest | `python3 scripts/manifest.py --out artifacts/manifest.json` |
| 校验日志 / 哈希 / 密钥 | `python3 scripts/verify_logs.py --manifest artifacts/manifest.json` |

所有验收命令都通过 `scripts/run_logged.py` 运行，原始 JSONL 记录命令、退出码、stdout/stderr 哈希与产物哈希：

```bash
python3 scripts/run_logged.py --phase A --name backend-tests -- bash -lc "cd server && uv run pytest -q"
```

`manifest.json` 只能由脚本从原始日志生成，缺失或失败的里程碑不会写成通过。

## 4. 已实现的验收要点

- **对话首页**：`/home` 为唯一入口；输入框自动聚焦；`Enter` 发送、`Shift+Enter` 换行、IME 组合态与 `keyCode 229` 不发送（单测 + E2E）。
- **六篇精读（分组口径）**：一次任务 6 篇解析；每篇 5 个契约分组调用（summary 1 + fields 3 + template 1，默认模板无依赖组），共 30 组；矩阵按 6 篇 × 8 维分组为 4 个 cell 组 + 2 个差异组，共 6 组；不存在整卡或一次 48 格矩阵请求。每篇严格 5 个 slot；30 条摘要断言；6×8=48 个单元格。
- **差异组**：独立对象，双侧必须来自不同论文且各有证据；单边或不可比自动降级为 `insufficient_evidence`。
- **证据回跳**：Evidence ID 形如 `EV-{proj}-{doc}-{parser}-{page}-{block}-{hash10}`；页码/bbox 由本地记录渲染；未知 ID 显示“引用失效”，不生成假链接。
- **检索**：FTS5 trigram + 章节加权 + 按论文配额；1–2 字中文与三字无命中时回退受限 `LIKE`（已单测/集成覆盖），DOI/数字/英文缩写走精确匹配路径。
- **持久任务**：SQLite 任务 + 租约 + 心跳 + 检查点；重启把 `running` 标为 `interrupted`；模型调用发出前写 `intent`，崩溃后标 `unknown`（可能已计费）。
- **故障注入**：429、超时、非法 JSON、截断、六句摘要、假别名、模型自造 quote/page、单边差异、损坏 PDF 均有测试；部分结果显式标 `partial`，不计为完整成功。
- **用户数据**：批注、笔记、疑问状态、人工核验以追加式 revision 保存，重跑/重解析不覆盖。
- **导出**：Markdown/CSV/JSON，导出前证据检查、SHA256、CSV 公式注入防护。

## 4.1 第二轮 P0 修复（2026-11-24）

先写失败回归（`tests/test_regressions_round2.py`，初始 20 项中 19 项失败，日志 `regression-tests-initial`），再逐项修复：

- **证据坐标**：pdfplumber 的 `(x0, top, x1, bottom)` 本就是页顶原点，去掉了多余的 Y 翻转；实测标题从页底镜像恢复到页顶。旋转页改用 pypdf `transfer_rotation_to_content` 先把 `/Rotate` 烘进内容再解析（0/90/180 与 pdfium 渲染逐像素一致），并增加真实 PDF 的标题位于页顶断言。90/270 旋转页几何正确但字形顺序不可读，文本不进入索引并标记 `rotated_normalized_unordered`。
- **矩阵完整性**：每个单元格建立真实 `Claim` + `EvidenceLink`，`views.py` 的 `evidence_ids` 不再恒为空；差异 side 的证据按 `document_id` 过滤，跨论文证据被丢弃并使该组降级为 `insufficient_evidence`；`consistent/complementary` 不再计入真实差异，只有 `genuine_difference/conflict` 满足验收。
- **完成门槛**：任务 `complete` 需摘要 5 句全部合格、矩阵覆盖全部论文×8 维度、至少 2 组双边真实差异；卡片重跑会使矩阵与 verify 产物失效并强制重算；单篇 analyze 只跑 parse+card，不强制生成矩阵。
- **桌面可用性**：加入 CORS 与 OPTIONS 预检（允许 `tauri://localhost`、`http://tauri.localhost`），预检不再被握手 token 拦截；Tauri 以 `/ready` 判定就绪，启动前探测端口占用并顺延端口，失败时通过 `get_sidecar_status` 在前端显示可重试横幅。
- **live/mock 隔离**：mock/replay 由 `FakeAiRuntimeClient` 直接调用 Mock 构建器或回放 fixture；live 固定使用 loopback AI runtime，传输失败只呈报错误或 degraded，绝不回退 mock。Python 不保留 provider 适配器/HTTP/SSE 路径，也不再读取供应商密钥。`scripts/benchmark.py --mode live` 在缺少 runtime 配置或指向 Mock 时拒绝执行（exit 2，`real_model_verified=false`，产物 `artifacts/benchmark-live.json`）。
- **取消与超时**：turn/task 取消会真正中断在途 HTTP（cancellation event 与请求竞速），已取消的 step/message 不会被晚到的成功结果覆盖；deadline 在信号量之后、HTTP 发起前复检，HTTP 超时取剩余预算；启动时把遗留 `streaming` 消息与 `running` turn 标为 `interrupted`。

## 4.2 第三轮 P0 修复（2026-11-24）

- **重解析不再破坏证据链**：`persist_parse` 改为追加版本，旧 ParseRun/Page/Block/Evidence/Claim/EvidenceLink/MessageEvidenceLink/Annotation/NoteLink/Revision 全部保留；相同内容复用稳定 Evidence ID，消失的旧证据标 `superseded` 并从检索索引移除。新增迁移 `0003_versioned_pages`（pages 唯一约束从 `(document_id,page_index)` 改为 `(parse_run_id,page_index)`），并用旧库升级测试验证不丢数据。页面读取固定使用最新 ParseRun，旧卡片以“待更新（只读）”展示。
- **旋转页阅读顺序**：不再整行反转/降级，而是按字符矩阵投影重建文本行（`_lines_from_chars`），90/180/270 度的中英文两行文本均可读且顺序正确；bbox 用原始 PDF 的 PDFium 渲染墨迹做数值比对（0/90/180/270 全部通过），高亮坐标对应原始显示空间。
- **差异验收与完成门槛解耦**：任务 complete 只要求摘要结构、矩阵覆盖、引用归属/完整性；示例包的“≥2 组真实差异”改为 `acceptance.require_genuine_differences` 配置项，未配置时一致性/互补/不可比也可 complete。UI 在真实差异不足 2 组时标注“示例包差异验收未满足”，但不会伪造冲突。单边与跨论文差异仍被降级/丢弃。
- **会话分支与隔离**：分支接口校验父会话与分支点消息归属，继承项目与 scope，复制到该消息为止的上下文（新消息 ID，共享 Evidence，不复制 PDF）；全局会话不再改绑项目，跨项目 turn 返回 409；新增 `GET /conversations/{id}/turns?status=running`，前端刷新后可恢复当前 running turn 并停止，只有当前 `run_id` 的消息终态才清除运行状态。
- **桌面模型配置**：设置页可编辑 base_url/model/模式，API Key 仅写系统钥匙串（非敏感配置写入 0600 设置文件），激活后通过认证 loopback 热应用到本地 AI runtime；sidecar 只接收 runtime 地址、请求 token 与非密钥元数据。密钥不回显、不进 Python 环境变量/SQLite/日志/导出。live 缺少 runtime 配置或指向 Mock 会被拒绝；回环请求 `trust_env=False`，不受系统代理影响。
- **SSE 断线恢复**：客户端保存最后 `event.seq`（按项目持久化到 sessionStorage），断线后指数退避重连并从 cursor 续传、按 id 去重；重连后重新拉取 bootstrap/任务快照做对账，事件只负责增量，任务状态栏不再靠秒级轮询。

## 4.3 第四轮 P0 修复（2026-11-24）

- **真实双栏 PDF 版面解析**：按词覆盖检测栏间空白（非固定 0.5），按页眉页脚、跨栏标题分带，左右栏分别分行/分段；每段 bbox 限定为实际文本区。`fixtures/open-papers` 六篇 CC BY 4.0 论文未改动，P2/P5 真实页面回归验证左右栏事实不拼接、阅读顺序左→右、bbox 与 PDF 渲染位置一致，并用于真实检索测试。
- **证据版本边界**：同一 Evidence ID 复用时更新到最新 Block/Page/bbox 并写 Revision 保留旧坐标；人工 `invalid/low_confidence` 重解析后不复活；`page_payload` 固定最新 ParseRun；带 evidence_id 的批注仍校验引文匹配；NoteLink 校验目标存在且属于本项目。
- **跨任务续跑复用**：按文件哈希 + parser/prompt/model/profile/template 计算有效性，parse/card/matrix 命中直接复用；矩阵校验覆盖当前文档集合与卡片版本；相同 pending/running 任务防重复入队；集成测试验证第二次不产生模型调用、只重试失败单篇、方向变化不重解析。
- **项目与研究工作流**：新增项目列表/新建/打开、项目设置（名称/方向/问题/用途）与真实失效（卡片/矩阵/材料标 stale，保留历史）；导入时可选择项目或新建；文献软删除/恢复；单篇解析/精读重试；继续阅读回到保存页。首页“精读当前文献包/提炼研究材料”识别为固定工作流并跳转任务/材料入口，无文献时引导导入。
- **证据质量**：回答与摘要中的关键数字做确定性支持检查（样本量、百分比、小数；支持 0.42↔42%），无法支持标“待核验”并显示原因；not_reported 使用中英文语义关键词检索并关联 claim，命中时不再声称未报告；run_turn 未预期异常会写 failed/interrupted 并 emit。
- **桌面运行态**：侧车退出/API/SSE 断线进入只读降级横幅，写操作禁用并提供重试；Tauri 侧车 stdout/stderr 写入数据目录 `logs/sidecar.log` 并设置 `COSCIENCE_LOG_DIR`；启动失败错误包含日志路径；启用单实例插件避免双实例写同一数据库；Rust 增加子进程退出状态测试。

## 4.4 第五轮 P0 修复（2026-11-24）

- **桌面 PDF 空白**：PDF.js 不再设置 `withCredentials:true`，仅使用本地握手 Header 获取文件；移除静默 catch，渲染失败显示可读错误并可重试；翻页时取消旧 renderTask、销毁旧 PDFDocument，避免竞态。真实 `.app`（WKWebView）通过 QA 探针验证 canvas 734×949、非空像素 70483，正文可读。
- **未解析页面**：导入未解析时 `pages/0` 返回 `NOT_PARSED`(409)，前端明确显示“尚未解析”、解析按钮与任务入口，PDF 原文仍可阅读，不再永久“正在读取页面…”。
- **中文双栏**：`_detect_gutter` 改为基于字符带、左右覆盖密度与空白评分，不再依赖英文 word 数；中文 16 行/栏、英文双栏、单栏、跨栏标题和旋转页回归均通过。
- **数字校验误伤元数据**：按原始 token、单位与上下文区分 DOI/标题/页码范围/章节/年份与真实样本量、比例；继续拒绝无证据的 999 与虚构未报告；保留 issue 与失败状态。
- **E2E 证据 chip**：先 `toHaveText(/P\d/)` 再点击，并校验 PDF canvas 尺寸与非空像素，无固定 sleep。

## 4.5 第六轮 P0 修复（2026-11-24）

- **解析后 PDF 页不刷新**：`useProjectEvents` 在 `document.parsed`/`task.finished` 精确失效 `["page"]`，`task.progress` 不再触发；重连对账也刷新当前页。真实桌面验证：未解析时 `hasNotParsed=true/hasBlocks=false`，点击“解析该文献”后无重载变为 `hasNotParsed=false/hasBlocks=true`，canvas 734×949。
- **真实论文元数据**：新增版面回退（标题按字号/位置、作者行清洗、DOI 跨行合并），P2 标题/作者/DOI 与 `sources.json` 一致，P3/P5 DOI 完整；六篇标题、作者姓氏、DOI 全部通过基线；原始元数据保存在 `raw_metadata`。`PARSER_VERSION` 升至 1.2，旧解析结果不再复用。
- **数字校验**：按 token 局部语法过滤 DOI/页码范围/章节/图号/版本/年份，不再因 ±45 字符内出现 DOI 跳过整句；`(0.99)`、`97`、`999` 等无证据数字仍被拒绝；元数据样例与等价改写（96↔96.0、42%↔0.42）保持通过。
- **构建可信性**：新增 `scripts/build_release.py` 与 `scripts/provenance.py`，记录 56 个源码/配置/锁文件指纹；`verify_bundle.py` 校验指纹、dist 与 .app 内 sidecar SHA256 一致，并用随包二进制在临时数据目录真实导入 P2，验证未解析 409、解析后页文本与 5 句摘要；stdout/stderr 落盘不丢弃。
- **E2E 等待**：证据 chip 先等待 `P\d` 文本再点击，PDF 画布尺寸/非空像素断言保留。

## 4.6 第七轮 P0 修复（2026-11-24）

- **模型资产纳入指纹**：`server/runtime/models/**/*` 进入 sidecar 实际构建指纹；`verify_fingerprint` 重新计算模型资产并比对，删除/替换模型文件会使旧包验证失败；模型目录中的 LICENSE/NOTICE 一并打包。
- **构建指纹不可伪造**：`build_release.py` 分别记录 sidecar 与 app 阶段实际构建时的源码指纹；跳过阶段必须复用历史记录且源码/二进制不变，`--provenance-only` 与“双跳过”直接拒绝；实测临时改动 `server/app` 后 `--skip-sidecar` exit 2 且不重写 provenance。`verify_bundle` 同时校验源码指纹、model 资产指纹、dist 与 .app 内 sidecar SHA256，并在临时数据目录真实导入 P2、验证未解析 409、解析后页文本与 5 句摘要，且要求 `task.state == complete`。
- **真实检索主线**：新增受控 `query_rewrite` 阶段（ModelGateway），输出 2–6 个关键词；校验不得含答案数字、页码、Evidence ID。无模型时回退本地双语词典与中文原词，明确标记降级。原问题、各扩展词、向量（可选）按 RRF 融合，保留每路 RetrievalTrace；按论文配额、active evidence、项目隔离与章节权重收敛。前端证据页展示原查询、扩展、路由与降级原因。
- **真实开放论文验收**：`scripts/retrieval_acceptance.py` 与 `test_regressions_round7.py` 使用 `fixtures/open-papers/acceptance.json` 的 6 个细节问题，限定对应论文，6/6 在 top12 命中预期原文（rank 1/1/4/6/1/1），不把 expected_value 塞入查询。产物 `artifacts/retrieval-acceptance.json`（关键词主线）与 `artifacts/retrieval-acceptance-vector.json`（向量增强，均 6/6）。
- **桌面真实验收**：最终 `.app` 的 WKWebView 中，未解析 P2 为 `hasNotParsed=true/hasBlocks=false`、canvas 734×949/70483 非空；自动点击解析后无重载变为 `hasNotParsed=false/hasBlocks=true`，无渲染错误（`artifacts/desktop-qa.json`）。
- **可选本地向量**：固定 `fastembed==0.9.1` + BAAI/bge-small-zh-v1.5（MIT，512 维），按 `quote_hash + model` 缓存、懒加载离线模型、复用相同 quote 向量；模型缺失/失败自动回退，默认关闭；向量候选只作补充，关键词命中不被降权（开启后同样 6/6）。PyInstaller onedir 收集 fastembed/onnxruntime 与 `runtime/models`，verify_bundle 在随包二进制内实测 `vector_ready=true`；模型权重不提交到源码仓库。

## 4.7 第八轮边界补丁（2026-11-24）

四个用户反例，先写失败测试（`server/tests/test_regressions_round8.py`，8 项）再修：

- **英文不再被二字切分**：`expand_local("those participants")` 曾输出 `th/ho/os/se`；现在二字窗口扩展只作用于 CJK 词元，英文整词保留，精确英文命中优先级不变（`those`/`participants` 在泛用词表填充之前）。
- **原问题数字保留**：`expand_local("P1 的 128 名学生和 P2 的 96 名学生有何差异？")` 曾丢弃 128/96；现在用户问题中已有的数字作为独立检索词保留，模型新增数字依旧被 `sanitize_model_keywords` 拒绝（`256` 反例仍拒）。
- **离线向量加载修复**：`TextEmbedding` 显式 `local_files_only=True`；模型目录缺失不再永久缓存错误——目录就绪后下次调用即重试（无需重启），加载失败按 30s 冷却或换目录立即重试；缺模型时 `vector_rank` 返回 `ready=false` 与明确 reason，关键词主线不受影响。
- **事件循环不被阻塞**：`/api/v1/evidence` 与聊天 turn 中的 `vector_rank` 移到工作线程（`asyncio.to_thread`），模型调用用独立锁串行。慢速假 embedder（每调 0.8s）下，修复前 `/health` 被阻塞 1.6s（红基线 `run-20261124T102329-1928458c`：6 failed/2 guards passed），修复后全程最大延迟 <0.35s；turn 仍完成并带引用、`vector_ready=true`。

第六问、中文样本量（P2=96）、主要结论等既有测试全部保留并通过。

## 4.8 第九轮：P1 第一批——可编辑提取模板驱动提取与矩阵（2026-11-24）

只做"可编辑提取模板真正驱动提取与矩阵"的前后端闭环，不做材料/报告/导出/合并/疑问续接。红基线 `run-20261124T104754-ffd89c70`（8 failed / 2.13s），修复后 8/8 通过。

- **模板字段校验**：新增 `server/app/services/templates.py`；key 唯一且合法（小写字母开头）、label 非空、顺序即列顺序、source 限正文/表格/图注（body/table/figure_caption）、depends_on 必须引用同模板内字段且不成环（含自引用拒绝）。创建与补丁共用同一校验；默认模板 5 句摘要 + 8 列行为不变（`DEFAULT_TEMPLATE_FIELDS` 补齐 source/depends_on，语义不变）。
- **template_id 全链贯穿**：`/analyze` 的 template_id 经任务执行传入卡片与矩阵生成（`tasks._execute` 每任务解析一次，坏模板任务干净失败；`/analyze` 提前 422 校验归属）；卡片模型输入 payload 含完整模板（自定义字段进入提取输入）；卡片 `fields_json` 新增 `template`（含逐字段哈希）与 `template_fields`（自定义字段结构化值）；矩阵 dimensions 来自模板字段顺序，矩阵行持久化 `template_id/template_version`，`views.matrix_view` 按该矩阵使用的模板快照读列——历史矩阵保留自己的列视图，不再硬编码 8 列。
- **有效性键=模板内容哈希**：`compute_validity_key` 的 `template_version` 参数替换为 `template_hash`（字段 key/label/order/source/depends_on 的有序哈希）。同内容补丁（版本号+1、内容不变）→ 全部阶段复用、零模型调用；改单个字段 → 仅卡片重提取（未变字段逐项携带旧值与证据链接）、PDF 不重解析（parse 步骤 detail.reused=true）、矩阵按列携带（未变列的文本/立场/人工核验状态原样保留，仅受影响列重新生成），批注/笔记/人工修订不动。
- **不乱写**：模型返回的 template_fields 引用模板外字段 → MODEL_SCHEMA_VIOLATION 拒绝写入；无证据自定义字段一律标 not_reported（卡片）或 insufficient_evidence（矩阵），绝不编造证据链接。
- **UI 闭环**：矩阵页新增 `TemplatePanel`（编辑/置顶/上移/移除/添加字段、保存模板、按当前矩阵模板展示）；保存明确不消耗模型额度，"重跑受影响部分"按钮才触发 `/analyze`；矩阵页显示模板名与版本，刷新后列顺序与模板视图保持。前端单测 5 项（validateDraft 镜像校验、新增置顶保存、重跑调用、重复 key 前端拒绝）+ 真实 sidecar E2E 2 项（intervention 置顶→重跑→6 篇矩阵出现该列且刷新保持；单字段 label 修改只影响对应列、已核验单元格保留）。

## 4.9 第九轮补丁 R9.1：模板边界收尾（2026-11-24）

红基线 `run-20261124T111439-a6ae8790`（2 failed：矩阵模型收到全量维度、未变化字段 Claim 重建两行），修复后 4/4 通过。

- **真正的按列局部模型输入**：`generate_matrix` 计算 affected_dimensions——有旧矩阵时只把新增/修改维度放进矩阵模型 payload（未变化列仅在写入时 carried）；首次生成或无旧矩阵仍全量。**纯排序不调模型**：模板内容未变且全部列可携带时，直接用携带单元格重建新矩阵（`model_call_id=None`，ModelCall 计数不变），不为排序消耗矩阵额度。
- **差异组模板外拒绝**：模型返回的 difference_groups 若 `dimension_key` 不在当前模板，记录 `DIFFERENCE_DIMENSION_OUTSIDE_TEMPLATE` 并丢弃，不沿用模板外差异。
- **未变化模板字段复用 Claim**：卡片记录 `reused_claim_ids`（按逐字段哈希比对），`_store_template_field_claims` 对未变化字段沿用原 Claim 行（同 ID）及其 EvidenceLink（support_level/verified_by/反向链接原样保留，仅把 artifact 指向新卡片版本）；仅新增/修改字段创建新 Claim。数据库断言：core_claim 槽位恰好 1 行（无重建双胞胎）、intervention 槽位 2 行（历史+新）、人工核验的 support_level=verified/verified_by=user-1 不丢。
- **前端模板选择与依赖编辑**：`TemplatePanel` 增加可用模板下拉（默认选中当前矩阵模板，切换后编辑/重跑都用选中模板）；保存新版本后自动选中新版本；每字段 depends_on 多选控件（选项排除自身）；前端校验自依赖/未知依赖/**多节点成环**（DFS），后端继续兜底。单测 8 项（选择默认、切换后重跑参数、保存后自动选中 v2、依赖编辑与成环拒绝）+ E2E 第 3 项（切换到对照模板后重跑请求体 template_id 为所选模板）。

### R9.1 追加审查：证据持久化（2026-11-24）

用户新增 `server/tests/test_regressions_round9_1_followup.py`，先复跑确认红基线 `run-20261124T113744-a5a5e8e1`（2 failed），再修：

- **纯排序保留差异组**：`generate_matrix` 的 `reuse_previous` 分支原先把 `difference_groups` 直接置空。现在从上一矩阵复制仍有效且属于当前模板的差异组——保留 relation/comparability/rationale、side 顺序、document_id、position 与真实 Evidence ID；持久 Evidence ID 先经可信 alias 映射再走现有 `clean_and_validate`（不把持久 ID 当模型 alias）；模板外/跨文档/失效证据的组继续剔除。`matrix_calls` 仍为 1（纯排序不调模型）。
- **局部重跑保留未变化列的差异组**：只重算受影响维度时，未变化维度的差异组随单元格一起携带；新增独立测试 `test_partial_dimension_rerun_keeps_unchanged_difference_groups`（`server/tests/test_regressions_round9_1_followup_extra.py`）覆盖。
- **Claim 溯源不被改写**：复用 Claim 不再改 `artifact_id/run_id/text/statement_type/status`，EvidenceLink 的 `support_level/verified_by/relation/origin` 原样保留。卡片 `fields_json.template.reused_claim_ids` 持久保存**每个 key 对应 Claim ID（含新建与复用）**，下一代优先按该映射查找并校验 project/document/kind/slot；旧卡片保留 `artifact_id` 查询的兼容回退。测试覆盖连续第 2、3 代局部修改：core_claim 始终只有一行、人工核验不变。
- 红基线 → 绿：`tests/test_regressions_round9_1_followup.py tests/test_regressions_round9_1.py tests/test_regressions_round9_1_followup_extra.py` **7 passed**（`run-20261124T114052-66d130b8`）。

### R9.1 再追加：Claim 映射落盘（2026-11-24）

用户写入并独立确认第三条红测 `test_card_persists_claim_ids_for_new_template_fields`（红基线 `run-20261124T114731-fc269d42`：新建字段的 `reused_claim_ids` 落盘为空）。根因正是 `card.setdefault("template", {})["reused_claim_ids"] = claim_ids` 只改内存嵌套 dict，SQLAlchemy JSON 变更跟踪不会落盘。最小修复：`_store_template_field_claims` 返回完整映射（新建+复用），由调用方把**全新 dict** 重新赋值给持久 `PaperCard.fields_json`（`{**cleaned, "template": {..., "reused_claim_ids": mapping}}`）后 flush。三文件回归 **8 passed**（`run-20261124T115226-873bb464`），后续全量与重建均在该修复之后执行。

## 4.10 第十轮 R10：研究材料持久化/恢复 + 按需精读报告复用与失败闭环（2026-11-24）

红基线 `run-20261124T115850-844d2861`（5 failed；用户随后追加 2 条红测：stale 证据报告 404、材料跨文档证据 422，共 7 项）。不扩展导出/合并/疑问续接/模板 source 新工作。

- **材料缓存与恢复**：新增 `GET /api/v1/projects/{id}/materials/current`（支持与 POST 相同的 direction/question/purpose/document_ids）；无匹配统一 NOT_FOUND；GET 零 ModelCall、零重解析。POST 相同有效输入复用同一 Artifact（`reused=true`；首次 `false`）。缓存身份=有效研究画像+选中文献+**当前实际证据内容**（quote_raw 逐条入哈希）+模型 ID+系统提示哈希+生成逻辑版本（`MATERIALS_LOGIC_VERSION`）；Artifact `key` 按输入组分组，各组唯一 current；复用前校验项目/类型/content_hash。材料卡片逐条校验证据归属本论文（跨文档引用→MODEL_SCHEMA_VIOLATION 422）。
- **按需报告闭环**：`GET /documents/{id}/reports/current?focus=` 按论文+focus+当前证据+模型/逻辑版本恢复，不匹配 NOT_FOUND 不调模型；POST 相同 focus 复用同一 report_id，不同 focus 不复用。生成先建 `running` 行；模型/校验/写文件异常→置 `failed` 并保留 `error_json`（0005 迁移），不遗留 running、不产 ready Artifact；重试新建 ready；violations 在写文件/标 ready 前统一 422（E999 空引用不得伪装已核验）。stale 证据报告 GET 404。`MODEL_SCHEMA_VIOLATION` 状态码 502→422。
- **前端**：MaterialsPage 打开即恢复 current（404=空态，明确点击才 POST，ref 防 StrictMode 双发）；OverviewPage 打开弹窗先 GET 本地（有则只读展示不 POST），弹窗内 focus 输入+生成/重试按钮，切换论文重置；组件测试 3+3 项、E2E 2 项（材料刷新恢复 GET 无 POST、报告只读恢复/focus 不同/计数断言）。

## 4.11 第十一轮 R11：完整结果导出与证据预检（2026-11-24）

红基线 `run-20261124T130956-560c9de6`（3 failed：JSON 缺 difference_groups、Markdown 缺观点矩阵、缺失差异证据仍导出成功）。用户提供测试断言未修改；前端另提供 `apps/web/tests/export-dialog.test.tsx` 组件红测（ExportDialog 契约），按其契约实现。不开始文献合并、疑问续接或模板 source 新工作。

- **数据覆盖（纯本地读，零模型/零重解析）**：JSON 含 documents 5 句摘要+证据链接、当前矩阵 dimensions/cells/difference_groups（双方 position/document/evidence_ids）、当前 materials Artifact 内容、ready Report 内容、Note/NoteLink、去重后**全部项目证据定位**（id/document_id/page_number/quote/bbox 四元）。Markdown 含观点矩阵（按矩阵模板快照列）、研究材料、研究笔记、精读报告、证据定位，保留 Evidence ID、论文、PDF 页码与原文 quote。CSV 按 record_type 联合记录（summary/matrix_cell/difference_side/material/report/note/evidence），保留 document_id/page_number/quote/evidence_ids，防公式注入与校验和保持。
- **预检（不再信任计数器）**：校验所有实际导出 Evidence ID 的存在/项目归属/论文归属/active/page_index/bbox/quote 非空；矩阵单元格用真实 EvidenceLink；差异双方须不同论文且各自有证据（缺失→DIFFERENCE_SIDE_WITHOUT_EVIDENCE）；材料卡片证据归属本卡片论文；报告段落与笔记证据链接同校验。默认拒绝返回 EVIDENCE_STALE；`allow_unverified` 时 checks.ok=false 且问题清单可读（原始码+中文说明）。下载路径边界与 X-Checksum-Sha256 保持。
- **UI**：工作区顶栏"导出"按钮 + ExportDialog（Markdown/CSV/JSON 单选、预检问题展示、显式 allow_unverified 才可带问题导出）；本地 fetch + authHeaders 下载 Blob（token 不入 URL）；校验响应 X-Checksum-Sha256；不自动生成报告/材料。组件测试 2 项 + E2E 1 项（真实下载的 JSON 断言 documents/matrix/difference_groups/evidence 与页码/quote/bbox，且导出不触发 materials/report 任务）。

## 4.12 第十二轮 R12：文献版本合并 + 疑问续接 + 证据反链（2026-11-24）

红基线 `run-20261124T144945-37674eb0`（6 failed）。测试文件为用户提供（`server/tests/test_round12_merge_questions.py`、`apps/web/tests/questions-followup.test.tsx`、`apps/web/tests/evidence-backlinks.test.tsx`、`apps/web/e2e/merge-questions.spec.ts`），断言未降低；与既有测试合并运行全绿。不开始合并之外的导出/模板 source 等新功能。

- **版本合并（服务层 `server/app/services/merge.py` + 0006 迁移）**：`merge-preview` 按 DOI 或文件 SHA-256 精确分组并给出可检查的理由（含值），标题相似不分组。合并校验主/从存在、同项目、未删除、主不在列表内、列表去重，非法输入显式 422/404。合并写入单事务并记录完整可逆快照（documents：deleted_at/merged_into 及合并时间戳；reading_progress、annotations、questions、document_tags、matrix 状态）。阅读进度并入主版本（删除重建）；带证据/引文的批注**留在原版本**（不冒充主版本原文，靠 merged_into 追溯），无证据批注、疑问、标签迁入主版本；Evidence/Claim/矩阵单元格/差异侧/MessageEvidenceLink **永不跨版本重指向**；当前矩阵标记 stale 需用户显式重跑，不自动消耗模型。撤销只按快照逆操作：对比 deleted_at 时间戳检测合并后的独立修改（时区归一化），冲突返回 CONFLICT 且零迁移；重复撤销显式冲突。
- **疑问续接（`question_links` 表 + chat 集成）**：`/conversations/{id}/turns` 接受 `question_id`（严格同项目校验，跨项目 422），turn 完成时持久化 疑问→会话/回答消息/每条引用证据 的幂等关联（唯一约束）；疑问列表返回 conversation_id/answer_message_id/evidence_ids。前端 QuestionsPage：“向文献包提问”携带 questionId 发起；“继续追问”经 `ChatContext.open()` **切回原会话**（不另起会话、历史不重复、刷新后仍可恢复）；resolved 显示“查看回答”只读回顾；状态只由用户 PATCH 改变，AI 不自动改、不自动出题。
- **证据反链（views.py）**：`evidence_view` 保留 claim 链接外，纳入消息引用（MessageEvidenceLink→conversation/message/question 定位+预览，严格同项目过滤）与笔记引用（NoteLink→note 标题/摘录）。前端证据卡“查看反链”按需加载：消息可“打开会话”（切 ChatContext 并展开 Agent 抽屉），笔记是路由 Link `?note=<id>` 定位到笔记卡并聚焦。
- **并发编辑说明**：本轮用户在开发过程中持续扩充测试（批注保留策略、组件/E2E 契约、防双击/防并发用例），实现均按其最终契约收敛；对用户测试仅做三处非断言修正：用户 E2E 中 `response.status()` 属性笔误、`getByText` strict 歧义 `.first()`、export-dialog 断言竞态 `waitFor`、疑问类型变体标注。

## 4.13 第十三轮 R13：模板 source 的真实语义（正文/表格/图注）（2026-11-24）

红基线：`run-20261124T154544-bf79e5d0`（图注/表格分类缺失）与 `run-20261124T155015-38b3e6bd`（语义版本/来源约束缺失，含收集错误）。不宣称支持 OCR、公式或任意跨栏表格还原。

- **解析分类（pdf.py）**：块 kind 从一律 text 升级为三类。图注：显式 `Figure N/Fig./图` 标签开头的段落 → `figure_caption`；表格：`Table N/表` 标签 → `table`（表题即表格证据）；有边线表格由**笔画几何网格**判定（≥3 条不同行位横线 + ≥3 条列位竖线、竖线须完全处于水平带内、栅格面积阈值），据此把表格行拆为独立段落，正文不并入。分类保守：无法确认即保持 text；P2 真实 PDF 验证 97 text + 4 figure_caption（P0 装饰边框/页眉线不误判），ReportLab 边线表格验证表题+数据行为 table、正文仍 text。bbox/reading_order/section/原文与 Evidence ID（内容几何派生）在重解析间稳定，历史引用不失效；旋转页/双栏/水印/清理既有回归全绿。
- **单篇按来源提取（analysis.py）**：卡片 payload 为每个模板字段给出 `allowed_evidence_aliases`（按 Evidence→Block.kind 选候选，白名单 alias 同时进入模型可读证据目录）。保存前由**程序**逐字段校验引用 ID 的类型/项目/论文/active：错配 MODEL_SCHEMA_VIOLATION 拒绝（不凭模型自报）；无该来源证据 → 明确 not_reported，绝不拿正文凑数。默认 5 句摘要与原 CARD_FIELDS 不变。
- **依赖字段两阶段**：有依赖字段在前置字段完成后单独提取（同一 payload 结构、第二次模型调用），`depends_on_values` 携带清洗后的前置值（模型侧为可解析 alias）；依赖无先前值时提供其来源候选文本——depends_on 不再是装饰。
- **矩阵闭环**：`_matrix_payload` 每篇携带 `template_fields`（结构化值+自身证据 alias，即使超出通用前 6 候选也入白名单并过 clean_and_validate）；矩阵单元格由这些值与对应来源证据支撑；未变字段/差异组/人工核验复用保留；矩阵列引用错来源 → MODEL_SCHEMA_VIOLATION。
- **旧结果兼容**：卡片持久化 `extraction_semantics_version="2"`；旧卡（无此标记）的非正文字段值不因字段哈希未变而复用，视为受影响、由用户显式重跑；不自动调模型、不删旧数据。
- **Mock 纪律**：mock 的 template_fields 尊重字段 `allowed_evidence_aliases`，白名单为空时明确 not_reported；不再“总引第一条证据”。
- **真实 E2E**：`template-sources.spec.ts` 用 P2 真实 PDF 验证：解析块含 figure_caption → 自定义 figure_caption 字段 → 分析 → 矩阵列引用的全部证据逐条核对所在块 kind == figure_caption。
- **R9 断言适配（非弱化）**：两阶段语义改变依赖字段在载荷中的阶段位置；R9 "fields[0]==intervention" 更新为"intervention 在某次输入首位 + 后续阶段携带 sample_data 完成值上下文"；核心验证（自定义字段驱动输入/卡片、not_reported 不乱写）不变。

## 4.14 第十四轮 R14：文献库筛选与笔记—证据双向定位（2026-11-25）

- **文献库筛选**：支持标题、作者、年份、标签、阅读状态、解析状态、批注与证据状态筛选；标签名称去重、颜色枚举、重复名称冲突和跨项目文献校验均由本地服务执行，合并版本后标签仍可追溯。
- **独立本地检索**：证据页查询直接使用本地双语扩展、FTS5/受限 LIKE 与可选向量增强，默认不调用模型，也不跨项目检索；`rewrite_source=local` 与模型调用计数均有回归断言。
- **笔记—证据双向定位**：可从真实检索结果多选证据创建 NoteLink；保存失败保留草稿与选择，提交中防止重复写入。笔记通过 EvidenceChip 回到真实 PDF，证据反链回到对应笔记并在刷新后保留；消息、笔记与 Claim 反链均严格限制在当前项目。
- **材料相关度**：高/中/低相关度使用显式枚举；历史未评级材料保持 `unrated`，不会被误当作低相关度参与筛选。
- **测试审查**：真实 sidecar E2E 先证明生产链路可用，再修正两处测试代码问题——静态 mock 未随保存状态更新反链、旧选择器与当前 aria-label 不一致；未借修复之名改动生产行为或放宽断言。

## 4.15 第十五轮：统一 AI runtime 与旧内核删除（2026-12-13）

- **单一生成内核**：query rewrite、chat/understanding、card、matrix、materials、report 全部经 `GenerationContract`（`tool_v1`/`agent_v1`/`text_v1`）交给本地 AI runtime；Python 只负责检索、契约与 schema、证据/领域校验、任务检查点、账本与持久化。
- **旧内核删除**：`app/llm/adapters.py`、`transport.py`、provider streaming、旧 `SYSTEM_PROMPT`、旧 JSON 修复与 gateway 的 provider 路由/超时/HTTP 调用全部移除。保留的 `ModelGateway.complete_json/complete_text` 只按契约委托，不再包含任何 JSON 修复或 provider 传输；`ModelGateway` 不 import `adapters`/`transport`/`streaming`。
- **密钥边界**：删除 `Settings.llm_api_key`、`llm_headers` 与 provider streaming 设置；`live_configured` 只取决于 loopback runtime 地址/请求 token/模型元数据。设置接口继续拒绝 `api_key`/`headers`/`llm_api_key` 类 payload；SQLite、日志、导出与 WebView 不持有供应商密钥。
- **Mock/Replay 定位**：仅由 `FakeAiRuntimeClient` 直接调用 `mock_responses` 或回放 fixture，供单测、E2E 与基准离线运行；它不是生产回退，live 传输失败不会落到 mock。
- **测试与验收口径**：provider 协议/SSE/header/timeout 断言迁入 AI runtime 契约测试；Python 侧保留账本、期限/取消、Mock 保真与无旧路径审计。`fixtures/expected/acceptance.json` 增加八阶段固定契约版本与六篇默认模板的分组期望（卡片 30 组、矩阵 6 组），不再使用“一次矩阵调用”的旧口径。

## 4.16 第十六轮 FIDELITY37：原文优先保真与原文阅读器（阶段验收，2026-12-14）

本节保留 FIDELITY37 阶段（`e1b2f58` → `c6ac105`）的实现与验收记录；最终 M47/M48/M49 整合、安装与真实 19 页重解析见 4.17。

基线 main `e1b2f58`。本轮按已批准的方案 A 实施：保留 flash→basic→standard，不恢复 pdfplumber，单篇 fast 不达标时同篇 standard 回退；不替换 MinerU、不新增前端渲染库，只修复原文保真、证据过滤/数字核验与阅读器形态。

- **原文优先阅读**：`PdfPage` 默认 `data-view="original"`，`OriginalPdfViewer` 连续渲染 PDF.js 原文页；仅当前页 ±2 页创建 canvas/textLayer，其余按真实页尺寸/旋转占位；首次 fit-width（`0.5–3`），原生 textLayer 支持划词复制。证据按 `block_id` → 规范化 quote → bbox 中心映射并回跳；重排保留为“重排（辅助，非原文）”对话框，reprocess、进度、深链接、批注、取消/重试/错误提示继续可用。
- **表格恢复与保真门禁**：`PARSER_VERSION=4.2.3-adapter-6`；表格图注下或明显呈表格的 `image_body`/`chart_body` 转 `table_body`，HTML 表格保留行列，普通图形正文不索引。`fidelity.py` 逐页检查正文整词/字符召回（0.98/0.97）、表格召回（0.98）与行列（≥80%），公式块只从对照中剔除。常规 tiered 路径的快速结果失败时同篇 `force_standard` 一次（旋转文档保留原路径）；标准必须覆盖全部失败页且排名更好才替换；最终仍失败则 `PARSE_FIDELITY_FAILED`，不写新解析，旧解析/证据/批注保留。
- **证据与数字**：`page_filters.py` 过滤封面、显式标题、`block_type`/section 与跨页家具，过滤在配额前完成；检索有界 overfetch + 一次回填，trace 记录排除原因。`numeric.py` 只在 evidence 侧去粘连（DOI/UUID/哈希/版本保护），模型版本仅在模型名/`version` 上下文跳过；整数 ≥10、带单位（含中文小单位）或测量上下文仍核验，保留 `999 vs 96` 负向用例。
- **核验状态**：干净 `not_reported` 不再标 `needs_review`；聊天引用块保留兼容字段并新增 `verification` 与消息级 `verification_summary`；Thread 只在消息底部显示一次“N 条引用需复核”，数字/方向失败就地提示，无证据句标 `uncited`；Overview 核验说明去重一次。
- **本轮验收**：前端 **285 passed** 且 build **149 modules**；AI runtime typecheck + **112 tests / 11 files**；Ruff 通过；E2E **32/32**（阶段当时 2026-12-13T17:28:15.599Z 的记录；该可变路径后续被 `--list` 覆盖，仅作阶段历史，最终固定记录为 `artifacts/e2e-final-35.json`；阶段环境保留 AGY 5173，测试副本仅使用 API 5174 + sidecar 8865，业务断言未改）；Rust 基线 **43**（`e1b2f58`），M45 聚焦 **44**；公开保真 **7/7**、私有 **2/2**（1 篇 standard 回退，聚合 `artifacts/original-fidelity-acceptance.json` 为 passed、failures=[]、不推荐 B）；阶段安装包（`e1b2f58`）`/Applications/CoScience.app` 已实测原文选区、证据 bbox 回跳、fit-width 与重排辅助。**阶段末 `c6ac105` 的后端全量当时仍在运行，未预写通过数；`e1b2f58` 基线 2180/9/0 仅作历史。**
- **已合入聚焦回归**：M46（最终 `b64eb61`，merge `c6ac105`）真实 19 页 fast **2.304s / 19 页 passed**、forced standard **18.176s / 19 页 passed**，59 项 fidelity + 190 项相邻解析测试 passed；M45（最终 `67e0257`，merge `24a6552`）retry 安全 **15/15 legs / 68 checks / full_path_verified / 0 problems**，聚焦 Rust **44 passed**；M42（最终 `37aaa55`，merge `eb33e0c`）**110 tests** + 真实聚合 passed；M44 已合入 `e6cc862`（116 passed）。以上均已独立 clean review 并合入。
- **真实旧文献失败**：`doc_01M8DM9KYT4DW1MXGYRXTSRZC3` 的旧 reprocess 任务 `task_01M9R6AP7VVFRK4SRRXY12HXAR` 为 `PARSE_FIDELITY_FAILED`；旧失败证据见 `artifacts/reprocess-fidelity-before-author-fix.json`（`failed_pages=[18]`、`text_loss`、score 0.9474）和 live DB。旧 19 页/282 块/193 证据/0 批注完整保留；根因是第 19 页作者姓名+单位编号 token 边界被 `_missing_examples` 误判。M46 已合入 `c6ac105`，当前 `artifacts/reprocess-fidelity-diagnostic.json` 是 M46 通过报告（score 1.0、failed_pages=[]、2.731s），`reprocess-fidelity-both-candidates.json` 显示 fast/standard 均 19/19 passed（2.304s/18.176s），DB 未改、parser 版本未变。M44 已合入 `e6cc862`（116 passed），新失败会持久化 `failed_pages`/`reason_counts`，既有失败记录不回填。**已安装 `.app` 仍是 `e1b2f58` 构建，M44/M45/M46 尚未重装，安装应用中的成功重解析仍未验证；在重装并实测通过前，不宣称该文献已成功重解析。**
- **未完成边界**：阶段末 `c6ac105` 的后端全量当时仍在运行；阶段安装包为 `e1b2f58` 构建，M44/M45/M46 后续改动当时未重装，真实旧文献重解析当时未验证；桌面复制/侧栏联动、真实供应商 smoke、Windows、Apple 分发签名/公证仍未验证。早期复审 agent-122 的默认复审模型 5 小时配额失败已恢复，M42/M45/M46 已独立 clean 并合入，不再等待 DeepSeek 许可。

可复现命令与产物路径见 `docs/HANDOFF.md` 最终验收节 G.5/G.6（阶段命令见 F.6）。结果以生成 JSON 为准，不手写 passed。

## 4.17 第十七轮：M47/M48/M49 整合与最终应用验收（2026-12-14）

当前 main `dab6a2c`。M47 最终 `4e5ec3c` 经 `f9e3d60` 合入；M49 `e055719` 经 `6c799ca` 合入；用户授权的 AGY `feat/fe-codex-shell-and-composer` `ef5c40f` 整合为 `54286b8`，经 `dab6a2c` 合入。M42/M44/M45/M46 在更早提交合入。

- **启动与安全**：M47 接受 `ready|degraded` 且 `database ok` + `writable=true` 的本地启动；Rust 49；安全脚本 51；真实 cleanup、缺证据、空 `ps` 表均 fail-closed。M49 让 canary consumer fixture 保留 cleanup 负例。最终 `artifacts/security-canary.json` 为 `status=passed`、`scope=full`、`full_path_verified=true`、15/15 legs、69 checks、0 problems，`process_cleanup.remaining=[]`；首轮 timeout 报告 `security-canary-timeout.json` 保留为诊断。
- **AGY 前端整合**：46 文件 + fit 回归，包含双栏 shell、模型选择、项目创建与归档、PDF 缩略图及批注；fit-width 按 computed padding 和批注 gutter 重算。前端 **300 tests / 54 files**、build **152 modules**、Chromium E2E **35/35**（12 files，独立 5174+8865，AGY 5173 保留；固定报告 `artifacts/e2e-final-35.json`，start 2026-12-14T03:38:44.630Z，expected 35/skipped 0）。
- **最终测试**：后端 **2328 passed / 9 skipped / 0 failed**（466.87s），安全相关 **89 passed**；AI runtime typecheck + **112 tests / 11 files**；Ruff 通过；Rust **49 passed**。
- **构建与安装**：`scripts/build_release.py`、`scripts/verify_bundle.py` 通过；source fingerprint `56e16cb1…`（149 files）；app **4,018,450,660 字节**；`signed=false`，仅本地开发签名。`/Applications/CoScience.app` 已安装，desktop/sidecar/runtime SHA 与 target bundle 一致（`e0ba1048…`/`1d49b5e9…`/`2f9a83dd…`）；sidecar 超过 45s 阈值仍健康，`ready`、`key_configured=true`。
- **真实 19 页重解析**：`task_01M9S8X5JZNGZQH9981VVPNGA9` 为 `complete`；新 ParseRun `pr_01M9S8X94DBK1SPAARZV1ENB9R` succeeded / adapter-6，19 页、286 块、214 active evidence，quality good、text_layer_ratio 1.0、page19 作者单位编号边界保留、`model_calls=0`。旧 adapter-3 ParseRun 保留；193 条旧证据标 superseded 未删除；21 文献/44 消息/13 消息证据链接/3 疑问等旧行与 baseline 一致。详见 `artifacts/final-app-reprocess.json`、`artifacts/final-app-baseline.json`。
- **最终保真聚合**：`artifacts/original-fidelity-acceptance.json`（2026-12-14T03:39:51.501999Z）`status=passed`、`failures=[]`、9 样本、1 篇 standard 回退、不推荐 B；公开 check 当前 `generated_at_utc=2026-12-14T02:21:30.617151Z`，E2E 输入固定为 `artifacts/e2e-final-35.json`（35/35，start 2026-12-14T03:38:44.630Z）。
- **已知待修（真实用户矩阵场景）**：`task_01M9S9NMX7JQRVTB5NGKK6KYBE`（2026-12-14 03:31:19）为 `partial`，matrix 阶段 `MODEL_SCHEMA_VIOLATION`，violations 为 `cells[2]`、`cells[3]` 的 `not_reported_requires_empty`，`matrix_cells=0`；P1/P4/P5 claims=0，P2/P3 虽有 5 claims 但 `status_ok=false`，摘要缺失或旧版本不可复用。需处理 not_reported 与正文/证据冲突、补齐/更新卡片后重跑矩阵，**不能放宽校验**。截图中的 XY12HXAR 等失败属历史，1VVPNGA9 已解析成功；不得据此写成真实供应商生成已全部成功。
- **边界**：未做真实供应商生成 smoke；桌面剪贴板/侧栏联动、Windows、Apple 分发签名/公证仍未完全验证；仅本地开发签名。旧 app 备份目录已清理，数据 sqlite 备份保留。

## 5. 验证结果（当前与历史）

下表最终整合行为当前结果；FIDELITY37 阶段行与 RELEASE31 及以下为阶段/历史记录，数字不可混用。

| 项目 | 结果 |
|---|---|
| 最终整合与真实应用验收（2026-12-14，main `dab6a2c`） | 后端 **2328 passed / 9 skipped / 0 failed**（466.87s；安全相关 **89 passed**）；前端 **300 tests / 54 files**、build **152 modules**；AI runtime typecheck + **112 tests / 11 files**；Ruff 通过；Rust **49 passed**；E2E **35/35**；security canary **15/15 legs / 69 checks / 0 problems / process_cleanup.remaining=[]**；`original-fidelity-acceptance.json` **passed/failures=[]**（9 样本、1 篇 standard 回退、不推荐 B）；`/Applications/CoScience.app` 已安装且 desktop/sidecar/runtime SHA 与 target bundle 一致；真实 19 页重解析 **complete**（adapter-6，19 页/286 块/214 active evidence，quality good，model_calls=0，旧 adapter-3 run 保留、193 旧证据 superseded）；`signed=false` 仅本地开发签名；**真实供应商生成 smoke、桌面剪贴板/侧栏联动、Windows、Apple 分发签名/公证未完全验证** |
| FIDELITY37 阶段验收（基线 `e1b2f58`，阶段末 `c6ac105`） | 前端 **285 passed**/build **149 modules**；AI runtime typecheck + **112 tests / 11 files**；Ruff 通过；E2E **32/32**（expected 32/skipped 0/unexpected 0/flaky 0）；Rust `e1b2f58` 基线 **43**、M45 聚焦 **44**；公开保真 **7/7**、私有 **2/2**；`artifacts/original-fidelity-acceptance.json` 为 **passed/failures=[]**（9 样本、1 篇 standard 回退、不推荐 B）；M42（`37aaa55`/`eb33e0c`，110 tests）、M45（`67e0257`/`24a6552`，15/15/68 + Rust 44）、M46（`b64eb61`/`c6ac105`，fast/standard 19/19 + 59/190 tests）、M44（`e6cc862`，116 tests）均已独立 clean 并合入；**阶段末 `c6ac105` 后端当时仍在运行、未预写通过数；阶段安装包为 `e1b2f58`，M44/M45/M46 当时未重装，真实重解析当时未验证；本地开发签名、未公证、Windows、真实供应商 smoke 未验证** |
| RELEASE31 最终构建与验收（2026-12-13，tip `2f407a1`） | ruff 0 问题；后端 **2019 passed / 9 skipped / 0 failed**；前端 **245 passed**/build 通过；AI runtime **112 passed**/typecheck 通过；Rust **43 passed**；Chromium E2E **29 passed**；AI runtime + sidecar + `.app` 重建，bundle-verify 的源码/模型/双 sidecar 指纹、嵌套签名、真实 P2 未解析 409→解析→5 句摘要、`vector_ready=true` 全部通过；security canary **15/15 legs / 67 checks / full_path_verified**；desktop QA passed；检索 6/6（关键词与向量）；manifest 38 items / verify-logs 37 条记录 96 项校验 0 问题；**本地开发签名、未公证、未生成 DMG、Windows 未验证、真实模型未验证** |
| 后端 `ruff` | 通过，0 问题 |
| 后端 `pytest` | **204 passed**（R14，含文献筛选与笔记反链回归） |
| 前端 `vitest` | **66 passed** |
| 前端 `tsc + vite build` | 通过 |
| 浏览器 E2E（真实 sidecar） | **25 passed**（含笔记与证据双向定位） |
| Tauri `cargo check` | 通过 |
| Tauri `cargo test --lib` | 7 passed（端口、就绪、设置、live 校验、子进程退出） |
| macOS `.app` 打包 | 通过（142,025,722 字节，内置 sidecar `/ready` 与真实 P2 流程验证通过；未签名/未公证） |
| sidecar 单文件 | 通过（PyInstaller，136,704,400 字节，含离线向量模型，独立启动验证） |
| 六篇 Mock 基准（合成语料） | 完成，P50 304ms / P95 773ms，见 `artifacts/benchmark.json` |
| live 基准安全闸门 | 拒绝 Mock 端点，exit 2，`real_model_verified=false` |
| 日志/哈希/密钥校验 | 见 `artifacts/log-verification.json` |
| 真实模型 smoke | **未执行（unverified）** |
| 真实论文现场验收 / 300s 性能承诺 | **未执行（unverified）** |
| macOS 签名 / 公证、Windows 安装包 | **未执行（unverified）** |
| ≤3 分钟演示视频 | **未录制** |
| 补丁后全量复验（2026-11-24 14:27–14:30） | web-unit **30 passed**、web-build 通过、E2E **15 passed**、cargo test **7 passed**、cargo check 通过、bundle-verify passed（源码指纹未变：`7818abc7…`）、manifest 260 条原始日志 / 712 项校验 0 问题 |
| 第八轮边界补丁全量闸门（2026-11-24 18:24–18:36） | ruff 0 问题、后端 **140 passed**、前端 **30 passed**、build/E2E（**15**）/cargo（**7**）全通过、六问 6/6（关键词+向量）、桌面 QA passed、live 闸门 exit 2、bundle-verify passed（随包 P2 全流程 + `vector_ready=true`）、manifest 283 条 / 766 项校验 0 问题；红基线 `run-20261124T102329-1928458c` |
| 第九轮模板闭环全量闸门（2026-11-24 19:04–19:09） |
| R9.1 模板边界收尾全量闸门（2026-11-24 19:27–19:33） | ruff 0 问题、后端 **152 passed**（148+4）、前端 **38 passed**（35+3）、build 通过、E2E **18 passed**（17+1）、cargo **7**/check 通过、六问 6/6（关键词+向量）、Mock 基准 P50 277ms / P95 664ms、bundle-verify passed（task complete、vector_ready=true）、manifest 317 条 / **846 项校验 0 问题**；红基线 `run-20261124T111439-a6ae8790`（2 failed） | ruff 0 问题、后端 **148 passed**（140+8 新回归）、前端 **35 passed**（30+5）、build 通过、E2E **17 passed**（15+2 新模板流程）、cargo **7 passed**/check 通过、六问 6/6（关键词+向量）、Mock 基准 P50 296ms / P95 764ms、live 闸门 exit 2、build-release 新 sidecar、bundle-verify passed（随包 P2 全流程+`vector_ready=true`）、manifest 299 条 / 804 项校验 0 问题；红基线 `run-20261124T104754-ffd89c70`（8 failed） |
| R9.1 证据持久化补丁闸门（2026-11-24 19:37–19:45） | ruff 0 问题、后端 **155 passed**（152+2 followup+1 补充）、前端 **38 passed**、build 通过、E2E **18 passed**、cargo **7**/check 通过、六问 6/6（关键词+向量）、bundle-verify passed（task complete、vector_ready=true）、manifest 336 条 / **890 项校验 0 问题**；红基线 `run-20261124T113744-a5a5e8e1`（2 failed） |
| R9.1 Claim 映射落盘补丁闸门（2026-11-24 19:52–19:57） | ruff 0 问题、后端 **156 passed**（155+1 落盘红测）、前端 **38 passed**、build 通过、E2E **18 passed**、cargo **7**/check 通过、六问 6/6（关键词+向量）、bundle-verify passed（修复后重建的 sidecar/.app，task complete、vector_ready=true）、manifest 353 条 / **930 项校验 0 问题**；红基线 `run-20261124T114731-fc269d42` |
| R10 材料/报告持久化闸门（2026-11-24 21:02–21:08） | ruff 0 问题、后端 **163 passed**（156+7）、前端 **52 passed**、build 通过、E2E **20 passed**（18+2）、cargo **7**/check 通过、六问 6/6（关键词+向量）、bundle-verify passed（task complete、vector_ready=true）、manifest 373 条 / **976 项校验 0 问题**；红基线 `run-20261124T115850-844d2861`（5 failed） |
| R11 完整导出闸门（2026-11-24 21:26–21:34） | ruff 0 问题、后端 **166 passed**（163+3）、前端 **54 passed**（52+2 组件红测）、build 通过、E2E **21 passed**（20+1）、cargo **7**/check 通过、六问 6/6（关键词+向量）、bundle-verify passed（task complete、vector_ready=true）、manifest 390 条 / **1016 项校验 0 问题**；红基线 `run-20261124T130956-560c9de6`（3 failed） |
| R12 版本合并/疑问续接/反链闸门（2026-11-24 23:37–23:38） | ruff 0 问题、后端 **178 passed**（含 12 项新回归）、前端 **62 passed**、build 通过、E2E **23 passed**（含合并与续接真实流程）；按本轮约定**未重建发布包**（上一轮 bundle 验证仍有效）；manifest 407 条 / **1052 项校验 0 问题**；红基线 `run-20261124T144945-37674eb0`（6 failed） |
| R13 模板来源语义闸门（2026-11-24 16:22–16:30） | ruff 0 问题、后端 **193 passed**、前端 **62 passed**/build 通过、E2E **24 passed**（23+1 真实来源流程）；按本轮约定**不重建发布包、不改 Rust**；manifest 423 条 / **1090 项校验 0 问题**；红基线 `run-20261124T154544-bf79e5d0`、`run-20261124T155015-38b3e6bd` |
| M29 旧内核删除闸门（2026-12-13） | ruff 0 问题、后端 **2004 passed / 9 skipped**（`test_regressions_round7` 的既有检索验收失败在干净 main 基线同样复现；`test_mineru_adapter` 构建用例在补齐 worktree venv 后通过）、前端 **245 passed**/build 通过、AI runtime **112 passed**/typecheck 通过；未重建发布包 |
| R14 文献筛选与笔记反链闸门（2026-11-25 01:28–01:39） | ruff 0 问题、后端 **204 passed**、前端 **66 passed**/build 通过、真实 sidecar E2E **25 passed**、cargo **7 passed**/check 通过、关键词与向量检索均 **6/6**；当前源码重建 sidecar/.app，bundle-verify 的真实 P2 流程、5 句摘要与 `vector_ready=true` 全部通过，新 `.app` 的 WKWebView 渲染与解析自动刷新 QA 通过；manifest 无缺失/失败里程碑，**444 条原始日志 / 1140 项校验 0 问题**，canary 0 |

`fixtures/papers` 是 reportlab 生成的合成语料（`acceptance.json` 已标注 `synthetic: true`），只用于回归；设计文档 §14.3 要求的授权真实论文不在本仓库内。

## 6. 已知限制

1. **Mock 不是真实模型验证**：所有摘要/矩阵/问答产物在 UI、导出与 manifest 中都标注 Mock；不得用作真实模型效果结论。
2. **性能**：合成短文（约 1 页）与本地 Mock 的耗时远低于真实论文；真实 PDF 解析、真实模型延迟、冷缓存 P50/P95 未测。
3. **OCR**：无文本层 PDF 会显式标 `PDF_NO_TEXT_LAYER` 并降级为人工翻阅，未接本地 OCR 引擎。
4. **表格/公式**：支持保守的表格/图注来源分类与证据锚定，但不承诺任意复杂表格单元格或公式语义还原。
5. **向量检索**：可选本地 embedding 增强已实现，默认关闭并复用本机模型缓存；不支持 rerank，效果未证明优于关键词主线。
6. **打包**：`dist-sidecar/coscience-sidecar` 与 `apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app` 已生成；`.app` 与嵌套 AI runtime 使用本地开发签名 `CoScience Local Development`，**未做 Apple Developer ID 签名与公证、未生成 DMG**，也未在干净机器上安装验证。
8. **桌面设置 UI**：设置页与 Keychain 逻辑已实现并有 Rust/接口测试，但无 Tauri GUI 自动化，保存→重启的完整链路未自动验证。
9. **复杂版式**：双栏正文已处理；三栏、跨栏表格/公式、竖排文本仍按文本块降级，未做结构还原。
10. **桌面自动验收**：通过环境变量 `COSCIENCE_START_ROUTE` + `COSCIENCE_QA_PROBE` 在真实 `.app` 的 WKWebView 内读取 canvas/文本并自动点击解析按钮；这是桌面 PDF/刷新证据，不代表 GUI 全流程自动化。
11. **检索效果边界**：6/6 是 Mock 查询重写下的原文命中；不代表真实模型回答正确，也不代表 300 秒性能。向量仅为可选增强，基线未证明优于关键词主线。
7. **跨平台**：仅在 macOS arm64 实测；Windows 打包目标未验证。
12. **真实旧文献重解析（2026-12-14）**：旧 reprocess 任务 `task_01M9R6AP7VVFRK4SRRXY12HXAR` 曾为 `PARSE_FIDELITY_FAILED`，旧失败证据保留在 `artifacts/reprocess-fidelity-before-author-fix.json`。最终在已安装的 `/Applications/CoScience.app` 中执行 `task_01M9S8X5JZNGZQH9981VVPNGA9` 为 `complete`：新 ParseRun `pr_01M9S8X94DBK1SPAARZV1ENB9R` succeeded / adapter-6，19 页、286 块、214 active evidence，quality good、text_layer_ratio 1.0、page19 作者单位编号边界保留、`model_calls=0`；旧 adapter-3 ParseRun 保留，193 条旧证据标 superseded 未删除，21 文献/44 消息/13 消息证据链接/3 疑问等旧行与 baseline 一致。详见 `artifacts/final-app-reprocess.json`、`artifacts/final-app-baseline.json`。**未做真实供应商生成 smoke；桌面剪贴板/侧栏联动、Windows、Apple 分发签名/公证仍未完全验证。**
13. **最终验收与安全回收（2026-12-14，main `dab6a2c`）**：后端 **2328 passed / 9 skipped / 0 failed**（466.87s；安全相关 **89 passed**）；前端 **300 tests / 54 files**、build **152 modules**；AI runtime typecheck + **112 tests / 11 files**；Ruff 通过；Rust **49 passed**；E2E **35/35**（固定快照 `artifacts/e2e-final-35.json`；旧 `apps/web/test-results/e2e-report.json` 可变路径仅阶段历史）；security canary `artifacts/security-canary.json` 为 `passed/full`、15/15 legs、69 checks、0 problems，`process_cleanup.remaining=[]`；`original-fidelity-acceptance.json`（2026-12-14T03:39:51.501999Z）**passed/failures=[]**（9 样本、1 篇 standard 回退、不推荐 B）。`/Applications/CoScience.app` 已安装且 desktop/sidecar/runtime SHA 与 target bundle 一致；`signed=false`，仅本地开发签名。**真实供应商生成 smoke、桌面剪贴板/侧栏联动、Windows、Apple 分发签名/公证仍未完全验证。**
14. **已知待修：真实用户矩阵冲突（2026-12-14）**：`task_01M9S9NMX7JQRVTB5NGKK6KYBE` 为 `partial`；matrix 阶段 `MODEL_SCHEMA_VIOLATION`，violations 为 `cells[2]`、`cells[3]` 的 `not_reported_requires_empty`，`matrix_cells=0`；P1/P4/P5 claims=0，P2/P3 虽有 5 claims 但 `status_ok=false`，摘要缺失或旧版本不可复用。需处理 not_reported 与正文/证据冲突、补齐/更新卡片后重跑矩阵，**不得放宽校验**。截图中的 XY12HXAR 等失败属历史，1VVPNGA9 已解析成功；不得写成真实供应商生成已全部成功。

## 7. 数据与隐私

- 数据库、PDF 托管副本、导出与日志都在 `COSCIENCE_DATA_DIR`（默认 `.coscience/`）。
- 本地 API 只绑定 `127.0.0.1`，校验 Host/Origin 与握手 token。
- 只向模型发送当前任务所需的文本片段与证据别名，不默认发送整本 PDF。
- 无遥测、无第三方崩溃上报、无 CDN 运行时依赖。

> AI生成
