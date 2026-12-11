# 分层 PDF 解析 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让可靠文本层页面默认走无模型加载的 MinerU `flash+txt`，只对可疑页升级结构分析或 OCR，同时修复双栏顺序、结构类型、参考文献、标题、字符偏移与阅读器正文显示。

**Architecture:** PDFium 逐页探针生成初始计划，纯函数 router 评估 G1–G7 并仲裁每页唯一结果；MinerU 原生阅读顺序始终保留。统一适配器输出 `Page/Block/Evidence` 契约，持久化记录路由诊断，前端只对新 `block_type` 数据启用结构渲染，旧结果保持可读。

**Tech Stack:** Python 3.12、MinerU 4.2.3、docvortex 0.6.26、pypdfium2 5.15.2、pdfplumber、SQLAlchemy/Alembic、FastAPI、React、Vitest、pytest。

**Source design:** `docs/superpowers/specs/2026-12-11-tiered-pdf-parsing-design.md`。阈值、路由枚举、原因码和输出不变量以该设计为准。

**版本控制:** 按用户要求直接实施；本计划不执行 Git commit、merge 或 push。

**Integration note:** AI 工作包已规划 `0007_ai_runtime_ledger`，因此本计划使用 `0008_add_block_type.py`，`down_revision="0007_ai_runtime_ledger"`，避免两个独立 0007 迁移头。

---

### Task 1: PDFium 逐页探针与初始路由纯函数

**Files:**
- Create: `server/app/parsing/pdf_probe.py`
- Create: `server/app/parsing/pdf_router.py`
- Create: `server/tests/test_pdf_probe.py`
- Create: `server/tests/test_pdf_router.py`
- Modify: `server/tests/fixtures_pdf.py`
- Modify: `server/pyproject.toml`
- Modify: `server/uv.lock`

- [ ] **Step 1: 写探针失败测试**

```python
def test_probe_distinguishes_text_scan_blank_and_image_pages(fixtures_pdf) -> None:
    pages = probe_pdf(fixtures_pdf.mixed_text_scan_blank)
    assert pages[0].char_count >= 40 and pages[1].char_count >= 40
    assert pages[2].char_count == 0 and pages[2].max_image_area >= 0.50
    assert pages[3].char_count == 0 and pages[3].max_image_area < 0.25
    assert all(p.width > 0 and p.height > 0 for p in pages)
```

用 P2/P5 实测探针耗时并输出数字，不把墙钟作为普通单测断言；旋转页必须返回非零 rotation，加密/损坏分别映射现有错误。

- [ ] **Step 2: 写初始路由失败测试**

```python
def test_router_never_uses_document_average_for_mixed_scan() -> None:
    plan = initial_plan([probe(120, 0.0), probe(80, 0.0), probe(0, 0.92)])
    assert plan.document_route == "tiered"
    assert plan.page_routes == ["native", "native", "ocr"]
    assert [(g.tier, g.parse_mode) for g in plan.groups] == [("flash", "txt"), ("basic", "auto")]
```

覆盖文本、稀疏文本、扫描、空白、图片占比、0/90/180/270 旋转；route 严格使用设计闭集 `native/structured/ocr/standard/rotated/unavailable`，tier/parse_mode 只作为独立执行属性；任何旋转文档 `document_route="rotated"`、每页 route=`rotated`（`standard/ocr`），不得进入 `native`/flash。

- [ ] **Step 3: 运行 RED**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_pdf_probe.py tests/test_pdf_router.py`

Expected: 模块不存在而失败。

- [ ] **Step 4: 实现探针与路由**

在 `pyproject.toml` 显式声明直接依赖 `pypdfium2>=5.15.2,<6`，使用项目现有锁工具更新 `uv.lock`，不升级 MinerU/docvortex。`PageProbe` 只含 char_count、image 面积/数量、页尺寸与 rotation；不加载任何模型。`initial_plan()` 是纯函数，严格按设计 §5/6 阈值输出 `document_route`、`page_routes` 与原因；route 闭集与 tier/parse_mode 分离。

- [ ] **Step 5: 运行 GREEN 与真实探针**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_pdf_probe.py tests/test_pdf_router.py && .venv/bin/python -c 'from app.parsing.pdf_probe import probe_pdf; from pathlib import Path; import time; p=Path("../fixtures/open-papers/P5_vr_simulator_feedback.pdf"); t=time.perf_counter(); r=probe_pdf(p); print(len(r), time.perf_counter()-t)'`

