# 原文优先的解析保真与阅读器设计（FIDELITY37，修订版）

- 日期：2026-12-13
- 状态：方案 A 已获用户确认；本修订版待复审，尚未实施产品代码
- 基线：`main=7a9a354`，工作分支 `feat/fidelity37-original-first-reader-and-ver`
- 用户原话：“好，那就先来 A 吧。如果不达标，那就退回到 B 来选择吧”
- 修订原因：首版计划把“非表格图形正文”纳入硬门禁、用短文本启发式过滤证据、把无单位小整数一律降级、并简化阅读器导致功能回退；本版逐项纠正。

## 0. 结论摘要

采用**方案 A**：保留现有分层快速解析（flash→basic→standard），只修复已经复现的四类保真缺陷：图片内的**表格正文**被丢弃、表格图注未被门控识别、有真实表格增益时仲裁仍保留低档结果、表格 HTML 被压平。增加**可复现的正文 golden**和**运行时保真门禁**；快速结果不达标时自动整篇 `standard` 重解析（**方案 B 回退**），仍不恢复 pdfplumber。

阅读器改为**默认 PDF.js 原始页**，但保留现有 `PdfPage` 的解析入口、进度、深链接、批注、取消/重试/错误提示和重排能力；重排移入“重排（辅助，非原文）”抽屉。证据映射改为 `block_id` 优先、规范化 quote 与 bbox 交叠兜底。

先写死判定边界：

- **单篇 A 内部回退**：tiered 结果未过保真门禁 → 同篇 `standard` 重解析；标准通过则采用标准结果，A 仍可接受。
- **方案 B 建议**：8 篇验收样本中，去重后的真实失败样本有 ≥2 篇需要标准回退或标准仍失败，才建议全局默认切到标准；非表格图形的图片标签**不计入**失败。
- **标准仍失败**：该样本本轮失败，保留旧解析与原 PDF 可读，不写入新结果；不得因为“分数更高”把失败描述为通过。

## 1. 实测事实与根因

### 1.1 解析与正文

| 事实 | 证据（本机只读复现，数值以原始返回为准） |
| --- | --- |
| 运行库 20 篇已解析：9 篇 legacy 1.2、2 篇 legacy 1.1、9 篇 adapter-3、0 篇 adapter-5；最新 4779 个 block 的 `block_type` 全为 NULL | 运行库 `~/Library/Application Support/com.coscience.local/coscience.sqlite3`；M35 survey |
| legacy 解析存在词粘连（如 `generateapowerfultabular`） | M35：Nature legacy 1.2 仅约一半页文本词以整词出现在 block 文本中 |
| adapter-5 flash 把表格放进 `image.image_body`，适配器只保留 caption/footnote | P1 0-based 第 5 页 flash 原始块：`image_caption` + `image_body`（原始返回 532 字）+ `image_footnote`；`mineru_adapter.py:195-243` 只遍历 caption/footnote |
| 同页 basic 能返回 `table_caption` + `table_body` | 本机复算：flash `recall=0.8373`、`low_text_recall`、content 2948；basic content 3279、`nonempty_tables=1`；`arbitrate(..., ["low_text_recall"])` 返回 `kept_lower` |
| 表格 HTML 被压成一行 | `mineru_adapter.py:156-159`、`:188-192`；P6 当前解析的 table block 无换行 |
| golden 只记录长度/类型/bbox/偏移 | `scripts/parse_benchmark.py --write-golden`；`fixtures/expected/tiered_parsing_golden.json` 的 blocks 无 `text` |

补充边界：P1 `image_body` 原始 532 字是只读观测；清洗后的字符数、行数、列数由实际 HTML/原始返回决定，本设计不把这些数值写成验收常量，也不把“空格”猜成列。

### 1.2 阅读器

`PdfPage.tsx:573-650` 主区是重排文章（`reader.css:85` 限宽 800px）；PDF 在右侧 372px 栏（`PdfPage.tsx:698-761`），画布被 `reader.css:282-296` 的 `max-width:100%` 钳制；无翻页按钮。透明 `.selectable-block` 渲染的是解析 block 文本，不是 pdf.js 原生 textLayer；证据映射 `buildEvidenceMap`（`PdfPage.tsx:37-44`）只按 `quote.trim() === block.text.trim()` 匹配。

现有 `PdfPage` 还带有必须保留的功能：`POST /documents/{id}/reprocess {stage:"parse"}` 与 NOT_PARSED 入口、`PUT /documents/{id}/progress`、`?page=`/`?evidence=` 深链接、批注 POST、PDF 取消/重试/错误提示、重排的 furniture/references 过滤。首版计划用整文件替换删掉了这些能力，本版改为增量改造。

