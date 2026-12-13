# 原文优先的解析保真与阅读器设计（FIDELITY37）

- 日期：2026-12-13
- 状态：方案 A 已获用户确认；本文件待用户审阅，尚未实施产品代码
- 基线：`main=7a9a354`，工作分支 `feat/fidelity37-original-first-reader-and-ver`
- 用户原话：“好，那就先来 A 吧。如果不达标，那就退回到 B 来选择吧”
- 影响范围：`server/app/parsing/**`、解析持久化诊断、证据候选/检索、数字与状态判定、`apps/web/src/features/pdf/**`、标签展示、真实样本验收
- 不在本轮范围：AI runtime 内核、pdfplumber 回退、人工核验流程扩展、HANDOFF 等文档同步

## 0. 结论摘要

采用**方案 A**：保留现有分层快速解析（flash→basic→standard），修复“图片里的表格被当图丢掉、表格门控不认图注、仲裁在有表格增益时反而保留低档结果、表格 HTML 被压成一行”四类保真缺陷；增加**正文 golden**和**运行时原文保真门禁**；快速结果不达标时自动用 MinerU `standard` 整篇重解析（**方案 B 回退**），仍不恢复 pdfplumber。

阅读器改为**默认原文优先**：主区渲染 PDF.js 原始页（连续懒加载、翻页、有效缩放、原生文本层划词复制），证据按 bbox 高亮，批注与“选中文字问 AI”保留；重排只作为可选的辅助视图，不再冒充原文，也不再占据主区。

判定规则先行写死：任何阻塞门禁在验收语料上失败，方案 A 即判不达标；单篇失败时该篇自动走标准回退，仍失败则保留旧解析并报告失败；若 8 篇验收语料中有 2 篇及以上失败，默认解析档整体切到标准（B），由用户确认后再实施全局切换。绝不以“看起来更快”或“路由成功”代替保真结论。

## 1. 用户可见问题与实测证据

### 1.1 解析与正文

| 事实 | 证据（本机只读复现） |
| --- | --- |
| 运行库 20 篇已解析：9 篇 legacy 1.2、2 篇 legacy 1.1、9 篇 adapter-3、0 篇 adapter-5；最新 4779 个 block 的 `block_type` 全为 NULL | 运行库 `/Users/xiongweini/Library/Application Support/com.coscience.local/coscience.sqlite3`；M35 survey |
| legacy 解析存在词粘连（如 `generateapowerfultabular`），证据文本可读性差 | M35：Nature legacy 1.2 仅 51.5% 的页文本词以整词出现在 block 文本中 |
| adapter-5 flash 把表格放进 `image.image_body`，适配器只保留图注 | P1 第 6 页（0-based 5）flash 原始块：`image_caption` 29 字 + `image_body` 532 字 + `image_footnote` 258 字；`mineru_adapter.py:201-214` 只保留 caption/footnote |
| 同一页 basic 能正确返回 `table_caption` + `table_body`（343 字），但 flash 路由被保留 | 本机用 `/tmp/pdf35/P1_page6_raw_tiers.json` 复算：flash `recall=0.8373`、`low_text_recall`；basic `content_chars=3279 > 2948`、`nonempty_tables=1`；`arbitrate(..., ["low_text_recall"])` 返回 `kept_lower` |
| 表格 HTML 用 `get_text(" ")` 压平，行列结构丢失 | `mineru_adapter.py:156-159`、`:188-192`；P6 当前解析 29 个非空 table block、16,313 字、0 个换行 |
| golden 只记录 `text_length/block_type/bbox/char_start/char_end`，不记录 block 正文 | `scripts/parse_benchmark.py --write-golden`；`fixtures/expected/tiered_parsing_golden.json` 的 `pages[].blocks[]` 无 `text` 字段 |
| 真实 P1/P2/P6、RS-WorldModel、中文期刊已只读复现；本轮不改用户数据 | M35/M36 调查，main=7a9a354 |

### 1.2 阅读器

`PdfPage.tsx:573-650` 的主区是重排文章（`.reader-article`，`reader.css:85` 限宽 800px）；PDF 只在右侧 372px 栏（`PdfPage.tsx:698-761`），内容宽约 348px；画布被 `reader.css:282-296` 的 `max-width: 100%` 钳制，滑块虽然改变 `scale`，实际显示尺寸不变；没有上一页/下一页按钮。

透明 `.selectable-block` 覆盖层（`reader.css:299-320`）渲染的是解析后的 `block.text`，不是 pdf.js 原生 textLayer；选区文字与 PDF 原文可能不一致。证据映射 `buildEvidenceMap`（`PdfPage.tsx:37-44`）只按 `quote.trim() === block.text.trim()` 匹配，重复页眉/页脚或多个同文 block 时会映射错或漏。

