# Backend Compatible Modular Refactor Implementation Plan

> **状态（2026-11-26 第六轮）**：实现已完成，当前 Ruff 通过；最终 pytest、前端、真实 sidecar E2E 与桌面验证由主 agent 执行。本文件保留任务边界和验收口径，不再用复选框表示逐项完成状态，也不预填未复核的通过数字。

**Goal:** 保持现有 API、SQLite 与证据链兼容，修复审计确认的后端缺陷并完成分域模块化。

**Architecture:** 保留 FastAPI/SQLAlchemy 公共入口，以兼容 facade + 小职责模块逐步拆分。每个缺陷先用独立回归测试锁定，非法输入只改变错误响应，不改变合法业务结果。

**Tech Stack:** Python 3.11+、FastAPI、Pydantic 2、SQLAlchemy 2、SQLite、httpx、pytest、Ruff。

---

## 通用执行规则

- 工作目录：项目根目录；本文编写时无 Git 元数据，不执行 commit。
- 基线源码：`.temp/backend-refactor-baseline-20261126`；基线记录为 Ruff 通过、既有 pytest 全绿，不在此复制易失的通过数。
- 每个实现 agent 只能修改任务明确分配的生产文件和唯一测试文件；不得修改既有测试断言。
- 每个行为任务严格按 RED → GREEN → REFACTOR；纯拆分必须保持公共导入路径并运行完整相关测试。
- 每个任务最后运行 `cd server && .venv/bin/python -m ruff check app tests` 和其范围内 pytest；主 agent 最后统一全量验证。

## 第六轮实际模块边界

- **HTTP**：`api/v1/router.py` 只做聚合；域路由为 projects（项目/导入/analyze/矩阵读模型/cell verify）、documents（详情/文件/分页/重解析/批注/进度/报告）、materials、templates、tags、merge、evidence、conversations、userdata（questions/notes/settings）、tasks（任务/exports/events）；共享逻辑在 `api/v1/common.py`。analysis/exports/events/settings 没有独立路由文件，分别落在 projects/tasks/userdata。
- **分析**：`analysis.py` 兼容入口；`paper_cards.py`、`matrices.py`、`views.py`；共享 `analysis_shared.py`、`evidence.py`、`validity.py`、`templates.py`。
- **任务/会话**：`tasks.py` 保留单一 `TaskRunner` 与事务/协程生命周期；`task_verify.py`、`cancellation.py`、`events.py`；`chat.py` 保留会话 API 与 turn 执行，证据范围在 `chat_scope.py`。
- **文档/检索**：`documents.py` 兼容入口 + `documents_persist.py`/`documents_query.py`；`retrieval.py` 兼容入口 + `retrieval_candidates.py`/`retrieval_rrf.py`/`retrieval_text.py`；另有 `query_expansion.py`、`query_rewrite.py`、`keywords.py`、`vector_index.py`、`numeric.py`。
- **PDF**：`pdf.py` 兼容入口 + `pdf_geometry.py`、`pdf_layout.py`、`pdf_metadata.py`、`pdf_sources.py`、`pool.py`。
- **材料/导出**：`materials.py` 兼容入口 + `materials_reports/`（identity/artifacts/生成/schema）；`exports.py` 兼容入口 + `export_collect.py`/`export_checks.py`/`export_format.py`。
- **合并/用户数据**：`merge.py` 内部按快照校验、冲突检测、恢复分段；`userdata.py`、`tags.py`、`projects.py`、`settings_store.py`、`datetimes.py` 保持小模块。
- **模型**：`llm/gateway.py` 保留账本与公共契约；`transport.py`、`adapters.py`、`validation.py`、`cancellation.py`、`mock_responses.py` 分别负责传输/供应商错误、协议预校验、取消和 Mock 失败响应。

## Golden 与兼容基线

- `fixtures/expected/parsing_compat_golden.json` 由 `server/tests/freeze_parsing_golden.py` 从基线 parser（1.2、`PARSER_MAJOR=1`）生成，覆盖 P2/P3/P4 与 `spaced_two_tables.pdf`，锁定 page/block 文本、`block_no`、bbox、kind/section/indexed 标志、Evidence ID 取值；`tests/test_refactor_parsing_compat.py` 逐篇对照。它是解析兼容基线，不是 live 模型或现场性能证据。
- 兼容入口/契约：`tests/test_analysis_import_paths.py`、`test_refactor_template_compat.py`、`test_refactor_export_compat.py`、`test_refactor_parsing_compat.py`、`test_import_paths.py`。
- 质量/审查回归：`tests/test_quality_*.py`、`tests/test_review_*.py` 固化本轮及前序审查确认的缺陷；用用例名作为行为证据，不在文档记录通过数。
- 合成验收：`fixtures/expected/acceptance.json` 明确 `synthetic=true`、`unverified`，只用于六篇结构回归和检索用例；不能据此宣称真实论文现场效果或 live 模型已验收。