### 1.3 证据、数字与状态

- 当前 14 张卡、70 条摘要：52 ok、1 not_reported、17 needs_review（15 not_reported_conflict + 2 unverified）。15 条冲突中 11 条与 P3 封面/目录候选有关。
- `candidates_for_document`（`retrieval.py:167-207`）只按 section 分桶取前 12；`search` 先取候选再按 section 权重排序，没有封面/标题/家具过滤；`search_rrf` 以 `limit=80` 取候选后再过滤会丢证据。
- numeric 在粘连证据 `datasetswithupto10,000samplesand500features` 上找不到 `10,000`/`500`；`CatBoost 9`/`XGBoost 7` 被上下文判为关键数字。`_item_needs_review`（`paper_cards.py:364-372`）把“无证据”一律当需要核验，干净 `not_reported` 被误标。
- `chat.py:1075-1092` 把模型 `verification_note` 与数字/方向检查合并成一个 note，前端 `Thread.tsx` 每条引用重复显示“待核验”与说明。
- `support_level` 全部 `unverified`，UI 不读取，不是本轮标签来源；本轮不扩展人工核验，也不伪造 `verified`。

## 2. 目标与非目标

### 2.1 目标

1. 表格图注下的 `image_body`/`chart_body` 转为 `table_body`；表格 HTML 保留行/列；普通图形正文不进入正文召回。
2. 门控识别 `image_caption`/`chart_caption` 中的 Table/表 N；有真实表格增益且正文保留 ≥95% 时接受 `recall=None` 的升级。
3. 保真门禁逐页检查正文、表格和表格结构；公式只排除公式块/区域，不跳过整页；区分采样噪声与真实丢字。
4. golden 默认 `--check`，只有显式 `--write-golden` 才更新；只冻结人工选取的公开原文片段和表格 cell 序列，不冻结脆弱全文。
5. 证据过滤优先使用 `kind`/`block_type`/`section`；封面、标题、家具用保守规则；过滤在 limit/quota 之前完成，并记录排除原因；不改变负向检索语义。
6. 数字只对模型版本上下文做标识符判定，不把所有小整数降级；真实粘连样本在 evidence 侧恢复；DOI/UUID/哈希不被误当测量值。
7. 标签默认不显示“通过”徽标；消息级聚合“N 条引用需复核”，确定性 numeric/direction 失败就地关联，无证据句保留提示；Overview 的核验说明去重一次。
8. 阅读器默认 PDF.js 原始页，保留现有入口、进度、深链接、批注、取消/重试/错误、重排；fit-width 初始缩放；旋转/不同页尺寸正确占位；textLayer 原生划词复制。
9. 旧解析、旧证据、批注和 reprocess 在保真失败后仍可用；失败只记录 task/run 诊断，不把失败 run 记为成功。
10. 验收脚本从真实结果生成 JSON；私有 PDF 从真实库 `documents.stored_path` 解析；不猜路径、不覆盖 golden、不提交构建/验收产物。

### 2.2 非目标

- 不替换 MinerU/docvortex，不引入 GROBID、Docling、Marker、PyMuPDF、新 OCR 引擎或新 PDF 渲染库。
- 不恢复 pdfplumber 作为默认/回退解析器。
- 不实现公式排版、图片资产持久化、跨 block 批注 API 或人工核验流程。
- 不改变负向检索和 `citation_state` 的语义；不把 `support_level` 变成 UI 来源。
- 不扩展 AI runtime 内核；不重写导出协议。
- 不在后台自动重解析全部历史文献。

## 3. 方案 A 设计

### 3.1 表格文本与适配器

新增 `server/app/parsing/table_text.py`：

- `html_table_text(value: str) -> str`：解析 `<table>`，每 `<tr>` 一行、`<td>/<th>` 用 `\t` 分隔；非表格返回空串。
- `looks_like_table_body(text: str) -> bool`：HTML 表格为真；纯文本至少 2 行、至少 2 行各含 2 个以上数字。

`mineru_adapter._block_records` 对 `image/chart`：

