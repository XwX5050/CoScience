# 分层 PDF 解析设计（PDFSPEC14）

- 日期：2026-12-11
- 状态：设计已定稿，待实现
- 依赖：M13（born-digital 解析实测）、M10（阅读顺序与 furniture 调查）
- 影响范围：`server/app/parsing/**`、解析持久化/查询、阅读器块渲染、解析验收
- 决策原则：正确率优先于速度；速度来自“默认不做无必要的模型计算”，不是来自放宽校验

## 0. 结论摘要

采用“逐页探针 + 分层解析 + 逐页质量门禁 + 可验证回退”的方案：

1. **默认层是 flash + txt**。`MinerUParser(tier="flash", parse_mode="txt", image_analysis=False)` 直接使用 PDFium/docvortex 文本层与 XYCut++ 阅读顺序，不加载 ONNX/OCR/VLM。M13 实测 0.050–0.157 秒/页，单篇 0.60–1.70 秒；当前 standard 路径 0.52–3.11 秒/页，单篇 5.7–49.8 秒。
2. **逐页探针**决定每页是文本页、扫描页还是空白/不可读页。禁止使用 docvortex 的文档级 `classify()` 代替页级判断：它最多采样 10 页、按平均字符数判定，混合文档里的扫描页会被静默丢掉。
3. **basic + txt 只用于结构升级页**：空公式、有表格标题但没有表格块、空表格、未标注的大图、以及经过样本校准确认“图片里含表格”的页面。M13 实测 basic 足以恢复表格/公式；在 P3–P6 的表格/公式样本上，standard 相对 basic 约多花 1.2–2.3 倍时间，默认不进入。P1 的 basic 整篇比 standard 慢，因此只升级触发页，不整篇 basic。
4. **standard + auto 只做最后兜底**，用于 basic 升级后仍未通过门禁的页；旋转文档整篇保留现有 `normalise_rotated_pdf + standard/ocr` 路径，不进入 flash 路由。
5. **绝不运行自写 `_reading_order`**。保留 MinerU 原生块顺序；只允许把 `header` 移到页首、`footer`/`page_number` 移到页尾，正文块相对顺序永不改动。顺序异常通过门禁升级处理，不靠启发式重排。
6. **块类型、正文与 furniture 分离、跨页 section、标题、字符偏移**都在适配器一次修正；阅读器按新 `block_type` 过滤 furniture、折叠参考文献、显示 OCR/升级提示；旧解析结果继续按旧行为可读。
7. **版本、迁移、诊断和失败行为可执行**：`PARSER_VERSION` 提升、`PARSER_MAJOR` 提升、每页 `text_source`、解析 artifact 内记录路由/原因/门禁/耗时、旧证据按现有 supersede 机制迁移，不静默丢页、不伪造成功。
8. **验收分正确性与性能两组**：双栏、混合扫描、旋转、表格、公式、中文、参考文献、旧 golden 均有明确断言；性能以“同机、同语料、同进程冷热分离”的基准脚本判定，不用不稳定的 CI 墙钟断言冒充验收。

M13 的结论“现成快速路径已经存在，但必须带门禁才能切换默认”是本设计的前提；本设计把门禁、回退、迁移和阅读器修正补全到可直接实现的程度。

## 1. 背景

### 1.1 用户要求

用户原话：“希望它能更快一些，当然它的解析也不能出错……综合一下，让现在这套方案速度更快，同时保证正确率。”

这不是“用更快但更粗糙的解析器替换现有解析器”，而是：

- 电子论文有文本层时，不应承担 OCR、公式识别、VLM 图片理解的全部开销；
- 速度提升不能以丢页、错序、参考文献泄漏、标题截断或证据坐标错误为代价；
- 当快速层不可靠时，必须自动升级到更强的一层，并让结果、诊断和界面如实反映。

### 1.2 当前实现

- 正式入口 `server/app/parsing/pdf.py:parse_pdf_file()` 委托给 `server/app/parsing/mineru_adapter.py:parse_pdf_file()`。
- 适配器固定 `MinerUParser(tier="standard", parse_mode="ocr" if 有旋转 else "auto", image_analysis=True)`（`mineru_adapter.py:232`）。`standard` 映射为 `effort="high"`（小模型 + VLM）。
- `image_analysis` 在 standard 档是无效参数：MinerU 只在 `effort == "xhigh"` 时启用（`mineru/backend/analysis/pdf/window.py:611`）。因此关闭它不会提速，速度杠杆是 `tier`。
- 适配器在 MinerU 输出上再次运行自写 `_reading_order`（`mineru_adapter.py:94-113`），把已排好的块按固定 x 阈值重排；M13 实测 standard 输出 24/98 页被改动，P2 第 1 页把 running header 移到第 11 位、页脚/页码移到 9–10 位，插进两栏之间。
- `current_section` 在每页开头重置（`mineru_adapter.py:282`），跨页参考文献续页失去 `references` section，重新进入索引。
- `_kind_for`（`mineru_adapter.py:59-64`）只保留 caption/table，`doc_title`、`paragraph_title`、`header`、`footer`、`page_number`、`ref_text` 全部压成 `kind="text"`；阅读器只看到 `text`，无法按结构过滤。
- 标题只取 MinerU 的 `document_title`，flash 在 P4 截断于 “…driving simulator:”，P1 出现 “Non- Markovian” 的多余空格（`mineru_adapter.py:350-351`）。
- `char_start`/`char_end` 从未由适配器设置，持久化默认 0..len(block_text)（`documents_persist.py:267-284`），不是页内全局偏移。
- 阅读器 `MarginNotes` 渲染传给它的全部块（`apps/web/src/features/pdf/MarginNotes.tsx:139-160`），`indexed=False` 只影响检索，不影响显示；因此页眉/页脚/页码会作为普通段落出现，参考文献也不折叠（M10/M13 均已确认）。

### 1.3 M13 已确认的关键事实

| 事实 | 证据 |
| --- | --- |
| flash+txt 走原生文本层，无 ONNX/OCR/VLM | `mineru/backend/analysis/pdf/window.py:805-818`；`docvortex/analyzers/native/models.py:32-47` |
| flash 原生顺序在双栏样本上正确 | P2 5/6 双栏页、BERT 6/7 双栏页 0 个左右交错；同一批块做 y→x 排序产生 42/37 个交错对 |
| flash bbox 与文本层一致 | P2/BERT/P6 100% 词中心落在 block bbox 内；0–1 归一化、左上原点 |
| 文本层覆盖高 | P2/P3/P4/P6 100%，P1 98.5%（参考文献 DOI/连字符），P5 98.7%（公式） |
| basic 足以补结构 | P6 8 表/22,336 字符（standard 22,592），P1 Table 2 恢复，P5 公式 8/832 字符；P6 基本档 22.1 秒 vs standard 49.8 秒 |
| 文档级分类不可信 | `docvortex/document/pdf/classify.py:18-19` 采样 ≤10 页、平均 <50 字符判 OCR；2 文本 + 1 扫描会被判 txt，flash 只留 1 个整页 image |
| 旋转路径必须保留 | 现有 `normalise_rotated_pdf` + `parse_mode="ocr"` 在 0/90/180/270 测试上通过 |
| 阅读器按 `reading_order` 渲染全部块 | `documents_query.py:274` 按 `reading_order` 排序；前端渲染全部；`indexed=False` 不等于不显示 |

### 1.4 本设计补充的实测

以下数据在 macOS arm64、主 checkout 的 `server/.venv`（mineru 4.2.3、docvortex 0.6.26）上于 2026-12-11 复测，用于确定探针和升级预算；它们不是 M13 原始表格的一部分，实施后需用基准脚本重新记录：

| 项目 | 实测 |
| --- | --- |
| PDFium 页级探针（取文本 + 最大图片面积） | P2 6 页 0.010 秒、P5 25 页 0.040 秒，约 0.0012–0.0016 秒/页 |
| pdfplumber 页级探针（`extract_text` + `images`） | 0.031–0.044 秒/页，约为 PDFium 的 20–30 倍 |
| basic 页级分块（同进程，模型已装载后） | 0.61–0.95 秒/页；单页 0.77–3.72 秒，差异来自首次调用装载模型和页面内容 |
| basic 对 P1 第 10 页（0-based 9） | 产生 1 个 table 块（Table 2 恢复） |
| basic 对 P5 第 6 页（0-based 5，首个大图页） | 只有 image/text，没有 table |
| basic 对 P6 第 4/8/9/11 页（0-based 3/7/8/10） | 分别产生 1/2/2/1 个 table 块；第 5 页（0-based 4）仍是 image |
| flash 对 P5 第 10 页（0-based 9） | 5 个空 equation 块；basic 产生 4 个带 LaTeX 的 equation 块 |

结论：

- 探针必须用 PDFium/pypdfium2，不能用 pdfplumber 做逐页扫描；25 页文档的 pdfplumber 探针约 0.8 秒，足以抵消 flash 的速度优势。
- basic 的模型装载是“每进程一次”，之后页级/小范围分块没有重复装载开销；因此“只升级可疑页”在速度上可行。
- “图片里是否有表格”不能只靠 bbox 或 caption 判断：P5 的大图没有表格，P6 的大图有表格。必须用一次受控的 basic 样本页校准，避免对整篇图片页盲目升级。

## 2. 目标与非目标

### 2.1 目标

1. 对存在可靠文本层的电子论文，默认走 flash+txt；单篇典型 20 页以内 ≤2 秒（无模型装载）。分层端到端相对当前适配器每篇至少快 1.5 倍，总体中位数 ≥3 倍；无需结构升级的纯文本/双栏文档（典型 P2/P3）目标 ≥5 倍。
2. 每页都有明确路由、原因、版本和 `text_source`；不存在“文档被判文本、扫描页被静默丢掉”的情况。
3. flash 不可靠时只升级可疑页到 basic+txt；basic 仍不可靠时才升级到 standard+auto；升级必须通过可验证门禁，且升级结果不比原结果差。
4. 保留 MinerU 原生阅读顺序；正文与 furniture 在数据层分离；双栏页左右栏不交错；furniture 不再插进正文。
5. 参考文献跨页不泄漏进索引；标题取完整、干净的版本；块类型、字符偏移、证据 bbox 可验证。
6. 旧 pdfplumber/MinerU-adapter-3 结果可继续阅读；重解析时按现有证据 supersede/审计机制迁移，不丢历史、不复活人工判定。
7. 正确性和性能都有可执行验收：固定语料、固定阈值、固定脚本，结果写入 artifact。

### 2.2 非目标

- 不替换 MinerU/docvortex，不引入 GROBID、Docling、Marker、PyMuPDF 或新的 OCR 引擎。
- 不修改 MinerU 内部算法、模型、许可证或版本；不升级 `mineru`/`docvortex`。
- 不实现新的表格渲染 UI、公式排版 UI 或 PDF 标注交互；只保留结构类型和文本。
- 不改变检索排序、BM25 权重、卡片/矩阵提示词或导出协议。
- 不改变 600 秒单篇解析超时和 1800 秒任务预算（`docs/superpowers/specs/2026-11-27-parse-time-budget-design.md`）。
- 不在后台自动重解析全部历史文献；迁移发生在用户下一次分析/重解析时。
- 不对图片内容做无 OCR 的“文字猜测”；没有文本层且没有 OCR 结果的页标记为不可用，不编造文本。
- 不把简单 y→x 排序、pdfplumber 通用 `extract_text()` 或文档级 `classify()` 作为双栏/扫描页方案。

## 3. 总体架构

```
                    +-----------------------------+
PDF bytes --------> |  pdf_probe.py               |
                    |  PDFium 页级文本/图片指标   |
                    +--------------+--------------+
                                   |
                                   v
                    +-----------------------------+
                    |  pdf_router.py              |
                    |  初始路由计划 + 门禁 + 仲裁 |
                    +--------------+--------------+
                                   |
              +--------------------+---------------------+
              |                    |                     |
              v                    v                     v
      flash + txt          basic + txt / auto     standard + auto
      （默认文本页）        （结构/扫描升级页）     （最后兜底）
              |                    |                     |
              +--------------------+---------------------+
                                   |
                                   v
                    +-----------------------------+
                    |  mineru_adapter.py          |
                    |  按 page_idx 合并、section   |
                    |  block_type、furniture、标题 |
                    |  字符偏移、证据几何          |
                    +--------------+--------------+
                                   |
                                   v
                    +-----------------------------+
                    |  documents_persist.py       |
                    |  ParseRun/Page/Block/Evidence|
                    |  artifact 路由诊断           |
                    +--------------+--------------+
                                   |
                                   v
                    +-----------------------------+
                    |  阅读器 / API               |
                    |  按 block_type 分组渲染      |
                    +-----------------------------+
```

### 3.1 模块职责

| 模块 | 职责 | 是否新增 |
| --- | --- | --- |
| `server/app/parsing/pdf_probe.py` | 用 pypdfium2 打开原 PDF，逐页返回字符数、最大图片面积、图片数量、是否旋转、页尺寸；不加载任何模型 | 新增 |
| `server/app/parsing/pdf_router.py` | 纯函数：根据探针和旋转生成初始路由；根据 MinerU 原始页块评估门禁；生成升级范围；页面级仲裁；路由诊断结构 | 新增 |
| `server/app/parsing/mineru_adapter.py` | 编排探针 → 计划 → 分档解析 → 合并 → 适配修正 → 质量/诊断输出 | 改造 |
| `server/app/parsing/pdf_layout.py` | section 模式、附录/补充材料重置、标题判定辅助 | 扩展 |
| `server/app/parsing/pdf_metadata.py` | 标题规范化与候选选择（纯函数） | 扩展 |
| `server/app/parsing/pdf.py` | `PARSER_NAME`/`PARSER_VERSION`/`PARSER_MAJOR` 单一来源；legacy 解析保持不变 | 修改常量 |
| `server/app/services/documents_persist.py` | 持久化 `block_type`、字符偏移、路由诊断；版本迁移语义 | 修改 |
| `server/app/services/documents_query.py` | 页面 API 暴露 `block_type` | 修改 |
| `server/app/models.py` + Alembic | `Block.block_type` 可空列 | 修改 |
| `apps/web/src/features/pdf/*` | 新解析按块类型渲染；旧解析保持旧行为 | 修改 |