阅读器还会合成“RESEARCH ARTICLE”标题（`PdfPage.tsx:575`），legacy 数据把行政字段移入折叠区（`readingOrder.ts:138-200`），structured 解析隐藏 furniture 并折叠 references/appendix。这些行为在重排视图里可以保留，但不能作为“原文”的默认呈现。

### 1.3 证据、数字与状态

- 当前 14 张卡、70 条摘要：52 ok、1 not_reported、17 needs_review（15 not_reported_conflict + 2 unverified）。全部 756 条 claims 中 needs_review 140 条（18.5%），其中 not_reported 62、insufficient_evidence 43、not_reported_conflict 19、unverified 16。
- 15 条当前冲突中 11 条与 P3 封面/目录候选有关：`candidates_for_document`（`retrieval.py:167-207`）只按 `Block.section` 分桶，再按 `(page_index, char_start)` 取前 12；没有封面页过滤，也没有 `_title_like`。
- 最新聊天消息 8 条标记：7 条是模型 `verification_note`，1 条无证据；确定性数字/方向检查实际通过。引用证据却是章节标题、页眉、参考文献、图题。`_citation_block`（`chat.py:1075-1092`）把模型说明和确定性检查合并成一个 `verification_note`，前端逐条重复显示。
- `numeric.py` 在粘连文本 `datasetswithupto10,000samplesand500features` 上找不到 `10,000`/`500`：`NUMBER` 的前后字母边界（`numeric.py:18-27`）把粘连数字排除；模型名后的 `CatBoost 9`/`XGBoost 7` 又被测量上下文判为关键数字。
- `_item_needs_review`（`paper_cards.py:364-372`）把“无证据”一律当成需要核验，导致干净的 `not_reported` 字段/模板 claim 被标 `needs_review`；M34 统计 45 条此类不可见误标。
- `support_level` 全部为 `unverified`，UI 不读取，不是本轮标签来源；本轮不扩展人工核验，也不伪造 `verified`。

## 2. 目标与非目标

### 2.1 目标

1. 修复图片内表格的正文丢失：`image_body`/`chart_body` 在表格图注下必须转成 `table_body` 并保留行列结构；表格门控识别 `image_caption` 中的 “Table/表 N”。
2. 修复仲裁：当升级结果带来真实表格增益且正文保留 ≥95% 时，即使 `recall=None`（因表格页禁用 G1）也必须接受，而不是 `kept_lower`。
3. 增加正文 golden：固定公开语料的逐页 block 正文与关键指标，任何正文/表格/词边界退化都会让测试失败。
4. 增加运行时原文保真门禁：用 PDFium 原始文本层对比最终页文本，按页给出 word boundary、文本召回、表格召回/结构、image body 召回；不达标自动整篇标准回退（B），仍不达标则拒绝替换旧解析。
5. 阅读器默认 PDF.js 原始页：连续懒加载、翻页按钮、真实缩放、原生 textLayer 划词复制、证据 bbox 高亮和批注；重排仅可选辅助，且明确标注“辅助/非原文”。
6. 证据映射以 `Evidence.block_id` 为主、规范化 quote 和 bbox 交叠为辅，不再只靠 `quote === block.text`。
7. 修复候选/检索、数字、`_item_needs_review` 和聊天核验说明展示；标签只来自 `Claim.status`、`statement_type`、`citation_state`。
8. 旧数据安全：不强制重解析、不删除 PDF/历史 ParseRun/Page/Block/Evidence/批注；新解析通过门禁后才原子替换。

### 2.2 非目标

- 不替换 MinerU/docvortex，不引入 GROBID、Docling、Marker、PyMuPDF、新 OCR 引擎或新的 PDF 渲染库。
- 不恢复 pdfplumber 作为默认或回退解析器；它只保留在 legacy 兼容路径和既有测试中。
- 不修改 MinerU 模型、版本或许可证；不重写 AI runtime。
- 不实现公式排版（KaTeX/MathJax）、图片资产持久化或新的表格编辑 UI；本轮保证表格文字与行列可读。
- 不扩展到人工核验流程，不改变 `support_level` 语义，不把 `verified` 当作人工确认。
- 不在后台自动重解析全部历史文献；迁移发生在用户下一次分析/重解析。
- 不把私有 PDF 提交到 git 或上传到任何网络；私有样本只在本机验收，结果写入 gitignored 的 `artifacts/`。

## 3. 根因