1. 先收集 caption；若任一 caption 命中 `^\s*(?:table|表)\s*\d+`，按表格图处理。
2. `image_body`/`chart_body` 有文本且（表格图或 `looks_like_table_body`）→ `AdapterRecord("table_body", text, bbox)`；**非表格图形正文直接忽略**，图形保真由原 PDF 视图负责。
3. `table_body` 的 HTML 用 `html_table_text`；纯文本保留原换行，不把空格猜成列。
4. caption/footnote 保持原顺序；块类型仍走 `block_semantics.py:54-56` 的 `table_body -> block_type=table, kind=table`。
5. `PARSER_VERSION` 提升到 `4.2.3-adapter-6`，`PARSER_MAJOR` 保持 3；旧证据按 quote/hash 重新生成，不沿用不匹配内容。

### 3.2 门控与仲裁

- `_is_table_caption` 对 `text`、`image_caption`、`chart_caption` 检查 Table/表 N（≤300 字）。
- `_table_gate_reason` 在“有表格图注、无 table 块”时产生 `table_caption_without_table`，触发 basic/standard。
- `arbitrate` 非结构分支：`upgraded.recall is None` 且 `table_gain`（nonempty_tables/table_chars 增加）、`content_chars ≥ original*0.95`、order/bbox 不退化 → `kept_higher`；否则保持原行为。

### 3.3 运行时保真门禁

新增 `server/app/parsing/fidelity.py`，纯函数，输入最终 pages、PDFium probes、最终 raw page、routes。

#### 3.3.1 正文指标

- **块集合**：`body_blocks = blocks excluding block_type=="equation"`；`equation_blocks` 只包含“看起来像公式”的块（无句末标点，且含 LaTeX 命令或符号比例高）；普通句子被误标 equation 时仍按正文检查。
- **源 token**：`probe.text` 的 NFKC、去软连字符、行末连字符合并后的字母/数字 token 与中文二字组；减去 `equation_blocks` 中真实公式 token 的**有界重数**（只减公式 token，不整页跳过）。
- **解析 token**：`pages[i]` 非公式 block 的 token。
- `word_boundary`：源英文词（≥3 字母）在解析正文中的整词召回；源词 <20 时 None。
- `text_recall`：源 token 在解析正文中的召回；源 token <30 时 None。
- **采样噪声**：`missing_tokens` 按源行分组；只有缺失行同时满足“缺失 ≥40% token”且“没有任何解析 block 与该行 token 重叠 ≥60%”才计为未解释缺失；这些未解释缺失 token 总数还必须超过 `max(3, 1% 源 token)` 噪声预算，才计入 `text_loss`。部分缺失但单块重叠 ≥60% 的行是重排/OCR 边界差异，不算整句丢失；测试覆盖该边界与真正整句丢失。缺失示例写入诊断，不用单一比例掩盖整句丢失。
- **测试**：同页“公式 + 正文”中正文整句丢失，即使公式块存在且 recall 计算排除公式，仍必须 `text_loss`。

#### 3.3.2 表格指标

- 只从 `table_body` 子块、`table.content` 直接为 HTML 字符串、或**表格图注下的** `image_body/chart_body` 提取 expected table text；普通 image/chart body 不进入正文召回，也不设阈值。
- `table_recall`：expected table token 在最终页文本中的召回，阈值 ≥0.98。
- `table_shape`：expected 来自 HTML `<tr>/<td>`；最终只统计 `kind=="table"` **且 `block_type=="table"`** 的 block 的文本行/制表符列，`table_caption`/`table_footnote` 虽然 `kind=table` 也不能增加行列。只有 expected 是真实 HTML cell 且 ≥2 列时，最终 `<2` 列才触发 `table_structure`；纯文本 expected 只检查行数，不把空格猜成列。
- 快速结果无结构（caption 是表格但最终 `kind=="table"` 的文本无行列）→ `table_structure` 失败，触发一次整篇 `standard`；标准仍无结构则该样本失败。
- 表格图注下的 `image_body` 由 `table_recall` 覆盖，不再单独设 `image_body_recall` 阈值。

### 3.4 标准回退与原子替换

`parse_pdf_file`：

1. 先跑 tiered；`routing.fidelity.status=="failed"` 时用同一 executor 跑一次 `_parse_tiered(force_standard=True)`。
2. `choose_fidelity_candidate` 选择更好者：标准结果通过或失败页更少/评分更高 → 整篇采用标准，`routing.fidelity.fallback="standard"`；标准不更好时保留 fast。无论选择哪个，只要最终 fidelity 仍是 failed，都必须标记 failed，不能因“分数更高”写成通过。
3. `parse_document` 在持久化前检查 `routing.fidelity.status`；failed → 抛 `PARSE_FIDELITY_FAILED`，**不调用 `mark_parse_failed`、不写 ParseRun/Page/Block/Evidence**。任务运行器把 step 记为 failed，diagnostics 只进 step/run；`Document.status` 保持原值，旧 succeeded run 仍是 `page_payload` 来源，原 PDF 和批注仍可读。
4. 首次解析失败时文档保持 `imported`，页面 API 返回 NOT_PARSED，PDF 仍可阅读，可再次 reprocess。
5. `persist_parse` 复用旧 Evidence 时增加保护：只有 `quote_raw` 规范化后与新 block 文本一致且 `quote_hash` 一致才复用；若同一确定性 ID 与不同文本冲突，拒绝覆盖并报 `EVIDENCE_ID_COLLISION`，旧数据不变。解析版本变化本身不禁止复用相同 quote。