### 3.2 关键设计选择

1. **探针与路由是纯函数模块**，不依赖 MinerU；因此可以用构造的探针/页块做单元测试，不需要每次都跑真实 PDF。
2. **解析执行按“连续同路由页段”分块**，每段一次 `MinerUParser.parse(page_range=...)`；同一 tier/parse_mode 复用一个 parser 实例，文档结束统一 `close()`。
3. **合并以 `page_idx` 为准**，绝不以 `enumerate(middle["pages"])` 推断页号。MinerU 的 `page_range` 是 1-based，返回的 `PageInfo.page_idx` 是原始 0-based 页号（本设计已实测：`page_range="2-3"` 返回 `page_idx=[1,2]`）。
4. **每页最多一个最终结果**；同一页被多个档解析时按 7.7 的仲裁规则选一个，不跨档拼接块，避免阅读顺序和 section 错乱。
5. **文档级元数据优先从原文件读取**（pypdf 元数据 + 第 0 页 pdfplumber layout + 第 0 页 doc_title）；page_range 重写后的分块 metadata 只在原文件字段缺失时作回退。本设计实测分块 metadata 的 `document.title` 是 `"pone.0088989 1..6"` 这类无价值字段。

## 4. 规范输出契约

适配器输出仍是 `dict[str, Any]`（进程池可序列化），字段只增不减；新增字段均可选，旧消费者忽略即可。

### 4.1 文档级字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `title` | `str` | 规范化后的完整标题；选择规则见 4.9 |
| `authors` | `list[str]` | 现逻辑不变（PDF metadata、layout、block、CJK 取最长合法列表） |
| `year` | `int \| None` | 现逻辑不变；优先原文件 `/CreationDate`、`/ModDate`，其次 MinerU document metadata |
| `doi` | `str \| None` | 现逻辑不变；从首页文本提取 |
| `page_count` | `int` | 原 PDF 物理页数，来自 `PdfReader`，不是分块页数 |
| `quality` | `"good"\|"partial"\|"low"\|"no_text_layer"` | 见 7.9 |
| `text_layer_ratio` | `float` | 探针判定“有文本层”（≥40 个字母数字字符）的页数 / 总页数，保留 4 位小数 |
| `parser_name` | `"mineru"` | 不变 |
| `parser_version` | `str` | 例 `"4.2.3-adapter-4"`，见 10.1 |
| `raw_metadata` | `dict` | 现结构不变：`title`/`authors`/`doi` |
| `source_rotations` | `dict[str,int]` | 现结构不变；只记录非 0 旋转页 |
| `routing` | `dict` | 新增；路由/门禁/版本诊断，见 10.4 |
| `pages` | `list[Page]` | 按 `page_index` 升序，每个物理页恰好一项 |

`routing` 是唯一新增的文档级字段；其余字段名、类型、语义保持现状。

`text_layer_ratio` 衡量的是“原始 PDF 有多少页带文本层”，不是解析成功率：扫描件 OCR 成功后该值可以为 0，`quality` 仍可为 `good`。

### 4.2 页面级字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `page_index` | `int` | 原始 0-based 物理页号；对应 `routing.page_routes[page_index]` |
| `width` | `float` | 显示宽度（旋转页按显示方向交换宽高） |
| `height` | `float` | 显示高度 |
| `rotation` | `int` | 输出恒为 0；旋转已在解析前烘焙进内容，原旋转值在 `source_rotations` |
| `text` | `str` | 最终块文本按阅读顺序以 `\n` 连接；空块不产生空行。包含 furniture/references（页面保真），检索只使用 `indexed=True` 的块 |
| `text_source` | `str` | 见 4.6；长度 ≤20，兼容 `Page.text_source` 列 |
| `blocks` | `list[Block]` | 按 `reading_order` 升序；`block_no == reading_order`，从 0 连续编号 |

`Page` 不新增必需字段。每页的路由/原因不放进 `Page`，统一放 `routing.pages`，避免持久化层误存未知键。

### 4.3 块级字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `block_no` | `int` | 页内顺序号，等于 `reading_order` |
| `reading_order` | `int` | 最终阅读顺序；正文相对顺序来自 MinerU 原生顺序 |
| `kind` | `"text"\|"table"\|"figure_caption"` | 证据类别，**词汇不变**；卡片/检索的 source 选择依赖它（`analysis_shared.py:39-51`） |
| `block_type` | `str` | 新增；结构类型，见 4.4；长度 ≤24，兼容 DB 列 |
| `bbox` | `list[float]` | `[x0,y0,x1,y1]`，0–1 归一化、左上原点、`x0<x1`、`y0<y1` |
| `text` | `str` | 块文本；结构占位块允许空字符串 |
| `section` | `str \| None` | 跨页继承的 section slug；front matter 为 `None` |
| `indexed` | `bool` | 是否进入证据/检索；见 4.5 |
| `char_start` | `int` | 新增；相对 `Page.text` 的起始偏移 |
| `char_end` | `int` | 新增；相对 `Page.text` 的结束偏移，`char_end - char_start == len(text)` |

`kind` 不增加新值。正文仍必须是 `kind="text"`，表格仍是 `kind="table"`，图注仍是 `kind="figure_caption"`；否则卡片字段的 source 过滤会失效。

### 4.4 `block_type` 闭集与原生类型映射

`block_type` 是结构语义，不是检索类别。闭集（全部 ≤24 字符）：

`title`、`heading`、`body`、`reference`、`header`、`footer`、`page_number`、`table`、`table_caption`、`table_footnote`、`figure_caption`、`figure_footnote`、`equation`、`list`、`code`、`footnote`、`aside`。

MinerU/docvortex 原生类型映射（`docvortex/schema.py:96-113`）：

| 原生类型 | `block_type` | `kind` | `indexed` 默认 |
| --- | --- | --- | --- |
| `doc_title` | `title` | `text` | `False`（标题来自文档元数据，不重复做证据） |
| `paragraph_title` | `heading` | `text` | `True`（保留现有可检索行为） |
| `text` | `body` | `text` | `True`，受 section/watermark 约束 |
| `ref_text` | `reference` | `text` | `False` |
| `header` | `header` | `text` | `False` |
| `footer` | `footer` | `text` | `False` |
| `page_number` | `page_number` | `text` | `False` |
| `aside_text` | `aside` | `text` | `True`，受 section/watermark 约束 |
| `page_footnote` | `footnote` | `text` | `False`（M10 确认脚注不应作为正文证据） |
| `table` / `table_body` | `table` | `table` | `True`，受 section 约束 |
| `table_caption` | `table_caption` | `table` | `True` |
| `table_footnote` | `table_footnote` | `table` | `True` |
| `image_caption` / `chart_caption` | `figure_caption` | `figure_caption` | `True` |
| `image_footnote` / `chart_footnote` | `figure_footnote` | `figure_caption` | `True` |
| `equation` | `equation` | `text` | 有文本时 `True`；空占位 `False` |
| `list` / `index` | `list` | `text` | `True` |
| `code` / `code_body` | `code` | `text` | `True` |
| 未知类型 | `body` | `text` | `True`，并累计 `unknown_block_type` 诊断 |

补充规则：

- `image`/`chart` 父块若有 `image_caption`/`chart_caption`/`image_footnote`/`chart_footnote` 子块，按子块逐条输出，父块本身不输出空块（现有 `_block_records` 行为）。
- 没有任何可提取文本子块的 `image`/`chart` 父块不输出块；它的 bbox 只用于 G4 门禁和诊断，不进入阅读流和证据。
- `table` 父块始终输出：有 `table_body` 文本时输出 `table` 块；`table_body` 为空时输出一个 `text=""`、`indexed=False` 的占位 `table` 块，bbox 取 `table_body` 或父块 bbox，并记录 `empty_table` 诊断。
- `equation` 文本为空时输出一个 `text=""`、`indexed=False` 的占位 `equation` 块，bbox 取原生 bbox，并记录 `empty_equation` 诊断。占位块让“公式没识别出来”在数据和阅读器里可见，而不是静默消失。
- 结构占位块 `block_no` 正常递增，`char_start == char_end == 当前偏移`；`Page.text` 拼接时跳过空文本，不产生连续空行。

### 4.5 `indexed` 规则

按顺序判定，任一命中即 `False`：

1. `block_type ∈ {title, reference, header, footer, page_number, footnote}`；
2. `text.strip() == ""`；
3. `section ∈ {"references", "acknowledgements"}`；
4. `_is_watermark(text)` 为真。

否则 `True`。`aside`、`heading`、`equation`（有文本）、`table`、caption 保持 `True`。

这条规则把“结构类型”和“是否进入检索”分开：阅读器可以显示 `heading`/`table`/`reference`，但只有 `indexed=True` 的块生成 Evidence。

### 4.6 `text_source` 取值

| 值 | 含义 |
| --- | --- |
| `mineru_native` | flash + txt，原生文本层 |
| `mineru_basic` | basic + txt，结构升级页 |
| `mineru_ocr` | basic + auto（扫描页） |
| `mineru_standard` | standard + auto（最后兜底） |
| `mineru_rotation` | 现有旋转归一化 + standard/ocr 路径 |
| `unavailable` | 所有档位都无法得到可用文本 |

旧值 `mineru_hybrid`、`mineru_rotation_normalized`、`text_layer`、`text_layer_column_aware` 只可能出现在历史行；新解析不再写入。阅读器对旧值按“未知/原生”处理，不报错。

### 4.7 阅读顺序、furniture 与顺序门禁

**正文顺序的唯一来源是 MinerU 原生块顺序。** 适配器不得调用 `_reading_order`，不得按 x/y 阈值重排正文，不得把宽块拆成左右栏。

允许的唯一顺序修正是 `_stabilise_furniture`：

```
headers = [块类型为 header 的块，保持相对顺序]
tail    = [块类型为 footer 或 page_number 的块，保持相对顺序]
middle  = 其余块，保持相对顺序
如果原顺序 != headers + middle + tail：
    输出 headers + middle + tail
    记录 furniture_moved 诊断（页号、移动数量）
```

- 只移动 furniture 组，正文块之间的相对顺序不变。
- `aside`、`page_footnote` 不参与首尾搬移；它们保持在原生位置。
- 正常情况下（flash/basic 原生顺序），该函数不改变任何块；它只修复个别引擎把 `page_number` 放在公式之间的异常（本设计在 P5 basic 第 10 页实测到该现象）。
- 顺序门禁 G6（7.6）只检测、不重排；检测失败升级到 basic/standard，仍失败则记录 `order_unverified`，保留原生顺序，质量降为 `partial`。

### 4.8 字符偏移与证据几何

**字符偏移**：

- 先算最终 `Page.text`：按 `reading_order` 拼接非空块文本，块间 `"\n"`。
- 再按同一顺序逐块设置偏移，`offset` 从 0 开始：

  ```
  for block in blocks:
      block.char_start = offset
      block.char_end = offset + len(block.text)
      if block.text:
          offset = block.char_end
          if 后面还有非空块:
              offset += 1          # Page.text 中该块后的换行
  ```

- 空占位块满足 `char_start == char_end`，不推进 `offset`；它的切片 `page.text[start:end]` 为空字符串。
- 不变量：对每个块 `page.text[block.char_start:block.char_end] == block.text`；块偏移单调不减。
- Evidence 沿用块的 `char_start`/`char_end`；`quote_raw` 等于块文本。
- 旧的 0..len 相对偏移不再使用；历史行保持原值，不迁移。

**bbox**：

- 坐标契约不变：0–1 归一化、左上原点、`x0<x1`、`y0<y1`。
- 子块优先用子块 bbox（表格体、图注）；没有子块时用父块 bbox；都没有时用 `[0,0,1,1]` 并记录 `bbox_invalid`。
- 非有限值（NaN/Inf）一律修正为 0；越界值 clamp 到 [0,1]；排序后仍为零面积则视为无效。
- 长段落 `_chunk_paragraph` 按字符比例插值 bbox 的现有近似保留；每个 chunk 的 bbox 仍保证 `y0<=y1`。这是已知近似，不作为错误；验收用词中心覆盖率衡量。
- 表格/图注的 bbox 必须是子块 bbox，不能是整张图片的 bbox；M13 已验证 caption 子块 bbox 只覆盖标题文字。
- Evidence bbox 等于所在块 bbox；不做二次缩放。

### 4.9 标题与元数据

**标题候选**：`doc_title`（第 0 页原生块）、`layout_title`（pdfplumber 第 0 页）、`metadata_title`（PDF `/Title`）、文件名 stem。

**规范化**（仅用于比较与输出，不改变作者/DOI）：

1. NFKC；连续空白折叠为单个空格。
2. 修复跨行连字符空格：`(?<=[A-Za-z])-\s+(?=[A-Za-z])` → `-`。这会把 P1 的 `Non- Markovian` 修成 `Non-Markovian`。
3. 去掉首尾空白；如果标题以 `[:：;,，]` 结尾，保留原文用于判断，但输出时去掉该标点。

**有效性**：

- 长度 8–300 字符；CJK 标题至少 4 个字符。
- 不在 `PLACEHOLDER_TITLES`；不等于文件名 stem；不以 `10.` 开头；不匹配 `pone.\d+`；不包含换行；不是全大写栏目词（`RESEARCH ARTICLE` 等 `TITLE_SKIP`）。
- `layout_title` 额外拒绝包含 `running head`（不区分大小写）的候选。

**选择顺序**：