1. **适配器把图片块只当图注来源**：`mineru_adapter.py:195-243` 对 `image/chart` 只遍历 caption/footnote，忽略 `image_body`。MinerU flash 在无法建表格结构时会把表格区域标成 image + image_body，于是表格正文被丢弃，页面文本短 532 字。
2. **门控不认图注里的表格标题**：`pdf_router.py:515-518` 只认 `native_type == "table_caption"` 或正文块以 Table/表 开头。flash 返回的是 `image_caption`，所以 `table_caption_without_table` 不触发，basic 不会升级，532 字永远不回来。
3. **仲裁在表格页禁用 recall 后自相矛盾**：`pdf_router.py:621-653` 的非结构触发分支要求两边 `recall` 都非空；表格页因 `_g1_applicable` 返回 False 得到 `None`，于是“basic 恢复了表格、正文还更多”仍被判 `kept_lower`。实测 P1 第 6 页正是这条路径。
4. **表格文本丢了结构**：`_html_text` 用空格连接所有单元格，`table_body` 变成一行 343 字；阅读器和后续卡片无法区分行列，表格保真无法验收。
5. **golden 没有正文**：现有 `tiered_parsing_golden.json` 只存长度/类型/几何/偏移，正文丢失或粘连不会让测试失败；`parsing_compat_golden.json` 虽有 legacy 文本，但不是当前 tiered 解析。
6. **阅读器优先级颠倒**：主区是重排，PDF 是 372px 侧栏且缩放被 CSS 钳制；透明选区来自解析 block，不是 PDF textLayer。用户看到的“原文”实际上是二次排版的解析结果。
7. **证据选择只看 section 和前 12 条**：封面/目录页的引用本文、DOI、在线阅读等 block 也进入候选，模型据此误判“未报告”，负向检索又在正文里找到真实证据，产生 `not_reported_conflict`。
8. **数字边界按“字母相邻即标识符”处理**：粘连正文里数字被字母包住就被跳过；同时小整数被测量上下文误判为关键数字。两类错误方向相反，必须同时修。
9. **状态谓词把“无证据”与“需核验”混为一谈**：干净的 `not_reported` 本来就没有证据，却被标 `needs_review`。
10. **核验说明合并展示**：模型自述不确定和确定性检查混在 `verification_note`，每条引用重复同一说明，用户无法区分“模型不确定”与“数字/方向检查失败”。

## 4. 方案 A 设计

### 4.1 解析保真修复

#### 4.1.1 适配器：保留图片里的表格正文

新增 `server/app/parsing/table_text.py`，由适配器和保真门禁共用：

- `html_table_text(value: str) -> str`：解析 `<table>`，每个 `<tr>` 一行、单元格用 `\t` 分隔、行间用 `\n`；非表格返回空串，由调用方回退到 `_html_text`。
- `looks_like_table_body(text: str) -> bool`：`<table>` 直接为真；否则至少 2 行、其中至少 2 行各含 2 个以上数字。

`mineru_adapter.py` 的 `_block_records` 对 `image/chart` 改为：

1. 先收集 caption 文本；若任一 caption 匹配 `TABLE_CAPTION_TEXT`（`^\s*(?:table|表)\s*\d+`），该图片按“表格图”处理。
2. 遍历 `image_body`/`chart_body` 子块：有非空文本且（caption 是表格标题或 `looks_like_table_body` 为真）时，产出 `AdapterRecord("table_body", text, bbox, bbox_invalid)`；否则保留原行为，不把图形像素区域当正文。
3. caption/footnote 仍按原顺序保留；`table_body` 文本保留换行和制表符。
4. `_table_body_text` 与 `_content_text` 遇到 `table_body` 时统一走 `html_table_text`，非 HTML 文本保留原换行。

预期：P1 第 6 页 flash 产出 `table_body`（532 字→清洗后 343 字、7 行、6 列），不再只有 29 字图注。

#### 4.1.2 门控：识别图片图注中的表格标题

`pdf_router.py`：

- `_is_table_caption` 对 `image_caption`/`chart_caption` 也检查 `TABLE_CAPTION_TEXT`（长度 ≤300）。
- `_table_gate_reason` 因此能在“有表格图注、没有 table 块”的页面上产生 `table_caption_without_table`，触发 basic 升级。
- `_g1_applicable` 继续在表格/表格图注页面禁用 G1，避免把表格页误判为文本召回失败。

#### 4.1.3 仲裁：真实表格增益优先于 recall=None

在 `arbitrate` 中增加“表格增益”分支：

```text
upgraded.recall is None                 # 升级结果含表格，G1 被禁用
AND (upgraded.nonempty_tables > original.nonempty_tables
     OR upgraded.table_chars > original.table_chars + 20)
AND upgraded.content_chars >= original.content_chars * 0.95
AND upgraded.order_violations <= original.order_violations
AND upgraded.bbox_invalid <= original.bbox_invalid
=> accepted, kept_higher
```

否则保持现有行为：`original.recall is None` 且没有表格增益时仍 `kept_lower`。这条规则只接受“表格内容变多且正文没有明显变少”的整页结果，不做跨档拼接。

#### 4.1.4 表格正文契约

- `Block.text` 的表格文本保留 `\n` 行和 `\t` 列；`char_start/char_end` 仍按最终 text 计算。
- `kind` 仍为 `table`，`block_type` 为 `table`/`table_body` 对应的规范值；不新增 block 类型，避免迁移。
- 阅读器重排视图用 `<pre>` 保留制表符；原文视图不依赖表格文本渲染。
- 卡片/矩阵/导出使用 block 文本时自然获得行列分隔；本轮不改它们的分词逻辑。