### 3.5 正文 golden（默认校验，不自动重写）

新增 `scripts/original_fidelity.py`：

- 默认 `--check`：解析公开 fixtures（`P1..P6` + `spaced_two_tables.pdf`），与 `fixtures/expected/original_fidelity_golden.json` 比较；输出 `artifacts/original-fidelity-check.json`，失败退出非 0。
- `--write-golden`：只有显式指定才更新 golden；更新前打印人工核对清单（公开 PDF 授权、页码、片段、表格 cell、parser 版本）。验收流程（Task 19）只允许 `--check`。
- `--documents <path...>`：本机私有样本；路径必须由真实库 `documents.stored_path` 解析，输出到 `artifacts/`；不读写公开 golden。
- golden 内容与覆盖：
  - provenance（生成时间、命令、parser 版本、Python/平台、PDF sha256、人工核对标记）；
  - **所有适用页都跑 fidelity 指标**；每篇人工核对**代表页**的正文片段，有表格的代表页还包含 cell 行序列（表头行 + 至少 2 行数据）；代表页必须覆盖 6 篇公开论文和 `spaced_two_tables.pdf`，不允许只给 P1/P2/P6 占位；
  - 完整逐页 block 文本只有在实现阶段确认稳定时才保存并逐块比较；否则片段/cell 只证明代表页，不能宣称“全文精确”。当前设计不预先编造未核对的逐页文本；
  - 指标阈值（word_boundary ≥0.98、text_recall ≥0.97、table_recall ≥0.98、table rows/cols 下限）。
- 测试不比较不稳定的完整 block 文本；片段/序列由人工维护，不由解析器随机抽取。公开 golden 在实现阶段从真实 PDF 人工选择并核对。
- 私有样本只在本机 `artifacts/original-fidelity-private.json` 记录实际结果，不提交。

### 3.6 证据候选与检索

新增 `server/app/services/page_filters.py`：

- `cover_page(text)`：首页无 `摘要/abstract`，且命中 ≥2 个封面标记（`引用本文`、`在线阅读`、`您可能感兴趣`、`related articles`、`download citation`、`journal homepage`）。
- `title_like(text)`：只认显式章节标题（Discussion、4. Conclusion、Materials and Methods、3.2 Experimental Setup、摘要、结论。等）；`Data availability`、`N = 87 participants`、`87`、`42.5` 不是标题。
- `usable_evidence(block_kind, block_type, text)`：优先排除 `block_type in {title,heading,header,footer,page_number,reference,figure_caption,figure_footnote,table_caption,table_footnote,footnote}`；legacy 下排除 `kind=="figure_caption"`；再排除 `title_like`。**不再按“短于 48 字且无数字/句末标点”过滤**，`Feedback improves learning.` 等短论点保留。
- `running_furniture(text, page_text, page_bbox, page_height)`：保守规则：跨 ≥2 页出现相同规范化文本，且 bbox 都位于页面顶部/底部 12% 带内，才判家具；没有 bbox 的 legacy 文本只用显式规则（期刊名、DOI 行、页码样式），不按页首位置删正文。
- `evidence_allowed(...)` 组合封面、block kind/type、section、running furniture。

`candidates_for_document`：SQL 取本文件全部候选（不先 limit），过滤后再按 section 轮转取 `limit`；记录 `excluded_by_reason` 到 trace。

`search`/`search_rrf`：

- `collect_candidates` 有界 overfetch（`limit*4`，上限 400），过滤后再 quota；若过滤后不足 limit，做一次有界 offset/backfill（最多 2 页），仍不足则返回实际数量。
- `EvidenceContext` 包含 blocks/page_texts/page_bboxes；过滤在 `apply_per_document_quota` 之前。
- trace 记录 `filtered` 计数与原因；负向检索继续走 `search`，不改变 `hit_count`/`citation_state` 语义。
- 测试：30 条标题/封面证据排在有效正文之前，有效正文仍被选中；短英文正文、页首正文、真实封面各自断言。

