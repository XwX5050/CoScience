# 阅读器交互设计：个人批注、原文/重排同级视图与独立侧聊（READER50，方案 A）

- 日期：2026-12-14
- 状态：方案 A 已获用户确认；本设计待独立复审，尚未实施产品代码
- 基线：`main=60146f9`，工作分支 `feat/reader50-approved-interaction-design`
- 用户原话：“行，那就 A 吧”
- 本文件是本次任务唯一允许修改的文件；产品代码、测试与迁移另立实施任务，不在本文件内排期
- 取代关系：本设计只取代 FIDELITY37 设计（`docs/superpowers/specs/2026-12-13-original-first-fidelity-design.md`）中“重排移入辅助抽屉”的**展示决定**；解析分档、保真门禁、证据映射、检索与引用校验一律不变

## 0. 结论摘要

本设计把用户已批准的方案 A 落成四条互相独立、可分别验收的改动：

1. **个人批注与 AI 证据白名单解耦。** 批注是用户写给自己看的本地数据，保存时不再要求引文能在解析文本中唯一定位，也不再把用户选区改写成证据原文。`evidence_id` 只在客户端明确提交时保存为可选的“关联证据”回链；没有 `evidence_id`、引文与证据不一致、备注为空、选区跨块、只有页码，或旧数据省略 `locator`/`page_index`（文档级批注），都可以保存/保留。服务端仍校验项目/文档归属、`kind` 白名单、字符串类型、`locator` 存在时的对象/页码类型，以及显式证据的跨项目/跨论文越权。AI 回答的引用仍只来自 `clean_and_validate` 的证据白名单，个人批注从不进入该白名单。
2. **原文 PDF.js 与结构化重排成为同级视图。** 两者占据同一个阅读内容区，用工具栏的“原文 / 重排”切换；重排不再是模态 `<dialog>`，不再遮挡原文，也不再需要“关闭重排/焦点归还”。缩略图改为一个可访问的模态对话框（复用现有 `Dialog`），侧聊移出阅读器布局。
3. **fit-width 按实际容器和每一页计算。** 自动适应宽度不再使用全文档单一缩放，也不再被 `MIN_ZOOM=0.5` 向上钳制；每一页按自己的页面宽高、当前可用内容和该页是否显示批注计算缩放。批注栏只有在“页面仍至少 480px 宽”时才与页面并排，否则下移到页下方。1024、1440、1920 和窄屏浏览器下，适应宽度模式不得出现横向溢出；不允许用 `overflow: hidden` 掩盖。
4. **侧聊是独立的原生窗口/浏览器标签，拥有按文献绑定的独立会话。** 桌面端用 Tauri 第二窗口，同一篇文献只保留一个窗口，再次打开聚焦原窗口；浏览器端回退为独立标签，按文献保存窗口句柄，句柄存活时只 `focus()`，句柄丢失时用 `_blank` 新开、不承诺恢复未提交草稿，持久历史仍按 `document_id` 恢复。侧聊不读写主窗口的 `coscience.conversationId`，不出现在主对话列表，不共用主对话历史；只恢复该文献绑定的会话。打开窗口只解析/创建会话行并读取消息，不创建 turn、不调用模型；关闭侧聊窗口只销毁该窗口，不触发 `begin_shutdown`，不停止 sidecar 或主程序。

四条改动共享以下底线（完整不变量见 3.1）：

- **AI 引用只认证据白名单。** 个人批注、批注引文、批注备注都不是证据；聊天检索不读取 `annotations` 表。
- **原文是保真基准。** 重排只展示解析文本，不是原文替代品；缺页、无文本层或 OCR 页不得用相邻页、模型或推测补齐正文。
- **阅读器布局不得靠裁剪解决问题。** 适应宽度模式的验收以 `scrollWidth - clientWidth <= 1` 和页面右边界落在容器内为准。

## 1. 现状证据（`main=60146f9`）

### 1.1 个人批注被证据 quote 校验拒绝

| 现状 | 代码位置 | 直接后果 | 现有测试 |
| --- | --- | --- | --- |
| 没有 `evidence_id` 但有引文时，服务端调用 `locate_quote`；命中多处或零命中直接 422 | `server/app/services/userdata.py:60-80`；`server/app/services/evidence.py:672-697` | 用户从 PDF 选区得到的文本只要与解析文本不完全一致、跨块或来自不同解析版本，就保存失败 | `server/tests/test_userdata_and_exports.py:184-199` 断言“改写引文”必须 422 |
| 有 `evidence_id` 时，服务端要求规范化后的用户引文与证据原文互相包含，否则 422 | `server/app/services/userdata.py:81-97` | 选区跨越多个证据框、只选到证据的一部分之外、或 PDF.js 文本层与解析文本有连字/断行差异时，保存失败 | `server/tests/test_regressions_round4.py:170-185` 断言“完全不同的另一句话”必须 422 |
| 原文视图的“加批注”在既无 `blockId` 又无 `evidenceIds` 时被禁用 | `apps/web/src/features/pdf/PdfPage.tsx:831-849` | PDF.js 选区没有几何命中证据时，用户根本无法进入批注编辑 | 无正面覆盖；只有 `margin-notes.test.tsx` 覆盖重排内的块批注 |
| 原文视图的 `blockId` 来自证据框重叠命中，而不是选区本身 | `apps/web/src/features/pdf/OriginalPdfViewer.tsx:443-459`；`apps/web/src/features/pdf/evidenceBinding.ts:55-82` | 选区没有证据命中时 `blockId=null`；即使有证据命中，用户引文仍可能不等于证据 `quote_raw` | `apps/web/tests/original-viewer.test.tsx` 只覆盖证据高亮 |
| 保存按钮在备注为空时禁用 | `apps/web/src/features/pdf/PdfPage.tsx:898-910`；`MarginNotes.tsx:131-144` | 只做高亮、不写备注的批注无法保存 | `apps/web/tests/margin-notes.test.tsx:56-78` 只覆盖有备注的保存 |

结论：当前实现把“用户批注”当成“AI 引用”来校验。`Evidence` 的 `quote_hash`/`quote_norm` 定位是为检索与引用服务的，不应成为个人笔记的保存前置条件。

### 1.2 重排只是模态辅助 dialog

- `PdfPage` 用 `reflowOpen` 状态和一个 `<dialog>` 承载重排，打开时 `showModal()`（`apps/web/src/features/pdf/PdfPage.tsx:96-103`、`:340-372`、`:920-1047`）。
- 重排内容在 `.reader-reflow-body` 内独立滚动，`max-height: calc(100vh - 120px)`（`apps/web/src/features/pdf/reader.css:1102-1106`）；原文被 `::backdrop` 遮住，无法边看原文边看重排。
- 现有 E2E 明确把重排当 dialog 验收：按 Escape 关闭并断言触发按钮重新获得焦点（`apps/web/e2e/continuous-reader.spec.ts:132-151`）。
- FIDELITY37 设计把重排写成“辅助、非原文”的抽屉；本设计只推翻这个展示决定，不推翻其“原文是保真基准”的内容原则。

### 1.3 横向裁切/溢出的根因不是单一“侧栏太宽”

A4 单页在现有 E2E 覆盖的 1024/1440 下确实没有全局溢出（`apps/web/e2e/continuous-reader.spec.ts:81-88`、`:225-248`）。剩余缺陷来自“全文档只算一次 fit + 0.5 下限 + 用第 1 页决定批注栏”，这些问题在横版页、A3/大幅面页、旋转页或混合页面尺寸时才暴露：

| 根因 | 代码位置 | 可复现的算术 |
| --- | --- | --- |
| 全文档只按第 1 页计算 fit，之后所有页共用同一个 zoom | `apps/web/src/features/pdf/OriginalPdfViewer.tsx:304-320`、`:349-360` | 第 1 页 A4 纵版 595pt、容器可用 720px：fit=720/595=1.21；第 2 页 A3 横版 1191pt 在同 zoom 下宽 1441px，溢出 721px |
| 自动 fit 被 `clampZoom` 的 `MIN_ZOOM=0.5` 向上钳制 | `apps/web/src/features/pdf/OriginalPdfViewer.tsx:8`、`:32-34`、`:317`、`:359` | 容器可用 280px、A4 595pt：280/595=0.471，被抬到 0.5 后页宽 297.5px，溢出 17.5px；2000pt 宽的页面在 672px 容器中需要 0.336，被抬到 0.5 后溢出 328px |
| 批注栏是否并排也用第 1 页宽度决定，而不是当前页 | `OriginalPdfViewer.tsx:362-373`；`reservedGutterWidth` 在 `:52-56` | 容器可用 720px、第 1 页 A4：保留 266px 批注栏；第 2 页 A3 横版按 (720-266)/595=0.763 缩放后宽 909px，加批注栏 266px 共 1175px，溢出 455px |
| 批注栏宽度在 JS 与 CSS 各写一份（266 = 244 + 22），且用 viewport 媒体查询而不是实际容器做二次判断 | `OriginalPdfViewer.tsx:11-12`、`:52-55`；`reader.css:323-331`、`:1113-1188` | 容器宽度与 viewport 脱钩（应用侧栏展开、侧聊加宽、浏览器分屏）时，两套判断可能一个说并排、一个说下移 |
| 页面行 `max-width: 100%`，内部却是固定宽度的页面槽和批注栏 | `reader.css:236-242`、`:244-257` | 行盒被限制在 100%，子元素仍按固定宽度绘制；超出部分落在行盒外，表现为右侧被裁切/需要横向滚动 |
| 侧聊面板固定 368/468px，阅读器在 1180px 以下才整体堆叠 | `reader.css:8-21`、`:550-557`；`PdfPage.tsx:644-829` | 面板不是唯一根因，但它持续挤压页面；当页面本身变宽时，挤压与单页 fit 叠加，放大裁切 |

现有 E2E 的覆盖边界也要写清楚：它只验证一篇 A4 纵版 PDF、1024/1440 两个宽度、以及“侧聊加宽”这一个面板场景；它没有覆盖横版页、混合页面尺寸、`fit < 0.5` 的窄容器、1920 宽屏或 430px 浏览器。因此“现有 E2E 通过”不能推出“所有 PDF 都不裁切”。

### 1.4 侧聊复用主窗口主对话

| 现状 | 代码位置 | 后果 |
| --- | --- | --- |
| `ChatProvider` 从 `localStorage["coscience.conversationId"]` 恢复主会话，并在初始化、`ask`、`open`、`branch`、`newTask` 中写回同一个 key | `apps/web/src/features/chat/ChatContext.tsx:82-90`、`:125-145`、`:225-245`、`:250-265`、`:330-345` | 阅读器侧栏和主界面共用同一个会话 |
| 阅读器侧栏直接使用 `useChat()` 的 `messages/running/ask/newTask/branch` | `apps/web/src/features/pdf/PdfPage.tsx:111-116`、`:415-457`、`:644-829` | 侧聊消息就是主对话消息；侧栏“新建对话”会把主界面当前会话也换掉 |
| 侧栏默认打开，且 `ask` 在项目不一致时会新建/切换主会话 | `PdfPage.tsx:90`、`ChatContext.tsx:220-235` | 阅读时提问会改变主界面的会话归属 |
| `App` 在全部路由外层挂载唯一的 `ChatProvider` | `apps/web/src/app/App.tsx:114-159` | 只要侧聊还在同一页面树内，就无法拥有独立会话生命周期 |
| 服务端 `GET /conversations` 返回全部最近 20 个会话，`get_or_create_conversation` 取项目最近一个会话 | `server/app/api/v1/conversations.py:30-48`；`server/app/services/chat.py:43-59` | 未来若把侧聊写入会话表，会污染主对话列表与主会话恢复 |

### 1.5 桌面关闭事件：任何窗口关闭都会停 sidecar

