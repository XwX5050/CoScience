# CoScience 后端兼容式分域重构设计

## 背景与目标

当前后端约 1.2 万行业务代码。基线记录为 Ruff 通过、既有 pytest 全绿；多轮只读审计发现现有套件未覆盖的真实缺陷：幂等冲突产生额外任务、证据作用域绕过、live 请求混入 Mock 字段、矩阵增量生成缺输入、合并撤销异常等。

目标是在不改变合法请求的外部行为、数据库格式和证据链语义的前提下，修复已确认缺陷，并把单体文件拆成职责清晰、可独立测试的模块。重构不是推倒重写，也不以文件行数作为唯一验收标准。

## 方案比较

1. **兼容式分域重构（采用）**：保留 FastAPI、SQLAlchemy、SQLite 和现有 URL/响应/表结构；先补失败测试，再修缺陷并抽取模块。风险可控，既有测试套件作为行为安全网。
2. **推倒重写**：另建 schema、服务框架和接口。可重新设计但会让现有证据、迁移、桌面端和前端契约同时失效，不采用。
3. **只修当前报错**：改动较小，但会保留 analysis/tasks/router 等单体文件的耦合，后续仍难维护，不采用。

## 非协商约束

- 合法请求的 URL、状态码、响应键、SSE 事件和任务状态保持兼容；非法或不安全输入可以修正为明确的 4xx problem+json。缓存命中可以减少模型调用；已确认缺陷导致的重算按“兼容性决策”执行，不以兼容性为名保留错误复用。
- 不新增或修改数据库迁移，不改变 Evidence ID、Evidence 版本保留策略、合并快照格式和 Artifact 身份格式；缓存有效性修复只允许影响后续复用判断。
- 保留 `app.models` 和现有导入路径。拆分文件时保留兼容 re-export，包括测试已经直接导入的辅助函数。
- 保留 `PARSER_MAJOR=1`，不改变 block 边界、坐标、页序和 Evidence ID。任何会改变这些结果的解析算法改造不在本轮。
- 不引入新依赖、不引入 async SQLAlchemy、不添加 Repository/UnitOfWork 框架。
- Mock 测试钩子 `faults`/`acceptance` 保持可用；live 请求不得携带 Mock 专用字段或本地握手 token。
- 本轮不新增产品功能或范围，只修复已确认缺陷、保持兼容并同步文档。
- 工作区无 Git 元数据，不执行 commit/worktree。基线源码保存在 `.temp/backend-refactor-baseline-20261126`。

## 兼容性决策（第六轮校正）

早期文档中的若干推定已被兼容性证据否决。以下口径以当前代码和回归测试为准，后续审查不再沿用旧表述。