### 4.2 运行时原文保真门禁与方案 B 回退

新增 `server/app/parsing/fidelity.py`，纯函数、可用构造数据单元测试，不依赖 MinerU。

输入：最终 `pages`（适配后）、`probes`（PDFium 原始文本层）、`raw_by_page`（最终选中的 MinerU 原始页块）、`routes`。

逐页指标：

| 指标 | 计算 | 阈值 | 失败原因码 |
| --- | --- | --- | --- |
| `word_boundary` | PDFium 源文本与最终页文本的整词召回（源词 ≥20 才判） | ≥0.98 | `word_glue` |
| `text_recall` | 源文本字母数字 token 与中文二字组在最终页文本中的召回（源 token ≥30 才判） | ≥0.97 | `text_loss` |
| `table_recall` | 原始 table_body/image_body 的 token 在最终页文本中的召回 | ≥0.98 | `table_loss` |
| `table_shape` | 最终 table block 的行数/列数 ≥ 原始表格行/列的 80% | 行、列分别判 | `table_structure` |
| `image_body_recall` | 原始 image_body/chart_body 的 token 在最终页文本中的召回 | ≥0.95 | `image_body_loss` |

跳过页：`route in {"unavailable","ocr","rotated"}`、PDFium 可读字符 <40、纯公式页（有非空 equation block 时不判词边界/文本召回，但仍判表格/图片正文）。

文档结果：

- `status = "not_applicable"`：没有可评估文本页（纯扫描/空白）。
- `status = "passed"`：所有评估页无失败原因。
- `status = "failed"`：至少一页失败；`failed_pages`、`reason_counts`、逐页指标写入 `routing.fidelity`。

回退（方案 B）：

1. `parse_pdf_file` 先跑 tiered。若 `routing.fidelity.status == "failed"` 且文档不是旋转路径，调用 `_parse_tiered(..., force_standard=True)` 对整篇做一次 `standard/auto` 重解析（复用同一个 `_TierExecutor`，不重复装载模型，不恢复 pdfplumber）。
2. 对标准结果重新执行同一套门禁；若标准结果 `passed`，或失败页更少/评分更高，则整篇采用标准结果，`routing.fidelity.fallback = "standard"`，`document_route = "standard"`。
3. 若标准结果仍失败，返回标准结果（它是当前最佳），但 `parse_document` 不写入新解析，保留上一次成功结果并报 `PARSE_FIDELITY_FAILED`。首次解析没有旧结果时同样不伪造成功，文档标记失败；PDF 原文件仍可阅读。
4. 全局切换只发生在验收结论：8 篇验收语料中 ≥2 篇需要标准回退或标准仍失败，才把默认解析档切到标准（B）；这是一次显式代码/配置变更，须经用户确认，不在运行时偷偷切换。

### 4.3 正文 golden

新增 `scripts/original_fidelity.py`：

- 只对 `fixtures/open-papers/sources.json` 列出的 6 篇公开 PDF 和 `fixtures/expected/spaced_two_tables.pdf` 生成，不读取私有 PDF。
- 用当前 `parse_pdf_file` 生成，记录 `provenance`（生成时间、命令、parser 版本、Python/平台、PDF sha256）。
- 每个文档存 `pages[]`：`page_index`、`text_source`、`blocks[]`（`block_no/reading_order/block_type/bbox/text`）、`fidelity`（门禁指标）。
- 输出 `fixtures/expected/original_fidelity_golden.json`；测试 `server/tests/test_original_fidelity.py` 重新解析公开 PDF 并逐 block 比较正文、表格行列和门禁指标。
- 私有样本（RS-WorldModel、中文期刊）只在本机运行 `scripts/original_fidelity.py --documents <path>`，输出到 `artifacts/original-fidelity-private.json`；`artifacts/` 已在 `.gitignore`，不提交、不上传。

### 4.4 候选、检索、数字与状态

#### 4.4.1 页面/块过滤

新增 `server/app/services/page_filters.py`：

- `cover_page(text) -> bool`：首页无 `摘要`/`abstract`，且命中至少 2 个封面标记（`引用本文`、`在线阅读`、`您可能感兴趣`、`related articles`、`download citation`、`journal homepage`）。
- `title_like(text) -> bool`：移植交接包的 `_title_like`，只认显式章节标题（`Discussion`、`4. Conclusion`、`Materials and Methods`、`3.2 Experimental Setup`、`摘要`、`结论。` 等），不用长度猜测；`Data availability`、`N = 87 participants`、`87`、`42.5` 不是标题。
- `usable_evidence(block_type, text) -> bool`：排除 `title/heading/header/footer/page_number/reference/figure_caption/figure_footnote/table_caption/table_footnote/footnote`，再排除 `title_like`。
- `running_furniture(text, page_text) -> bool`：≤120 字、无句末标点、且页面文本以它开头的短文本，视为 running header；不依赖跨页统计，避免候选查询加载整篇文本。