1. 如果 `layout_title` 有效，并且满足以下任一条件，选 `layout_title`：
   - `doc_title` 无效；或
   - `doc_title` 以 `[:：;,，]` 结尾；或
   - `layout_title` 以“去标点的 `doc_title`”开头，且长度 ≥ `doc_title` 长度 + 4。
2. 否则如果 `doc_title` 有效，选 `doc_title`。
3. 否则如果 `metadata_title` 有效，选 `metadata_title`。
4. 否则用文件名 stem。

输出时去掉标题末尾的 `[:：;,，]`。

验证样例：

- P4：`doc_title` 以 `:` 结尾，`layout_title` 是完整标题 → 选 `layout_title`。
- P1：`doc_title` 规范化后是 `Non-Markovian`，不以标点结尾 → 选 `doc_title`，空格被修掉。
- 只有 PDF `/Title` 是 `pone.0088989 1..6` 时，它无效 → 用 `doc_title` 或 stem。

**不改变**：作者合并、CJK 作者识别、DOI 提取、年份提取。标题选择结束后，`_cjk_layout_authors` 用最终标题继续工作（现有测试依赖这一点）。

### 4.10 输出不变量

实现必须用测试保证以下不变量：

1. `pages` 覆盖 `0..page_count-1`，每个页号恰好一次，升序。
2. 每页 `block_no == reading_order`，从 0 连续；`bbox` 四项、有限、0–1、`x0<x1`、`y0<y1`（无效已修正）。
3. `Page.text` 由非空块按顺序 `\n` 连接；每个块 `page.text[char_start:char_end] == text`。
4. `indexed=True` 的块 `text.strip() != ""`，且 `block_type` 不在 furniture/reference/title/footnote 集合。
5. `kind` 只在 `{text, table, figure_caption}` 中；`block_type` 在闭集中。
6. 正文块相对顺序等于 MinerU 原生顺序；`header` 全在正文前，`footer`/`page_number` 全在正文后（经 `_stabilise_furniture` 后）。
7. 同一文档所有页的 `text_source` 在 4.6 的枚举中；不存在空字符串。
8. `routing.page_routes` 长度等于 `page_count`，每页恰好一个路由值；`routing.pages` 对每个非 native 或带原因的页恰好一条，native 页的默认原因是 `text_layer`；`routing.pages` 超过 200 条时按 10.4 截断并置 `truncated=true`；`routing.version` 非空。

## 5. 逐页探针

### 5.1 实现方式

`pdf_probe.py` 使用 **pypdfium2**（MinerU 已依赖，版本随项目环境固定）打开原 PDF，逐页读取：

```python
page = doc[index]
textpage = page.get_textpage()
text = textpage.get_text_range()
alnum = sum(ch.isalnum() for ch in text)
max_image_area, image_count = _max_image_area(page)  # FPDFPage_CountObjects / FPDFPageObj_GetType / FPDFPageObj_GetBounds
rotated = page.get_rotation() % 360
```

- 只读原始 PDF，不打开 pdfplumber，不加载 ONNX/OCR/VLM。
- `alnum` 使用 Unicode `isalnum()`；中文、拉丁、数字都计入。
- `max_image_area` 取页面上单个 `FPDF_PAGEOBJ_IMAGE` 对象面积占页面面积的最大值；不合并多张图。
- 探针失败（PDFium 打不开/页对象异常）时返回 `probe_failed`，路由降级为整篇 `basic + auto`，记录诊断；不猜测页类型。
- 探针结果不缓存到磁盘；同一文档只运行一次，传递给路由器和适配器。

### 5.2 指标与阈值

所有阈值是 `pdf_router.py` 的模块常量，任何修改都必须提升 `PARSER_VERSION`（10.1）。

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `TEXT_ALNUM_MIN` | 40 | 页有可用文本层的最低字母数字字符数 |
| `SCAN_IMAGE_AREA` | 0.50 | 无文本页判扫描的最大图片面积 |
| `SCAN_EMPTY_IMAGE_AREA` | 0.25 | `alnum == 0` 时判扫描的图片面积（容忍扫描页留白/裁切） |
| `LARGE_VISUAL_AREA` | 0.15 | 结构门禁关注的大图面积 |
| `PAGE_READABLE_ALNUM` | 50 | 最终页文本可读的最低字符数（质量统计） |
| `SCAN_DOMINANT_RATIO` | 0.50 | 扫描页占比超过它时整篇走 OCR 档 |
| `TEXT_RECALL_MIN` | 0.90 | G1 页级文本召回下限 |
| `TEXT_RECALL_WARN` | 0.95 | G1 告警阈值，不触发升级 |
| `TABLE_SAMPLE_MIN_CHARS` | 200 | 样本页 basic 产生新表格的最小字符数 |
| `VISUAL_ESCALATION_CAP` | 8 | 单篇按图片升级的最大页数；超过则整篇 basic |
| `MAX_CHUNKS_PER_DOC` | 12 | 单篇最多解析分块数；超过则合并为整篇 basic |

### 5.3 页面分类

对每一页计算：

```
scan_like =
    alnum < TEXT_ALNUM_MIN
    且 (max_image_area >= SCAN_IMAGE_AREA
         或 (alnum == 0 且 max_image_area >= SCAN_EMPTY_IMAGE_AREA))

text_layer =
    alnum >= TEXT_ALNUM_MIN

large_visual =
    max_image_area >= LARGE_VISUAL_AREA

blank_or_vector =
    alnum < TEXT_ALNUM_MIN 且 max_image_area < SCAN_EMPTY_IMAGE_AREA

sparse_page =
    alnum < TEXT_ALNUM_MIN 且不属于 scan_like 且不属于 blank_or_vector
```

注意：

- `scan_like` 与 `text_layer` 互斥；`large_visual` 可以在文本页上为真（正常插图页）。
- `blank_or_vector` 包含真空白页和“文字被转成矢量轮廓、没有文本层也没有图片”的页。它不进入 OCR（OCR 也读不到轮廓），最终标记 `unavailable`，质量 `partial`/`low`，阅读器显示占位提示。不要把它误判为扫描页。
- `sparse_page` 是“有少量文本（1–39 字符）且图片面积在 0.25–0.50 之间”或“有少量文本、图片面积 <0.25”的页。它走 `ocr`，原因码 `sparse_text`；OCR 后仍 <50 字符则 `unavailable`。这样既不会把短文本封面误判为空白，也不会把扫描页当 native。
- 封面、版权页等短文本页可能 `alnum < 40` 且有大 logo；如果图片面积 ≥0.5 会被判扫描并 OCR，这是可接受的保守选择（多花一次 OCR，不丢内容）。

### 5.4 旋转与损坏

- 任意页 `rotated != 0` → 整篇 `rotated`，不进入逐页路由。保留现有 `normalise_rotated_pdf` + `MinerUParser(tier="standard", parse_mode="ocr", image_analysis=False)` 行为；`text_source="mineru_rotation"`。
- 旋转文档不因本设计变慢或变快；验收要求与当前 round3 结果一致（±10% 时间，内容/bbox 不变）。
- 原文件打不开/加密/损坏：沿用现有 `PDF_ENCRYPTED`/`PDF_CORRUPTED` 错误码，不进入路由。
- 单页在 page_range 重写后损坏：MinerU 会插入空 `PageInfo`；适配器把该页标为 `unavailable`，其余页正常，质量 `partial`，不整篇失败。

## 6. 逐页路由与分档执行

### 6.1 路由枚举

页面级 `route`（写进 `routing.pages`）：

| route | tier / parse_mode | 触发条件 |
| --- | --- | --- |
| `native` | `flash / txt` | 文本页，且无需结构升级 |
| `structured` | `basic / txt` | 结构门禁触发（公式/表格/大图/顺序/bbox/召回） |
| `ocr` | `basic / auto` | `scan_like` 或 `sparse_page` 页 |
| `standard` | `standard / auto` | structured 或 ocr 仍失败 |
| `rotated` | `standard / ocr` | 整篇旋转文档 |
| `unavailable` | 无 | 空白/矢量页或所有档位失败 |

扫描页选择 `basic / auto` 而不是 `flash / ocr`：两者首篇成本接近（M13 实测 5.07s vs 4.95s），但 basic 带布局/表格/公式模型，能给出表格和公式结构；本设计优先结构可靠，扫描页数量通常有限。

文档级 `document_route`（`routing.document_route`）：

| 值 | 含义 |
| --- | --- |
| `native` | 全部页 native |
| `tiered` | native + structured/ocr/standard 混合 |
| `scan` | 扫描页 >50%，整篇 `basic / auto` |
| `rotated` | 整篇旋转路径 |
| `standard` | 整篇 standard 兜底（罕见） |
| `degraded` | 存在 `unavailable` 页 |

### 6.2 初始路由计划

```
输入：probe.pages, source_rotations
输出：plan = {document_route, page_routes: list[route], groups: list[page ranges], reasons}
```

规则按顺序：

1. 若任意页有旋转 → `document_route="rotated"`，所有页 `rotated`，一个整篇 group。
2. 否则统计 `scan_count`。若 `scan_count / page_count > SCAN_DOMINANT_RATIO` → `document_route="scan"`，所有页 `ocr`，一个整篇 group（`basic / auto`）。
3. 否则：
   - `scan_like` 或 `sparse_page` 页 → `ocr`；
   - `blank_or_vector` 页 → `unavailable`（不解析，保留占位）；
   - 其余 → `native`。
   - 把连续相同 route 的页合并为 group；`unavailable` 页不产生 group。
4. 若 group 数超过 `MAX_CHUNKS_PER_DOC` → 把全部有文本/扫描页合并为一个 `basic / txt`（或 `basic / auto` 若含扫描页）整篇 group，避免过多分块和跨块状态。
5. 若整篇只剩 `unavailable` → 不解析，所有页 `unavailable`，`quality="no_text_layer"`。
6. 解析/仲裁结束后，只要有页最终为 `unavailable`，`document_route` 统一记为 `degraded`（覆盖初始的 `native`/`tiered`/`scan` 值）；若所有非 unavailable 页最终都是 `standard`，记为 `standard`；`routing.counts` 仍按页统计。

### 6.3 分档执行

执行器按 group 顺序调用：

```python
parser = MinerUParser(tier=..., parse_mode=..., image_analysis=False)
result = parser.parse(path, page_range=range_string)
middle = result.to_dict()
```

要求：

- **`page_range` 是 1-based**（`docvortex/document/page_range.py:116-118`）。0-based 页索引 `[start, end]` 转为 `f"{start+1}-{end+1}"`；非连续页用 `format_page_range([p+1, ...])`。禁止把 0-based 直接传入。
- **一个 (tier, parse_mode) 组合复用一个 parser 实例**，在当前文档所有 group 执行完后 `close()`。basic 的模型装载在同进程只发生一次；不要为每页 new 一个 parser。
- **按页号映射**：先 `pages = sorted(middle["pages"], key=lambda page: int(page["page_idx"]))`，再 `for page in pages: page_index = int(page["page_idx"])`；不得用 `enumerate`。`page_idx` 是原始 0-based 页号。
- **禁止并发执行同一文档的多个 group**：同一进程顺序解析，保证 section 继承、诊断顺序和模型内存可控；进程池仍可并行不同文档。
- 每次 parse 捕获 `mineru.errors.InvalidRequestError`：
  - `file_encrypted` → `PermissionError`；
  - `file_corrupted` → 先重试该 group 的 `standard+auto`，仍失败则整篇 `standard+auto`；整篇仍失败才抛 `ValueError("corrupted: ...")`；
  - `page_range_invalid` / `file_type_unsupported` → 属于实现错误（range 由内部生成），抛 `RuntimeError`，不得标记 PDF 损坏；
  - 其他异常 → 记录 `chunk_failed`，按 6.5 回退。

### 6.4 合并规则

1. 初始化 `pages_by_index: dict[int, dict]`。
2. 每个 group 的每个 `page` 以 `page["page_idx"]` 放入；重复页号视为实现错误，抛异常（不静默覆盖）。
3. 每个页面结果保留 `raw_blocks`（MinerU 原始块，供门禁使用）和 `adapter_records`（已映射块）。
4. 解析结束后校验 `set(pages_by_index) == set(range(page_count))`；缺失页：
   - 如果是 `unavailable` 计划页，生成空页；
   - 否则把缺失页加入补解析列表，用 `standard+auto` 单页补；仍失败则标 `unavailable` 并记录 `page_unreadable`。
5. 按页号升序输出；每页的块顺序保持该档原生顺序（再做 furniture 稳定）。
6. 跨页 section 状态不在每个 group 内各自计算：门禁前用当前候选块预算一次（供 G1），最终输出在合并/仲裁后按页号顺序重算一次（8.2）。
7. 最终页若不是计划中的 `unavailable` 页、却没有任何非空块文本，改为 `unavailable` 并记录 `page_unreadable`；不得把空页当作解析成功。

### 6.5 文档级回退阶梯

| 情况 | 动作 |
| --- | --- |
| 初始计划全部 native | 一次 flash 整篇/分组解析 |
| 含 scan_like 页但 ≤50% | scan 页独立 `basic / auto` group；文本页 flash |
| scan_like >50% | 整篇 `basic / auto` |
| 结构门禁触发页 ≤ `VISUAL_ESCALATION_CAP` | 只解析触发的连续段 `basic / txt` |
| 结构门禁触发页 > cap 或 >50% 页 | 整篇 `basic / txt`（保留已解析的 OCR/flash 结果，按页仲裁；basic 只在触发改善时替换） |
| basic 后仍失败 | 失败页/段 `standard / auto`；失败页 >50% 则整篇 standard |
| standard 门禁复检仍失败 | 保留之前最佳结果；失败页 `*_unverified`；质量 partial |
| 引擎异常且没有任何可用结果 | 文档失败（例如整篇 standard 抛错）；不提交半成品 |
| 旋转文档 | 整篇现有 `standard / ocr`，不进入上述阶梯 |
| 探针失败 | 整篇 `basic / auto`；失败再整篇 standard |
| 超时 | 现有 `DEADLINE_EXCEEDED`；不提交部分结果 |