```rust
// apps/desktop/src-tauri/src/lib.rs:2721-2727
.on_window_event(|window, event| {
    if let tauri::WindowEvent::CloseRequested { .. } = event {
        if let Some(state) = window.try_state::<AppState>() {
            begin_shutdown(&state);
        }
    }
})
```

`begin_shutdown` 会置 `shutting_down` 并停止 sidecar 与 AI runtime（`apps/desktop/src-tauri/src/lib.rs:364-372`）。当前只有一个主窗口，所以“任何窗口”等价于“主窗口”；一旦增加侧聊窗口，关闭侧聊就会误停本地服务。这是独立侧聊窗口必须在同一改动中修正的生命周期边界。

### 1.6 解析、重解析与证据白名单的现状（本设计不改）

- `persist_parse` 明确“User data is untouched”，历史页、块、证据不删除；消失的证据标为 `superseded`（`server/app/services/documents_persist.py:498-511`、`:816-820`）。现有 `test_annotation_survives_reprocessing` 已验证带 `evidence_id` 的批注在重分析后仍在（`server/tests/test_userdata_and_exports.py:28-44`）。
- AI 引用白名单在 `clean_and_validate`：剥掉模型自带的引文字段，按 alias 只接受存在的、`active` 的、同项目的、在允许文档集合内的证据；其余记入报告并从 `evidence_ids` 中剔除（`server/app/services/evidence.py:580-643`）。本设计不修改此函数、检索、RRF 或引用校验。
- 无文本层页面的现有提示是“请阅读右侧原始 PDF”（`apps/web/src/features/pdf/sourceBadges.ts:30-37`），原文/重排同级后该文案必须改成“切换到原文视图”。
- 当前 `NOT_PARSED` 提示写“解析后支持选区提问与批注”（`PdfPage.tsx:591-606`），但原文 PDF.js 的选区并不依赖解析；新设计要区分“原文可读可批注”和“重排/证据需要解析”。

## 2. 目标与非目标

### 2.1 目标

1. **个人批注可保存**：不一致选区、空白备注、无 `evidence_id`、跨块、OCR 文本、只有页码的批注都能保存；省略 `locator`/`page_index` 的旧文档级批注仍可写入/保留并为文档级；重解析不删除、不丢页、不静默改写。
2. **批注与证据分层**：个人批注显示为“我的批注”，AI 证据仍显示为证据高亮/引用 chip；批注的 `evidence_id` 只是可选回链，不参与引用白名单。
3. **原文/重排同级**：同一内容区、同一页码、可键盘切换、可回退；重排不再用模态遮住原文。
4. **适应宽度真的适应**：按实际容器、按每一页、无 0.5 下限；1024/1440/1920/窄屏浏览器无横向溢出；批注在窄容器下移到页下方。
5. **侧聊独立**：原生第二窗口或浏览器独立标签；按文献绑定独立会话；主对话与侧聊互不读写；同篇复开聚焦原窗口并恢复该文献历史。
6. **生命周期安全**：打开侧聊不调模型；关闭侧聊不触发主程序 shutdown、不停止 sidecar；关闭主窗口时有序关闭侧聊并停止服务。
7. **兼容与隐私**：既有批注、主会话、项目导出导入和重解析保持可用；个人批注不自动进入模型上下文；缺页/OCR 不编造正文。

### 2.2 非目标（不得顺手扩大）

- 不修改分层解析、MinerU 适配、保真门禁、golden、标准回退、OCR 策略或阅读顺序算法。
- 不修改检索、RRF、向量、证据生成、`clean_and_validate`、引用 chip、核验标签或数字/方向检查。
- 不新增批注类型，不把批注升级为证据，不做多人协作、评论回复、云同步或跨设备同步。
- 不改变主对话、首页、项目侧栏、矩阵/材料/导出等页面的交互；主界面的 Agent 抽屉保持原样。
- 不替换 PDF.js，不删除原文视图，不把重排当作原文的替代品。
- 不新增侧聊多会话选择器、侧聊分支或侧聊清空；本轮一个文献一个持久侧聊。
- 不为批注做富文本、图片、@提醒或自动摘要；批注正文就是纯文本引文 + 纯文本备注。

## 3. 设计

### 3.1 术语与硬不变量

| 术语 | 含义 | 不是什么 |
| --- | --- | --- |
| 个人批注（annotation） | 用户在某篇文献某页写下的引文与备注，保存在 `annotations` 表 | 不是证据，不是引用，不参与检索/回答 |
| 关联证据（evidence backlink） | 批注上可选的 `evidence_id`，用于从批注跳到证据高亮 | 不是保存前置条件，不是引用白名单成员 |
| AI 证据（evidence） | 解析产生、经 `state=active` 过滤、可被回答引用的 `Evidence` 行 | 不是用户笔记，不因批注而创建 |
| 原文视图（original） | PDF.js 渲染的 PDF 页面、文本层、证据高亮 | 不是解析文本，不依赖解析完成 |
| 重排视图（reflow） | 按解析块排列的结构化文本、表格、图注、页码来源徽标 | 不是原文，不补齐缺页，不生成正文 |
| 侧聊（reader side chat） | 绑定到单篇文献、独立窗口/标签、独立会话的问答 | 不是主对话，不是项目 Agent 抽屉 |

硬不变量：

1. `annotations` 表不被 `chat`/`retrieval`/`evidence` 读取；个人批注永远不会自动进入模型上下文。
2. AI 回答的 `evidence_ids` 只来自 `clean_and_validate` 的返回值；未知、失效、跨项目、越界证据一律剔除。
3. 原文 PDF 是保真基准；重排缺页时只显示“不可用”，不得用相邻页、模型输出或推测文本填充。
4. 适应宽度模式（fit）下，阅读器内容区不得横向溢出；手动缩放允许横向滚动，但不得裁剪内容。
5. 打开侧聊窗口只做会话解析与历史读取，不创建 turn、不调用模型；只有用户点击“问 AI”或发送才创建 turn。
6. 关闭侧聊窗口不调用 `begin_shutdown`、不停止 sidecar、不改变主窗口会话；关闭主窗口才停止服务并关闭侧聊窗口。
7. 一个文献最多一个侧聊会话、最多一个同文献侧聊窗口；同篇复开聚焦原窗口/标签。

### 3.2 个人批注与 AI 证据白名单解耦

#### 3.2.1 数据契约

`Annotation` 表结构不变（`server/app/models.py:341-351`）：`project_id`、`document_id`、可空 `evidence_id`、`kind`、`comment`、`quote`、`locator_json`、`created_at`。新增的锚点信息全部放进 `locator_json`，不新增列、不做数据迁移：

```json
{
  "page_index": 2,
  "rects": [[0.12, 0.22, 0.48, 0.26], [0.12, 0.27, 0.44, 0.30]],
  "block_id": "blk_...",
  "evidence_ids": ["ev_..."]
}
```

- `rects` 是与 `Evidence.bbox` 相同的**页面归一化坐标**：左上角原点，`0 <= x0 < x1 <= 1`、`0 <= y0 < y1 <= 1`，按 PDF.js 页面元素的实际宽高归一化。旋转页以显示后的页面矩形为准；不做第二套坐标变换。
- `rects` 最多 64 个；客户端只提交面积大于 0 的矩形。`locator` 可省略或为空对象（旧客户端/旧数据），若提供必须是对象；`page_index` 若提供必须是非负整数（`server/app/api/v1/documents.py:138-145` 只在字段存在时校验）。`page_index` **不是所有批注的必填项**：省略表示**文档级批注**；只有 UI 的“本页批注”新建路径必须带 `page_index`。服务端不得把缺页码的批注强制放到第 0 页。
- `block_id`、`evidence_ids` 是可选提示；`evidence_id` 顶层字段只在客户端明确提交时保存。**服务端不再从 `quote` 反查证据**，不自动补 `evidence_id`，不改写 `quote`。
- `quote` 是用户选区原文：只去掉首尾空白用于空值判断与存储，内部换行、连字符、OCR 错字一律不改写、不做规范化；`comment` 是纯文本备注，可以为空。

#### 3.2.2 保存校验（服务端唯一规则）

HTTP 层保留现有字段类型/形状校验（`server/app/api/v1/documents.py:132-147`）。服务层 `create_annotation` 按下表顺序判定；**显式证据归属硬错误先于空内容校验**，不得把跨项目/跨论文证据的空内容请求变成 `VALIDATION_FAILED`。表中 `quote`/`locator` 的形状由 HTTP 层先行校验，列在此处仅为完整规则；服务层关键是证据归属先于空内容与 `kind/comment` 业务校验：

| 检查 | 结果 |
| --- | --- |
| 文档不存在，或 `document.project_id != project_id` | `404 NOT_FOUND`，不保存 |
| `evidence_id` 是空白字符串 | 按 `null` 处理，继续 |
| `evidence_id` 存在但 `project_id` 不同 | `422 EVIDENCE_CROSS_PROJECT`，不保存（越权硬错误；先于空内容/kind/comment 业务校验） |
| `evidence_id` 存在但 `document_id` 不同 | `422 EVIDENCE_OUT_OF_SCOPE`，不保存（越权硬错误；先于空内容/kind/comment 业务校验） |
| `kind` 不是 `support/refute/question/definition` | `422 VALIDATION_FAILED` |
| `comment` 不是字符串 | `422 VALIDATION_FAILED` |
| `quote` 不是字符串 | `422 VALIDATION_FAILED` |
| `locator` 存在但不是对象；或 `locator.page_index` 存在但不是非负整数 | `422 VALIDATION_FAILED` |
| `comment.strip()` 与 `quote.strip()` 都为空 | `422 VALIDATION_FAILED`（“批注内容不能为空”） |
| `locator` 省略、为空对象或没有 `page_index`，且内容非空 | 201；保存为**文档级批注**（旧客户端/旧数据契约）；不伪造第 0 页，不建立页锚点 |
| `quote` 为空、`comment` 非空、有 `page_index` | 201；保存为页级批注；UI 的“本页批注”入口要求备注 |
| `evidence_id` 指向不存在的证据行 | 保存成功，`evidence_id` 存 `null`；响应中的 `evidence_id` 为 `null`，客户端提示“证据链接已失效，批注已保存” |
| `evidence_id` 存在、同项目同论文，且 `page_index` 存在但与证据页不同 | 保存批注，`evidence_id` 存 `null`（丢回链）；避免卡片链接指向该页不可见的证据 |
| `evidence_id` 存在、同项目同论文，且 `page_index` 省略或与证据页一致 | 保存该 id，作为可选回链；**不比较 `quote` 与 `evidence.quote_raw`**；`page_index` 省略时显示为文档级批注 |
| 没有 `evidence_id` | 保存 `null`；不调用 `locate_quote`，不因命中多处/零命中报错 |

顺序约束：服务层先做文档/项目归属；显式 `evidence_id`（非空白）若指向跨项目/跨论文证据，立即 422，**最早于空内容校验**；证据行不存在只丢回链、不阻断后续校验。归属通过后才做 `kind/comment` 业务校验与 `comment/quote` 空内容校验；随后做文档级/页级与回链页判定。**`page_index` 省略时不做跨页判定**，保留显式同文档回链并显示为文档级批注。旧客户端省略 `locator`/`page_index` 的 201 契约保持不变（`server/tests/test_round14_library_review.py:29`、`server/tests/test_review_final_http_utc.py:319-323`）；`server/tests/test_refactor_http_contract.py:243-255` 的“只传跨论文 evidence_id 仍返回 422 `EVIDENCE_OUT_OF_SCOPE`”契约必须保持。

关键点：

- **不再抛出**批注路径的 `EVIDENCE_QUOTE_NOT_FOUND`。错误码本身保留在 `server/app/errors.py:28`，`locate_quote`/`require_single_hit`（`server/app/services/evidence.py:672-703`）保留给证据定位相关代码；它们不再是批注保存的一部分。
- 不做“引文与证据规范化后互相包含”的校验（删除 `userdata.py:85-93` 的分支）。
- `evidence_id` 失效时选择“保存批注、丢掉回链”，而不是“拒绝用户数据”；跨项目/跨论文仍硬拒绝，因为那是数据归属错误，不是正常的解析版本变化。
- 备注为空但选区非空是合法的“只高亮不写字”批注；页级批注在引文为空时必须有备注，否则没有任何可显示内容。