## Tasks

### Task 1: HTTP 契约与域路由

**Files:** `server/app/api/v1/*`、`server/app/main.py`、`server/app/security.py`、`server/app/errors.py`、`server/tests/test_refactor_http_contract.py`

- 为幂等键同 key 不同 body、缺失父会话/项目、错误字段类型、非 ASCII token、405 Allow 头、负数 limit 写失败测试，逐一运行确认当前失败。
- 实现同 hash 重放、不同 hash 409 且零新增任务；缺失资源返回 404；非法类型返回 422；认证失败返回 401；保留 405 状态和 Allow。
- 将服务端 provider_mode 放在客户端 scope 之后合并；为 ready probe 使用唯一文件名；关闭时取消/等待 `bg_tasks`。
- 按实际域拆路由并保持 `api_router` 聚合及所有 URL/响应形状；不批量替换 Pydantic 请求模型。
- 运行 smoke、integration、round2/3/4/8/14 和新增契约测试。

### Task 2: 项目、设置与时间序列化

**Files:** `server/app/services/projects.py`、`settings_store.py`、`validity.py`、`datetimes.py`、必要时新增小 helper；`server/tests/test_refactor_projects_settings.py`

- 为空白 PATCH、错误类型/空项目名、畸形/userinfo URL、空模型、SQLite 读回时间无时区写红测。
- 统一字符串规范化，空语义变化不创建画像版本/失效产物；设置值校验通过后才修改 runtime/持久化。
- 用共享 UTC serializer 保证创建响应与数据库读取响应一致；保留现有键集合。
- 合并重复的项目摘要/默认模板辅助逻辑但保留各端点形状；限制 bootstrap 文档查询数量。
- 运行项目、设置、旧库迁移与 round4 测试。

### Task 3: analysis 纯拆分（先行任务）

**Files:** `server/app/services/analysis.py`，新建 `paper_cards.py`、`matrices.py`、`views.py`、`analysis_shared.py`；`server/tests/test_analysis_import_paths.py`

- 用导入测试锁定 `generate_paper_card`、`generate_matrix` 和现有测试直接引用的 helper 路径。
- 不改行为地移动卡片与矩阵实现，`analysis.py` 只做兼容 re-export；不得同时修缺陷。
- 删除 `/tmp/coscience-diag.log` 写盘单独留到矩阵行为任务，避免混入纯拆分。
- 运行 round2/3/4/9/9.1/13 全部相关测试和 Ruff。

### Task 4: 卡片、摘要与模板（Task 3 后）

**Files:** `server/app/services/paper_cards.py`、`templates.py`、`evidence.py` 及卡片共享模块；`server/tests/test_refactor_cards.py`

- 为乱序 summary slot、非数组 `evidence_ids`、非法字段形状、摘要无证据 direct、旧版本模板 PATCH、返回/落盘 claim mapping 不一致写红测。
- 按 slot 映射重排；非字符串数组证据记录 fatal violation；非法模型形状返回 `MODEL_SCHEMA_VIOLATION`。
- **摘要无证据 direct 归一为 `unverified` 并附 `verification_note`，不伪造 `not_reported`，也不触发负向检索；通用/模板字段无证据仍按 R13 记 `not_reported`；只有显式 `not_reported`（及冲突标记）才触发负向检索。**
- **旧版本模板 PATCH 返回 200、不走 409：生成链上 `max+1` 的新不可变行，链内仅新行 active；diff/Revision 相对被编辑行，与当前 active 行内容相同则不失效下游。**
- 为单次生成建立请求内证据索引，去除重复扫描/O(n²) 排序；保持 alias 和证据来源语义。
- 运行 round9/9.1/13、evidence、numeric 与新增测试。

### Task 5: 矩阵、差异组与本地复用（Task 3 后）

**Files:** `server/app/services/matrices.py`、`views.py` 及矩阵共享模块；`server/tests/test_refactor_matrices.py`