## 7. 质量门禁与升级

门禁在 **MinerU 原始页块**上评估，不依赖适配器已过滤的 records。每个门禁返回 `triggered: bool`、`reason: str`、`evidence: dict`（数值/计数，不含文本）。

### 7.1 G1 页级文本召回

**目的**：发现 flash 丢了正文词。

**前置**：门禁前先用 flash/当前候选页的原生块按 8.2 规则预算一次 `section`（只依赖块类型和文本），G1 用这次 `section` 判断是否跳过 references/acknowledgements 页；最终输出在仲裁后再用最终块重算一次 section，以最终结果为准。

**算法**：

1. 探针页文本（PDFium `get_text_range()`）产生 token：
   - 拉丁：`[A-Za-z]{3,}` 和 `\d{2,}`；
   - CJK：连续 CJK 字符的 2-gram（每个相邻两字为一个 token）；
   - NFKC + 小写；去重。
2. 最终页文本做同样规范化，但去掉所有非字母数字字符后作为连续串（CJK 不去字，只去标点/空白）。
3. `recall = 命中的 token 数 / token 总数`；token 总数 <20 时跳过。
4. 只在“普通正文页”上启用：`section` 不是 references/acknowledgements，页面没有 `equation` 块，没有 `table` 块/表格标题，且不是扫描/旋转页。原因：参考文献的 DOI/连字符、公式 LaTeX、表格 HTML 与文本层 token 形态不同，会把正常结果误判为低召回（M13 的 P1 90–92.5%、P5 75.9% 都属于这些区域）。
5. 判定：
   - `recall < TEXT_RECALL_MIN` → `low_text_recall`，升级 `structured`；
   - `TEXT_RECALL_MIN <= recall < TEXT_RECALL_WARN` → 记录 `recall_warn`，不升级；
   - `recall >= TEXT_RECALL_WARN` → 通过。

### 7.2 G2 公式门禁

**触发**：页内存在至少一个原生 `equation` 块，且其文本为空（`content` 为空字符串/空列表/无可提取文本）。

**动作**：该页升级 `basic / txt`（MFR 公式识别）。

**复检**：basic 后统计非空 `equation` 块数；若仍存在空 equation：
- 该页升级 `standard / auto`；
- standard 后仍空 → 保留占位块，`reason="empty_equation"`，质量 `partial`，`routing.warnings` 计数。

**实测**：P5 第 10 页（0-based 9）flash 5 个空 equation，basic 4 个带 LaTeX；P1 整篇有 1 个空 equation（M13 计数）。

### 7.3 G3 表格门禁

**触发**（任一）：

1. 页内有表格标题块（`table_caption`，或文本匹配 `^\s*(table|表)\s*\d+` 的块），但页内没有任何 `table`/`table_body` 块；
2. 页内有 `table`/`table_body` 块但文本为空；
3. 页内表格标题的 bbox 与某个 `table` 块 bbox 不重叠，且该页没有其他 table 块（标题与表格分离，可能是图片表格）。

**动作**：该页升级 `basic / txt`。

**复检**：
- basic 后页内出现至少一个非空 `table` 块 → 触发解除，basic 结果参与仲裁；
- 仍无 table → 升级 `standard / auto`；
- standard 仍无 → 保留 basic/flash 结果，`reason="table_unverified"`，质量 `partial`，但不得把标题块误标为 table 正文。

**实测**：P1 第 10 页（0-based 9）flash 0 表，basic 1 个 table（Table 2）；P6 第 4/8/9/11 页（0-based 3/7/8/10）basic 分别 1/2/2/1 表。

### 7.4 G4 图片/非闭合表格门禁

**G4a 未标注大图**：

- 页内存在 `max_image_area >= LARGE_VISUAL_AREA` 的视觉对象；
- 且页内没有任何 `figure_caption`/`chart_caption`/`table_caption` 块，或没有 caption 文本匹配 `^(figure|fig\.?|chart|图|table|表)\s*\d+`；
- 且页内没有非空 `table` 块（已有表格结构就不需要因为图片再升级）；
- → 该页升级 `basic / txt`，`reason="uncaptioned_visual"`。

**G4b 图片表格样本校准**：

触发条件（全部满足）：

1. flash 解析后整篇 `table` 块数量为 0；
2. 初始 G3 触发页数为 0（有表格标题的页已经单独升级，无需再用图片样本判断）；
3. `large_visual` 页数 ≥2。

动作：

1. 选样本页：`large_visual` 页中按页号升序的第一页；如果面积最大的页不是它，再加入面积最大的页（最多 2 页）。
2. 样本页用 `basic / txt` 解析。
3. 如果任一样本页产生至少一个非空 `table` 块，且该页 flash 原本没有 table 块，且表格文本 ≥ `TABLE_SAMPLE_MIN_CHARS` → 判定“该文档的图片里含表格”，升级所有 `large_visual` 页：
   - 页数 ≤ `VISUAL_ESCALATION_CAP` 且 ≤50% 页 → 连续段 `basic / txt`，已解析的样本页不重复解析；
   - 否则整篇 `basic / txt`（样本页包含在整篇里，以整篇结果为准，按页仲裁）；
   - `reason="visual_sample_table"`。
4. 否则不批量升级；样本页的 basic 结果按 7.8 仲裁，通常保留 flash。

**为什么用样本页**：P5 有 9 个 ≥0.15 的大图，但 basic 对首个大图页只产生 image/text，没有 table；P6 有 7 个大图页，basic 对首个大图页产生 1 个 8,376 字符的 table。若对所有大图页无条件 basic，P5 会多花约 7 秒且没有结构收益；样本页用约 1 页成本把两类文档区分开。

**已知限制**：样本页可能不代表全部图片（P6 的第 5 页 0-based 4 就没有被 basic 转成 table）。未被升级或升级后仍未产生表格的 `large_visual` 页计入 `routing.warnings.visual_unverified`，只作诊断，不阻塞解析。因此：
- 批量升级后逐页仲裁，basic 没带来新结构的页保留 flash；
- `routing.warnings` 记录 `visual_unverified` 数量；
- 验收只要求“至少恢复样本页和多数可恢复表格”，不承诺每个图片表格都能恢复；standard 兜底只在门禁触发页使用，不对全部图片页运行 VLM。

### 7.5 G5 参考文献门禁

G5 不是升级门禁，而是适配器后处理必须满足的正确性条件：

- `current_section` 跨页继承；
- `references` 标题之后到 `appendix`/`supplementary`/`acknowledgements` 重置标题之前，所有块 `indexed=False`；
- 参考文献续页的块 `block_type="reference"`（能识别条目时）；
- 若解析后发现 references section 内仍有 `indexed=True` 的块 → 记录 `reference_leak`，质量 `partial`；这是实现错误，验收必须为 0。

**实测目标**：P1 References 标题之后的所有页、P6 参考文献页 `indexed=True` 的块数为 0；P1 的 flash 版本曾多索引 849 token，修复后应回到 standard 基线附近（±1%）。

### 7.6 G6 阅读顺序门禁

**目的**：发现引擎级双栏错序，不重排。

**适用页**：非旋转、非扫描，且页内正文块（`block_type` 为 body/heading/list/table/caption/equation，排除 furniture/reference）中：
- 左栏块 ≥2（`bbox.x1 < 0.55`）；
- 右栏块 ≥2（`bbox.x0 > 0.45`）。

**违规定义**（任一）：

1. 按 y 中心分 band（`round(y_center / 0.04)`）；同一 band 内存在右栏块排在左栏块之前；
2. 相邻两个正文块构成 `右→左` 且纵向重叠 >0.5（同一 band 内的反向切换）；
3. 同一栏内相邻块 `y0` 比前一块 `y0` 小 0.02 以上（栏内纵向逆序）。

**动作**：
- 违规 → 该页升级 `basic / txt`，`reason="order_violation"`；
- basic/standard 后仍违规 → `reason="order_unverified"`，保留该档原生顺序，质量 `partial`；
- 绝不对正文调用 `_reading_order` 或任何 x/y 排序。

**验收目标**：P2 第 0/1 页、合成中文双栏页违规数为 0。

### 7.7 G7 bbox 门禁

- 运行时检查每个块的 bbox：四项、有限、0≤x0<x1≤1、0≤y0<y1≤1。
- 无效 → 先用父块/子块 bbox 修复；无法修复 → `[0,0,1,1]`，`reason="bbox_invalid"`，该页升级 basic。
- basic 后仍无效 → 记录 `bbox_unverified`，质量 partial。
- 词中心覆盖率是验收指标，不是运行时门禁（需要 pdfplumber 词几何，成本高）。

### 7.8 升级仲裁（同一页多个结果）

同一页可能先后有 flash、basic、standard 结果。按页面整体选一个，不跨档拼块。

**评分**（页级）：

```
recall            # G1；不适用时为 None
body_chars        # 非 table/equation/reference/furniture 块文本总字符（诊断）
table_chars       # 非空 table 块文本总字符
equation_chars    # 非空 equation 块文本总字符
content_chars     # body_chars + table_chars + equation_chars（用于防丢失比较）
order_violations  # G6 计数
bbox_invalid      # G7 计数
```

**结构触发（G2/G3/G4/G6/G7）后的选择**：

- 升级结果必须满足触发条件（公式有文本 / 出现 table / 顺序违规减少 / bbox 修复），否则保留原结果；
- 且 `recall is None or recall >= max(TEXT_RECALL_MIN, 原 recall - 0.02)`；
- 且 `content_chars >= 原 content_chars * 0.95`（防止升级换来表格却丢掉内容；table/equation 文本计入内容，不因正文被重分类为表格而误判丢失）；
- 且 `order_violations <= 原值`、`bbox_invalid <= 原值`；
- 满足 → 选升级结果；否则保留原结果，`reason="escalation_failed"`，原结果质量按 7.9 降级。

**召回触发（G1）后的选择**：

- 升级结果 `recall >= 原 recall + 0.01`，或原 recall <0.90 且新 recall ≥0.90；
- 且顺序/bbox 不更差；
- 否则保留原结果。

**并列**：保留低档结果（更快、原生顺序更可信），记录 `arbitration="kept_lower"`。

**标准档兜底**：相同规则；standard 只在触发条件仍未满足时运行。

### 7.9 质量计算

最终页文本可读的定义：`text_source != "unavailable"` 且页内非空块文本合计 ≥ `PAGE_READABLE_ALNUM` 个字母数字字符（不要求 `indexed`，参考文献页也可读）。

```
readable_ratio = 可读页数 / 总页数
unresolved = 存在 reason ∈ {blank_page, page_unreadable, ocr_low_text,
                            order_unverified, bbox_unverified,
                            empty_equation_unverified, table_unverified,
                            reference_leak, escalation_failed}
```

| 条件 | quality |
| --- | --- |
| `readable_ratio >= 0.9` 且无 unresolved | `good` |
| `readable_ratio >= 0.9` 且有 unresolved | `partial` |
| `0.5 <= readable_ratio < 0.9` | `partial` |
| `0 < readable_ratio < 0.5` | `low` |
| `readable_ratio == 0` | `no_text_layer` |

现有状态映射不变：`good/partial` → `status="parsed"`；`low` → `parsed_degraded`；`no_text_layer` → `parsed_degraded` + `PDF_NO_TEXT_LAYER` 警告。

### 7.10 门禁优先级与原因码

同一页多个门禁触发时，按以下顺序决定第一个原因码；动作合并为一次 basic 升级，不重复解析：

1. `scan_page`（初始路由，OCR）
2. `sparse_text`（初始路由，OCR）
3. `blank_page`（初始路由，unavailable）
4. `empty_equation`（G2）
5. `table_caption_without_table` / `empty_table`（G3）
6. `uncaptioned_visual` / `visual_sample_table`（G4）
7. `order_violation`（G6）
8. `bbox_invalid`（G7）
9. `low_text_recall`（G1）

原因码闭集（`routing.pages[].reasons`，每页最多 6 个）：

`text_layer`、`scan_page`、`sparse_text`、`blank_page`、`rotated_document`、`empty_equation`、`table_caption_without_table`、`empty_table`、`uncaptioned_visual`、`visual_sample_table`、`low_text_recall`、`recall_warn`、`order_violation`、`bbox_invalid`、`chunk_retry`、`escalation_failed`、`ocr_low_text`、`page_unreadable`、`order_unverified`、`bbox_unverified`、`table_unverified`、`empty_equation_unverified`、`reference_leak`、`unknown_block_type`。

`routing.warnings` 是上述非致命码到计数的映射，另外允许文档级聚合码 `probe_failed`、`visual_unverified`；这些码不进入 `routing.pages[].reasons`。例如 `{"unknown_block_type": 2, "visual_unverified": 7}`。

## 8. 适配器修正

本节修改 `server/app/parsing/mineru_adapter.py` 及其依赖的纯函数。所有修正在同一版本内完成；不得只做路由不做修正，否则会保留 M13 已确认的缺陷。

### 8.1 移除 `_reading_order`

- 删除 `_reading_order` 函数及 `records = _reading_order(records)` 调用（`mineru_adapter.py:94-113,313`）。
- 删除 `test_mineru_adapter.py` 中 `test_full_width_front_matter_keeps_native_position_before_columns` 和 `test_reversed_column_runs_are_sorted_without_moving_wide_blocks` 两个直接测试 `_reading_order` 的用例；替换为：
  - `test_native_block_order_is_preserved`：构造左/右栏块与 furniture，断言输出顺序等于输入顺序（除 furniture 稳定）。
  - `test_furniture_is_stabilised_without_moving_body`：构造 header 在中间、page_number 在正文之间的输入，断言 header 到首位、footer/page_number 到末位、正文相对顺序不变。
  - `test_body_order_is_never_resorted`：构造右栏块先于左栏块的输入，断言不重排，只由 G6 升级/诊断处理。