### 3.7 数字

- `_deglue_measurements` **只用于 evidence 侧**：`10,000samples`、`500features`、`to10,000` 插入空格；claim 侧保持原文。
- 去粘连前保护 DOI、URL、UUID、哈希、版本号；`_identifier_spans` 在去粘连后的文本上重算。
- 删除“整数 <10 一律非关键”。`_critical` 保留：带单位（含 `分/组/项/个/条/种/类`）→ 关键；整数 ≥10 → 关键；整数 <10 有测量上下文 → 关键。
- 仅当数字紧邻 `CatBoost`、`XGBoost`、`XGB`、`LGBM`、`LightGBM`、`ResNet`、`BERT`、`GPT`、`ViT`、`LLaMA`、`Qwen` 等模型名（或 `version/v`）时，才按模型版本/标识符跳过。
- 保留 `999 vs 96`、`97 vs 96` 负向用例；新增 `7分`/`三组` 量表用例（中文数字至少覆盖 `一..十` + 组/名/人/项/条/种/类/分）。

### 3.8 状态与核验说明

`_item_needs_review`：`verification_note`、`unverified`、`not_reported_conflict`、空白文本但有证据 → 需要核验；干净 `not_reported` 且无 note/conflict → 不核验；`direct` 无证据仍核验。字段/模板 claim 的 status 用 `needs_review|not_reported|ok`。

`chat._citation_block`：

- 保留 `citation_state`（`unverified|verified`）和 `verification_note` 兼容字段；正文不再前缀 `（待核验：...）`。
- 新增 `verification = {model_note: str|null, checks: [{kind:"numeric"|"direction", detail}], needs_review: bool}`。
- `_build_answer_content` 生成 `verification_notes`（去重）和 `verification_summary = {needs_review_count, model_notes, deterministic_checks}`；无证据句用 `{type:"text", text, uncited:true}`，不伪造 citation。
- 消息级 `verification_summary` 是 UI 聚合来源；导出继续使用 `verification_notes`/`citation_state`，语义不变。

### 3.9 标签 UI

- 删除每个 citation 的通用“待核验”徽标和模型自述文本重复。
- Thread：citation 文本 + 证据 chips；numeric/direction 失败就地显示小标签（“数字未对上”/“方向冲突”，tooltip 为 detail）；消息底部一个“N 条引用需复核”按钮/详情，聚合 `verification_summary.model_notes` 与 checks，去重一次。无证据句显示“无引用证据”提示一次。
- Overview：摘要行只在 `status=="needs_review"` 或 `statement_type=="not_reported_conflict"` 显示标签；`verification_note` 在卡片级“核验说明”详情中按唯一文本展示一次，不在每行重复。
- **默认不显示通过徽标**；`citation_state=="verified"` 仍保留在数据和导出中，不改变安全语义。
- MessageBlock 增加 `verification_note?`、`verification?`、`uncited?`；ChatMessage content 增加 `verification_notes?`、`verification_summary?`；测试流式增量更新：partial→full 时 summary 从 0/N 更新，重复 note 只出现一次。

### 3.10 阅读器

#### 3.10.1 保留的现有能力

- `POST /documents/{id}/reprocess {stage:"parse"}` 与 NOT_PARSED 按钮；完成后通过现有 project events 失效 `document`/`page`/`annotations` 查询并刷新。
- `PUT /documents/{id}/progress` 与 GET progress：无 `?page=` 时用 `last_page_index` 初始化；保留 `sessionStorage.coscience.pdf.return` 返回链接。
- 批注继续 `POST /documents/{id}/annotations`；`evidence_id` 只来自选区命中的 active evidence；quote 交给服务端 exact/normalized 校验；跨 block 不命中时显示服务端错误，不伪造 evidence。
- 深链接 `?page=`、`?evidence=`；页面 payload 到达后再判断 evidence 是否存在；存在则滚动到 bbox，不存在显示“该引用在本页没有可定位坐标”。
- 取消/重试/错误提示、单页失败隔离、PDF 文档实例复用与卸载销毁。

#### 3.10.2 原文视图