`candidates_for_document`（`retrieval.py:167-207`）：

1. 查询同时取 `Page.text`，建立 `(document_id, page_index) -> page_text`。
2. 排除第 0 页且 `cover_page` 为真的证据。
3. 排除 `usable_evidence` 为假的 block。
4. 排除页首短 running header（`running_furniture`）。
5. 仍按 section 轮转取 12 条；不按长度猜测，不把标题/封面重新放回。

`search`（聊天/负向检索共用）：

- `EvidenceContext` 增加 `blocks` 和 `page_texts`；查询最新成功 ParseRun 的 Page 文本。
- 评分前过滤封面页、标题/家具块和 running furniture。
- 负向检索通过 `search` 自动获得同一过滤，P3 封面命中不再制造 `not_reported_conflict`。

#### 4.4.2 数字

`numeric.py`：

- 在 token 化前做有界“去粘连”：`10,000samples` → `10,000 samples`、`500features` → `500 features`、`to10,000` → `to 10,000`；只对已知计量单位词和千分位数字插入空格，`CatBoost9`/`XGB7` 保持原样。
- `_critical`：带中文/英文计量单位的数字仍关键；整数 ≥10 仍关键；整数 <10 且无单位不关键（避免把模型版本号当测量值）。
- 真实不支持的数字仍必须报错（如 999 vs 96、97 vs 96），不关闭负向检查。

#### 4.4.3 状态与核验说明

`paper_cards.py::_item_needs_review`：

- `verification_note`、`unverified`、`not_reported_conflict`、空白文本但有证据 → 需要核验。
- 干净 `not_reported` 且无 note/conflict → 不需要核验；字段/模板 claim 的 status 改为 `not_reported`。
- `direct` 无证据仍需要核验，不能放宽。

`chat.py::_citation_block`：

- 返回 `verification = {"model_note": str|None, "checks": [{"kind":"direction"|"numeric","detail":...}]}`；保留 `verification_note` 兼容字段（合并文本），但正文不再前缀 `（待核验：...）`。
- `verification_notes` 按唯一文本去重；前端集中展示一次“核验说明”，每条引用只显示“模型自述不确定/数字未对上/方向冲突”标签。
- `citation_state` 仍由确定性检查或模型 note 决定为 `unverified`；不把 `verified` 解释为人工确认。

### 4.5 原文优先阅读器

#### 4.5.1 默认结构

`PdfPage.tsx` 改成页面壳，主区 `.reader-viewer`：

- 工具栏：文章切换、上一页/下一页、页码 `第 N / M 页`、缩放滑块（0.5–3.0，显示百分比）、“重排（辅助）”开关、AI 面板开关。
- 连续页：每个 `data-page-index` 渲染 PDF 页容器；只有当前页 ±2 页真正渲染 canvas/textLayer，其余占位并随滚动懒加载。
- 页码同步：IntersectionObserver 更新 `?page=` 和阅读进度；保留深链接 `?page=`、`?evidence=`。
- 翻页按钮调用 `scrollIntoView` 并更新 URL；不使用“上一页/下一页不存在”的旧行为。

#### 4.5.2 原文渲染与缩放

新增 `apps/web/src/features/pdf/usePdfDocument.ts`：

- 复用 `buildPdfDocumentOptions(apiUrl(...), authHeaders())`，保留本地握手认证；不启用 cookie/credentials。
- 返回 `{doc, error, retry, retryToken}`；卸载时销毁 `PDFDocumentProxy`；重试递增 token。

新增 `apps/web/src/features/pdf/pdfTextLayer.ts`：

- `renderTextLayer(pdfjs, page, container, viewport)`：设置容器 `--scale-factor = viewport.scale`，调用 `new pdfjs.TextLayer({textContentSource, container, viewport}).render()`；返回 `{cancel}`。
- 使用 pdfjs-dist 4.10.38 已导出的 `TextLayer`；不新增依赖，不引入 `pdf_viewer.mjs` 全量 viewer。

每页：

- `page.getViewport({scale: zoom})` 得到 CSS viewport；canvas 像素尺寸乘 `devicePixelRatio`，CSS 尺寸保持 viewport 宽高，避免模糊。
- `.pdf-page` 宽度由 canvas CSS 宽度决定；主区允许横向滚动，CSS 不再用 `max-width:100%` 钳制缩放。
- 默认 zoom 由主区宽度和首页宽度计算一次 fit-width，之后滑块值就是实际 zoom；缩放后 canvas CSS 宽度必须单调变化。

#### 4.5.3 原生选区、证据与批注

新增 `apps/web/src/features/pdf/evidenceBinding.ts`：