- `_stabilise_furniture` 是唯一允许改变顺序的函数，见 4.7。

### 8.2 `current_section` 跨页

- 将 `current_section` 初始化移到页循环之外（`mineru_adapter.py:282` 删除页内初始化）。
- 遍历顺序：合并后的页号升序、页内原生块顺序（furniture 稳定前或后均可，section 只由标题块决定）。
- 规则（section 只由“标题类块”驱动，避免正文句子里的 “see references” 误触发）：
  - 标题类块定义：原生 `paragraph_title`，或长度为 1–80、无句末标点（`。！？.!?`）、匹配标题模式的 `text` 块；
  - 标题类块：`_detect_section(text)` 命中则更新 `current_section`；
  - `doc_title`：第 0 页保持 `None`；第 1 页及以后视为新文章开头，重置 `None`；
  - 标题类块匹配附录/补充材料模式（`appendix|appendices|supporting information|supplementary|补充材料|附录`）→ `current_section="appendix"` 或 `"supplementary"`（不加入 `EXCLUDED_SECTIONS`）；
  - 标题类块匹配参考文献标题（`references?|bibliography|works cited|literature cited|参考文献|引用文献`）→ `references`；
  - 标题类块匹配致谢标题（`acknowledge?ments?|致谢`）→ `acknowledgements`；
  - 其他标题不重置 section；引用续页保持 `references`。
- `EXCLUDED_SECTIONS` 仍为 `{"references", "acknowledgements"}`；`appendix`/`supplementary` 的内容继续可索引，但不会继承 `references`。
- 参考文献/致谢/附录的重置模式必须是整块匹配（允许前导编号、冒号、空白，标签之外不得有其他正文），避免正文句子 "Reference values..." 误触发；`abstract`/`introduction` 等普通 section 仍沿用 `_detect_section` 的现有前缀匹配。
- 参考文献条目识别（仅用于 `block_type`）：当 `current_section == "references"` 且块是 `text`，若文本满足以下任一条件，设为 `reference`：
  - 以 `[n]`、`(n)`、`n.` 开头（n 为 1–4 位数字）；
  - 前 120 字符内出现 4 位年份（1900–2099）；
  - 含 DOI（`10.\d{4,9}/`）、PMID、URL；
  - 含 `et al.` 且含年份。
  不满足的块保持 `body`，但仍因 section 为 references 而 `indexed=False`。
- section 计算两次：门禁前用当前候选块预算一次（供 G1 判断），仲裁后用最终页块重算一次作为输出；两次使用同一规则，group 的解析结果本身不带 section，由适配器统一赋值。

### 8.3 块类型与结构占位

- `_kind_for(block_type, text)` 改为 `_semantics_for(native_type, text) -> (kind, block_type, indexed_default)`，按 4.4 映射表实现。
- `_block_records` 保留现有子块拆分逻辑，但：
  - 返回原生 `type`、`bbox`、`text`、`children`；
  - 空 `table_body`/空 `equation` 不再直接丢弃，生成占位记录（见 4.4）；
  - `image`/`chart` 父块无文本且无 caption 子块时不输出块，只由门禁/诊断统计。
- `indexed` 按 4.5 计算；不能在 `_kind_for` 里硬编码。
- `block_type` 未知时映射为 `body`，累计 `unknown_block_type`，不抛异常。

### 8.4 标题选择

- 在 `pdf_metadata.py` 新增纯函数：
  ```python
  def normalise_title(text: str) -> str: ...
  def select_title(doc_title: str, layout_title: str, metadata_title: str, stem: str) -> str: ...
  ```
- 在 `mineru_adapter.py` 的文档级元数据阶段调用 `select_title`；删除现有 `document_title or layout_title or metadata_title or file_path.stem` 的简单取首逻辑（`mineru_adapter.py:350-351`）。
- 作者、DOI、年份逻辑不变；CJK 作者回退使用最终标题。
- 验收：P1–P6 标题与 `fixtures/open-papers/sources.json` 完全一致；P4 含副标题；P1 无 `Non- Markovian`。

### 8.5 表格、公式、图片

- **表格**：`table`/`table_body` 子块的文本通过 `_html_text` 提取；表格标题单独成块，`kind="table"`、`block_type="table_caption"`；表格脚注 `table_footnote`。表格 bbox 取子块 bbox。空表输出占位块（4.4）。
- **公式**：`equation` 的 `content` 是字符串（KaTeX/LaTeX）时直接作为文本；空内容输出占位块（4.4）。不要对公式文本做 HTML 清洗。
- **图片**：`image`/`chart` 的 caption/footnote 子块正常输出；图片本体不输出文本块；`max_image_area` 只用于探针/门禁，不进入 bbox。
- **列表/代码**：`list`/`index`/`code` 的文本按现有 `_content_text` 提取，`block_type` 对应；不做 Markdown 重建。
- **aside/page_footnote**：按 4.4 映射；`page_footnote` 不索引，`aside` 索引（受 section/watermark 约束）。

### 8.6 `text_source`

移除现有 `mineru_hybrid`/`mineru_ocr` 的二选一逻辑（`mineru_adapter.py:321`），改为由每页最终路由写入 4.6 的值：

- 页级路由 `native` → `mineru_native`
- `structured` → `mineru_basic`
- `ocr` → `mineru_ocr`
- `standard` → `mineru_standard`
- `rotated` → `mineru_rotation`
- `unavailable` → `unavailable`

不再根据“原始页是否有文本”推断；扫描页 OCR 成功也应是 `mineru_ocr`，不是 `mineru_hybrid`。

### 8.7 旋转路径

- 保持 `normalise_rotated_pdf` + `parse_mode="ocr"` 的整篇行为（`mineru_adapter.py:219-232`）。
- 如果旋转文档某页正常返回文本、某页为空，质量按 7.9 统计；`text_layer_ratio` 仍由原文件探针/文本层统计。不把旋转页切到 flash。
- `_rotation_records`（pdfplumber 字符几何回退）保留，仅在旋转文档某页 `records` 为空时使用；`text_source="mineru_rotation"`。
- 旋转页宽度/高度交换逻辑保留（`mineru_adapter.py:279-280`）。

### 8.8 质量与元数据

- `quality` 按 7.9 计算；不再只用“有文本页数比例”。
- `text_layer_ratio` 由探针计算（4.1）；不再调用 `source_page.extract_text()` 统计。
- `page_count` 用原 `PdfReader` 页数；不用 `len(middle["pages"])`（分块会错）。
- `_document_year` 优先原文件 metadata；`document` 来自分块时也只在原文件 metadata 缺失时使用。
- `metadata_title` 只取原文件 `/Title`；MinerU 分块 metadata 的 `document.title`（例如 `pone.0088989 1..6`）只用于诊断，不参与标题选择。
- `raw_metadata`、`source_rotations` 结构不变。

### 8.9 `Page.text` 与偏移

- 在合并、section、furniture、占位块全部确定后，统一计算 `Page.text` 和每个块的 `char_start`/`char_end`（4.8）。
- 空文本块不参与拼接；块的 `char_start == char_end == 当前偏移`。
- 不要在每个 group 内计算偏移；偏移必须基于最终页块序列。

### 8.10 适配器实现顺序

1. 纯函数：`normalise_title`/`select_title`、section 模式、`_semantics_for`、`_stabilise_furniture`、偏移计算。
2. 路由/门禁纯函数接入，但先不改变默认 tier（可先用构造的 middle JSON 跑单测）。
3. 分档执行与合并；用真实 P1–P6 跑内容/顺序/bbox。
4. 版本常量与诊断落库。
5. 阅读器/API。
6. 基准与验收。

## 9. 阅读器与 API 修正

### 9.1 数据与 API

- `Block` 新增可空列 `block_type: str | None`（`String(24)`），Alembic 迁移 `0007_add_block_type.py` 只做 `ADD COLUMN`，不回填历史行。
- `documents_query.page_payload()` 的 `blocks` 增加 `block_type`（旧行返回 `null`）；不增加 `char_start/char_end` 到 API（内部/证据已用，避免前端契约膨胀）。
- `apps/web/src/api/types.ts` 的 `PagePayload.blocks` 增加 `block_type: string | null`。
- `import_restore.py` 不新增字段：恢复块的 `block_type` 为 `NULL`，阅读器走旧路径；重解析后获得新类型。`RESTORE_PARSER_VERSION` 不变。
- `export` 不新增字段；导出仍基于证据/页面文本，不依赖 `block_type`。

### 9.2 阅读器分组（新解析）

`arrangeReadingPages` 扩展输入 `ReadingPage { pageIndex, blocks: ReaderBlock[], textSource?: string }`，其中 `ReaderBlock { id, text, section, blockType?: string|null }`；输出：

```
{
  bodyPages: ReadingPage[],     // body/heading/table/caption/equation/list/code/aside/footnote
  auxiliary: AuxiliaryBlock[],  // 现有首页出版/作者信息折叠区
  references: AuxiliaryBlock[], // 参考文献、致谢、附录
  unavailablePages: number[]    // text_source=unavailable 的页
}
```

`unavailablePages` 由输入页的 `textSource === "unavailable"` 汇总；`PdfPage` 负责把页面 API 的 `text_source` 传进来。

**新解析判定**：页面中至少一个块 `blockType` 非空。此时：

- 从正文流移除：`title`、`header`、`footer`、`page_number`。显示判定只使用 `block_type`，不以 `indexed` 作为显示条件：references 虽然 `indexed=False`，仍进入折叠区显示；furniture 虽然 `indexed=False`，不在正文显示。
- 从正文流移除并放入 `references`：`reference`，以及 `section` 为 references/acknowledgements 的块；`appendix`/`supplementary` 也放入 references 折叠区（标题为“参考文献与附录”）。
- 保留在正文：`body`、`heading`、`table`、`table_caption`、`table_footnote`、`figure_caption`、`figure_footnote`、`equation`、`list`、`code`、`aside`、`footnote`。
- `title` 不渲染，因为 `PdfPage` 顶部已用 `document.title` 显示论文标题；避免重复 H1。
- `footnote` 渲染在该页正文之后、页尾之前，用较小的脚注样式；不参与证据选择。

**旧解析判定**：所有块 `blockType` 为空 → 完全走现有 `arrangeReadingPages` 行为，不隐藏任何块；只有 `auxiliary` 首页信息折叠。这样 `apps/web/tests/reading-order.test.ts` 的现有用例无需修改即可通过。

### 9.3 标题、表格、图注

- `heading` 块渲染为 `<h3 className="reader-subheading">`，并把它标记为“该 section 已显示标题”；同一 section 不再额外插入现有 `<h2>`，避免 “Methods” 出现两次。
- `title` 块不渲染。
- `table` 块用 `<pre className="reader-table">` 保留文本换行，加 `data-block-type="table"`；不改表格语义；`table_caption` 用图注样式。
- `figure_caption`/`figure_footnote` 用图注样式；`equation` 用等宽/公式样式；空文本占位块显示 “公式未能识别” / “表格未能提取文本” 的不可选中占位（`aria-disabled`），不生成 Evidence。
- `aside` 用边注样式，仍在正文流中；`footnote` 用脚注样式。

### 9.4 参考文献与 furniture

- furniture（header/footer/page_number）不进入连续正文；原始 PDF 右侧仍可见，API 仍返回这些块，PDF 叠加层/证据定位不受影响。
- 参考文献/致谢/附录进入正文末尾的 `<details className="reader-references">`，默认收起；标题“参考文献与附录”；展开后按原阅读顺序显示。旧解析不折叠。
- 不在前端按文本正则重新判断 furniture；只信 `block_type`（新解析）或旧行为（旧解析）。

### 9.5 OCR/升级提示与不可用页

- 每页正文区段标题旁显示小徽标，仅当 `text_source` 为：
  - `mineru_ocr` → “OCR”；
  - `mineru_basic` → “结构升级”；
  - `mineru_standard` → “增强解析”；
  - `mineru_rotation` → “旋转校正”；
  - `unavailable` → “本页不可用”。
- 徽标带 `title` 说明（如“该页通过 OCR 识别，文字可能有误差”），不阻断阅读、不改变证据。
- `unavailable` 页在正文区段显示一行提示：“该页没有可提取的文本层，请阅读右侧原始 PDF。” 不显示空段落。
- 徽标不显示在 `mineru_native` 页，避免视觉噪声。

### 9.6 前端测试

- 新增 `apps/web/tests/reader-block-types.test.tsx`：
  - 新解析块：header/footer/page_number 不渲染；reference 进折叠区；heading 只出现一次；table caption 有图注类；OCR 徽标出现；unavailable 提示出现。
  - 旧解析块（无 blockType）：现有行为不变（可直接复用 `reading-order.test.ts` 的断言）。
- `margin-notes.test.tsx`、`reader-continuous.test.tsx` 保持通过；测试数据不需要加 `blockType`。
- `pdf-document.test.ts` 不受影响。

## 10. 版本、迁移、诊断与失败行为

### 10.1 版本常量

单一定义源：`server/app/parsing/pdf.py`。

```python
PARSER_NAME = "mineru"
PARSER_MAJOR = 3
PARSER_VERSION = "4.2.3-adapter-4"
```

- `mineru_adapter.py` 从 `pdf.py` 导入这三个常量，删除自己的重复定义，避免 `tasks.py`/`matrices.py` 与适配器版本漂移。
- `PARSER_MAJOR` 从 2 提升到 3：新适配器会改变块边界、顺序、section 和 indexed 语义，提升 major 保证新 Evidence ID 不会与旧 ID 碰撞；旧证据在重解析时按 supersede 迁移。
- 新增 `ROUTING_VERSION = "tiered-1"`、`PROBE_VERSION = "probe-1"`，放在 `pdf_router.py`/`pdf_probe.py`，写入 `routing` 诊断。
- **规则**：任何探针阈值、门禁阈值、分档策略、块映射、section 规则、标题规则的变化，都必须提升 `PARSER_VERSION`；`ROUTING_VERSION`/`PROBE_VERSION` 只用于诊断区分，不单独作为检查点。
- `MINERU_VERSION` 从 `mineru` 包元数据读取（`importlib.metadata.version("mineru")`），写入 `routing.mineru_version`；不在代码里硬编码 4.2.3。