- 默认 `data-view="original"`；主区连续渲染 PDF 页，只有当前页 ±2 页创建 canvas/textLayer，其余按真实页尺寸占位。
- 页数：`documentInfo.page_count || pdf.doc.numPages || 0`；doc info 未就绪时仍可翻页。
- fit-width：首次拿到 doc、首页 viewport 和容器宽度后计算 `zoom = clamp((containerWidth - padding) / pageWidth, 0.5, 3)`，只初始化一次；之后滑块值就是实际 zoom。
- 缩放保持当前页位置：记录当前页顶部相对滚动容器的偏移，缩放后按新页高比例恢复滚动；翻页/深链接用显式 `scrollTo` token，观察器更新 URL 不触发强制滚动。
- placeholder 使用缓存的实际页 viewport（含 rotation）宽高 × zoom；不同页尺寸/旋转不能固定 `800*zoom`。未知尺寸用首屏比例占位并标记 `aria-busy`。
- canvas：`viewport = page.getViewport({scale: zoom})`；像素尺寸乘 devicePixelRatio，CSS 尺寸为 viewport 宽高；CSS 不再 `max-width:100%` 钳制。
- textLayer：`renderTextLayer` 启动后立即返回 `{completion, cancel}`，`cancel` 在 `getTextContent`/`render` 尚未完成时也可用；内部 `new pdfjs.TextLayer({textContentSource, container, viewport})`，设置 `--scale-factor`；pdfjs-dist 4.10.38 已导出，不新增依赖。
- 渲染 effect 必须有 operation/cancel 标记，卸载/改页/改缩放时 `renderTask.cancel()`、`textLayer.cancel()`，异步过期不 setState；页尺寸读取逐页 try/catch，单页失败显示可见错误 + “重试页面尺寸”，其余页继续渲染，不能因一次失败整片空白；canvas/textLayer 错误显示到页级 error + 重试，不允许 `catch(()=>undefined)` 吞掉。
- 证据层位于 canvas 之上、textLayer 之下，`pointer-events:none`；批注侧栏只列当前页，点击跳页；旧证据不在当前 page payload 时标“基于旧解析”。

#### 3.10.3 选区与批注

- `onMouseUp` 使用真实事件 `clientX/clientY` 定位菜单，并 clamp 到视口；不能用固定 x24/y84。
- 选区矩形与证据 bbox 求交，返回全部命中证据；`evidenceBlockId` 优先 `evidence.block_id`，再规范化 quote 唯一匹配，再 bbox 中心唯一包含。
- 问 AI 使用完整选区和全部命中 evidence_ids；批注使用交叠面积最大的 block/evidence，quote 为用户实际选中文字，`locator={page_index, block_id, evidence_ids}`。
- 跨 block 且服务端 quote 校验失败：保留选区与错误提示，用户可缩小选区重试；不回退为伪造 evidence 或改写 quote。

### 3.11 重排辅助

“重排（辅助）”打开抽屉/对话框，标题“重排（辅助，非原文）”，复用现有 `MarginNotes`、`arrangeReadingPages`、furniture/参考文献折叠；默认不渲染，旧 `block_type=NULL` 不会自动进入重排。原文视图不合成“RESEARCH ARTICLE”标题。

## 4. 组件边界与文件

| 模块 | 职责 | 文件 |
| --- | --- | --- |
| 表格文本 | HTML 表格行列、表格体判定 | 新增 `server/app/parsing/table_text.py` |
| 保真门禁 | 正文/表格/结构指标，公式排除，采样噪声 | 新增 `server/app/parsing/fidelity.py` |
| 适配器 | image_body 表格保留、表格结构、强制标准 | 修改 `server/app/parsing/mineru_adapter.py` |
| 路由 | 图注表格、表格增益、fidelity 原因码 | 修改 `server/app/parsing/pdf_router.py` |
| 解析入口 | 标准回退、fidelity 写入 routing | 修改 `server/app/parsing/pdf.py` |
| 持久化 | 拒绝未过门禁结果、旧证据复用保护 | 修改 `server/app/services/documents_persist.py` |
| 页面 API | evidence 增加 `block_id` | 修改 `server/app/services/documents_query.py` |
| 证据过滤 | kind/block_type/section、封面、跨页家具 | 新增 `server/app/services/page_filters.py`；修改 `retrieval.py`、`retrieval_candidates.py` |
| 数字 | evidence 侧去粘连、模型版本、中文小单位 | 修改 `server/app/services/numeric.py` |
| 状态 | 干净 not_reported | 修改 `server/app/services/paper_cards.py` |
| 聊天核验 | 分离 note/check、消息级 summary | 修改 `server/app/services/chat.py` |
| 正文 golden | `--check`/`--write-golden`/私有输出 | 新增 `scripts/original_fidelity.py`、`fixtures/expected/original_fidelity_golden.json` |
| 验收聚合 | 从真实结果生成 JSON | 新增 `scripts/fidelity_acceptance.py` |
| 阅读器 | 原文视图、fit-width、页面尺寸、取消 | 新增 `usePdfDocument.ts`、`pdfTextLayer.ts`、`OriginalPdfViewer.tsx`；修改 `PdfPage.tsx` |
| 证据映射 | block_id/quote/bbox | 新增 `evidenceBinding.ts` |
| 样式 | textLayer、原文布局、重排抽屉 | 修改 `reader.css` |
| 标签 | 消息级聚合、Overview 去重 | 新增 `StatusBadge.tsx`；修改 `Thread.tsx`、`OverviewPage.tsx`、`types.ts` |