1. **旧模板 PATCH 不是 409。** 对任意版本（含已 superseded 的行）执行 PATCH 返回 200，并在版本链上生成 `chain max + 1` 的新不可变行；链内其他 active 行全部置为 inactive，新行是唯一 active。变更 diff 与 Revision 快照相对“被编辑的那一行”，内容是否失效下游则相对“当前 active 行”判断：与当前 active 行内容相同则不失效。见 `server/app/services/templates.py:373`、`tests/test_refactor_template_compat.py`、`tests/test_quality_projects_templates.py`。
2. **摘要无证据的 `direct` 是 unverified，不是 not_reported。** `summary_sentences` 中有实质文本但 `evidence_ids` 为空时，归一为 `unverified` 并附 `verification_note`，保留模型文本、交给复核；不伪造“论文未报告”，也不触发负向检索。显式 `unverified` 同样补 note；只有显式 `not_reported`（及冲突标记）才触发负向检索。通用/模板字段没有证据时仍沿用 R13 的 `not_reported` 口径。`evidence_ids` 不是字符串数组时是致命 `MODEL_SCHEMA_VIOLATION`，不做静默归一。见 `server/app/services/paper_cards.py:463`、`:426`、`tests/test_review_card_summary_edges.py`、`tests/test_quality_cards.py`。
3. **紧凑多表页优先保持 legacy block/Evidence ID。** 同一页多个表格可以拆成独立 zone，但 zone 只用于来源分类；段落分组始终使用 legacy 单带。紧凑页的表格区因此仍按 legacy 单带分组，可能形成一个合并 block，两块表格之间的正文也可能留在其中；关键是不因 zone 拆分而改变 block 文本、`block_no`、bbox 或 Evidence ID，这是为证据链兼容付出的已知代价。见 `server/app/parsing/pdf_sources.py:162`、`server/app/parsing/pdf.py:252`、`tests/test_refactor_parsing_compat.py`。
4. **矩阵可在 complete/stale 时本地重建，不额外调用模型。** 旧矩阵为 `complete` 或 `stale`，且其 `validity_key` 仍匹配当前 model/stage fingerprint/profile/parser/template 和旧 cell 的 card versions，并且当前所有 active `(document, dimension)` 对都有签名一致的 carried cell 时，直接重建矩阵记录，不调用模型。`partial`/`draft` 永不本地复用；模型、prompt/schema、profile、parser、模板或卡片字段签名变化时，重算受影响维度或全部列。见 `server/app/services/matrices.py:552`、`:589`、`:651`、`tests/test_review_matrices_validity.py`。
5. **矩阵导出只接受 complete。** `stale`、`draft`、`partial` 不会作为完整矩阵导出，只记录一条 matrix omission 并说明状态；缺论文或缺列的矩阵不能伪装成完整产品。见 `server/app/services/export_collect.py:340`、`tests/test_review_export_edges.py`。
6. **导出默认阻断失效证据，归档/省略走 warnings/omissions。** 只要被导出产物引用非 active 证据（invalid、superseded 等）或 out-of-scope、已归档证据，默认返回 `EVIDENCE_STALE`（409）；`allow_unverified` 只把阻断降级为 issue 列表，并为不存在的 ID 生成显式 missing locator，不静默过滤。归档文献、旧报告、partial material item、stale/draft/partial matrix 等不阻断整个项目导出，而是进入非阻断 `warnings`/`omissions`，导出 UI 明确展示“以下内容未包含”。见 `server/app/services/exports.py:80`、`server/app/services/export_checks.py:92`、`server/app/services/export_collect.py:330`、`apps/web/src/features/exports/ExportDialog.tsx:280`。
7. **合并撤销严格逆序。** 同一项目存在更晚且未撤销的合并操作时，撤销较早操作返回 `CONFLICT`（409），scope 带 `later_operation_id`，且不修改任何行；必须先撤销最新操作，再撤销更早操作。撤销仍只恢复属于该快照且未被后续修改的状态。见 `server/app/services/merge.py:537`、`tests/test_review_merge_edges.py`。
8. **旧库 stage 指纹变化可能造成一次重算。** `validity_key` 由当前 `SYSTEM_PROMPT`、当前 stage schema、抽取/阶段逻辑版本、当前请求模型和 live profile 计算；卡片/矩阵自己保存的 `prompt_hash`、响应模型 ID 只作 provenance，不参与复用判定。旧库中按旧指纹生成的产品在首次复用检查时可能重算一次，重算后按新指纹稳定；模型/prompt/profile 真正变化时继续重算，而不是沿用旧结果。见 `server/app/services/validity.py:51`、`server/app/services/tasks.py:702`、`tests/test_refactor_validity_integration.py`。

## 目标结构（第六轮实际边界）

### HTTP 与应用组合层

`api/v1/router.py` 只做聚合。实际域路由为 projects（项目、导入、analyze、矩阵读模型与 cell verify）、documents（详情、文件、分页、重解析、批注、进度、报告）、materials、templates、tags、merge、evidence、conversations、userdata（questions/notes/settings）、tasks（任务、exports、events）；共享的 request state、序列化、校验和后台任务管理在 `api/v1/common.py`。analysis/exports/events/settings 没有单独路由文件，分别落在 projects/tasks/userdata，避免为形式统一新增文件。`main.py` 继续负责 lifespan、middleware 和异常映射。

应用关闭时取消并等待 chat 后台协程，然后停止 TaskRunner、关闭解析池和数据库。所有未预期异常记录服务端堆栈，客户端仍收到统一 `INTERNAL_ERROR` problem+json。

### 分析与证据

`analysis.py` 是兼容入口；卡片在 `paper_cards.py`，矩阵在 `matrices.py`，API 读模型在 `views.py`；共享的证据索引、profile/validity 和模板逻辑在 `analysis_shared.py`、`evidence.py`、`validity.py`、`templates.py`。卡片和矩阵按当前 stage 指纹与请求模型 ID 判定复用，响应模型 ID 仅作 provenance。

模型输出先经过统一形状校验，再进行 alias、项目、论文、来源和 stance 校验。无证据的直接陈述不得伪装成已核验；具体归一规则见“兼容性决策”第 2 条。

### 任务、会话与模型调用

`tasks.py` 保留 `TaskRunner` 单一公共实现和事务/协程生命周期；verify 抽到 `task_verify.py`，复用判定走 `validity.py`，没有为了行数把 runner 拆成多个互相调用的小 runner。取消注册在 `cancellation.py`，SSE 事件在 `events.py`。所有子协程结束后任务才可进入终态；取消、deadline、resume 和进度记账采用同一套规则。

`chat.py` 保留会话 API 与 turn 执行；证据范围在 `chat_scope.py`。selected evidence 必须受 document scope 和单轮上限约束；查询改写与主回答都透传取消和 run_id。