- `evidenceBlockId(evidence, blocks)`：优先 `evidence.block_id`；否则规范化 quote 精确匹配；否则 bbox 中心落在 block bbox 内且唯一。
- `evidenceHitsForRects(pages, pageIndex, rects)`：把证据 bbox 转成页面像素矩形，与选区 `getClientRects()` 求交，按交叠面积排序；返回 `{evidenceId, blockId, bbox, overlap}`。
- 同一 block 多个证据时全部返回；不再用 `Map<blockId, evidenceId>` 单值。

页面证据 payload 增加 `block_id`（`documents_query.py:304-306`）；旧 payload 无该字段时走规范化 quote/bbox 回退。

`PdfPage`：

- `onMouseUp` 读取原生 textLayer 选区，按 `evidenceHitsForRects` 解析证据；选中文字问 AI 使用完整选区和全部命中证据 ID。
- 批注附着到交叠面积最大的 block/evidence；`quote` 为用户实际选中的文字，`locator = {page_index, block_id, evidence_ids}`。跨 block 选区若无法通过服务端 quote 校验，界面给出明确提示，不静默改写 quote。
- 证据高亮层位于 canvas 之上、textLayer 之下；`pointer-events: none`；焦点证据 `?evidence=` 用更明显的 outline。
- 批注标记显示在对应页的证据 bbox 旁；侧栏列出当前文档批注，点击滚动到页。

#### 4.5.4 重排仅辅助

- “重排（辅助）”打开抽屉/对话框，标题固定为“重排（辅助，非原文）”；内部复用现有 `MarginNotes` 和 `readingOrder`，保留 structured 过滤、行政字段归末、参考文献折叠。
- 默认不渲染重排；旧文档不因没有 block_type 而自动进入重排。
- 原文视图不合成“RESEARCH ARTICLE”标题；工具栏只显示文档元数据标题。
- 现有 `reader-block-types.test.tsx` 的重排行为测试保留，但不再断言“主区是重排”。

### 4.6 标签 UI

新增 `apps/web/src/features/status/StatusBadge.tsx`：

| 来源 | 标签 | 说明 |
| --- | --- | --- |
| `Claim.status === "needs_review"` | 待核验 | 确定性检查失败/证据冲突；tooltip 给出原因 |
| `statement_type === "not_reported"` | 未报告（已做否定检索） | 不是“无证据即待核验” |
| `statement_type === "not_reported_conflict"` | 待核验（否定检索命中） | 负向检索找到正文证据 |
| `citation_state === "unverified"` | 待核验 | 模型 note 或确定性检查未通过 |
| 自动检查通过 | 自动检查通过（非人工） | 不写成“已验证” |

`support_level` 不进入 UI；不新增人工核验按钮，不把 `verified` 当人工确认。OverviewPage 的摘要行、Thread 的引用块统一使用该组件；重复说明收进消息级折叠区，只显示一次。

## 5. 组件边界与文件清单

| 模块 | 职责 | 文件 |
| --- | --- | --- |
| 表格文本 | HTML 表格→行/列文本；表格体判定 | 新增 `server/app/parsing/table_text.py` |
| 保真门禁 | 逐页指标、文档状态、失败原因；纯函数 | 新增 `server/app/parsing/fidelity.py` |
| 适配器 | 保留 image_body 表格；表格结构文本；强制标准入口 | 修改 `server/app/parsing/mineru_adapter.py` |
| 路由/门控/仲裁 | 识别图片图注表格；表格增益仲裁；fidelity 原因码 | 修改 `server/app/parsing/pdf_router.py` |
| 解析入口 | 标准回退、fidelity 写入 routing | 修改 `server/app/parsing/pdf.py`、`mineru_adapter.py` |
| 持久化 | 拒绝未过门禁的新结果；routing.fidelity 白名单 | 修改 `server/app/services/documents_persist.py` |
| 页面 API | evidence 增加 `block_id` | 修改 `server/app/services/documents_query.py` |
| 证据过滤 | 封面/标题/家具过滤 | 新增 `server/app/services/page_filters.py`；修改 `retrieval.py`、`retrieval_candidates.py` |
| 数字 | 去粘连、小整数不误判 | 修改 `server/app/services/numeric.py` |
| 状态 | 干净 not_reported 不标 needs_review | 修改 `server/app/services/paper_cards.py` |
| 聊天核验 | 模型 note 与确定性检查分离、去重 | 修改 `server/app/services/chat.py` |
| 正文 golden | 公开语料逐 block 正文与指标 | 新增 `scripts/original_fidelity.py`、`fixtures/expected/original_fidelity_golden.json` |
| 阅读器 | 原文主视图、翻页、缩放、textLayer | 新增 `apps/web/src/features/pdf/usePdfDocument.ts`、`pdfTextLayer.ts`、`OriginalPdfViewer.tsx`；重写 `PdfPage.tsx` |
| 证据映射 | block_id/quote/bbox 解析 | 新增 `apps/web/src/features/pdf/evidenceBinding.ts` |
| 样式 | 去钳制、textLayer、原文布局 | 修改 `apps/web/src/features/pdf/reader.css` |
| 标签 | 统一状态徽标 | 新增 `apps/web/src/features/status/StatusBadge.tsx`；修改 `OverviewPage.tsx`、`Thread.tsx` |