#### 3.2.3 读取与展示

- **原文视图（页级）**：每页右侧（宽容器）或页下方（窄容器）显示该页的页级批注卡片；卡片编号按页、纵向位置、创建顺序稳定排序。无 `evidence_id` 的批注不显示“基于旧解析”；有 `evidence_id` 但证据已不在当前 `currentEvidenceIds` 中时保留现有“基于旧解析”标记（`OriginalPdfViewer.tsx:525-560`）。
- **文档级批注**：`locator` 省略、为空或没有 `page_index` 的批注（含旧数据）不得渲染到第 0 页；原文/重排都在阅读器顶部的“文档级批注”区显示，卡片带“文档级”标签。`OriginalPdfViewer` 必须把这类批注从按页分组中分离，不能继续用 `locator.page_index ?? 0`；有显式证据回链时点击定位到证据页，没有则留在文档级区。
- **页面着色**：优先级为 `locator.rects` > 关联证据 `bbox` > 当前页同 `block_id` 的块 `bbox` > 不画着色。无 `page_index` 的文档级批注不参与页面着色。个人批注使用现有灰色 `.pdf-annotation-tint`，AI 证据使用现有琥珀色 `.pdf-evidence`；两种颜色不得互换。无任何几何锚点时，批注仍出现在卡片列表，不丢失。
- **卡片内容**：标签“我的批注”；有引文显示引文；有备注显示备注；有 `evidence_id` 显示“关联证据”按钮（点击定位证据高亮），不显示引用 chip、核验徽标或“已核验/未核验”。页级批注可用当前页 `currentEvidenceIds` 快速判断；文档级批注不得因证据不在当前加载页就误标旧，失效状态以证据 `state` 为准。证据已失效时，按钮只定位到批注页/证据页、不高亮，并显示“基于旧解析”。引文为空时，页级显示“本页批注”，无 `page_index` 显示“文档级批注”。
- **重排视图**：块内批注保持现有 `MarginNotes` 的行内编号；页末增加“本页其他批注”区，显示 `page_index` 匹配但 `block_id` 已不存在、或引文与当前块不匹配的批注，并标注“原文段落已重排”。顶部另有“文档级批注”区。两区都只展示已有数据，不重新匹配、不改写引文。
- **计数**：阅读器元信息里的“N 条批注”统计个人批注总数，包含文档级批注；证据数量不出现在这里。
- **定位**：文档级批注有证据回链时定位到证据所在页；无回链时滚动到文档级区；不跳第 0 页。证据不在当前已加载页时，按 `evidence_id` 读取 `GET /api/v1/evidence/{id}` 取 `page_index`/`state` 再导航；读取失败或已失效时只显示“关联证据”标签，不高亮、不跳第 0 页。
- **选择菜单**：原文视图的“加批注”不再以 `blockId/evidenceIds` 为禁用条件；只要有非空选区就可打开。跨页选区不创建批注（无法用单页锚点表达），显示一次非阻塞提示“请在同一页内选择”；同页跨块选区允许，保存多个 `rects`。
- **页级批注入口**：每页页眉/页标签提供“本页批注”按钮，打开同一个编辑卡片，必须带 `page_index`，`quote=""` 时备注必填。这样扫描页/无文本层页/OCR 页也能批注，且不需要编造引文。本设计不提供新建文档级批注的 UI；文档级批注只用于旧数据/API 客户端兼容。
- **以服务端响应为准**：批注保存成功后，本地卡片与列表必须使用响应里的 `quote/comment/locator/evidence_id` 回填；不得用请求体覆盖响应，尤其是服务端丢弃失效 `evidence_id` 时。若请求带非空 `evidence_id` 而响应为 `null`，提示“证据链接已失效，批注已保存”。
- **窄屏编辑卡片**：卡片 `max-width: min(304px, calc(100vw - 24px))`，位置同时受左右 12px 约束；在 360/430px 宽度下不得超出视口。
- **键盘**：重排视图保留 F10 / Ctrl+Shift+N 在块上打开批注菜单；原文视图的页级批注按钮可 Tab 到达；编辑卡片打开后焦点进入备注框，Escape 关闭并把焦点还给触发元素。它不是模态，不设焦点陷阱。

#### 3.2.4 重解析、合并与版本变化

- `persist_parse` 已保证不删除用户数据（`documents_persist.py:498-511`）；本设计不新增删除路径。重解析后批注行、`quote`、`comment`、`locator.rects`、`locator.page_index` 原样保留。
- 有显式 `evidence_id` 且该证据在新解析中消失时，证据行被标 `superseded`，批注仍保留；原文视图显示“基于旧解析”，重排页末“本页其他批注”仍可见。
- 没有 `evidence_id` 的批注永远不因解析版本变化而被标记失效；这正是“个人批注与证据解耦”的可观察结果。
- `block_id` 在新解析中不存在时，原文视图仍按 `page_index` 显示卡片（块 `bbox` 回退失效，不画着色）；重排视图进入“本页其他批注”。不自动把批注改挂到同文本的新块，避免错误归属。
- 合并文献时沿用现有规则：无 `evidence_id` 的批注跟随 master 文档，带 `evidence_id` 的批注留在原版本（`server/app/services/merge.py:353-365`）。本设计不改变该规则；由于不再自动回填 `evidence_id`，普通个人批注默认是“自由批注”，会跟随 master。
- `locator` 缺失/无 `page_index` 的旧批注不做迁移、不回填页码；保持文档级展示。导出不把缺失 `page_index` 改写成 0：有证据时沿用现有 evidence page 作为 `page_number`，没有则为 `null`；import 原样恢复 `locator`。
- **导出/导入的 `quote` 保真**：`annotation_entries` 的 `quote` 只取 `annotation.quote`，禁止 `annotation.quote or source.quote_raw`（`server/app/services/export_format.py:545-573`，原回填在 :567）。JSON 的空引文保持 `""`；CSV 的 `quote` 列为空（`:939-955`）；Markdown 的“正文批注”不输出 `原文：` 行（`:1226-1240`）。`import_restore` 按归档 `quote` 原样写回（`server/app/services/import_restore.py:812-823`、`:1284-1296`），空字符串保持空，绝不用证据 `quote_raw` 回填。`page_number` 仍可按证据页回退，但不得影响 `quote`；显式 `evidence_id` 回链照常导出/恢复。
- 若 `page_index` 存在且超出当前文档页数，原文视图把卡片显示在最后一页并标注“原第 N 页（页数已变化）”；重排视图放入“本页其他批注”。不删除、不静默改页码。

#### 3.2.5 隐私边界

- 批注文本只存在本地 SQLite 与用户主动导出的项目归档中；不进入检索索引、向量、`Evidence` 表、alias map、模型提示或 SSE。
- “问 AI”只把用户刚选中的原文作为用户消息的一部分发送；**不自动附带批注备注**。用户想讨论批注，需要自己复制/输入。
- 侧聊的 `scope.evidence_ids` 只包含当前选区真实命中的 active 证据 id；没有证据时传空数组，不把批注 id 或引文伪装成证据。
- 不新增遥测、日志或错误上报字段来记录批注正文；现有请求日志不包含请求体文本。

### 3.3 原文与重排同级视图

#### 3.3.1 视图模型与 URL

- 阅读器只有一个 `pageIndex`（URL `page`）和一个 `viewMode`（URL `view=original|reflow`，缺省 `original`）。
- 视图切换使用 history push（浏览器后退可回到上一个视图）；翻页使用 replace（保持现有进度保存语义）。
- `?evidence=<id>` 缺省进入原文视图并高亮证据；`?view=reflow&evidence=<id>` 进入重排并尝试按 `block_id` 定位，找不到时显示“该引用在本视图没有可定位段落”，提供“在原文中定位”按钮。定位失败不回退到错误页、不伪造段落。
- 重新打开同一 URL 必须恢复同一页、同一视图、同一证据焦点。

#### 3.3.2 原文视图（保留）

- 继续使用 `usePdfDocument`、`OriginalPdfViewer`、PDF.js 文本层、证据高亮、分页、阅读进度、NOT_PARSED 解析入口和 PDF 取消/重试/错误提示。
- 原文视图是唯一允许“未解析也能读”的视图；PDF.js 的页数以其自身 `numPages` 为准。
- 原文视图不渲染解析块正文；解析块只出现在重排视图。

#### 3.3.3 重排视图（同级，不再是 dialog）

- 重排内容放进与原文相同的阅读内容区：一个 `ReflowView`（从现有 dialog body 抽出），占据同一 flex 高度；工具栏、页眉、告警仍在上方。
- 页面按 `data-reflow-page` 分段；页码来源徽标（OCR/结构升级/增强解析/旋转校正/不可用）继续显示（`sourceBadges.ts:1-23`）。
- 不可用页只显示“该页没有可提取的文本层，请切换到原文视图。”，不显示相邻页文本、模型摘要或推测内容。`UNAVAILABLE_PAGE_MESSAGE` 与 `PAGE_SOURCE_BADGES.unavailable.title` 的“右侧原始 PDF”文案同步改为“原文视图”。
- 重排页末渲染“本页其他批注”（见 3.2.3）；附录/参考文献/出版信息的折叠区保留现有 `readingOrder` 行为。
- 表格/公式等 `pre` 使用 `white-space: pre-wrap`、`overflow-wrap: anywhere`、`max-width: 100%`；单个表格内容确实超宽时，只允许该表格外层成为可键盘滚动的局部横向滚动区（`tabindex=0` + `aria-label`），阅读器根节点和重排滚动容器不得横向溢出。
- 重排视图不是模态：没有 `::backdrop`，没有焦点陷阱，没有 Escape 关闭语义；页面滚动是唯一的纵向滚动（不与 dialog 的独立滚动叠加）。

#### 3.3.4 切换、焦点与可访问性

- 工具栏用 `role="group"` + 两个 `aria-pressed` 按钮：“原文”“重排”，组标签“阅读视图”。选中项用视觉高亮和 `aria-pressed=true` 双重表达；Tab 可到达两个按钮，Enter/Space 切换。
- 切换后焦点留在被按下的按钮上，不跳走、不进入新视图；用 `role="status"` 的隐藏文本播报“已切换到重排视图/原文视图”。
- 原文视图的 `section` 标 `aria-label="原文视图"`，重排视图标 `aria-label="重排视图"`；两者不同时存在于可访问树中（隐藏的视图用条件渲染卸载，避免屏幕阅读器读到两份正文）。
- 缩略图仍是一个真正的模态对话框：复用 `apps/web/src/components/Dialog.tsx`（`showModal`、焦点陷阱、Escape、关闭后焦点归还），标题“页面缩略图”。这是“保留可访问 dialog 行为”的落点；重排不再使用 dialog，因此不再需要 dialog 的焦点陷阱。
- 批注编辑卡片/菜单不是模态；保留 3.2.3 的焦点与 Escape 规则。

#### 3.3.5 回退与失败语义

- 原文视图永远可用（只要 PDF 可加载）；重排失败、缺页、无文本层、解析未完成时，用户都可以切回原文，且页码不变。
- `NOT_PARSED` 告警文案改为：“尚未解析：原文可读并可添加批注；解析后才能使用重排、证据与 AI 检索。”解析按钮保留。
- 重排组件抛错时，由阅读器级错误边界显示“重排视图加载失败”+“切换到原文”，不把错误页当成正文。
- PDF 加载失败时，原文视图显示现有重试；重排 view 仍可读取已解析页；两者互不阻塞。
- 页数不一致时：原文按 PDF.js 页数，重排按解析页数；共享的 `pageIndex` 取两者较大值做导航，超出某一视图的页在该视图显示“该视图没有此页/此页未解析”，不得用另一视图的内容补位。
- 缩略图只按 PDF.js `numPages` 调 `getPage`；解析页数多出的页在缩略图中显示“不可用”占位，不越界调用 PDF.js，也不伪造缩略图。