`llm/gateway.py` 保留账本契约；传输、供应商错误映射、协议预校验和取消执行器在 `llm/transport.py`、`adapters.py`、`validation.py`、`cancellation.py`。失败/重试响应由 `mock_responses.py` 提供；不在本轮引入连接池生命周期改造。

### 文档、检索、材料与导出

`pdf.py` 保留解析编排与兼容 re-export；几何、行/栏布局、元数据和来源分类在 `pdf_geometry.py`、`pdf_layout.py`、`pdf_metadata.py`、`pdf_sources.py`，解析池在 `pool.py`。旋转页的 page text 与 metadata 复用同一份旋转感知行数据；多表 zone 只影响来源分类，不移动 block 边界。

`documents.py` 是导入/生命周期/进度兼容入口；解析持久化在 `documents_persist.py`，文献库查询在 `documents_query.py`。`retrieval.py` 是检索兼容入口；候选、RRF 和查询文本识别在 `retrieval_candidates.py`、`retrieval_rrf.py`、`retrieval_text.py`；查询扩展/改写、关键词、向量和数字识别留在 `query_expansion.py`、`query_rewrite.py`、`keywords.py`、`vector_index.py`、`numeric.py`。项目/论文过滤在任何 fallback 中都不得丢失。

`materials.py` 是兼容入口；缓存身份、Artifact 存取、材料和报告生成在 `materials_reports/` 下。`exports.py` 是兼容入口；数据收集、证据预检和格式化在 `export_collect.py`、`export_checks.py`、`export_format.py`。导出语义见“兼容性决策”第 5、6 条。

`merge.py` 内部按快照校验、冲突检测和恢复分段，保持 `undo_json` 格式与单事务边界；`userdata.py`/`tags.py` 保持小模块，不为了形式统一重写。

## 数据流与错误处理

主数据流不变：HTTP → service → SQLAlchemy transaction → local Artifact/event；模型调用只接收白名单证据片段，返回 alias 后由本地校验并渲染真实 Evidence。

所有错误码必须进入目录或有明确的任务内部错误分类。供应商 4xx 保留可读、脱敏的摘要；未发请求的 deadline 不得记为 unknown/可能已计费。禁止把原始模型输出写入固定 `/tmp` 文件。

## 测试基线

- **解析 golden**：`fixtures/expected/parsing_compat_golden.json` 由 `server/tests/freeze_parsing_golden.py` 从基线 parser（1.2、`PARSER_MAJOR=1`）生成，覆盖 P2/P3/P4 与 `spaced_two_tables.pdf`，锁定 page/block 文本、`block_no`、bbox、kind/section/indexed 标志和 Evidence ID 取值；`tests/test_refactor_parsing_compat.py` 逐篇对照。该文件是解析兼容基线，不是 live 模型或现场性能证据。
- **兼容入口/契约**：`tests/test_analysis_import_paths.py`、`test_refactor_template_compat.py`、`test_refactor_export_compat.py`、`test_refactor_parsing_compat.py`、`test_import_paths.py` 锁定公共导入路径、模板版本链、导出历史和解析/Evidence 身份。
- **质量与审查回归**：`tests/test_quality_*.py`、`tests/test_review_*.py` 固化本轮及前序审查确认的缺陷（摘要证据、模板链、矩阵复用、导出预检、合并逆序、任务恢复等）；具体用例名可直接作为行为证据，不在本文记录通过数。
- **合成验收清单**：`fixtures/expected/acceptance.json` 明确 `synthetic=true`、`unverified`，用于六篇导入→分析→矩阵→问答→导出的结构回归和检索用例；不能据此宣称真实论文现场效果或 live 模型已验收。

最终 Ruff、完整 pytest、前端单测/构建、真实 sidecar E2E 和桌面检查由主 agent 统一执行；本文不预填未复核的通过数字。

## 实施顺序

1. 保存基线，按域新增唯一命名的失败回归文件并确认红测。
2. 并行实施互不共享写入文件的域任务；`analysis.py` 由单个 agent 先纯拆分。
3. 拆分后并行修复卡片、矩阵和跨域集成问题。
4. 规格符合性审查，修复漏项；随后代码质量审查，修复质量问题。
5. 第六轮补齐兼容性决策与回归；最后做全量后端、前端、真实 sidecar E2E 和桌面检查，并重新生成、核对 OpenAPI。

## 验收

- 每个行为修复都有先失败后通过的回归测试；每个新函数/模块有 focused test。
- Ruff、完整 pytest、前端单测/构建、真实 sidecar E2E 和桌面 `cargo check`/`cargo test --lib` 全部通过；以最终命令输出为准。
- 验证六篇导入→分析→矩阵→问答→导出主流程，核对模型调用与 Evidence 归属；确认矩阵本地重建不额外调用模型，导出 blockers/warnings 与 UI 展示一致。
- 无真实供应商凭据时，只能确认协议级 HTTP 行为，不能宣称 live 模型效果或现场性能已验收。