### 10.2 旧结果迁移

现有可能有四类解析结果：

| 来源 | parser_name / version | 处理 |
| --- | --- | --- |
| pdfplumber legacy | `pdfplumber` / `1.2` | 保留可读；下次分析/重解析时被新解析取代 |
| MinerU adapter-3 | `mineru` / `4.2.3-adapter-3` | 保留可读；可复用性检查因版本不同而失效，下次任务重解析 |
| 恢复的归档 | `restore-v1` | 保留可读；不重写证据；下次分析重解析 |
| 新分层解析 | `mineru` / `4.2.3-adapter-4` | 当前格式 |

迁移语义（复用现有 `persist_parse`，不新增数据迁移脚本；只新增 `block_type` 的 schema migration）：

1. **不后台批量重解析**。历史行、历史 ParseRun、Page、Block、Evidence 永不删除。
2. `documents_query.page_payload()` 取“最新成功的 ParseRun”，不按版本过滤；用户在新解析发生前仍看到旧页面。
3. 下一次 `analyze`/`reprocess parse`：
   - `_parse_reusable` 因 `latest.parser_version != PARSER_VERSION` 返回 `None` → 重新解析；
   - 新证据按确定性 ID 写入；旧证据中不再出现的行标记 `superseded`，并写 Revision 审计；
   - 人工 `invalid`/`superseded` 判定保持冻结；人工 `low_confidence` 保留 confidence，但状态可恢复；
   - 版本变化使当前卡片失效（现有 `parser_version_changed` 逻辑），卡片在下次分析时重建；旧卡片按版本保留。
4. `Block.block_type` 可空；旧行 `NULL`，阅读器走旧路径。不做数据回填，避免大表迁移和误标。
5. `import_restore` 不新增字段：恢复块 `block_type=NULL`，走旧渲染；恢复项目不因新版本自动重解析。
6. `test_refactor_parsing_compat.py` 的 legacy golden 继续调用 `_parse_pdf_file_legacy`，不受影响；新增分层 golden 存于 `fixtures/expected/tiered_parsing_golden.json`，只记录路由/块类型/索引/顺序，不记录文本，版本变化时需显式重建。legacy golden 冻结的是 `PARSER_MAJOR=1` 的基线模块，`PARSER_MAJOR` 提升后不得重新冻结 legacy golden。
7. 验收必须包含“旧 pdfplumber 页面 + 新解析”的迁移测试（11.4）。
8. 迁移入口：用户在任务中心对单篇/项目触发“重试解析”（现有 `reprocess` stage=parse），或在下次分析任务中自然重解析；不新增后台批处理、不扫描数据库自动重跑。
9. `PARSER_MAJOR` 提升意味着新 Evidence ID 与旧 ID 不同：旧批注/消息/卡片里的证据链接仍指向旧 Evidence 行（保留可读，不删除），新分析使用新证据；这是版本升级的预期行为，不做旧链接重写。

### 10.3 检查点身份

- 任务步 `validity_key = f"{file_sha256}:{PARSER_VERSION}"`（`tasks.py:70-72`），格式不变。
- `_parse_reusable` 要求最新 ParseRun 的 `parser_version == PARSER_VERSION`（`tasks.py:682`），格式不变。
- 解析 artifact 的 `validity_key = sha256(f"{file_sha256}:{PARSER_VERSION}")`，格式不变。
- 卡片/矩阵的 validity key 已包含 `parser_version`，不新增字段；版本提升自动使旧卡片/矩阵失效。
- `_legacy_parse_key` 继续兼容旧 `<hash>:<quality>` 步键；但由于版本已变，`_parse_reusable` 先返回 `None`，不会误升级。
- 结论：不新增第二套版本键；`PARSER_VERSION` 是唯一检查点身份。

### 10.4 诊断落库

`Artifact.metadata_json`（现有 `kind="parse"` artifact）新增 `routing`，与现有 counts 并列：

```json
{
  "pages": 15,
  "blocks": 214,
  "evidence": 156,
  "new_evidence": 156,
  "superseded": 0,
  "run_id": "...",
  "parse_run_id": "...",
  "routing": {
    "version": "tiered-1",
    "probe_version": "probe-1",
    "mineru_version": "4.2.3",
    "adapter_version": "4.2.3-adapter-4",
    "document_route": "tiered",
    "counts": {"native": 12, "structured": 2, "ocr": 1, "standard": 0, "unavailable": 0},
    "page_routes": ["native", "native", "native", "native", "native", "native", "native",
                    "structured", "structured", "ocr", "native", "native", "native", "native", "native"],
    "chunks": [
      {"id": "c0", "pages": [0, 1, 2, 3, 4, 5, 6], "tier": "flash", "parse_mode": "txt", "duration_ms": 820},
      {"id": "c1", "pages": [7, 8], "tier": "basic", "parse_mode": "txt", "duration_ms": 4300},
      {"id": "c2", "pages": [9], "tier": "basic", "parse_mode": "auto", "duration_ms": 5100},
      {"id": "c3", "pages": [10, 11, 12, 13, 14], "tier": "flash", "parse_mode": "txt", "duration_ms": 410}
    ],
    "pages": [
      {"page_index": 7, "route": "structured", "reasons": ["empty_equation"],
       "chunk_id": "c1", "recall": null, "tables": 0, "equations": 4,
       "escalated_to": null, "arbitration": "kept_higher"},
      {"page_index": 8, "route": "structured", "reasons": ["visual_sample_table"],
       "chunk_id": "c1", "recall": null, "tables": 1, "equations": 0,
       "escalated_to": null, "arbitration": "kept_higher"},
      {"page_index": 9, "route": "ocr", "reasons": ["scan_page"],
       "chunk_id": "c2", "recall": null, "tables": 0, "equations": 0,
       "escalated_to": null, "arbitration": "kept_higher"}
    ],
    "warnings": {"visual_unverified": 7, "unknown_block_type": 0},
    "truncated": false
  }
}
```

约束：

- `page_routes` 是每页路由的紧凑数组，长度必须等于 `page_count`；它保证“每页都有路由记录”，不受 `pages` 截断影响。
- `pages` 只记录 **非 native 或带原因** 的页；全部 native 的文档 `pages` 为空，用 `counts` 汇总。最多 200 条；超过时只保留前 200 条并设 `truncated=true`，同时保证 `counts` 完整。
- `chunks` 最多 32 条；超过时按 tier 聚合，丢弃逐块耗时。
- 只存页号、路由、原因码、数值门禁结果、chunk id、耗时；**不存页文本、块文本、bbox、标题、作者、密钥、路径**。
- `duration_ms` 是 chunk 级墙钟；页级不伪造耗时。
- 诊断读取入口：现有任务详情已返回 artifact metadata（`tasks.py:1228`）；不新增 HTTP 端点。任务详情展示 `routing.counts` 与 `routing.warnings`，不展示逐页文本。
- 每页 `text_source` 已在 `Page` 行，阅读器直接使用。
- 版本是文档级属性：同一 ParseRun 的所有页共享 `adapter_version`/`probe_version`/`routing.version`；页级记录的是路由、原因、门禁数值和 `text_source`，不重复存版本字符串。

### 10.5 日志

- 每个文档一条 info 日志：`parse.routing_summary`，字段：document_id、page_count、document_route、counts、chunks、elapsed_ms、quality。
- 每个升级/回退一条 warning 日志：`parse.escalation`，字段：document_id、page_index、from、to、reason、gate 数值。
- 不记录页文本、块文本、标题、作者、文件路径（路径只记录文件名）。
- 解析异常沿用现有错误日志；不把异常吞掉后返回空页。

### 10.6 安全失败行为

| 失败 | 行为 | 用户可见 |
| --- | --- | --- |
| 原文件加密 | `PDF_ENCRYPTED`，解析失败 | 现有错误提示 |
| 原文件损坏 | `PDF_CORRUPTED`，解析失败 | 现有错误提示 |
| 探针失败 | 整篇 `basic+auto`；记录 `probe_failed` | 无额外提示；若成功则正常 |
| 单个 group 解析失败 | 重试该 group 的 standard；仍失败则整篇 standard；仍失败才文档失败 | 任务错误；不提交半成品 |
| 单页在成功解析中缺失 | `unavailable` 页 + `page_unreadable` | 阅读器占位提示；质量 partial |
| 门禁未解决 | 保留最佳结果 + `*_unverified` | 质量 partial；诊断可见 |
| 超时 | `DEADLINE_EXCEEDED`，不提交部分结果 | 现有任务错误 |
| 进程池崩溃 | 现有 `BrokenProcessPool` 处理与池重建 | 现有错误/重试 |
| 标题/作者提取失败 | 标题回退 stem；作者空列表；解析不失败 | 文献标题可能为文件名 |

**禁止**：

- 返回 `quality="good"` 但存在 `unavailable` 页或未解决门禁；
- 返回空页但不记录 `page_unreadable`；
- 为了“看起来成功”把空 equation/table 占位块标成 `indexed=True`；
- 吞掉 chunk 异常后把该页当 native。

### 10.7 超时、并发与资源

- 单篇 600 秒、任务 1800 秒预算不变；分层顺序是“先便宜后昂贵”，flash 页在 basic/standard 之前完成，但整篇仍是一个原子解析：超时则整篇失败，不提交部分页。
- 同一文档的 group 顺序执行；不同文档仍由 `ProcessPoolExecutor` 并行。
- 每个 (tier, parse_mode) 一个 parser 实例，文档结束 `close()`；异常时 `finally` 关闭所有实例并删除旋转临时文件。
- 不新增线程池/协程；探针在 worker 内同步执行。
- basic 模型装载每进程一次；验收分别记录冷启动首篇和热进程后续篇。

## 11. 验收

### 11.1 语料矩阵

仓库内可用语料：

| 语料 | 路径 | 用途 |
| --- | --- | --- |
| P1–P6 PLOS 开放论文 | `fixtures/open-papers/P1..P6.pdf` | 真实电子论文、双栏、表格、公式、参考文献、图片表格 |
| 合成六篇 | `fixtures/papers/P1..P6.pdf` | 端到端导入/分析/导出回归（非真实论文） |
| 合成中文双栏 | `server/tests/test_regressions_round5.py` 构造 | 中文双栏、CJK 标题/作者 |
| 旋转 PDF | `server/tests/test_regressions_round3.py` 构造 | 0/90/180/270 |
| 混合扫描 | 新增 `server/tests/fixtures_pdf.py` 构造：P2 前 2 页文本 + 第 3 页栅格化 | 逐页扫描门禁 |
| 回归 golden | `fixtures/expected/parsing_compat_golden.json` | legacy pdfplumber 兼容 |
| ACL BERT | 不在仓库（M13 使用 `/tmp`） | 仅作参考证据，不作为 CI 断言 |

新增混合扫描构造要求：

- 用 pypdfium2 把 P2 第 3 页渲染为 200 dpi PNG，再用 Pillow 写入新 PDF；
- 新 PDF 保留前两页原文本页，第三页只有整页图片；
- 不引入新依赖（Pillow 已随 pdfplumber 安装）；
- 测试文件放在 `server/tests/fixtures_pdf.py`，函数名 `build_mixed_scan_pdf(tmp_path) -> Path`。

### 11.2 正确性验收

#### A. 双栏与阅读顺序

| 断言 | 语料 | 阈值 |
| --- | --- | --- |
| 左右栏不交错 | P2 第 0/1 页、合成中文双栏 | G6 违规数 = 0 |
| 左栏整体先于右栏 | 同上 | 每个 band 左块索引 < 右块索引 |
| header 首位、footer/page_number 末位 | P2/P5 所有页 | 0 例外 |
| 块宽度/高度受限 | P2/P5 第 1 页 | 宽 <0.8、高 <0.3（现有 round4 断言） |
| 中文双栏左块 x1<0.55、右块 x0>0.45、左先右 | 合成中文 | 现有 round5 断言 |

#### B. 扫描与混合

| 断言 | 阈值 |
| --- | --- |
| 扫描页有文本 | 非空块数 ≥1，字母数字 ≥50 |
| 扫描页 `text_source` | `mineru_ocr` |
| 扫描页 token 召回 | ≥0.99（混合扫描 fixture 的第三页由 P2 第 3 页栅格化，用该页原始文本层作 ground truth） |
| 文本页不被误判 OCR | `text_source="mineru_native"` |
| 文档质量 | 3 页混合（2 文本 + 1 扫描）为 `good` |

#### C. 旋转

| 断言 | 阈值 |
| --- | --- |
| 0/90/180/270 文本可读 | round3 现有断言 |
| bbox 与渲染 ink 区域一致 | round3 现有断言 |
| `text_source` | `mineru_rotation` |
| 时间 | 不超过当前 baseline 的 110% |

#### D. 表格

| 断言 | 语料 | 阈值 |
| --- | --- | --- |
| Table 2 恢复 | P1 第 10 页（0-based 9） | ≥1 个非空 table 块，文本含 “Table 2” 对应内容 |
| 图片表格恢复 | P6 第 4/8/9/11 页（0-based 3/7/8/10） | 每页 ≥1 个非空 table 块；整篇 ≥4 个 table 块 |
| 已闭合表格不退化 | P3/P4 | flash table 块数不减；basic 仲裁后表文本 ≥ flash 的 98% |
| 表格标题不丢失 | P1/P3/P4 | table_caption 块存在，kind=table |

#### E. 公式