## 5. 契约、兼容与迁移

- API 只增不改：`PagePayload.evidence[].block_id`、citation block `verification`/`verification_summary`、`uncited`；旧客户端忽略。
- 无数据库迁移：`Block.block_type`、`Evidence.block_id` 已存在；legacy `block_type=NULL` 继续旧渲染。
- 解析版本 `4.2.3-adapter-6`；旧 ParseRun/Page/Block/Evidence/Annotation 不删除。
- 保真失败：不写新 Run/Page/Block/Evidence；`Document.status` 保持原值，旧 succeeded run 继续被 `page_payload` 读取；失败诊断只在 task step/run。首次解析失败保持 `imported`，PDF 可读，可再次 reprocess。
- 证据复用：quote 规范化与 hash 一致才复用；正常 quote 不同会生成新证据 ID 并让旧证据 supersede；若同一确定性 ID 与不同文本冲突，拒绝覆盖并报 `EVIDENCE_ID_COLLISION`；不做跨版本错误内容沿用。
- 批注：旧 evidence 被 supersede 时保留文本与 locator，侧栏标“基于旧解析”；本轮不做批注迁移。
- 私有 PDF：脚本从真实库 `documents.stored_path` 解析并校验在 `Settings.projects_dir` 内；只写 `artifacts/`；golden 只含公开 fixtures。
- 依赖：不新增 npm/Python 依赖；使用现有 pdfjs-dist 4.10.38 `TextLayer`。

## 6. 可判失败条件与回退

验收样本：6 篇公开 fixtures + 2 篇本机私有样本（RS-WorldModel、中文期刊）。私有样本通过库内 document id/stored_path 解析，不猜路径。

### 6.1 阻塞门禁

| 编号 | 条件 | 说明 |
| --- | --- | --- |
| A1 | 非公式正文页 `word_boundary < 0.98` | 源词 ≥20 才判；公式块已排除，不整页跳过 |
| A2 | 非公式正文页缺失行规则触发 `text_loss` | 缺失行 ≥40% token 且无 ≥60% 重叠 block；允许有界噪声预算 |
| A3 | 表格图注下的 table body `table_recall < 0.98` | 只测明确表格/真实 table_body |
| A4 | 表格 `kind=="table"` 的行/列低于 expected 的 80% | 列只从 HTML tab 统计，不猜空格 |
| A5 | 双栏页/中文双栏样例 `order_violations > 0`；references 泄漏；adapter-6 furniture 进入正文 | 现有门控 + 阅读器检查 |
| A6 | P3 第 0 页封面证据进入候选或负向检索命中 | 过滤后应为 0 |
| A7 | numeric 真实粘连、模型版本、999 vs 96、7 分量表用例失败 | 保留负向检查 |
| A8 | 干净 `not_reported` 仍被标 `needs_review` | 已复现原因 |
| A9 | 阅读器 e2e：默认非原文、textLayer 无 span、复制为空、缩放宽度不变、证据高亮不显示、reprocess/进度/批注回归 | 现有行为 + 新行为 |
| A10 | 后端/前端/AI runtime/Rust/E2E 全量回归失败 | 按实际运行结果 |

### 6.2 回退与判定

- 单篇 tiered 未过门禁 → 标准回退；标准通过 → 该篇采用标准，A 内部回退成功。
- 标准仍失败 → 该样本本轮失败；保留旧解析，原 PDF 可读；**不写入新解析，不把 failed 描述为通过**。
- 8 篇中去重后的真实失败样本 ≥2 篇（需要标准回退或标准仍失败）→ 建议全局默认切标准（B），经用户确认后实施。非表格图形的图片标签不计入失败，因为不进入正文门禁。
- 图像表格误报、公式排除、采样噪声的调整必须有新增样本和测试，不能靠放宽阈值或关闭门禁。
- 验收统计按实际重跑计算；不写死 `needs_review_after<=2`。已复现原因（封面候选、数字误报、clean not_reported、重复展示）消失即可；真实综述/笔谈冲突允许保留。