### 3.4 实际容器 fit-width 与窄屏批注

#### 3.4.1 缩放模型

- 缩放模式只有两种：`fit`（默认）与 `manual`。
- `fit`：每一页独立计算
  `scale = min(pageAvailable / pageWidth, MAX_FIT_PAGE_WIDTH / pageWidth)`，
  其中 `available` 是阅读内容区**内容盒**宽度减去内边距（用 `ResizeObserver` 测实际容器，不用 `window.innerWidth`）；该页有批注且并排时 `pageAvailable = available - 266`，否则 `pageAvailable = available`；`MAX_FIT_PAGE_WIDTH = 1100`。fit 不设 0.5 下限；允许小于 0.5，保证页面一定落在容器内。
- `manual`：沿用 50%–300% 的全局缩放；所有页共用同一 scale；允许横向滚动，但不得裁剪。手动缩放不被窗口 resize、批注加载或视图切换自动覆盖。
- 工具栏显示“适应宽度”切换按钮（`aria-pressed`）与只读百分比；fit 模式下隐藏/禁用 50%–300% 滑块，避免 `fit<0.5` 时 range 控件把显示值钳回 0.5。切到 manual 后才显示滑块；manual 模式用“适应宽度”按钮恢复 fit。
- 计算使用 `Math.floor(available * 1000 / pageWidth) / 1000` 级别的向下取整，避免亚像素把页面推到容器外；验收允许 1px 误差。
- 页面占位符使用同一页的 fit 比例；未取到页面尺寸时用 `width:100%; aspect-ratio:3/4` 占位，不产生横向溢出。

#### 3.4.2 批注栏规则

- 批注栏外层宽度统一为 `266px`（244px 卡片 + 22px 间距），只保留一个来源：CSS 变量 `--reader-gutter-width: 266px`，JS 读取该变量；禁止再在 TS 与 CSS 各写一份。
- 是否并排只看**当前页**：`available - 266 >= 480` 且该页有批注 → 并排；否则该页批注下移。`MIN_SIDE_BY_SIDE_PAGE_PX = 480` 是固定设计常量，不随 viewport 断点变化。
- 并排时页面宽度 = `available - 266`；批注栏在页面右侧，顶部对齐。下移时页面宽度 = `available`（受 `MAX_FIT_PAGE_WIDTH` 限制），批注栏在页面下方，宽度 100%，不保留左侧连接线/负边距装饰。
- 禁止再用 `@media (max-width: 1180px)` 决定批注是否并排；viewport 媒体查询只用于工具栏换行、整体页面留白等与容器无关的样式。容器变化由 `ResizeObserver` 驱动。
- 每页独立判断：第 1 页 A4 与第 2 页 A3 横版可以一个并排、一个下移，互不影响。

#### 3.4.3 布局与溢出

- 删除阅读器内的 368/468px 侧聊面板（`.reader-side`、`is-side-wide`、`is-side-closed`）；`.reader-layout` 变成单列 `minmax(0,1fr)`，不再为侧聊预留宽度。缩略图改为模态对话框，不占布局宽度；侧聊改为独立窗口/标签。原内嵌侧栏的“解释/追问/比较”快捷片随面板删除：“问 AI”仍发送解释问题，追问/比较在侧聊窗口的 Composer 与文献级 starters 完成。
- 页面行不再使用 `max-width:100%` 限制一个内部固定宽度的 flex 行；fit 模式下行的宽度由页面 + 批注栏精确合成，`margin:0 auto` 居中。manual 模式下允许行超宽，由 `.reader-viewer` 的 `overflow:auto` 提供横向滚动。
- `.reader-viewer` / 重排滚动容器保留 `overflow:auto`；禁止在它们或 `.reader-layout`、`.reader-content` 上新增 `overflow:hidden`/`overflow:clip` 来“通过”验收。页面画布自身的圆角裁剪（`.pdf-page { overflow:hidden }`）只裁装饰，不裁页面内容。
- 工具栏在 ≤1200px 允许换行/纵向堆叠，使用 `flex-wrap`、`min-width:0`；任何控件不得把工具栏撑出横向滚动。
- 重排视图不使用 dialog 的 `max-height + overflow:auto` 内层滚动；它与原文一样占据阅读内容区的唯一纵向滚动。
- 窄屏（≤720px）阅读器内边距降为 8px；批注卡片宽度 100%；编辑卡片按 3.2.3 限制宽度。

#### 3.4.4 尺寸验收表（适应宽度模式）

下表是设计期望，不是当前实现结果。1024/1440/1920 按桌面侧栏 296px（56 + 240）、阅读器内边距 56px 估算；760 按 shell 的 ≤960 侧栏 272px（56 + 216）、阅读器内边距 56px；430 按 shell 折叠、阅读器内边距 16px。E2E 以实测宽度为准，但“并排/下移”的结论和 `scrollWidth - clientWidth <= 1` 的阈值不变。

| viewport | 阅读可用宽度（估） | 无批注 fit：A4 纵版 / A3 横版 | 有批注时页面宽度 | 结论 |
| --- | --- | --- | --- | --- |
| 1024×768 | 672px | 1.129（672px）/ 0.564（672px） | 672px | `672-266=406 < 480` → 下移 |
| 1440×900 | 1088px | 1.829（1088px）/ 0.914（1088px） | 822px | `1088-266=822 >= 480` → 并排 |
| 1920×1080 | 1568px | 1.849（1100px 上限）/ 0.924（1100px 上限） | 1100px | 1100 + 266 = 1366 < 1568 → 并排 |
| 760×900（浏览器） | 约 432px | 0.726（432px）/ 0.363（432px） | 432px | `432-266=166 < 480` → 下移 |
| 430×900（浏览器） | 约 414px | 0.696（414px）/ 0.348（414px） | 414px | 下移 |
| 360×640（侧聊窗口） | 约 328px | — | — | 侧聊单列，无横向溢出 |

## 4. 独立侧聊窗口与会话

### 4.1 入口与窗口

- 阅读器工具栏新增“侧聊”按钮（消息图标，`aria-label="打开侧聊窗口"`）。按钮只负责打开/聚焦，不发送消息、不创建 turn。
- **桌面端**：`hasTauriBridge()` 为真时调用新命令 `open_side_chat_window(document_id)`。命令同步执行在主线程：
  - 校验 `document_id` 匹配 `^[A-Za-z0-9_-]{1,64}$`，否则拒绝；
  - label 固定为 `side-chat-{document_id}`；
  - 已存在同 label 窗口则 `show()` + `set_focus()` + `unminimize()`，不重建、不重载；WebView 内存中的未提交草稿保留。新建窗口不承诺未提交草稿，持久历史按 `document_id` 恢复。
  - 否则用 `WebviewWindowBuilder` 创建 420×760（最小 360×480）窗口，加载 `WebviewUrl::App("index.html")`，通过 `initialization_script` 注入 `window.__COSCIENCE_SIDE_CHAT__ = { documentId }`，标题“CoScience 侧聊”。
  - 用 `serde_json` 编码注入值；不把 `document_id` 直接拼进脚本字符串。
- **浏览器端**：不使用 `popup/width/height` features，也不使用命名 target 作为复用机制；每次需要新开时用 `window.open(url, "_blank")` 打开独立标签。命名 target 会在已有命名上下文时把该上下文导航到非空 URL，可能重载并覆盖未提交草稿，因此禁用。`url = location.origin + "/?side-chat=1&document=" + encodeURIComponent(documentId)`，URL 不含引文、备注、token 或会话 id。
  - 主阅读器维护应用级/模块级 `Map<documentId, Window>` 句柄（放在 `PdfPage` 卸载后仍存活的单例，不放在组件局部 state）。点击“侧聊”时：句柄存在且 `!handle.closed` → 只调用 `handle.focus()`，不再调用 `window.open`、不导航/不重载；侧标签内存里的未提交草稿保留。句柄不存在或 `closed` → 用 `window.open(url, "_blank")` 新开标签并保存返回的句柄。
  - 句柄丢失（主窗口刷新/关闭后重开、浏览器未返回句柄）时按 `_blank` 新开；**不承诺恢复未提交草稿**；持久历史仍按 `document_id` 从服务端恢复。句柄存活时不因“同篇复开”而 Reload。
  - 若浏览器拒绝或忽略 `handle.focus()`，不重新调用 `window.open` 非空 URL；保持现有标签不变，提示用户手动切换到已打开的侧聊标签。
  - `window.open` 返回 `null`（被拦截）时，显示可点击的“在新标签打开侧聊”链接：`target="_blank" rel="noopener noreferrer"`。该链接不保存句柄，后续点击可能再开新标签；同样不承诺未提交草稿；不退回主对话内嵌侧聊。
  - 工具栏“侧聊”是同步打开，不经过 await；主窗口“问 AI”在 POST turn 之后打开，浏览器可能因用户手势已过期而拦截，此时按 D10 显示链接。问题已持久化到侧聊会话，链接打开后仍能看到，不丢。
  - 成功拿到 `win` 后设置 `win.opener = null`，避免反向 tabnabbing；这不会使父窗口保存的句柄失效，`win.closed`/`win.focus()` 仍可用。
- 侧聊窗口不渲染 `AppShell`、主侧栏、项目导航或阅读器；只渲染标题栏（文献标题 + 关闭）、Thread、Composer、Toast。窗口关闭使用 Tauri `getCurrentWindow().close()`（桌面）或 `window.close()`（浏览器）。
- 窗口/标签尺寸变化不改变主窗口布局；主窗口侧栏展开/收起也不影响已打开的侧聊窗口。

### 4.2 按文献绑定的独立会话

当前 `Conversation` 有 `project_id`、`scope_json`、标题与父子关系，但没有文档绑定（`server/app/models.py:288-297`），无法区分“主对话”和“某文献侧聊”。新增一个可空、唯一的 `document_id`：

```text
conversations.document_id  VARCHAR(40) NULL
  FK -> documents.id
  UNIQUE INDEX ux_conversations_document_id
```

- 迁移 `server/alembic/versions/0009_side_chat_conversations.py`（`down_revision = "0008_add_block_type"`）：只加列、加 FK、加唯一索引，不回填。SQLite 允许多个 NULL，所以所有既有主会话保持 `document_id=NULL`。
- 既有主会话、分支、消息、导出全部不受影响；`document_id=NULL` 即“主对话”。
- `get_or_create_conversation` 和 `GET /conversations` 都必须过滤 `document_id IS NULL`：主对话列表和主会话恢复永远看不到侧聊（`chat.py:43-59`；`conversations.py:30-48`）。
- `create_branch` 继承 `document_id` 会违反唯一索引；因此对 `document_id != NULL` 的父会话拒绝分支，返回 `409 CONFLICT`（`CONFLICT` 在 `server/app/errors.py:45` 固定映射 409，不得改成 422）。侧聊窗口不提供分支入口；直接调用 `POST /conversations` 带侧聊 `parent_id` 也在 API 层拒绝，不创建分支、不改父会话/消息。
- 合并文献沿用软删除：被合并文档的侧聊仍指向原文档，不迁移到 master；原文档恢复后侧聊仍可打开。这是“侧聊随文档版本”的明确规则，不把多个版本的侧聊拼成一条。
- 导出/导入保留侧聊：`conversations_entries` 增加可空 `document_id`（`export_format.py:409-420`），`import_restore` 校验它属于归档文档集合后恢复（`import_restore.py:530-556`、`:1250-1263`）。未知文档 id、或同一归档内同一 `document_id` 出现两条侧聊，都使归档校验失败，不静默降级成主对话，避免恢复后污染主列表或违反唯一索引。
- 导出只包含 `document_id` 属于本次归档 active `document_ids` 的侧聊；该会话及其消息/消息证据链接一并排除，被合并/软删除文档的侧聊留在本地 DB，不进入归档，避免归档出现“会话引用了未导出文档”或孤儿消息的失败。这与现有导出只带 active 文档（`export_collect.py:630-637`）一致；隐藏文档的侧聊不因导出被删除，恢复文档后仍可打开。
- OpenAPI 与前端类型重新生成（`python3 scripts/gen_openapi.py`、`corepack pnpm --dir apps/web gen:api`），不手改 `apps/web/src/api/schema.ts`。