| 断言 | 语料 | 阈值 |
| --- | --- | --- |
| 空公式触发升级 | P5 第 10 页（0-based 9） | `empty_equation` 原因；路由 structured |
| 升级后公式非空 | 同上 | ≥4 个 equation 块文本非空 |
| 仍为空时可见 | 任意 | 占位块 `text=""`、indexed=False、质量 partial |

#### F. 参考文献与 section

| 断言 | 语料 | 阈值 |
| --- | --- | --- |
| references 后续页不索引 | P1 References 标题之后的所有页、P6 参考文献页 | indexed=True 块数 = 0 |
| 参考文献块类型 | 同上 | 至少 1 个 `reference` 块 |
| appendix 不继承 references | 构造：References 后 Appendix 标题 | appendix 块 indexed=True，section="appendix" |
| 中文“参考文献/附录” | 合成中文 | 同上 |

#### G. 标题与元数据

| 断言 | 语料 |
| --- | --- |
| 标题与 sources.json 完全一致 | P1–P6 |
| P4 含副标题 | P4 |
| P1 无 `Non- Markovian` | P1 |
| authors/DOI/year 与 sources.json 一致 | P1–P6 |

#### H. 字符偏移与证据几何

| 断言 | 阈值 |
| --- | --- |
| 每个块 `page.text[start:end] == text` | 100% |
| 偏移单调、连续 | 100% |
| bbox 合法 | 100% |
| 词中心落在块 bbox 内 | ≥99.5%（P2/P6 用 pdfplumber 词中心） |
| caption bbox 不等于图片整页 bbox | P6/P2 抽样 |

#### I. 旧解析与迁移

| 断言 |
| --- |
| legacy golden 不变（`test_refactor_parsing_compat.py`） |
| 旧 pdfplumber/adapter-3 页面在重解析前可读 |
| 重解析后旧证据 superseded、人工 invalid 保持、卡片 demoted、Revision 有审计 |
| 恢复项目旧行 `block_type=NULL`，阅读器不报错 |
| `test_api_smoke.py` 的 `text_source` 更新为 `mineru_native` |

### 11.3 性能验收

**测量协议**：

- 机器：macOS arm64（M 系列）、`server/.venv`、`mineru 4.2.3`、`docvortex 0.6.26`；记录 CPU/内存/OS。
- 跑两组：冷启动组每篇独立进程（包含首次 basic 模型装载）；热进程组在同一进程按固定顺序连续解析 P2→P3→P4→P1→P5→P6。性能目标用热进程数据；冷启动单独记录，首次 basic 文档允许额外 ≤5s。
- 冷启动 = 该进程第一次解析；热 = 同一进程后续文档。
- 计时包含探针、路由、所有分档解析、合并、适配器修正；不包含导入/任务调度/LLM。
- 每篇跑 3 次，取中位数；同时记录 p95。
- 基准脚本：新增 `scripts/parse_benchmark.py`，输出 `artifacts/parsing-benchmark.json`，字段：
  ```json
  {"hardware": "...", "mineru_version": "4.2.3", "parser_version": "4.2.3-adapter-4",
   "documents": [{"file": "P2...", "pages": 6, "cold_ms": 720, "warm_ms": 690,
                  "route_counts": {"native": 6}, "chunks": 1,
                  "probe_ms": 10, "text_recall_min": 1.0, "tables": 0, "equations": 0}]}
  ```
- baseline：在 `main`（adapter-3）同机同语料跑同一脚本的 `--baseline` 模式（直接调用旧适配器/固定提交），记录 `baseline_ms`；分支与 baseline 在同一轮运行，避免机器漂移。

**目标**（P1–P6，热进程，单篇）：

| 文档 | 当前基线 | 分层目标 | 说明 |
| --- | --- | --- | --- |
| P2（6 页双栏） | 8.41s（adapter-3 端到端） | ≤1.0s | native，无升级 |
| P4（11 页） | 5.72s（standard+txt） | ≤3.0s | 可能 1 页 G3 升级 |
| P1（15 页，Table 2） | 13.61s（adapter-3 端到端） | ≤8.0s | G3 升级 1–2 页 |
| P3（18 页，3 表） | 14.02s（standard+txt） | ≤3.0s | native，表已恢复 |
| P5（25 页，公式+图片） | 24.36s（standard+txt） | ≤9.0s | 样本页 + 公式页升级 |
| P6（16 页，图片表格） | 49.79s（standard+txt） | ≤15.0s | 样本触发 + 6 页 basic |
| 中位数加速 | — | ≥3x | 按目标上限计算；实际通常更高 |
| 无升级 native 文档 | — | ≥5x | P2/P3 这类文档 |
| 单篇最低加速 | — | ≥1.5x | 每篇都必须更快 |

表中的“当前基线”优先用同机实测的 adapter-3 端到端；M13 没有 adapter-3 端到端的篇目用 standard+txt 作为保守基线。目标列是验收上限，不是预期值；实际测量若明显低于上限，按实测计算加速比。

**其他指标**：

| 指标 | 目标 |
| --- | --- |
| 探针开销 | ≤0.01 秒/页，且 ≤总解析时间 5% |
| native 文档（≤25 页） | ≤2.0s（热进程） |
| 首次 basic 调用（冷进程） | 模型装载 ≤5s，单独记录，不摊入 native 文档 |
| 混合扫描 3 页 | ≤12s（首篇冷启动）/≤8s（热） |
| 旋转文档 | baseline ±10% |
| 超时/失败率 | 0（验收语料） |

**CI 策略**：

- 单元/集成测试只断言路由、原因码、结构、顺序、偏移、阅读器行为，不断言墙钟。
- 性能用 `scripts/parse_benchmark.py` 手动/发布前运行，结果写入 `artifacts/parsing-benchmark.json` 并在验收报告引用；不把一次机器波动当成回归。
- 若目标未达成，先检查是否误升级（route_counts 中 structured/ocr 页数），再调阈值；不得通过放宽正确性断言达标。

### 11.4 测试清单

**后端单元/集成**：

- `server/tests/test_pdf_probe.py`：文本页/扫描页/稀疏页/空白页/旋转页分类；探针失败降级。
- `server/tests/test_pdf_router.py`：
  - 初始路由（native/ocr/unavailable/rotated/scan-dominant）；
  - 1-based range 格式化；
  - G1–G7 用构造页块触发/不触发；
  - G4 样本策略（无表样本不批量、单表样本批量、cap、>50% 整篇）；
  - 仲裁（结构触发保留/升级、召回触发、并列保留低档）；
  - 原因码闭集。
- `server/tests/test_mineru_adapter.py`：更新版本/类型/标题/section/偏移/furniture/占位块；保留作者/CJK/本地模型测试。现有 `runtime` fixture 的 PDF 是空白页，真实探针会判 `unavailable`；fixture 必须 monkeypatch `app.parsing.mineru_adapter.probe_document` 返回构造探针（文本页/扫描页），或改用带文本层的真实 PDF。
- `server/tests/test_regressions_round4.py`、`round5.py`、`round6.py`：现有断言必须通过；它们不检查 `text_source`，不应改动。
- `server/tests/test_regressions_round3.py`：旋转不变。
- `server/tests/test_tiered_parsing_real.py`（新增）：
  - P1 Table 2、P5 公式、P6 图片表格；
  - P1 参考文献 0 索引；
  - P2 native 路由、无升级；
  - 混合扫描 fixture；
  - 标题/作者/DOI。
- `server/tests/test_parse_migration.py`（新增）：旧 pdfplumber/adapter-3 行 → 新解析；supersede/人工判定/卡片/Revision。
- `server/tests/test_tiered_golden.py`（新增）：分层 golden 稳定；重建需显式版本说明。
- `server/tests/test_api_smoke.py`：`text_source` 期望改为 `mineru_native`。
- `server/tests/test_refactor_parsing_compat.py`：不改 golden，不改断言。
- `server/tests/test_quality_documents.py`、`test_review_reparse_cards.py`：确认解析结果契约变化后仍通过。

**前端**：

- `apps/web/tests/reader-block-types.test.tsx`（新增）：9.6。
- `apps/web/tests/reading-order.test.ts`：不改，旧行为回归。
- `apps/web/tests/margin-notes.test.tsx`、`reader-continuous.test.tsx`：不改，必须通过。
- `apps/web/tests/pdf-document.test.ts`：不改。

**脚本/基准**：

- `scripts/parse_benchmark.py`（新增）：冷/热、baseline、JSON 输出。
- `scripts/gen_openapi.py`：重新生成 `artifacts/openapi.json`（由 `pnpm gen:api` 调用）。
- 根目录 `pnpm gen:api`：重新生成 `artifacts/openapi.json` 与 `apps/web/src/api/schema.ts`；若页面响应仍是无模型 dict，schema 不会新增块字段，前端类型由 `types.ts` 维护。
- `scripts/retrieval_acceptance.py`：保持现有评分语义不变；P1 参考文献不进入索引的断言放在 `test_tiered_parsing_real.py`。

### 11.5 端到端验收

1. 根目录 `pnpm typecheck`、`pnpm test`、`pnpm build` 通过；后端 `cd server && .venv/bin/python -m pytest -q` 全量通过（除既有环境相关用例，需记录）。
2. 用 `fixtures/open-papers` 导入 P1–P6，跑 Mock 分析任务；每篇：
   - 任务成功，`quality ∈ {good, partial}`；
   - 页面 API 的 `text_source` 符合路由；
   - P2 双栏断言、P5 主文/侧栏分离断言、P1/P6 表格断言、P5 公式断言、P1 参考文献断言通过；
   - `fixtures/open-papers/acceptance.json` 的 detail questions 能在索引证据中检索到 expected fragment（现有检索验收）。
3. 阅读器：
   - P2 无页眉/页脚作为正文段落；
   - P1 参考文献折叠；
   - P5 公式页显示公式文本或占位；
   - OCR 页显示徽标；
   - 旧解析文档仍按旧行为阅读。
4. 迁移：
   - 用旧版本数据库备份/构造旧行，重解析一篇，确认旧证据 superseded、卡片 demoted、批注仍可打开。
5. 性能：`scripts/parse_benchmark.py` 结果满足 11.3；不达标则记录原因和后续项，不伪造通过。

### 11.6 验收判定规则

**必须全过（P0）**：

- 双栏顺序、furniture、参考文献、标题、字符偏移、证据几何、旧 golden、迁移、阅读器过滤。
- 混合扫描页不丢文本。
- 旋转路径不变。
- P1/P5/P6 的结构恢复断言。

**性能（P1）**：

- 每篇比 baseline 快 ≥1.5x；总体中位数 ≥3x；无升级 native 文档 ≥5x；探针 ≤5%；native ≤2s；P6 ≤15s。
- 若某篇未达标但正确性全过：先定位是否误升级；允许把该篇记为“性能未达标，功能正确”，由用户决定是否接受，不得修改正确性阈值。

**未验证项**：

- 真实中文期刊（非合成）双栏：仓库无 fixture，标记 `unverified`，发布前人工抽检 1–2 篇。
- 100+ 页书籍/报告：无 fixture，标记 `unverified`；分块上限和诊断截断已设计，但需真实样本验证。
- BERT 论文：M13 参考证据，不在仓库；不作为 CI。
- GROBID/Docling/Marker 对比：本设计不引入，不验收。

## 12. 实施边界与顺序

### 12.1 文件清单

| 文件 | 动作 |
| --- | --- |
| `server/app/parsing/pdf_probe.py` | 新增 |
| `server/app/parsing/pdf_router.py` | 新增 |
| `server/app/parsing/mineru_adapter.py` | 改造 |
| `server/app/parsing/pdf.py` | 版本常量单一来源；legacy 不动 |
| `server/app/parsing/pdf_layout.py` | section 模式/重置 |
| `server/app/parsing/pdf_metadata.py` | 标题规范化/选择 |
| `server/app/models.py` | `Block.block_type` |
| `server/alembic/versions/0007_add_block_type.py` | 新增迁移；`revision="0007_add_block_type"`，`down_revision="0006_merge_and_question_links"` |
| `server/app/services/documents_persist.py` | 持久化/诊断 |
| `server/app/services/documents_query.py` | 暴露 `block_type` |
| `server/app/services/import_restore.py` | 不新增字段；恢复块 `block_type=NULL`（旧渲染） |
| `apps/web/src/api/types.ts` | `block_type`（页面响应目前是未声明模型的 dict，OpenAPI 可能不含块形状；以 `types.ts` 为准） |
| `apps/web/src/features/pdf/readingOrder.ts` | 分组扩展 |
| `apps/web/src/features/pdf/PdfPage.tsx` | 传 `blockType`/`text_source` |
| `apps/web/src/features/pdf/MarginNotes.tsx` | 新渲染 |
| `apps/web/src/features/pdf/reader.css` | 标题/图注/徽标样式 |
| `server/tests/test_pdf_probe.py`、`test_pdf_router.py`、`test_tiered_parsing_real.py`、`test_parse_migration.py` | 新增 |
| `server/tests/test_mineru_adapter.py`、`test_api_smoke.py` | 更新 |
| `fixtures/expected/tiered_parsing_golden.json` | 新增分层 golden（路由/块类型/索引/顺序） |
| `server/tests/fixtures_pdf.py` | 混合扫描构造 |
| `apps/web/tests/reader-block-types.test.tsx` | 新增 |
| `scripts/parse_benchmark.py` | 新增 |
| `artifacts/openapi.json` | 重新生成 |

### 12.2 实施顺序

1. **纯函数层**：`pdf_probe`、`pdf_router`、`normalise_title`/`select_title`、section 模式、`_semantics_for`、`_stabilise_furniture`、偏移计算 + 单测。
2. **适配器修正**（不切换默认 tier）：用构造 middle JSON 验证块类型、索引、section、标题、偏移、furniture；真实 P1–P6 验证内容/顺序/bbox（仍走 standard 也可）。
3. **分层执行**：探针 → 初始计划 → flash/basic/ocr/standard 分档 → 合并 → 门禁 → 仲裁；用真实 P1–P6 跑路由断言。
4. **持久化/API**：`block_type` 迁移、`documents_persist`、`documents_query`、OpenAPI。
5. **阅读器**：分组、过滤、折叠、徽标、不可用提示；旧行为回归。
6. **版本/迁移**：`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-4`；迁移测试。
7. **基准/验收**：`scripts/parse_benchmark.py`、全量测试、端到端、性能报告。