- 为新增论文时空 dimensions、跨论文单元格证据、A/A/B 与空差异组、relation 漂移、软删除后视图漂移写红测。
- 以缺失 `(document,dimension)` 计算模型输入；严格拒绝跨论文单元格证据；差异边先按论文去重再选两边，空组跳过。
- **旧矩阵为 `complete`/`stale`，`validity_key` 与当前 model/stage/profile/parser/template 及旧 cell card versions 一致，且所有当前 active `(document,dimension)` 对都有签名一致 carried cell 时，本地重建矩阵记录，不额外调用模型；`partial`/`draft` 不本地复用；模型、prompt/schema、profile、parser、模板或卡片签名变化时重算受影响维度或全部列。**
- relation 统一为设计文档枚举并兼容映射旧模型词；清除固定 `/tmp` 原始输出写盘。
- matrix_view 从矩阵实际单元格/差异侧派生历史文档集合并批量查询 EvidenceLink。
- 分离模型 alias 与携带数据映射，规范 stance/text/evidence 约束；运行 round2/9/9.1/13。

### Task 6: 持久任务、恢复与指纹

**Files:** `server/app/services/tasks.py`、`cancellation.py`、`events.py`、`task_verify.py`、`server/app/parsing/pool.py`，可新增 task helper；`server/tests/test_refactor_tasks.py`

- 为非 CoScienceError 兄弟协程、旧 parser resume、过期 deadline resume、verify 取消、单篇 matrix、进度/attempt、去重键遗漏写红测。
- 等所有子协程结束后 finalize，并防止终态后写进度；成功 parse 也必须复核当前复用条件。
- resume 使用保存的本轮预算刷新 deadline 并清旧终态元数据；verify 绑定 task/当前矩阵且感知取消。
- matrix 少于两篇返回 VALIDATION_FAILED；verify 终态记账且 resume 不超过 total；去重覆盖 stage/faults/deadline。
- **旧库卡片/矩阵的 `validity_key` 是旧 stage 指纹时，首次复用检查可能重算一次；重算后按当前指纹稳定。存储的 `prompt_hash`、响应 `model_id` 只作 provenance，不参与复用判定；模型/prompt/profile 真变化继续重算。**
- 信号量后重查取消/deadline，关闭解析池；运行 faults/recovery、round2/3/4/6。

### Task 7: PDF、文档与证据版本

**Files:** `server/app/parsing/pdf.py` 与新 parsing helper、`server/app/services/documents.py`；`server/tests/test_refactor_documents_parsing.py`

- 为 0/90/180/270 page.text/title/author/DOI、多表 zone、复用 Evidence provenance、真实状态枚举和恢复状态写红测。
- 每页只生成一份旋转感知行数据供 page text/metadata/blocks 使用；多个表格按独立 zone 分类。
- **多表 zone 只用于来源分类；段落分组始终使用 legacy 单带，紧凑多表页不因拆 zone 改变 block 文本/`block_no`/bbox/Evidence ID，表格区可能保持为一个合并 block。**
- **用 `fixtures/expected/parsing_compat_golden.json` 锁定上述身份；`server/tests/freeze_parsing_golden.py` 只在基线备份存在时重新生成，禁止用当前实现自证。**
- Evidence 复用刷新 parser_version/raw quote/offset 并保留人工 invalid/superseded；接通现有 `PARSER_MAJOR=1`，不提升 major。
- 将几何/布局/metadata/source 分类和导入/persist/filter 拆成小模块，保留 `pdf.py`/`documents.py` 公共入口。
- 运行 round2–6、round13/14、真实开放论文解析回归；不得改变 block 边界或 Evidence ID。

### Task 8: 检索与查询文本

**Files:** `server/app/services/retrieval.py`、`query_expansion.py`、`query_rewrite.py`、`vector_index.py`、`numeric.py`；`server/tests/test_refactor_retrieval.py`

- 为 document_id fallback 丢失、中文紧邻 P1、5 mg/kg/min、negative check 重复和 trace 重复写红测。
- 空文档范围必须返回空，不得回退全项目；用 ASCII 安全 lookaround 识别 P 编号，保留无匹配时既有兜底。
- 只把独立 m/M 当“百万”，质量/时间单位不放大；negative check 计算一次并只写最终关联行。
- 抽取查询文本、候选检索和 RRF helper，保持 FTS/LIKE 配额、项目隔离、向量降级和事件循环非阻塞。
- 运行 round7/8、numeric、local workflow 测试。

### Task 9: 会话与 turn 生命周期

**Files:** `server/app/services/chat.py` 与 `chat_scope.py`；`server/tests/test_refactor_chat.py`