### 4.3 会话解析接口

新增：

```http
POST /api/v1/documents/{document_id}/side-conversation
```

- 无请求体；幂等。文档不存在或 `deleted_at != NULL` → `404 NOT_FOUND`。
- 查找 `Conversation.document_id == document_id`；存在则返回；不存在则创建：
  - `project_id = document.project_id`
  - `document_id = document.id`
  - `title = "侧聊 · " + (paper_no or title 前 30 字)`
  - `scope_json = {"project_id": ..., "kind": "reader_side_chat"}`
- 成功返回 `200 {id, project_id, document_id, title, created}`；`created=false` 表示复用。唯一索引冲突时回滚并重查一次，保证并发打开同一文献返回同一会话。
- 该接口只写会话行，不创建 turn、不调用模型、不读取 PDF、不触发解析。
- 侧聊的每个 turn 仍走现有 `POST /conversations/{id}/turns`，项目归属与 scope 校验保持（`chat.py:396-430`）。**不强制把检索范围缩到该文献**：现有“对照项目内其他论文”的提问需要项目级检索；本设计只把“历史”绑定到文献，不改变检索范围。若用户显式在问题里写 P 编号，`chat_scope` 仍按现有规则处理。

### 4.4 会话隔离

`ChatProvider` 增加显式 `session` 描述，而不是继续从全局 localStorage 推断：

```ts
type ChatSession =
  | { kind: "main" }
  | { kind: "side"; documentId: string };
```

- `main`：保持现有全部行为（列表、localStorage、newTask、branch、open、历史分页、SSE/轮询）。
- `side`：
  - 挂载时只调用 `POST /documents/{documentId}/side-conversation`，然后按返回的 conversation id 加载消息；**不调用** `GET /conversations`，不读取/写入 `coscience.conversationId`，不读取主会话 `projectId`。
  - `ask` 永远发到该 id；即使 `projectId` 与当前不同也不新建会话，不调用 `POST /conversations`。
  - 不提供 `newTask`、`branch`、`open` 的 UI；Thread 不传 `onBranch`。`stop`、`loadOlder`、`applyEvent`、`refresh` 保留。
  - 侧聊窗口不承载阅读器路由：Thread 里的证据 chip/引用回链只显示引用文本与页码，不渲染指向 `/p/.../pdf/...` 的导航；点击不得把侧聊标签/窗口导航走。需要看原文时回到主窗口操作。
  - 消息查询开启 `refetchOnWindowFocus: true`（仅侧聊），用于主窗口“问 AI”后聚焦侧聊时拉取新消息；同一 focus 还刷新 `GET /conversations/{id}/turns?status=running`，恢复 `activeTurn` 与停止按钮。主查询保持现有全局 `refetchOnWindowFocus: false`。
  - 侧聊窗口的 QueryClient 独立于主窗口（独立 WebView/标签天然如此）；不共享 React Query 缓存。
- `App` 在渲染前解析入口：
  - 原生：读 `window.__COSCIENCE_SIDE_CHAT__`；
  - 浏览器：读 `location.search` 的 `side-chat=1&document=...`；
  - 有侧聊入口 → 只渲染 `SideChatWindow`（自带 `ChatProvider session={{ kind: "side", documentId }}`），不挂载主 `ChatProvider`/`AppShell`；
  - 无入口 → 保持现有主树。
- 主窗口的“问 AI”不再调用主 `useChat().ask`，而是用独立的 `askSideConversation` 辅助：
  1. `POST /documents/{id}/side-conversation`；
  2. `GET /conversations/{id}/turns?status=running`，有运行中的 turn 则只聚焦侧聊窗口并提示“侧聊正在回答”；该检查失败时同样只聚焦并提示，不盲目再发一条；
  3. 否则 `POST /conversations/{id}/turns`，带用户问题、`project_id`、`scope`；
  4. 打开/聚焦侧聊窗口；侧聊窗口聚焦后按 4.4 的 `refetchOnWindowFocus` 拉取。
  主窗口不改变自己的会话、不显示侧聊答案；问题已持久化，侧聊窗口打开失败也不会丢。发送成功后清空选区菜单与草稿；发送失败保留选区与草稿。

### 4.5 打开、关闭与“问 AI”的语义

| 动作 | 是否创建 turn | 是否调用模型 | 对主窗口/主会话 | 对 sidecar/进程 |
| --- | --- | --- | --- | --- |
| 点击工具栏“侧聊” | 否 | 否 | 无影响 | 无影响 |
| 侧聊窗口加载历史 | 否 | 否 | 无影响 | 无影响 |
| 主窗口选中文本点“问 AI” | 是（发到侧聊会话） | 是（正常问答） | 不切换主会话、不写主 localStorage | 无影响 |
| 侧聊窗口点“发送” | 是（该会话） | 是 | 无影响 | 无影响 |
| 关闭侧聊窗口 | 否 | 否 | 主窗口/主会话不变 | **不停止 sidecar、不触发 begin_shutdown** |
| 关闭主窗口 | — | — | 应用退出 | 先关闭所有侧聊窗口，再 `begin_shutdown` 停止 sidecar/AI runtime |

- 关闭侧聊窗口不取消正在生成的侧聊 turn：服务端 turn 继续，消息持久化；重开窗口恢复消息与运行状态，用户可用停止按钮显式取消。这样关闭窗口不会丢答案，也不会把“关窗”误当成“停止主程序”。
- 打开侧聊窗口时若已有运行中的 turn，侧聊窗口只恢复状态，不新建 turn；这与“打开不调模型”一致。
- 侧聊窗口不提供“新建对话”/“分支”；一个文献一个持久侧聊。这是为了满足“同篇复开恢复同一历史”，避免再引入第二套会话选择器。需要全新上下文时使用主对话；本设计不提供侧聊清空或多侧聊。

### 4.6 窗口生命周期（桌面）

`apps/desktop/src-tauri/src/lib.rs`：

- 抽出纯函数供单元测试：

```rust
enum CloseAction { ShutdownMain, CloseSideOnly, Ignore }
fn close_action(label: &str) -> CloseAction
```

- `on_window_event` 只在 `close_action(label) == ShutdownMain` 时：
  1. 关闭所有 label 以 `side-chat-` 开头的窗口；
  2. 调用 `begin_shutdown(&state)`；
  3. 允许主窗口继续默认关闭。
- `side-chat-*` 的 `CloseRequested` 返回 `CloseSideOnly`：不取 `AppState`、不调用 `begin_shutdown`、不阻止默认关闭。
- `RunEvent::ExitRequested | Exit` 继续调用 `begin_shutdown`（`lib.rs:2743-2750`），保证 Cmd+Q/系统退出仍停 sidecar。
- `open_side_chat_window` 注册进 `invoke_handler`（`lib.rs:2729-2740`）；单实例插件仍只聚焦 `main`（`lib.rs:2629-2638`），不重开侧聊。
- Rust 单元测试至少覆盖：
  - `close_action("main") == ShutdownMain`；
  - `close_action("side-chat-doc_...") == CloseSideOnly`；
  - `close_action("other") == Ignore`；
  - 抽出 `handle_close(label, &state)` 并测试：对 `side-chat-*` 调用后 `shutting_down` 仍为 `false`，`stop_children` 未被调用；对 `main` 调用后 `shutting_down` 为 `true`。

### 4.7 隐私与 URL

- 侧聊 URL/初始化脚本只含 `document_id`，不含 `project_id`、会话 id、引文、备注、选区、token 或 handshake。项目由服务端从文档派生。
- 桌面端 token 由 `get_bootstrap_config` 注入到 WebView 内存，不写 URL/localStorage/日志；侧聊 WebView 复用同一注入路径，不新增持久化。
- 浏览器端侧聊标签同源，走 Vite/serve 代理；不新增网络目标。
- 侧聊会话不出现在主对话列表，但属于项目数据：项目导出包含它（4.2）；用户主动导出时才离开本机。
- 侧聊消息与批注一样不进入日志正文；错误上报只带 trace id/错误码。

### 4.8 错误与空状态

| 场景 | 行为 |
| --- | --- |
| 侧聊入口缺少 `document_id`，或原生初始化脚本未注入 | 显示“侧聊配置缺少文献”+ 关闭；不回退主界面/主对话（原生可通过窗口 label `side-chat-*` 检测） |
| 侧聊接口 404（文档不存在/已删除） | 侧聊窗口显示“无法打开该文献侧聊”+ 关闭；不回退主对话 |
| 侧聊接口 422/500 | 显示错误与重试；不创建主会话、不调用模型 |
| 直接 API 对侧聊会话做分支 | `409 CONFLICT`；不创建分支；父会话与消息不变 |
| 本地服务未就绪 | 复用 `SidecarBanner` 的启动/重试提示；侧聊接口在 ready 前不调用 |
| 侧聊没有消息 | 显示空状态与文献级 starters（总结这篇文献、研究方法、对照项目其他论文）；不自动发送 |
| 侧聊 turn 失败/取消 | 复用现有 Thread 错误/取消展示；不生成替代答案 |
| 弹窗被浏览器拦截 | 显示“在新标签打开侧聊”链接；已发送的问题仍在会话中 |
| 浏览器标签不是由脚本打开、`window.close()` 被拒 | 保持页面并提示“请手动关闭此标签页”；不调用任何停止/退出逻辑 |
| 原窗口已存在 | `show` + 聚焦 + `unminimize`；不重载、不覆盖未发送草稿 |
| 关闭侧聊时正在回答 | 窗口关闭，turn 继续；重开恢复；不停止 sidecar |
| 主窗口关闭 | 关闭所有侧聊窗口，再停止 sidecar/AI runtime；应用退出 |

## 5. 缺页、OCR 与错误语义

| 场景 | 原文视图 | 重排视图 | 侧聊 | 批注 |
| --- | --- | --- | --- | --- |
| 未解析（NOT_PARSED） | PDF.js 正常渲染，可读、可选、可批注 | 显示“尚未解析”+ 解析按钮；不显示推测正文 | 可打开；检索不到证据时按现有“没有可检索文献/证据”路径回答，不编造 | 可保存；无证据回链 |
| 页面无文本层（unavailable） | PDF 页面图像正常显示；选区不可用 | 显示“该页没有可提取的文本层，请切换到原文视图”；不借用相邻页 | 不直接读页面；没有证据时明确说没有可用证据 | 页级批注可保存；引文为空 |
| OCR 页 | PDF.js 文本层若存在则可选；原文视图不额外宣称 OCR 来源 | 显示 OCR 徽标与识别文本；不自动纠错、不伪装成原文 | 引用 OCR 证据时仍走证据白名单；现有核验提示不变 | 保存用户看到的 OCR 文本，不改写 |
| 解析页缺失/页数不一致 | 按 PDF.js 页数显示；该页可读 | 该页显示“此页未解析”；不复制上一页/下一页 | 不把缺页内容加入上下文 | 页级批注仍可保存 |
| PDF 加载失败 | 显示现有错误 + 重试；重排仍可读已解析页 | 正常 | 正常 | 页级批注仍可保存 |
| 重排组件异常 | 原文可用 | 错误边界 + “切换到原文” | 正常 | 正常 |
| 页面读取 404/500 | 原文可用；显示页错误 | 显示错误 + 重试 + “查看原文” | 正常 | 页级批注仍可保存（不依赖页文本） |
| 批注保存 422（内容为空/类型错/越权证据） | 保留草稿与选区；显示错误 | 保留草稿；显示错误 | — | 不写入 |
| 批注保存时证据链接失效 | 保存成功，提示“证据链接已失效，批注已保存” | 同左 | — | `evidence_id=null`，其余保留 |
| 批注保存成功但引文与证据不一致 | 保存成功；显示用户引文；关联证据可点击 | 同左 | — | 不报错、不改写 |