每一步都可以独立提交，但只有第 6 步完成后才能把新解析写进正式数据；在此之前保持测试通过。

### 12.3 明确不做

- 不增加用户可配置的解析档位/阈值 UI。
- 不按文件大小、页数、期刊名做特殊路由。
- 不对 PDF 做机器翻译、版面重排或阅读顺序的第三方模型调用。
- 不删除 legacy pdfplumber 解析器；它仍是 golden 对照和最后的手工回退工具。
- 不改变 `parse_sync` 的进程池/超时语义。
- 不在本设计内实现表格/公式的富文本渲染。
- 不自动修复历史证据的 bbox/偏移；历史行只读。

## 13. 风险与缓解

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| `page_range` 1-based 误用 | 页号错位、丢页 | 单元测试固定 `"2-3" → [1,2]`；合并用 `page_idx`；不 `enumerate` |
| 分块 metadata 丢失/错误 | 标题变成 `pone...`、年份缺失 | 文档级元数据只读原文件；标题用第 0 页 doc_title/layout |
| basic 模型装载拖慢首篇 | 首个升级文档慢 3–5s | 冷/热分开验收；native 文档不装载模型；样本页只 1–2 页 |
| 样本页不代表全部图片 | 部分图片表格未恢复 | 逐页仲裁；`visual_unverified` 诊断；standard 仅门禁页兜底；真实样本人工复核 |
| G1 token 化对中文/公式误判 | 错误升级或漏升级 | CJK bigram；references/equation/table 页跳过 G1；阈值 0.90/0.95 |
| 参考文献重置漏掉附录 | 附录被误排除或 refs 泄漏 | 附录/补充材料模式；测试 References→Appendix |
| 标题选择选到 running head | 元数据错误 | 有效性规则拒绝 running head；P1–P6 全量断言 |
| 旧解析阅读行为被新逻辑影响 | 旧文档显示错乱 | 全空 `blockType` 走旧路径；前端旧测试不改 |
| `block_type` 迁移失败 | 解析写入失败 | 可空列、ADD COLUMN、不回填；迁移测试 |
| Evidence ID 全量变化 | 旧卡片/矩阵失效、批注重定位 | 预期行为；现有 supersede/Revision；人工判定冻结；验收覆盖 |
| 超时导致整篇失败 | 大文档/慢机器体验差 | 分层先便宜后贵；basic 整篇 ≤2x standard；不改 600s；失败可见 |
| 阈值随 MinerU 升级漂移 | 路由不准 | 版本记录 `mineru_version`；升级 MinerU 必须重跑基准并提升 `PARSER_VERSION` |
| 诊断 JSON 过大 | DB/任务详情膨胀 | 只存非 native 页、最多 200 条、chunk 最多 32 条、无文本 |
| 性能验收机器差异 | 误判回归 | 同轮 baseline、3 次中位数、记录硬件；CI 不跑墙钟 |

## 14. 自审记录

### 14.1 占位符与未决项

- 全文没有未决占位符；所有阈值、路由、回退、版本、迁移和验收都有确定值或确定规则。
- 未知项只有“真实中文期刊/100+ 页文档”两个仓库外语料，明确标记 `unverified` 并给出发布前人工抽检要求；不阻塞本设计。

### 14.2 与 M13 结论的差异及理由

1. **M13 建议“标题取最长”**：本设计改为“先修复连字符空格，再按超集/长度/有效性选择”。原因：P1 的 `Non- Markovian` 比 `Non-Markovian` 多一个空格，简单取最长会保留错误版本；P4 则需要 layout title 的超集。规则在 4.9 明确。
2. **M13 建议“大图 >15% 升级”**：本设计改为“未标注大图必升级；有 caption 的大图先用 1–2 页样本校准，再决定批量”。原因：本设计实测 P5 大图页 basic 不产生表格，P6 才产生；无条件升级会让 P5 多花约 7 秒且无收益。样本策略在 7.4 明确，且保留 `visual_unverified` 诊断。
3. **M13 建议“升级失败整篇 basic”**：本设计改为“按触发页/连续段升级，超过 cap 或 50% 才整篇”。原因：本设计实测 basic 单页/小段 0.61–0.95 秒（模型已装载），逐段升级比整篇 basic 快，且保留 native 页的原始顺序。
4. **M13 的“0.64–1.38 秒/页 basic”**：本设计补充了“首次调用含模型装载、后续页级 0.61–0.95 秒”的区分；性能验收按冷/热分别记录。
5. **M13 的 BERT 数据**：BERT 不在仓库，不能作为 CI；本设计只把它作为 M13 参考证据，验收以 P1–P6 + 合成语料为准。

### 14.3 内部一致性检查

- 路由枚举（6.1）、`text_source`（4.6）、原因码（7.10）、诊断示例（10.4）使用同一组名称。
- `kind` 词汇保持 `text/table/figure_caption`，`block_type` 是新增结构维度；卡片 source 选择不受影响。
- `indexed` 规则（4.5）与 G5 参考文献、阅读器折叠（9.2）一致：references 不索引但可显示。
- 质量计算（7.9）与门禁原因码（7.10）一致：`*_unverified`/`reference_leak`/`escalation_failed` 都计入 unresolved。
- 版本（10.1）、迁移（10.2）、检查点（10.3）使用同一个 `PARSER_VERSION`，没有第二套键。
- 性能目标（11.3）与实测数据（1.4、7.x）一致：P2/P3/P4 主要是 native；P1/P5/P6 有升级；每个目标都 ≥1.5x。
- 阅读器新/旧路径（9.2）与前端测试（9.6）一致：旧测试数据不带 `blockType`，走旧行为。

### 14.4 实施者需要遵守的硬约束

1. 不得在 MinerU 输出上运行 `_reading_order` 或任何正文 y/x 排序。
2. 不得用文档级 `classify()` 代替页级探针。
3. 不得用 pdfplumber 做逐页探针。
4. 不得把 `page_range` 当 0-based。
5. 不得让 references/acknowledgements 的块进入索引；appendix/supplementary 可索引，但不得继承 references section。
6. 不得让 furniture 作为正文段落显示（新解析）。
7. 不得在门禁失败时返回 `quality="good"`。
8. 不得删除/回填历史证据；迁移只用现有 supersede/Revision。
9. 不得为达标放宽 11.2 的正确性断言。
10. 任何阈值/映射/策略变化必须提升 `PARSER_VERSION`。

## 附录 A：原生类型到输出字段的完整映射

| 原生 `type` | 子块处理 | `kind` | `block_type` | `indexed` |
| --- | --- | --- | --- | --- |
| `doc_title` | 自身 | `text` | `title` | `False` |
| `paragraph_title` | 自身 | `text` | `heading` | `True` |
| `text` | 自身 | `text` | `body` | `True`* |
| `ref_text` | 自身 | `text` | `reference` | `False` |
| `header` | 自身 | `text` | `header` | `False` |
| `footer` | 自身 | `text` | `footer` | `False` |
| `page_number` | 自身 | `text` | `page_number` | `False` |
| `aside_text` | 自身 | `text` | `aside` | `True`* |
| `page_footnote` | 自身 | `text` | `footnote` | `False` |
| `table` | `table_body`/`table_caption`/`table_footnote` 子块 | `table` | `table`/`table_caption`/`table_footnote` | `True`* |
| `image` | `image_body`/`image_caption`/`image_footnote` 子块 | `figure_caption`（caption）；无文本 body 不输出 | `figure_caption`/`figure_footnote` | `True`* |
| `chart` | 同 image | `figure_caption` | `figure_caption`/`figure_footnote` | `True`* |
| `equation` | 自身 | `text` | `equation` | 有文本 `True`，空 `False` |
| `list`/`index` | 自身 | `text` | `list` | `True`* |
| `code`/`code_body` | 自身 | `text` | `code` | `True`* |
| 未知 | 自身 | `text` | `body` | `True`* |

`*` 还受 4.5 的 section/watermark/空文本规则约束。

## 附录 B：原因码与诊断字段

| 原因码 | 触发 | 动作 | 是否计入 unresolved |
| --- | --- | --- | --- |
| `text_layer` | 文本页正常 | 无 | 否 |
| `scan_page` | 探针判扫描 | OCR | 否（OCR 成功） |
| `sparse_text` | 探针判稀疏文本 | OCR | 否（OCR 成功） |
| `blank_page` | 空白/矢量页 | unavailable | 是（页面不可用） |
| `rotated_document` | 任一页旋转 | rotated 整篇 | 否 |
| `empty_equation` | G2 | basic | 否（升级成功） |
| `table_caption_without_table` | G3 | basic | 否（升级成功） |
| `empty_table` | G3 | basic | 否（升级成功） |
| `uncaptioned_visual` | G4a | basic | 否（升级成功） |
| `visual_sample_table` | G4b | basic 批量 | 否（升级成功） |
| `low_text_recall` | G1 | basic | 否（升级成功） |
| `recall_warn` | G1 0.90–0.95 | 无 | 否 |
| `order_violation` | G6 | basic | 否（升级成功） |
| `bbox_invalid` | G7 | basic | 否（升级成功） |
| `chunk_retry` | group 失败 | 重试 | 否 |
| `escalation_failed` | 升级未改善 | 保留原结果 | 是 |
| `ocr_low_text` | OCR 后仍 <50 字符 | unavailable/standard | 是 |
| `page_unreadable` | 缺失/坏页 | unavailable | 是 |
| `order_unverified` | 升级后仍违规 | 保留 | 是 |
| `bbox_unverified` | 升级后仍无效 | 保留 | 是 |
| `table_unverified` | 升级后仍无表 | 保留 | 是 |
| `empty_equation_unverified` | 升级后仍空 | 保留 | 是 |
| `reference_leak` | references 内 indexed=True | 实现错误 | 是 |
| `unknown_block_type` | 未知原生类型 | body + 计数 | 否（warning） |

## 附录 C：输出示例

```json
{
  "title": "The impact of driving versus undistracted listening on podcast knowledge acquisition and retention using a driving simulator: A randomized, cross-over trial",
  "authors": ["Yasaman Jabbari", "Michael Gottlieb", "Martin von Mohrenschildt", "Mark Lee"],
  "year": 2025,
  "doi": "10.1371/journal.pone.0331299",
  "page_count": 11,
  "quality": "good",
  "text_layer_ratio": 1.0,
  "parser_name": "mineru",
  "parser_version": "4.2.3-adapter-4",
  "raw_metadata": {"title": "pone.0331299 1..11", "authors": [], "doi": "10.1371/journal.pone.0331299"},
  "source_rotations": {},
  "routing": {
    "version": "tiered-1",
    "probe_version": "probe-1",
    "mineru_version": "4.2.3",
    "adapter_version": "4.2.3-adapter-4",
    "document_route": "native",
    "counts": {"native": 11, "structured": 0, "ocr": 0, "standard": 0, "unavailable": 0},
    "chunks": [{"id": "c0", "pages": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10], "tier": "flash", "parse_mode": "txt", "duration_ms": 610}],
    "pages": [],
    "warnings": {},
    "truncated": false
  },
  "pages": [
    {
      "page_index": 0,
      "width": 612.0,
      "height": 792.0,
      "rotation": 0,
      "text": "The impact of driving versus undistracted listening\nAbstract",
      "text_source": "mineru_native",
      "blocks": [
        {"block_no": 0, "reading_order": 0, "kind": "text", "block_type": "title",
         "bbox": [0.08, 0.05, 0.92, 0.12], "text": "The impact of driving versus undistracted listening", "section": null,
         "indexed": false, "char_start": 0, "char_end": 51},
        {"block_no": 1, "reading_order": 1, "kind": "text", "block_type": "heading",
         "bbox": [0.08, 0.14, 0.3, 0.17], "text": "Abstract", "section": "abstract",
         "indexed": true, "char_start": 52, "char_end": 60}
      ]
    }
  ]
}
```

示例为结构节选：作者列表、块文本和路由诊断均省略了部分内容；真实输出必须满足 4.10 的全部不变量。

## 附录 D：本设计复测数据（2026-12-11）

环境：macOS arm64、主 checkout `server/.venv`、mineru 4.2.3、docvortex 0.6.26。

| 测试 | 结果 |
| --- | --- |
| PDFium 探针 P2（6 页） | 0.010 秒 |
| PDFium 探针 P5（25 页） | 0.040 秒 |
| pdfplumber 探针 P2/P5 | 0.261 秒 / 0.779 秒 |
| basic 单页分块 P1 pages 4/7/9/10（1-based） | 0.95 / 0.61 / 0.68 / 0.68 秒（同进程，模型已装载） |
| basic P1 第 10 页（0-based 9，Table 2） | 1 个 table 块 |
| basic P5 第 6 页（0-based 5，首个大图） | 无 table 块（image/text） |
| basic P6 第 4/8/9/11 页（0-based 3/7/8/10） | 1 / 2 / 2 / 1 个 table 块 |
| basic P6 第 5 页（0-based 4） | 无 table（image/text） |
| flash P5 第 10 页（0-based 9） | 5 个空 equation |
| basic P5 第 10 页（0-based 9） | 4 个带 LaTeX 的 equation |
| `page_range="2-3"` | 返回 `page_idx=[1,2]`（1-based 范围，0-based 页号） |
| 分块 metadata title | `"pone.0088989 1..6"`（无价值，不能用于标题） |

这些数据用于确定阈值和预算；实现完成后必须用 `scripts/parse_benchmark.py` 在目标机器上重新记录，不能把本表当作最终性能证明。