## 6. 契约、兼容与迁移

- **API 只增不改**：`PagePayload.evidence[]` 增加 `block_id`；聊天 citation block 增加 `verification` 对象；旧客户端忽略新字段。
- **无数据库迁移**：`Block.block_type`、`Evidence.block_id` 已存在；不新增表/列。`block_type` 为 NULL 的 legacy 数据继续走旧渲染。
- **解析版本**：`PARSER_VERSION` 提升到 `4.2.3-adapter-6`，`PARSER_MAJOR` 保持 3；旧 ParseRun/Page/Block/Evidence 不删除。
- **替换语义**：`persist_parse` 仍在单事务内写新 ParseRun/Page/Block/Evidence；只有 `routing.fidelity.status != "failed"` 才调用。新证据 supersede 旧证据，但保留历史行；人工 invalid/superseded 决策不变。
- **旧批注**：批注引用旧 Evidence ID 时不清空、不重写；重新解析后若证据被 supersede，界面标注“基于旧解析”，用户仍可读批注文本。本轮不做批注迁移。
- **私有数据**：`scripts/original_fidelity.py --documents` 只在本机读取私有 PDF；输出到 `artifacts/`，该目录已 gitignore；golden 只包含公开 fixtures。
- **依赖**：不新增 npm/Python 依赖。`pdfjs-dist@4.10.38` 已验证导出 `TextLayer`、`setLayerDimensions`；`pypdfium2`、`pymupdf`（若已有）不新增。

## 7. 可判失败条件与回退决策

验收语料：`fixtures/open-papers/P1..P6` 六篇公开论文 + 两篇本机私有样本（RS-WorldModel 31 页、中文期刊 9 页）。私有样本只在本机运行，结果记入 `artifacts/`。

### 7.1 阻塞门禁（任一失败即方案 A 不达标）

| 编号 | 条件 | 判定 |
| --- | --- | --- |
| A1 | 任一非扫描文本页 `word_boundary < 0.98` | 失败（`word_glue`） |
| A2 | 任一非扫描、非公式文本页 `text_recall < 0.97` | 失败（`text_loss`） |
| A3 | P1 第 6/10 页、P6 第 4/8/9/11 页的表格 `table_recall < 0.98`，或最终表格行/列不足原始的 80% | 失败（`table_loss`/`table_structure`） |
| A4 | 任一 `image_body` ≥200 字的页 `image_body_recall < 0.95` | 失败（`image_body_loss`） |
| A5 | P2 双栏页/BERT 双栏页/中文双栏样例出现 `order_violations > 0`；references 泄漏；adapter-6 解析仍有 furniture 进入正文 | 失败 |
| A6 | P3 第 0 页封面证据仍进入候选/负向检索（命中数 >0） | 失败 |
| A7 | numeric 去粘连与 CatBoost9/XGB7 用例失败，或 999 vs 96 不再报错 | 失败 |
| A8 | 干净 `not_reported` 字段仍被标 `needs_review` | 失败 |
| A9 | 阅读器 e2e：默认视图不是 PDF 原文、textLayer 无 span、划词复制为空、缩放后 canvas CSS 宽度不变、证据高亮不显示 | 失败 |
| A10 | 全量 `pytest`、`ruff`、`vitest`、`tsc/build`、Playwright 任一失败 | 失败 |

### 7.2 决策规则

- **单篇**：tiered 失败 → 自动标准回退；标准通过 → 该篇采用标准，记 `fallback=standard`；标准仍失败 → 保留旧解析并报 `PARSE_FIDELITY_FAILED`。
- **方案 A 通过**：8/8 篇通过全部阻塞门禁，P3 封面候选为 0，当前 14 卡 17 条 needs_review 降到 ≤2（真实 unresolved 保留），阅读器 e2e 通过。
- **方案 A 不达标**：任一阻塞门禁在去重后的真实样本上失败，且标准回退不能修复。此时按用户选择退回方案 B：默认解析档改为整篇 `standard/auto`，仍使用同一适配器/表格/阅读器修复，不恢复 pdfplumber；切换须用户确认后实施。
- **评分只用于排序**：`DocumentFidelity.score = 通过页 / 评估页`，只在快速/标准两个候选之间选优，不能拿高分掩盖任一阻塞失败。
- **不得关闭门禁**：不能为了通过而删掉 `table_loss`/`word_glue`/`numeric` 检查，也不能把 `support_level` 改成 `verified`。阈值调整必须附带新的误报样本和回归用例。

## 8. 验收

### 8.1 解析