底线：任何视图都不得用“看起来合理”的文本填补缺页、OCR 失败或解析失败；错误状态必须可见、可重试、可切回原文。

## 6. 兼容、迁移与行为变化

### 6.1 数据库与 API

- `0009_side_chat_conversations` 只加 `conversations.document_id`（可空、FK、唯一索引），不回填、不删除。旧版本代码忽略该列；回滚代码不会丢数据，但回滚迁移会丢侧聊绑定，不作为支持路径。
- 新接口 `POST /documents/{id}/side-conversation`；会话响应新增可空 `document_id`；主列表/主会话查询过滤 `document_id IS NULL`。
- 批注 API 请求/响应结构不变（`locator` 仍是 JSON 对象）；`locator` 可省略，省略或无 `page_index` 表示文档级批注，不新增 `page_index` 必填。`EVIDENCE_QUOTE_NOT_FOUND` 错误码保留，但不再由批注保存抛出。`server/tests/test_round14_library_review.py:29` 与 `server/tests/test_review_final_http_utc.py:319-323` 的“省略 locator 仍 201”契约必须保持。
- 导出/导入 `quote` 保真：JSON/CSV/Markdown 的个人批注 `quote` 原样输出，空字符串不得用 `source.quote_raw` 补齐；import 原样写回空字符串。`page_number` 可按证据页回退，但 `quote` 与 `evidence_id` 分离。
- 侧聊会话分支拒绝固定为 `409 CONFLICT`（与 `server/app/errors.py:45` 一致），不新增/修改全局错误映射。
- 导出/导入会话条目新增可空 `document_id`；旧归档没有该字段时按主会话恢复（保持旧行为），新归档按文档绑定恢复。
- 重新生成 OpenAPI 与 `apps/web/src/api/schema.ts`；生成物不手改。

### 6.2 行为变化清单

| 场景 | 旧行为 | 新行为 |
| --- | --- | --- |
| 无 `evidence_id`、引文在解析文本中定位不到 | 422 | 201，`evidence_id=null` |
| 有 `evidence_id`、引文与证据原文不一致 | 422 | 201，保留用户引文与显式回链 |
| 有 `evidence_id` 但证据行已不存在 | 409 | 201，`evidence_id=null` + 客户端提示 |
| 跨项目/跨论文证据 + 空 `comment/quote` | 422 归属错误（现状） | 422 归属错误（先于空内容；不得变成 `VALIDATION_FAILED`） |
| 备注为空、选区非空 | UI 禁用保存 | 201，只存引文 |
| 省略 `locator` 或无 `page_index` 的文档级批注 | 201（现状） | 201；文档级展示，不伪造第 0 页；不迁移 |
| `page_index` 缺省 + 显式同文档证据（引文一致时） | 201（现状不校验页） | 201；保留回链；不做跨页判定 |
| 有 `page_index` 且与证据页不同（引文一致时） | 201（现状不校验页） | 201；`evidence_id=null`（丢回链） |
| 空引文 + 显式同文档证据的导出/导入 | 导出用 `evidence.quote_raw` 回填 `quote` | 导出/导入 `quote=""` 原样；`evidence_id` 回链保留；不用证据原文补齐 |
| 侧聊会话分支 | 无（新增） | `409 CONFLICT`；不创建分支；父会话/消息不变 |
| 选区无 `blockId`/`evidenceIds` | UI 禁用“加批注” | 可保存；页级锚点/rects |
| 重排 | 模态 dialog，Escape 关闭 | 同级视图，URL `view=reflow`，无焦点陷阱 |
| 阅读器侧聊 | 内嵌，复用主会话/localStorage | 独立窗口/标签，独立会话，不碰主会话 |
| 关闭任意窗口 | 停止 sidecar | 只有关闭 `main` 才停止；关闭 `side-chat-*` 只关窗口 |
| 批注栏并排判断 | 第 1 页 + viewport 断点 | 当前页 + 实际容器 + 480px 规则 |

### 6.3 需要改写的既有测试（不是删除覆盖）

除下列重点外，实施时用 `rg 'reader-side|reflowOpen|onFitWidth|coscience.conversationId'` 全量排查受影响测试；任何依赖旧 dialog、内嵌侧栏或主会话 localStorage 的断言都必须改写为新契约，不得静默删除或只改快照。

- **必须保持、不得改写**：`server/tests/test_round14_library_review.py:29` 与 `server/tests/test_review_final_http_utc.py:319-323` 均断言省略 `locator` 的合法批注返回 201；新契约继续 201（文档级批注）。`server/tests/test_refactor_http_contract.py:243-255` 只传跨论文 `evidence_id`、无 `comment/quote`，仍必须返回 422 `EVIDENCE_OUT_OF_SCOPE`——显式证据归属硬错误先于空内容，不得改成 `VALIDATION_FAILED`。
- **新增测试**：省略 `page_index` + 显式同文档 `evidence_id` 返回 201 且保留回链、显示文档级；`page_index` 缺省时跨页判定不执行；有 `page_index` 且与证据页不同才丢回链；文档级批注不出现在第 0 页。
- **导出/round-trip 契约同步**：`server/tests/test_export07_complete_data.py:185-193` 的 fixture 批注省略 `quote`、显式 `evidence_id`；把 `:446`（JSON）与 `:531`（CSV）的 `quote` 断言从证据原文改为 `""`，并在 Markdown 用例（`:455-472`）断言“正文批注”段落不输出该证据的 `原文：`。`server/tests/test_restore07_export_roundtrip.py:103-107` 增加 `annotation.quote == ""`，保留 `evidence_id`/`comment`/`locator` 断言。新增 A14/A15 往返：JSON/CSV/Markdown 导出、导入后 `quote=""`、`evidence_id` 回链、文档级/页级属性均保持。不得删除或跳过上述测试规避契约。
- `server/tests/test_userdata_and_exports.py:184-199`：同一测试的前半段从“只传匹配引文会自动得到 `evidence_id`”改为“不传 `evidence_id` 时恒为 `null`（不自动反查）；显式传 `evidence_id` 时才保留回链”；后半段从“改写引文必须 422”改为“改写引文 201、`evidence_id=null`、列表可见”。保留“重解析后仍在”的断言（`:28-44`）。
- `server/tests/test_regressions_round4.py:170-185`：从“引文不一致 422”改为“不一致仍 201，显式 `evidence_id` 保留，用户引文不被改写”；跨项目/跨论文仍 422。
- `apps/web/e2e/continuous-reader.spec.ts:132-151`：从 dialog/Escape/焦点归还改为 `aria-pressed` 视图切换、URL、页码保持、无 dialog。
- `apps/web/e2e/continuous-reader.spec.ts:154-223`：移除“侧聊加宽重算 fit”场景（内嵌侧聊已删除），改写为缩略图对话框与独立侧聊标签的 fit/隔离场景；1024 批注布局断言保留并扩展到横版页。
- `apps/web/tests/original-viewer.test.tsx:91-123`：`onFitWidth` 单值契约改为每页 fit/缩放模式；新增横版页、`fit<0.5`、批注栏下移的断言。
- `apps/web/tests/margin-notes.test.tsx:56-78`：新增两组保存用例——重排内保存（`locator` 无 `rects`）与原文保存（`locator` 带 `rects`）；两组都覆盖空备注和无证据命中，确认不因证据缺失禁用保存。

### 6.4 明确不改变

- `persist_parse` 的“user data untouched”、证据 superseded、版本化页/块。
- `clean_and_validate`、alias map、`EVIDENCE_STALE/CROSS_PROJECT/OUT_OF_SCOPE` 对 AI 引用的处理。
- 检索/RRF/向量/阅读顺序/OCR 策略/保真门禁/golden。
- 主对话、AgentDrawer、首页、项目侧栏、矩阵、材料、导出检查。
- 批注 kind 闭集、批注表结构、`locator` 作为 JSON 的存储方式。
- 除 §3.2.4/§6.1 明列的批注 `quote` 取值外，导出格式的其他字段、`page_number` 的证据页回退与导出检查逻辑不变；空引文不再回填证据原文是本节唯一例外。

## 7. 可验收场景

约定：每条场景都必须在 `main=60146f9` 之后的新分支上可重复执行；涉及 UI 的用 Playwright/Testing Library，涉及 API 的用后端 pytest，涉及原生窗口的用 Rust 单测 + 真实安装 QA。所有断言都要有可见证据（报告、截图或 JSON），不以“手工看起来可以”代替。

### 7.1 个人批注（A）

| ID | Given | When | Then |
| --- | --- | --- | --- |
| A1 | 已解析文献、当前页有证据 | 在原文视图选中一段与证据 `quote_raw` **不一致**的文字，提交 `evidence_id=ev`、`quote=用户选区` | 201；`quote` 除首尾空白外与用户选区逐字一致；`evidence_id=ev`；列表可见；证据高亮仍可定位；不抛 `EVIDENCE_QUOTE_NOT_FOUND` |
| A2 | 同上 | 选中一段**没有证据命中**的文字，不传 `evidence_id` | 201；`evidence_id=null`；`locator.rects` 保存；原文页有灰色批注着色/编号；不因无 block 被禁用 |
| A3 | 同上 | 选中文字、备注留空、保存 | 201；`comment=""`；卡片只显示引文；列表/重解析后仍在 |
| A4 | 同上 | 在扫描页/无文本层页点击“本页批注”，只写备注 | 201；`quote=""`；`locator.page_index` 正确；卡片显示“本页批注”；不生成假引文 |
| A5 | 同一文献重解析前已存在 A1–A4、A13–A15 的批注 | 触发 `POST /documents/{id}/reprocess {stage:"parse"}` 并等待 complete | 所有批注 id/quote/comment/rects/page_index（若有）全部保留；文档级批注仍为文档级；无 `evidence_id` 的批注不被标“基于旧解析”；有旧证据的批注仍显示且可读 |
| A6 | 批注引文在解析文本中命中多处/零命中 | 不传 `evidence_id` 保存 | 201；`evidence_id=null`；不返回 422；不自动挑一个证据 |
| A7 | 提交不存在/已删除的 `evidence_id` | 保存 | 201；响应 `evidence_id=null`；UI 提示链接失效；批注正文保留 |
| A8 | 只传另一个项目/另一篇论文的 `evidence_id`，`comment/quote` 均为空 | 保存 | 422 `EVIDENCE_CROSS_PROJECT` 或 `EVIDENCE_OUT_OF_SCOPE`，**不是** `VALIDATION_FAILED`；归属硬错误先于空内容；不写入；项目/文档/既有批注/证据行不变（父数据不变）；草稿保留；覆盖 `test_refactor_http_contract.py:243-255` |
| A9 | 同时保持 AI 引用路径可用 | 让模型输出未知/失效/跨项目证据别名 | `clean_and_validate` 仍剔除；回答不生成引用 chip；与 A1–A8 的“批注可保存”互不影响 |
| A10 | 跨页选区 | 在原文视图跨两页拖选 | 不创建批注；显示“请在同一页内选择”；不产生半条/错误页批注 |
| A11 | 选区文字恰好等于某条证据原文 | 不传 `evidence_id` 保存 | 201；`evidence_id=null`（不自动反查）；只有显式传 `evidence_id` 的场景才建立回链（与 A1 对照） |
| A12 | 提交同文档另一页的 `evidence_id`，`locator.page_index` 为当前页 | 保存 | 201；`evidence_id=null`；批注保留在当前页；不把证据错误挂到当前页 |
| A13 | 旧客户端/旧数据创建不带 `locator` 的批注（`comment` 非空） | `POST /documents/{id}/annotations`，body 不含 `locator` | 201；`locator={}`；显示为“文档级批注”，不在第 0 页；列表/导出/导入保留；与 `test_round14_library_review`/`test_review_final_http_utc` 的 201 契约一致 |
| A14 | 省略 `page_index`、`quote=""`，但显式提交同文档 `evidence_id` | 保存 → 分别导出 JSON/CSV/Markdown → 导入新工作区 | 201；`evidence_id` 保留；卡片显示“文档级批注”+“关联证据”；导出 `quote=""`（JSON `""`、CSV 空列、Markdown 无 `原文：` 行）；导入后 `quote=""`、`evidence_id` 与文档级 `locator`（无 page）保留；绝不用证据 `quote_raw` 回填 |
| A15 | `quote=""`、有 `page_index`、显式同页 `evidence_id` | 保存 → 导出/导入 | 201；页级批注；导出/导入 `quote=""`、`evidence_id` 与 `locator.page_index` 保留；Markdown 不输出 `原文：`；回链不因空引文被丢弃或补齐 |