Expected: 测试全绿；25 页探针只读取 PDFium 文本/图片指标，无模型初始化。

### Task 2: 块语义、原生顺序、跨页 section、标题与偏移

**Files:**
- Create: `server/app/parsing/block_semantics.py`
- Modify: `server/app/parsing/pdf_layout.py`
- Modify: `server/app/parsing/pdf_metadata.py`
- Modify: `server/app/parsing/mineru_adapter.py`
- Create: `server/tests/test_block_semantics.py`
- Create: `server/tests/test_adapter_structure.py`
- Modify: `server/tests/test_mineru_adapter.py`

- [ ] **Step 1: 写结构与 furniture 失败测试**

用构造 MiddleJson 断言 `doc_title→title`、`paragraph_title→heading`、`ref_text→reference`、header/footer/page_number 不索引、appendix 可索引；`kind` 仍只允许 `text/table/figure_caption`。标题不进入 Evidence，正文 heading 保留现有可检索行为。

```python
assert semantics_for("ref_text", "1. Reference", None).block_type == "reference"
assert semantics_for("ref_text", "1. Reference", None).indexed is False
assert semantics_for("header", "Journal", None).indexed is False
```

- [ ] **Step 2: 写原生顺序与跨页 section 失败测试**

重放 M13 的 P2 page 1 顺序：header → 左栏 → 右栏 → footer/page_number。适配后正文相对顺序必须不变，furniture 仅稳定到页首/页尾。构造 References 下一页无标题续页，续页仍不得索引；遇到 Appendix/Supplementary 后重新可索引。

```python
assert [b.block_type for b in adapted] == ["header", "body", "body", "footer", "page_number"]
assert [b.text for b in adapted[1:3]] == ["LEFT", "RIGHT"]
assert all(not b.indexed for b in continuation.blocks)
```

- [ ] **Step 3: 写标题和偏移失败测试**

P1 连字符规范化为 `Non-Markovian`，P4 选择完整 layout title 超集；拒绝 running head。每块必须满足 `page.text[char_start:char_end] == block.text`，相邻块间隔恰为一个换行，bbox 在 0–1 且 x0<x1/y0<y1。

- [ ] **Step 4: 运行 RED**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_block_semantics.py tests/test_adapter_structure.py tests/test_mineru_adapter.py`

Expected: 新语义/偏移测试失败，旧测试暴露需要更新的结构断言。

- [ ] **Step 5: 实现适配器修正**

新增闭集 block_type 与原生类型映射；移除生产 `_reading_order` 调用，只允许 `_stabilise_furniture`。`current_section` 移到 page 循环外并在 Appendix/Supplementary 重置。标题先修复连字符空格，再按有效性/超集/长度选择。长段落切块后从最终 page.text 计算真实偏移，禁止按 0..len(block_text) 伪造页内偏移；缺少 bbox 的记录进入质量门禁，不默认全页成功。

- [ ] **Step 6: 运行 standard 路径 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_block_semantics.py tests/test_adapter_structure.py tests/test_mineru_adapter.py tests/test_refactor_parsing_compat.py`

Expected: 新结构全绿；旧 golden 只允许设计说明的 parser-version/kind 差异，不得修改旧 fixture 来掩盖双栏错误。

### Task 3: G1–G7 门禁、升级仲裁与分层执行

**Files:**
- Modify: `server/app/parsing/pdf_router.py`
- Modify: `server/app/parsing/mineru_adapter.py`
- Create: `server/tests/test_pdf_quality_gates.py`
- Create: `server/tests/test_tiered_parsing_real.py`
- Modify: `server/tests/fixtures_pdf.py`

- [ ] **Step 1: 写门禁单元测试**

分别构造：G1 文本召回不足、G2 空公式、G3 caption 无 table/空 table、G4 图片表格与 P5 非表格大图、G5 references 泄漏、G6 正文顺序异常、G7 bbox 缺失/越界。每个测试断言原因码和下一 route（`structured`/`ocr`/`standard`/`unavailable`），不通过几何重排“修好”结果。

```python
decision = evaluate_page(flash_page, probe, context)
assert decision.accepted is False
assert decision.reason == "empty_equation"
assert decision.next_route == "structured"
```

- [ ] **Step 2: 写仲裁与内容丢失测试**