1. `server/.venv/bin/python -m pytest tests/test_fidelity_metrics.py tests/test_pdf_router.py tests/test_tiered_parsing_real.py -q`：门禁指标、仲裁、P1 第 6 页表格、P6 表格、双栏顺序全部通过。
2. `server/.venv/bin/python -m pytest tests/test_original_fidelity.py -q`：公开语料逐 block 正文与 golden 一致；P1 第 6 页 `table_body` 含 `Model\tk\tRSS 1...` 和 `Spiking Neuron Network`。
3. `server/.venv/bin/python scripts/original_fidelity.py --documents <RS-WorldModel.pdf> --output artifacts/original-fidelity-rs.json`：本机私有样本 word boundary ≥0.98、无 table/image body 丢失；结果不提交。
4. 复解析真实库中一篇 legacy 文档：新 ParseRun 成功、旧 ParseRun/Page/Block 仍可查、批注仍在；证据只在门禁通过后 supersede。

### 8.2 证据与状态

1. `server/.venv/bin/python -m pytest tests/test_evidence_selection.py tests/test_numeric_identifiers.py tests/test_review_status_filters.py -q`。
2. P3 封面页候选/负向检索命中为 0；`10,000samplesand500features` 通过；`CatBoost 9`/`XGBoost 7` 不报；999 vs 96 仍报。
3. 14 卡重跑后 needs_review ≤2；真实 `not_reported_conflict` 保留；聊天引用不再以标题/页眉/参考文献/图题为主证据，核验说明每条消息只出现一次。

### 8.3 阅读器

1. `corepack pnpm --dir apps/web exec vitest run tests/pdf-text-layer.test.ts tests/original-evidence.test.ts tests/original-viewer.test.tsx tests/reader-continuous.test.tsx`。
2. `corepack pnpm --dir apps/web exec playwright test e2e/continuous-reader.spec.ts`：
   - 默认 `data-view="original"`，第 1 页 canvas 宽 >300、textLayer span 数 >20；
   - 上一页/下一页按钮存在并改变 `?page=`；
   - 缩放 1.0→2.0 后 canvas CSS 宽度增加；
   - 在 textLayer 上划选并复制，剪贴板非空且包含原文词；
   - `?evidence=` 显示 `data-testid="evidence-highlight"`；
   - “重排（辅助）”打开后标题含“辅助/非原文”。
3. 截图存 `artifacts/reader-qa/`（gitignored），包含原文页、缩放后、选区、证据高亮、重排抽屉五张。

### 8.4 构建与安装

1. `cd server && .venv/bin/python -m pytest -q`、`ruff check server/app server/tests`、`corepack pnpm --dir apps/web test`、`corepack pnpm --dir apps/web build`。
2. `python3 scripts/build_release.py`，再 `python3 scripts/verify_bundle.py`；构建日志落 `artifacts/logs/`。
3. `ditto apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app /Applications/CoScience.app`，打开后确认真实库仍显示旧文档、PDF 原文可读、重新解析一篇后通过门禁并原子替换。
4. 全量回归 + 本机真实样本验收记录写入 `artifacts/original-fidelity-acceptance.json`；不提交构建产物和私有 PDF。

## 9. 风险与假设

- **阈值误伤**：0.98/0.97 可能把公式、化学式、特殊排版页判失败；先跑公开+私有语料，误报页记录为样例再调阈值，不能直接关检查。公式页已从词边界/文本召回中排除。
- **标准回退成本**：整篇 standard 明显慢于 flash；只在 fidelity 失败时触发，单篇最多一次，不进入常规路径。若 8 篇中 ≥2 篇触发，按 B 决策，不长期双跑。
- **原生 textLayer 字体差异**：pdf.js textLayer 依赖 CMaps/standard_fonts；`copy-pdf-assets.mjs` 已复制，e2e 需验证中文 PDF 不出现空白。
- **跨 block 批注**：选区跨多个证据时，服务端 quote 校验可能拒绝；界面明确提示，不自动改写原文。后续如需跨块批注，单独设计 API，不塞进本轮。
- **旧批注证据 supersede**：重解析后旧批注可能指向已 supersede 的证据；本轮只展示“基于旧解析”标记，不做迁移。
- **隐私**：私有 PDF 只在本机读取；`artifacts/` gitignored；验收命令不包含上传步骤。

## 10. 实施顺序

1. 保真指标 + 正文 golden（先失败，后修复）。
2. 适配器 image_body/表格结构、门控、仲裁。
3. 运行时 fidelity 门禁 + 标准回退 + 持久化拒绝。
4. 候选/检索/数字/状态/聊天核验说明。
5. 原文优先阅读器（textLayer、缩放、翻页、证据映射、批注）。
6. 标签 UI。
7. 真实端到端、截图/复制、全量回归、构建安装 `/Applications/CoScience.app`。

每步的精确文件、失败测试、最小实现、测试命令和提交步骤见 `docs/superpowers/plans/2026-12-13-original-first-fidelity.md`。