### 7.2 原文/重排视图（B）

| ID | Given | When | Then |
| --- | --- | --- | --- |
| B1 | 已解析文献 | 点“重排” | 同一内容区只显示重排（原文条件卸载，切回时恢复）；URL `view=reflow`；无 `<dialog>`/backdrop/模态遮罩；按钮 `aria-pressed=true` |
| B2 | 重排在 `page=5` | 切回“原文” | 原文滚动到第 6 页（0-based 5）；URL 保留 `page=5`；再切回重排仍在第 6 页 |
| B3 | 重排视图 | 滚动到第 8 页 | URL `page=7`（replace）；进度保存仍触发；切回原文定位第 8 页 |
| B4 | 重排视图 | 按 Escape | 不发生关闭/焦点陷阱；视图保持；无 dialog 语义 |
| B5 | `?view=reflow&evidence=<有 block 的证据>` | 打开 | 重排定位到对应块并高亮；`?view=reflow&evidence=<无 block 的证据>` 显示“本视图无法定位”+“在原文中定位”按钮，点击切原文并高亮 |
| B6 | 无文本层/缺页 | 在重排视图滚动到该页 | 只显示不可用提示；不出现相邻页/模型生成正文；提供“切换到原文” |
| B7 | 未解析文献 | 打开阅读器 | 原文正常渲染、可批注；“尚未解析”只提示重排/证据/AI 需要解析；重排显示解析入口 |
| B8 | 430px 宽打开缩略图 | 打开/关闭缩略图对话框 | 无横向溢出；`showModal` 焦点陷阱；Escape 关闭；焦点回到触发按钮；选择页后关闭并在当前视图定位 |

### 7.3 fit-width 与窄屏批注（C）

混合尺寸 PDF 由 `server/tests/fixtures_pdf.py` 新增的 `build_mixed_orientation_pdf` 生成（A4 纵版 + A3 横版 + 文本层），提交为 `fixtures/papers/P7_mixed_orientation.pdf`，后端测试与 Playwright 共用同一文件。

| ID | Given | When | Then |
| --- | --- | --- | --- |
| C1 | 含 A4 纵版 + A3 横版的混合 PDF，第 2 页有批注 | 1024×768 打开，fit 模式 | `document.documentElement.scrollWidth - innerWidth <= 1`；`.reader-viewer` 溢出 <=1；两页右边界都在容器内；第 2 页 `672-266=406 < 480`，批注下移到页面下方 |
| C2 | 同上 | 1440×900 | 无全局溢出；两页均 fit；第 2 页批注与页面并排（`available-266 >= 480`）；页面右边界 + 批注栏不超出内容区 |
| C3 | 同上 | 1920×1080 | 无全局溢出；页面宽度不超过 1100px；页面 + 批注栏居中；无横向滚动 |
| C4 | A3 横版页、容器可用 672px | fit | 页面宽度 672（scale≈0.564），不被 0.5 下限抬高；`scrollWidth-clientWidth <=1` |
| C5 | 浏览器 760×900 / 430×900 | 打开有批注的文献 | 无全局溢出；批注在页下方；卡片左右边界在视口内；编辑卡片不超出视口 |
| C6 | 手动缩放到 200% | 调整窗口宽度 | 缩放值不被自动覆盖；允许横向滚动；页面不被 `overflow:hidden` 裁掉；点“适应宽度”恢复 fit |
| C7 | 批注栏并排/下移 | 改变窗口宽度跨过 480px 规则，轮询到布局稳定 | 每页独立重算；不会出现“第 1 页并排、第 2 页仍并排但溢出”；稳定后无 1px 以上横向溢出 |
| C8 | 宽表格重排 | 430px 宽打开含长表格的页 | 阅读器/重排根节点无横向溢出；表格外层如可横向滚动则可用键盘滚动且有标签；不得用根级 `overflow:hidden` 掩盖 |

### 7.4 独立侧聊（D）

| ID | Given | When | Then |
| --- | --- | --- | --- |
| D1 | 桌面端已就绪 | 点“侧聊” | 打开 label `side-chat-{docId}` 的窗口；标题含文献；主窗口仍在；无 `POST /turns`（用 QA/网络记录断言） |
| D2 | 同一文献侧聊已打开（浏览器句柄存活 / 原生窗口存在；含主阅读器切走再回来） | 再点“侧聊” | 标签/窗口数不增加；浏览器只 `handle.focus()`，不调用 `window.open` 非空 URL、不导航/不重载、未提交草稿保留（focus 被拒也不 reload）；原生 `show`+focus+`unminimize`，不重载 |
| D3 | 浏览器端 | 点“侧聊” | 用 `_blank` 打开独立标签（无 `popup/width/height` features、无命名 target）；URL 只含 `side-chat=1&document=...`；主标签 localStorage `coscience.conversationId` 不变；主标签消息不变 |
| D4 | 主对话有历史 | 在侧聊发送一个问题 | 侧聊消息只出现在侧聊会话；主对话消息/当前会话不变；主侧栏列表不出现该侧聊会话 |
| D5 | 侧聊有历史 | 关闭侧聊窗口，重开同文献 | 恢复同一会话 id 与消息；不出现另一篇文献的历史 |
| D6 | 打开文献 A 与 B 的侧聊 | 分别提问 | 两个会话 id 不同；A 只恢复 A 的历史；B 只恢复 B 的历史 |
| D7 | 侧聊窗口关闭 | 检查主窗口与 sidecar | 主窗口可继续翻页/提问；`get_sidecar_status().ready=true`；`GET /health` 200；不出现 `begin_shutdown` |
| D8 | 主窗口关闭且侧聊窗口打开 | 关闭主窗口 | 所有 `side-chat-*` 先关闭，再停止 sidecar/AI runtime；应用退出；无孤儿进程 |
| D9 | 侧聊正在生成回答 | 关闭侧聊窗口后重开 | turn 未被取消；重开后可看到完成的回答或运行状态；停止按钮仍可取消 |
| D10 | 浏览器弹窗被拦截（stub `window.open` 返回 null） | 点“侧聊” | 显示 `target="_blank" rel="noopener noreferrer"` 的“在新标签打开侧聊”链接；不把侧聊退回主对话；不覆盖主会话 |
| D11 | 360×640 侧聊窗口 | 显示含长引文/长 URL 的消息并输入 | 无横向溢出；长文本换行；Composer 与发送按钮可见可操作 |
| D12 | 侧聊会话已存在 | 直接 `POST /conversations`，`parent_id` 指向侧聊会话 | `409 CONFLICT`；不创建分支；父会话及消息不变；侧聊接口仍返回同一会话 |
| D13 | 浏览器侧聊标签已关闭，或主窗口刷新导致句柄丢失 | 再点“侧聊” | 用 `_blank` 新开标签；不冒充恢复未提交草稿；持久历史按 `document_id` 恢复；不新增主会话 |

### 7.5 全量门禁与真实安装（E/F）

后端、前端、E2E、构建与安装命令按 README 的验收表执行（`README.md:112-126`），每一条都必须有原始日志/产物，不得用“局部通过”代替。本设计不触碰解析；README 的原文保真/FIDELITY37 专项门禁沿用 `main` 的既有通过产物，不作为本设计的改动门槛，但后端 pytest 中的解析回归必须保持全绿。

| ID | 目标 | 命令 | 通过标准 |
| --- | --- | --- | --- |
| E1 | 后端静态检查 | `cd server && uv run ruff check app tests` | 0 问题 |
| E2 | 后端单元 + 集成 | `cd server && uv run pytest` | 0 failed；跳过项必须是既有且逐条列出 |
| E3 | 前端单测 | `corepack pnpm --dir apps/web test` | 0 failed；新增 A/B/C/D 组件测试全绿 |
| E4 | 前端类型 + 构建 | `corepack pnpm --dir apps/web build` | tsc + vite 构建通过 |
| E5 | 真实 sidecar 浏览器 E2E | `corepack pnpm --dir apps/web test:e2e` | 现有用例 + 新增 A/B/C/D 场景全绿；测试报告 `apps/web/test-results/e2e-report.json` 可读 |
| E6 | Tauri 壳 | `cd apps/desktop/src-tauri && cargo check && cargo test --lib` | 编译通过；`close_action`/窗口生命周期单测通过 |
| E7 | 真实安装构建 | `python3 scripts/build_release.py` + `python3 scripts/verify_bundle.py` | 源码/模型/双 sidecar 指纹、嵌套签名、随包 P2 未解析 409→解析→5 句摘要、`vector_ready=true` 全部通过（以实际产物为准） |
| E8 | 日志/哈希/密钥校验 | `python3 scripts/manifest.py --out artifacts/manifest.json` + `python3 scripts/verify_logs.py --manifest artifacts/manifest.json` | 0 问题；批注/侧聊正文不进入日志 |
| F1 | 安装后的 `.app` | 用 `COSCIENCE_DATA_DIR` 指向临时目录 + 合成 fixture 打开 `/Applications/CoScience.app`，导入并解析 P7 | 原文/重排切换、批注保存、侧聊窗口打开均可用；不读写用户真实项目数据 |
| F2 | 原生窗口关闭安全 | 打开侧聊 → 关闭侧聊 | 主窗口仍可翻页；sidecar `/health` 200；`get_sidecar_status` ready；无 shutdown |
| F3 | 同篇聚焦 | 同文献再点侧聊 | 只有一个 `side-chat-{doc}` 窗口；历史恢复；无重复窗口 |
| F4 | 主对话隔离 | 主对话与侧聊各发一条 | 两侧消息互不出现；主侧栏不列侧聊；主 localStorage 不变 |
| F5 | 安装包退出 | 关闭主窗口 | 侧聊窗口先关、应用退出、sidecar 进程退出；无孤儿进程 |

所有验收产物落到 `artifacts/` 或 `apps/web/test-results/`，报告中不得写入私密论文正文、批注正文、密钥或 token；如需截图，使用合成 fixture（`fixtures/papers/P7_mixed_orientation.pdf` 等）。

原生窗口场景的自动化入口沿用现有 `COSCIENCE_QA_PROBE=1` + `qa_report` 通道（`apps/desktop/src-tauri/src/lib.rs:2652-2691`）：主窗口探针点击“侧聊”并记录 `side-chat-open`；侧聊窗口探针上报自己的 label/conversation id 后延迟调用 `window.close()`；主窗口在关闭后 2s 上报 `main-alive`、`get_sidecar_status` 和 `/health` 结果；`scripts/verify_desktop_qa.py` 校验这些 JSON，缺项按失败处理。该探针只在 QA 环境变量下运行，不影响正常启动。

## 8. 风险、假设与边界

### 8.1 假设