## 7. 验收

### 7.1 解析

1. `pytest tests/test_fidelity_metrics.py tests/test_pdf_router.py tests/test_adapter_table_body.py tests/test_tiered_parsing_real.py -q`。
2. `python3 scripts/original_fidelity.py --check`：公开 7 个 fixture 的片段/cell/阈值全部通过；不写 golden。
3. 私有样本：从真实库 `documents.stored_path` 解析两篇，输出 `artifacts/original-fidelity-private.json`；记录实际 metrics，不覆盖公开 golden。
4. 复解析一篇旧文档：旧 Run/Page/Evidence/批注仍可读；新 Run 只有通过门禁才写入；失败的 task step 有 diagnostics，旧 `page_payload` 仍读最近 succeeded run。

### 7.2 证据/状态/标签

1. 封面/标题/家具过滤在候选和检索都生效；有效正文排在 30 条标题证据之后仍被选中；短英文正文和页首正文保留。
2. numeric 粘连、DOI/UUID、CatBoost9/XGB7、999 vs 96、7 分量表用例。
3. 干净 not_reported 不标 needs_review；P3 封面冲突原因不再产生；真实冲突保留。
4. Thread 消息级“N 条引用需复核”只出现一次；numeric/direction 就地标签；无证据句提示；流式增量更新测试。
5. Overview 的 verification_note 只展示一次。

### 7.3 阅读器

1. 单元测试：`pdf-text-layer`、`original-evidence`、`original-viewer`、更新后的 `reader-continuous`、`reader-block-types`。
2. 真实 Chromium E2E：默认原文、fit-width 非 1、翻页、缩放宽度变化、textLayer 划词复制、证据高亮、重排抽屉、reprocess、进度、批注。
3. E2E 直接请求 sidecar 时使用 handshake token（`COSCIENCE_HANDSHAKE` + `X-CoScience-Token`），不裸用 `localhost:5173` 无认证请求。
4. 截图保存到 `artifacts/reader-qa/`，由主控用 `ReadMediaFile` 检查原文、缩放、选区、高亮、重排五张。

### 7.4 全量回归与构建

1. 后端 `pytest -q`、ruff；前端 vitest/typecheck/build；AI runtime `pnpm --dir apps/ai-runtime typecheck` + `test`；Rust `cargo test --lib`；全量 Chromium E2E。
2. 构建前关闭旧实例；`python3 scripts/build_release.py`、`python3 scripts/verify_bundle.py`，保留包内真实工作流。
3. 安装 `ditto apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app /Applications/CoScience.app`，确认版本、旧库可读、原文可复制、reprocess 可用。
4. 验收 JSON 由 `scripts/fidelity_acceptance.py` 从 golden check、私有结果、E2E JSON、bundle verify 实际生成，不手写 passed。

## 8. 风险与假设

- **公式排除误伤**：公式块识别只排除明显公式；同页正文丢失测试保证不会因公式存在整页跳过。
- **采样噪声**：PDFium 文本层与解析 block 的边界差异用行级缺失规则和噪声预算处理；阈值调整必须附样本。
- **标准回退成本**：只在 fidelity failed 时触发，单篇最多一次；≥2 篇触发按 B 决策。
- **textLayer 字体**：依赖现有 `copy-pdf-assets.mjs` 的 cmaps/standard_fonts；e2e 验证中文页不空白。
- **跨 block 批注**：服务端 quote 校验可能拒绝；界面明确提示，不伪造 evidence。
- **旧批注**：旧 evidence supersede 后仍可读并标“基于旧解析”；不做迁移。
- **隐私**：私有 PDF 只在本机读取；`artifacts/` gitignore；构建/测试产物不提交。

## 9. 实施顺序

1. 保真指标 + 表格文本 + 适配器/门控/仲裁 + 真实 P1/P6。
2. `--check` golden + 片段/cell 测试。
3. 保真门禁 + 标准回退 + 失败持久化语义。
4. 证据过滤/检索 overfetch + numeric + 状态 + 聊天核验 + 标签。
5. 原文阅读器（保留旧能力）+ fit-width/旋转/取消 + 测试更新。
6. E2E 认证/截图/复制 + 全量回归 + 构建安装。

详细任务、代码、命令和提交步骤见 `docs/superpowers/plans/2026-12-13-original-first-fidelity.md`。