同一页多个结果只能选一个，分别覆盖结构触发与召回触发的完整判据：结构触发（G2/G3/G4/G6/G7）须触发条件改善，且 `recall is None` 或 `recall >= max(TEXT_RECALL_MIN, 原 recall - 0.02)`，且 `content_chars >= 原 content_chars * 0.95`（table/equation 文本计入内容），且顺序/bbox 不更差；召回触发（G1）须 `recall >= 原 recall + 0.01`，或原 recall <0.90 且新 recall ≥0.90，且顺序/bbox 不更差。失败页不得标 good，不得跨档拼接块。超过升级页数 cap 或 50% 时按设计升级连续段/整篇，仍受 600 秒期限。

- [ ] **Step 3: 运行 RED**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_pdf_quality_gates.py`

Expected: G1–G7 和仲裁尚无实现。

- [ ] **Step 4: 实现纯函数门禁与仲裁**

按设计 §7 实现 CJK bigram/拉丁 token 召回、公式/表格/视觉/参考文献/顺序/bbox 门禁。图片表格使用受控 1–2 页 basic 样本校准；P5 大图无收益时不得盲目升级所有图片页，P6 确认图片表格后按页仲裁。诊断记录 `visual_unverified`，不能静默当完整表格。

- [ ] **Step 5: 实现分档执行与 page_idx 合并**

复用同 tier/parser 实例，按连续同路由页段调用 `page_range`。明确 1-based 输入与原始 0-based `page_idx` 输出：

```python
assert parse_page_range("2-3") == [1, 2]
```

route 与执行属性分离：`native`→`flash+txt`；`structured`→`basic+txt`；`ocr`→`basic+auto`；`standard`→`standard+auto`；`rotated`→`standard+ocr`（保留现有 normalise+OCR）；`unavailable` 不解析。basic 未通过才升级 `standard`。文档元数据从原文件和第 0 页读取，分块 metadata 只能补缺。

- [ ] **Step 6: 跑真实 P1–P6 与混合/双栏语料**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_pdf_quality_gates.py tests/test_tiered_parsing_real.py`

Expected: P2/中文双栏无左右交错；P1 Table 2、P5 公式、P6 图片表格按门禁恢复；混合扫描页有正文；参考文献续页不泄漏；标题/作者/DOI 与词中心 bbox 断言通过。

### Task 4: 持久化、API、版本迁移与诊断

**Files:**
- Modify: `server/app/models.py`
- Create: `server/alembic/versions/0008_add_block_type.py`
- Modify: `server/app/services/documents_persist.py`
- Modify: `server/app/services/documents_query.py`
- Modify: `server/app/services/import_restore.py`
- Modify: `server/app/parsing/pdf.py`
- Create: `server/tests/test_parse_migration.py`
- Create: `server/tests/test_parse_diagnostics.py`
- Modify: `server/tests/test_api_smoke.py`

- [ ] **Step 1: 写迁移失败测试**

数据库升级后 `Block.block_type` 可空且旧行 NULL；restore 的旧块也 NULL。新块 round-trip 保留 block_type 与页内偏移。`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-4` 单一来源，checkpoint identity 仍为 `file_sha256:PARSER_VERSION`。

- [ ] **Step 2: 写旧证据与诊断失败测试**

重解析时旧 Evidence 按现有 supersede/Revision 机制迁移，人工 invalid/superseded 不复活，旧卡片按版本失效但历史可读。routing 只保存页号、路由、原因、门禁、chunk、耗时与版本（`ROUTING_VERSION`、`PROBE_VERSION`、`mineru_version`），不保存正文/bbox/PII；非 native 页最多 200 条、chunk 最多 32 条、detail 不超 64 KiB。

- [ ] **Step 3: 实现迁移与持久化**

迁移 ID 为 `0008_add_block_type`，down revision 为 `0007_ai_runtime_ledger`。`documents_persist` 使用适配器真实 char offsets 和 block_type；Page text_source 保持 ≤20 字符。`documents_query` 按 reading_order 返回 block_type/text_source，旧 NULL 原样返回。