1. 桌面端最小宽度 1024px、最小高度 640px（`apps/desktop/src-tauri/tauri.conf.json:13-20`）；验收用 1024×768 视口。窄屏/430px 场景属于浏览器回退，不作为桌面最小尺寸承诺。
2. 一个文献一个侧聊会话、一个同文献侧聊窗口；不做多侧聊/分支/清空。
3. 侧聊的检索范围仍是项目级（保留“对照项目内其他论文”），只有历史与窗口按文献绑定。
4. 原文保真以 PDF.js 渲染为准；重排只展示解析文本，视觉上不冒充原文。
5. 个人批注是单用户本地数据；无多人共享/权限模型；导出即用户主动带走。
6. 现有 `Evidence` 白名单、检索与解析无需修改即可支撑侧聊；侧聊只复用既有 turn 路径。

### 8.2 主要风险与缓解

| 风险 | 缓解 |
| --- | --- |
| Tauri 第二窗口创建线程/asset 路径问题 | `open_side_chat_window` 用同步命令在主线程创建；`WebviewUrl::App("index.html")` 与 `initialization_script` 在 dev 与安装包各验一次；原生窗口不在 URL 拼 query，浏览器回退的 query 只含 `side-chat=1&document=<id>` |
| 侧聊窗口已打开时主窗口“问 AI”看不到新消息 | 侧聊消息查询开启 `refetchOnWindowFocus`；主窗口发 turn 后聚焦侧聊；首次打开时正常加载；E2E 用 focus 事件验证 |
| 浏览器弹窗被拦截 | `window.open` 返回 null 时显示 `target="_blank" rel="noopener noreferrer"` 链接；不保存句柄；问题已持久化；不退回主对话 |
| 导出/恢复把侧聊变主对话 | 会话条目带 `document_id` 并在导入时校验；未知文档 id 使归档失败；round-trip 测试 |
| 合并/软删除导致侧聊悬空 | 侧聊随原文档保留；主列表不显示；恢复文档后可继续；不迁移、不拼接历史 |
| 横版页/混合尺寸 fixture 解析不稳定 | 用 reportlab 生成确定性 PDF（A4+A3+文本层）；后端与 E2E 共用；只断言几何/布局，不依赖模型 |
| 手动缩放被误判为溢出 | 验收明确只在 fit 模式断言 `scrollWidth`；manual 允许横向滚动，但检查“可滚动而非被裁剪” |
| 窄屏编辑卡片超出视口 | `max-width: min(304px, calc(100vw - 24px))` + 左右 12px 约束；430/360 测试 |
| 既有测试把旧行为当契约 | 6.3 明确改写清单；新增 A/B/C/D 场景覆盖新契约；不删覆盖、不只改断言 |
| 侧聊关闭误停 sidecar | 纯函数 `close_action` + Rust 单测 + 安装后 F2；`on_window_event` 不再对任意窗口调用 `begin_shutdown` |
| `overflow:hidden` 掩盖布局问题 | 代码评审禁止；E2E 直接量 `scrollWidth`/页面右边界；发现即失败 |

### 8.3 明确边界

- 本设计不做“批注编辑/删除/搜索/筛选”的新交互；展示顺序按页、纵向位置、创建时间固定，不提供用户排序控件。
- 本设计不做“侧聊多会话/分支/清空”；一个文献一个持久会话。
- 本设计不做“侧聊与主对话互相同步/迁移”；两者是不同会话。
- 本设计不改变“自由批注随 master、证据批注随版本”的合并规则。
- 本设计不改变 AI 回答质量、检索召回或模型提示；只改变入口、会话归属与阅读器布局。

## 9. 自查与复审清单

### 9.1 任务对照

| 任务要求 | 本设计落点 | 验收 |
| --- | --- | --- |
| 个人批注与 AI 证据白名单解耦 | 3.2、6.2 | A1–A15、E2/E3 |
| 原文 PDF.js 与结构化重排同级切换 | 3.3、6.2 | B1–B8、E5 |
| 实际容器 fit-width 与窄屏批注下移 | 3.4、3.4.4 | C1–C8、E5 |
| 独立原生侧聊窗口和独立会话、浏览器标签回退 | 4.1–4.5 | D1–D13、F1–F5 |
| 项目文档归属与基本数据校验保留 | 3.2.2、4.2 | A8、E2 |
| 显式证据归属硬错误先于空内容 | 3.2.2、6.2 | A8、E2（`test_refactor_http_contract.py:243-255`） |
| AI 引用仍用证据白名单 | 1.6、3.1、3.2.5 | A9、E2 |
| 缺页/OCR 不编造正文 | 5 | B6、B7、E5、F1 |
| 打开侧聊不调模型 | 4.5 | D1、D3 |
| 关闭侧聊不停主程序/sidecar | 4.5、4.6 | D7、F2 |
| 同篇复开聚焦原窗口并只恢复该文献历史 | 4.1、4.2、4.4 | D2、D5、D6、D13、F3 |
| 不一致选区/空白备注/无 evidence 可保存且重解析保留 | 3.2.2、3.2.4 | A1–A7、A11–A15 |
| 旧 locator/缺页码文档级批注兼容 | 3.2.1–3.2.4、6.1–6.3 | A13–A15、E2（保持 `test_round14`/`test_review_final` 201） |
| 空引文导出/导入保真 | 3.2.4、6.1–6.3 | A14、A15、E2（`test_export07`/`test_restore07` 契约） |
| 侧聊分支拒绝 409 | 4.2、4.8 | D12、E2 |
| 1024/1440/宽屏无横向溢出 | 3.4、3.4.4 | C1–C3、C5 |
| 原文/重排可回退 | 3.3.5 | B2、B3、B6 |
| 原生窗口与主对话隔离且关闭安全 | 4.4、4.6 | D4、D7、F2–F4 |
| 全量后端/前端/E2E/真实安装 | 7.5 | E1–E8、F1–F5 |
| 自查无 TBD/矛盾/含糊范围 | 本节 | 9.2、9.3 |

### 9.2 无 TBD、无矛盾

- 所有行为都写成“必须/禁止/201/409/422/低于 480px 下移”等可判断的条件；没有“视情况/后续再定/可考虑”。
- **重排不是 dialog** 与“保留可访问 dialog 行为”不矛盾：重排改为同级视图，不再需要 dialog 的焦点陷阱；缩略图仍是 `Dialog`（`showModal`、Escape、焦点归还），这是可访问 dialog 行为的保留点。
- **侧聊历史按文献绑定** 与“对照项目内其他论文”不矛盾：绑定的是会话历史与窗口，不是检索范围；检索仍是项目级，文档范围不缩小。
- **关闭侧聊不停服务** 与“关闭侧聊时正在回答”不矛盾：关闭只销毁窗口，turn 继续并持久化；用户可用停止按钮显式取消，重开可恢复。
- **个人批注可无证据** 与“AI 引用仍用证据白名单”不矛盾：两者是不同表、不同路径；批注的 `evidence_id` 只是可选回链，不是引用。
- **原文是保真基准** 与“原文/重排同级”不矛盾：同级指交互层级与内容区，不指证据权威；重排页始终显示来源徽标与“非原文”的文本语义。
- **手动缩放可横向滚动** 与“无横向溢出”不矛盾：验收明确只在 fit 模式要求页面落在容器内；manual 是用户主动放大，允许滚动但禁止裁剪/隐藏。
- **一个文献一个侧聊** 与“独立会话”不矛盾：独立于主对话，不要求一个文献多个侧聊；这是本轮明确边界。
- **`page_index` 可选（文档级/旧数据）** 与“页级批注新建必须页码”不矛盾：API 只在字段存在时校验，省略即文档级；UI 的“本页批注”入口必须带 `page_index`；旧客户端 201 契约保持，不把缺页批注伪造到第 0 页。
- **浏览器句柄存活时 focus 保草稿** 与“句柄丢失另开 `_blank`、不承诺草稿”不矛盾：同篇复开只在句柄存活时保证不 Reload；句柄丢失按新标签处理，持久历史仍由 `document_id` 恢复。
- **`409 CONFLICT`** 与 `server/app/errors.py:45` 的全局映射一致；不修改错误目录，也不把侧聊分支写成 422。
- **空引文保留证据回链** 与“导出/导入 quote 原样”不矛盾：`evidence_id` 是回链字段，`quote` 是用户文本；三个导出格式都只输出 `annotation.quote`，空字符串保持空，`page_number` 可回退到证据页但不得回填 `quote`。
- **显式证据归属硬错误先于空内容** 与“空内容/文档级批注 201 或 422”不矛盾：跨项目/跨论文是越权硬错误，最早返回 422；只有证据同项目同论文、不存在或未提供时，才进入空内容/文档级判定。A8 与 `test_refactor_http_contract.py:243-255` 覆盖前者。

### 9.3 范围与术语检查

- 术语统一：个人批注（annotation）/证据（evidence）/关联证据（backlink）/原文（original）/重排（reflow）/侧聊（side chat）/主对话（main conversation）。
- 未把“重排”写成“原文”，未把“批注”写成“证据”，未把“侧聊”写成“主对话”。
- 除阅读器/窗口交互与 `conversations.document_id`（及其导出/导入字段）外，未新增其他系统改动；解析、检索、引用校验、OCR 策略未改。该列是“按文献恢复同一侧聊历史”所必需的最小数据模型改动。
- 所有不在本设计的系统在 6.4 明确列出。

### 9.4 复审清单（给独立审查者）

- [ ] 逐条核对 9.1 的任务映射，确认每条都有设计落点与可执行验收。
- [ ] 核对 3.2.2 的保存规则：无证据/不一致/空备注/页级批注可保存；省略 `locator`/`page_index` 的文档级批注仍 201；跨项目/跨论文仍拒绝且先于空内容（`test_refactor_http_contract.py:243-255` 必须保持），A8 断言父数据不变；没有重新引入 quote 定位。
- [ ] 核对 3.2.1–3.2.4：`page_index` 缺省不伪造第 0 页；文档级批注有独立展示区；有 `page_index` 才做跨页回链判定；旧 locator 不迁移。
- [ ] 核对 4.1 浏览器：无 popup/命名 target；句柄存活只 focus、不 Reload、保草稿；句柄丢失 `_blank` 且不承诺草稿；拦截链接 `_blank`+`noopener`。
- [ ] 核对 1.6/3.1：`clean_and_validate`、检索、引用 chip 未被修改；批注不进入模型上下文。
- [ ] 核对 3.4：fit 按每页/实际容器/无 0.5 下限；批注 480px 规则；无 `overflow:hidden` 掩盖；1024/1440/1920/窄屏均有断言。
- [ ] 核对 4.2/4.4：`document_id` 唯一索引、主列表/主会话过滤、导出导入、分支拒绝 `409 CONFLICT`、同篇聚焦、只恢复该文献历史。
- [ ] 核对 4.5/4.6：打开不调模型、关闭不 `begin_shutdown`、主窗口关闭有序退出；Rust 单测与安装 QA 覆盖。
- [ ] 核对 5：缺页/OCR/未解析/页数不一致均不编造正文；错误可见、可重试、可切回原文。
- [ ] 核对 3.2.4/6.1：空引文批注在 JSON/CSV/Markdown 中 `quote` 原样为空，不用 `evidence.quote_raw` 回填；import 保持空字符串；`page_number` 回退不影响 `quote`。
- [ ] 核对 6.3：旧测试改写而不是删除；`test_round14_library_review`/`test_review_final_http_utc` 的 201 契约保持；`test_export07_complete_data`/`test_restore07_export_roundtrip` 的 quote 断言已更新；A14/A15 往返覆盖；新增场景覆盖 A/B/C/D。
- [ ] 核对 7.5：全量命令、真实安装、日志/哈希/密钥检查均通过；报告不泄露正文/密钥。
- [ ] 确认全文没有 TBD、未决问题、含糊的“可选/建议”或超范围功能。