- 为最新 N 条消息、evidence 绕过 document scope、selected evidence 超过 12、rewrite 取消/run_id、strengths 反链写红测。
- 查询最新 N 条后按 seq 升序返回；selected evidence 同项目、active、未删除且在 document scope 内，并统一截断。
- rewrite 透传 cancel/deadline/run_id，CANCELLED 不得降级 fallback；问题 conversation 关联在 create_turn 建立。
- strengths/omissions 的证据统一去重并进入 MessageEvidenceLink；不擅自改变全局无项目会话语义。
- 运行 round2/3/8/12、integration review 与新增测试。

### Task 10: 模型网关与协议

**Files:** `server/app/llm/gateway.py`、`adapters.py`、`transport.py`、`validation.py`、`server/app/api/mock_stub.py`；`server/tests/test_refactor_llm.py`

- 为 live 无 coscience_mock/X-Mock-Fault、外层取消取消 HTTP、4xx 摘要、非法 effort、deadline 账本、repair tokens 写红测。
- Mock 字段只在非 live 发送；外层取消同时取消并等待 request_task；live 移除 X-CoScience-Token。
- 供应商错误保留脱敏摘要，非法协议参数请求前 VALIDATION_FAILED；未发请求不得记 unknown，repair tokens 累加。
- 抽传输/错误映射/预校验/取消 helper，保留 `ModelGateway.complete_json` 和账本 schema；不为连接复用扩大 lifespan 改造。
- Mock repair 保留原 stage，无法解析返回 400；运行 model protocols、faults/recovery、取消测试。

### Task 11: 材料、报告与导出

**Files:** `server/app/services/materials.py`、`exports.py`、`materials_reports/*`、`export_collect.py`/`export_checks.py`/`export_format.py`；`server/tests/test_refactor_materials_reports.py`、`test_refactor_exports.py`

- 为 focus 空格恢复、relevance 复用、非法模型结构、归档/旧报告导出、历史证据 superseded、invalid active 证据和路径边界写红测。
- focus 统一 strip；relevance 是读取筛选而非重新生成/覆盖模型评级的理由；错误 document_id/缺 sections/cards 拒绝 ready。
- **导出默认阻断任何被导出产物引用的非 active 证据（invalid/superseded 等）或 out-of-scope/archived 证据，返回 `EVIDENCE_STALE`（409）；`allow_unverified` 只降级为 issues + 显式 missing locator，不静默过滤。**
- **只导出当前 active 文档的当前材料/报告和 `complete` 矩阵；归档文献、旧报告、partial material item、`stale`/`draft`/`partial` 矩阵进入非阻断 `warnings`/`omissions`，不永久阻断整个项目；导出 UI 展示“以下内容未包含”。**
- 分离 Artifact identity/store、生成、导出 collect/check/format；保持 checksum、CSV 防注入和响应键。
- 运行 round10/11/12、materials/report/export 全部测试。

### Task 12: 合并、用户数据与文献库

**Files:** `server/app/services/merge.py`、`userdata.py`、`tags.py`；`server/tests/test_refactor_merge_userdata.py`

- 为自由批注撤销、进度合并、撤销后矩阵已重建、问题链接顺序写红测。
- **撤销严格逆序：存在更晚且未撤销的合并时返回 `CONFLICT`（409，scope 带 `later_operation_id`），不修改任何行；先撤销最新操作，再撤销更早操作。**
- 修正 `.items()` 撤销迭代；进度按确定性规则合并；只恢复仍属于该合并快照的矩阵状态。
- 抽快照/恢复 helper，保持 undo_json 格式、证据批注留原版本和 DOI/SHA 精确候选策略。
- tags 小模块不做无收益重写；运行 round12/14、merge safety、userdata 测试。

### Task 13: 两阶段审查与整体验收

**Files:** 仅用于修复审查确认的问题；测试按域归属。

- 每个域先做规格符合性审查：逐项核对本计划、非协商约束、兼容性决策与新增回归，不接受“接近完成”。
- 规格审查通过后再做代码质量审查：依赖方向、事务/协程生命周期、重复逻辑、注释漂移和测试质量。
- 运行 `cd server && .venv/bin/python -m ruff check app tests && .venv/bin/python -m pytest -q`。
- 运行 `corepack pnpm --dir apps/web test`、`corepack pnpm --dir apps/web build`、`corepack pnpm --dir apps/web test:e2e`。
- 运行 `cd apps/desktop/src-tauri && cargo check && cargo test --lib`，用真实 sidecar 走六篇主流程。
- 重新生成 OpenAPI 并核对所有路由；更新受结构变化影响的 README/注释，清理本轮临时测试产物，保留基线备份。
- 最终结果以命令输出为准；无真实供应商凭据时只确认协议级 HTTP，不宣称 live 模型或现场性能已验收。