- [ ] **Step 4: 运行 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_parse_migration.py tests/test_parse_diagnostics.py tests/test_api_smoke.py tests/test_refactor_parsing_compat.py`

Expected: 迁移、旧数据、审计、诊断大小与 API 全绿。

### Task 5: 阅读器结构化显示与旧数据兼容

**Files:**
- Modify: `apps/web/src/api/types.ts`
- Modify: `apps/web/src/features/pdf/readingOrder.ts`
- Modify: `apps/web/src/features/pdf/PdfPage.tsx`
- Modify: `apps/web/src/features/pdf/MarginNotes.tsx`
- Modify: `apps/web/src/features/pdf/reader.css`
- Create: `apps/web/tests/reader-block-types.test.tsx`
- Modify: `artifacts/openapi.json`
- Modify: `apps/web/src/api/schema.ts`

- [ ] **Step 1: 写阅读器失败测试**

```tsx
render(<MarginNotes blocks={[header, leftBody, rightBody, footer, pageNumber]} {...props} />);
expect(screen.queryByText("RUNNING HEADER")).toBeNull();
expect(screen.queryByText("42")).toBeNull();
expect(bodyOrder()).toEqual(["LEFT COLUMN", "RIGHT COLUMN"]);
```

覆盖 heading 不重复、references/acknowledgements/appendix 折叠、OCR/升级 badge、不可用页提示、PDF selectable DOM 顺序、全部 block_type=NULL 时完整旧渲染。

- [ ] **Step 2: 实现 API 类型与阅读器**

重新生成 OpenAPI 和前端 schema，并在手写 `types.ts` 增加 `block_type?: string | null`。仅新解析启用 furniture 隐藏与结构折叠；旧 NULL 不经过新过滤。PDF 画布坐标不改，正文与透明 selectable-block 使用同一稳定顺序。

- [ ] **Step 3: 运行前端 GREEN**

Run: `corepack pnpm --dir apps/web test reader-block-types && corepack pnpm --dir apps/web test && corepack pnpm --dir apps/web build`

Expected: 新旧阅读器、PDF 选区和构建全绿。

### Task 6: Golden、性能基准与端到端验收

**Files:**
- Create: `fixtures/expected/tiered_parsing_golden.json`
- Create: `scripts/parse_benchmark.py`
- Create: `server/tests/test_tiered_parsing_golden.py`
- Modify: `docs/HANDOFF.md`
- Modify: `docs/CoScience应用设计文档.md`

- [ ] **Step 1: 固化经过人工核对的 golden**

golden 包含每页 route/reason、块类型、reading_order、indexed、标题、偏移与 bbox 摘要，不冻结已知的 pdfplumber 双栏错误。P1–P6、合成中文双栏、混合扫描、旋转与旧 legacy 数据均有覆盖。生成后人工核对 P2 首页、P1 references、P4 标题、P5 公式和 P6 表格。

- [ ] **Step 2: 实现同轮基准**

`parse_benchmark.py` 同机同进程分别测 current-standard 与 tiered，冷/热分开、3 次取中位数，输出 `artifacts/parsing-benchmark.json`：页数、路由分布、每篇耗时、加速比、探针占比、内存/模型加载、正确性断言结果。性能判定：native 典型 ≤20 页不超过 2 秒；每篇 ≥1.5x；总体中位数 ≥3x；P2/P3 类纯文本/双栏目标 ≥5x；探针 ≤5%。

- [ ] **Step 3: 运行全量后端与前端**

Run: `cd server && .venv/bin/python -m pytest -q && cd .. && server/.venv/bin/python -m ruff check server/app server/tests && corepack pnpm --dir apps/web test && corepack pnpm --dir apps/web build && corepack pnpm --dir apps/web test:e2e`

Expected: 全部通过；没有为提速放宽 Evidence、正文顺序或引用校验。

- [ ] **Step 4: 运行解析基准与应用端验收**

Run: `server/.venv/bin/python scripts/parse_benchmark.py --output artifacts/parsing-benchmark.json`

在真实应用导入 P1–P6，检查 PDF 画布、正文、选区复制、页码高亮、参考文献折叠、扫描页、表格/公式提示和重解析迁移。真实中文期刊与 100+ 页文档需用户提供或另行准备样本；未实际运行时在报告中明确标 unverified，不宣称全类型 PDF 已保证正确。

---

## 自审覆盖

- 输出契约与 block_type：Task 2、4；逐页探针：Task 1；路由与 G1–G7：Task 1、3；适配器：Task 2–3；阅读器：Task 5；版本/迁移/诊断：Task 4；正确性与性能：Task 3、6。
- 不运行自写正文排序、不用文档级 classify 替代页探针、不用 pdfplumber 做页探针、不把 page_range 当 0-based、不静默丢扫描页、不让门禁失败页标 good。
- 不引入新 PDF 引擎，不更换 MinerU/docvortex，不通过降低正确性门槛换速度。
