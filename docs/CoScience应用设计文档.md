# CoScience 本地文献研究 Agent：前后端应用设计文档

> 文档版本：v1.0  
> 目标读者：负责实际构建、测试、打包和交付本应用的 TeleAgent 或全栈工程师  
> 文档用途：作为实现的单一事实来源。除非用户明确改变需求，不得自行缩减核心验收范围。  
> 相关文件：`项目功能.md`、`index.html`、`simplified.css`、`app.js`

## 1. 产品定义与执行边界

### 1.1 一句话定义

CoScience 是一套单用户、本地优先的桌面文献研究 Agent。用户以文献项目为单位导入 PDF，通过对话驱动本地工具完成文献包精读、跨文献观点比较、研究导向提炼、证据问答、用户主导的理解诊断和按需精读报告。

### 1.2 不可改变的约束

1. **对话优先**：应用冷启动后的唯一首页必须是对话页，不得先展示摘要、指标、矩阵或后台仪表盘。
2. **本地处理**：PDF 解析、OCR、证据锚定、全文检索、向量索引、任务调度、缓存、日志、笔记和对话均在本机完成。
3. **云端边界**：云端仅承担大模型推理，不建设自有云端 PDF 算力、业务数据库或文件存储。
4. **证据优先**：模型只能返回本地分配的 Evidence ID，不得由模型自由生成页码、原文摘录或引用链接。
5. **用户数据安全**：重跑和重新生成不得覆盖用户批注、笔记、人工纠错及疑问状态。
6. **用户主导学习**：不自动生成复习题，不设置 AI 主导的固定提问路径；用户可以直接提问，也可以主动提交理解请求诊断。
7. **按需报告**：精读报告只在用户明确要求时生成，不占首轮五分钟任务预算。
8. **运行时独立**：TeleAgent 是开发工具，不是产品运行时依赖。生产包不得包含 TeleAgent SDK、域名或开发期密钥。

### 1.3 核心验收任务

在现场导入同一研究方向的 6 篇常规电子版 PDF 后，应用应在 5 分钟内输出：

- 每篇严格 5 句话摘要，共 30 个摘要句子对象。
- 每篇的核心论点、研究方法、样本/数据、主要结论、局限与适用边界。
- 一张完整的跨文献观点矩阵。
- 示例文献包中至少 2 组具有双方原文证据的真实观点差异。
- 支持随机论文细节问答，答案能定位到正确论文、PDF 页码和原文段落，不得张冠李戴。
- 学生主动提交理解后，至少指出 1 处真实遗漏并引用原文；没有依据时不得编造遗漏。

### 1.4 非目标

P0/P1 不建设账号体系、云端同步、多人协作、自动写综述、通用知识图谱、自动选题与实验、完整 Zotero、通用笔记平台、复杂掌握度评分、CSL 引文排版或文献下载管理器。外部文献推荐仅为 P2。

### 1.5 默认环境与输入假设

- P0 目标系统：macOS arm64；Windows x64 为后续打包目标。
- 开发期同一 React 前端可运行在浏览器中，连接同一本地 FastAPI 后端。
- 标准性能样本：6 篇文本层正常的中英文论文，每篇不超过 30 页，不含加密文件和整篇扫描件。
- 扫描件、复杂公式、图片型表格和超长论文必须可处理或明确降级，但不纳入五分钟保证。
- 默认模型接口：OpenAI 兼容 Chat Completions 或 Responses API，要求支持结构化 JSON；供应商通过适配器替换，业务代码不得绑定特定厂商。

## 2. 功能优先级

### 2.1 P0：必须形成完整闭环

- 对话首页、本地项目创建与恢复、多 PDF 导入、元数据和重复文件检查。
- 单篇结构化 PaperCard、严格 5 句摘要、跨文献观点矩阵与双边差异证据。
- 本地证据库、PDF 原文阅读、页码/区域高亮、选区问答、跨文献问答。
- 研究导向可用内容卡片和跨文献研究材料汇总。
- 用户批注、证据卡、轻量研究笔记、人工纠错及版本历史。
- 用户主动疑问清单和理解诊断，不自动出题。
- 持久任务、局部重试、断点恢复、模型调用记录、引用校验、Mock 模式。

### 2.2 P1：增强长期使用价值

- 可编辑提取模板、矩阵列与字段依赖。
- 本地全文搜索、筛选、重复论文和预印本/正式版关系管理。
- 阅读进度、疑问状态续接、会话分支。
- Markdown、CSV、JSON 导出及导出前证据检查。
- 用户主动触发的单篇精读报告。
- 本地向量检索与重排，作为 FTS5 的增强而非单点依赖。

### 2.3 P2：后续扩展

- 外部权威文献搜索与推荐、引用邻域和关联阅读。
- 外部候选必须先进入独立暂存区，用户明确加入后才进入项目 Evidence 范围。
- Windows 安装包及更多模型供应商适配。

## 3. 总体架构与技术决策

### 3.1 架构图

```text
┌──────────────────────────── 用户电脑 ────────────────────────────┐
│ Tauri 2 桌面壳                                                   │
│  - 窗口、文件选择、受控文件授权、系统钥匙串、sidecar 生命周期     │
│                                                                 │
│ React + TypeScript 前端                                         │
│  - 对话首页 / 文献工作区 / PDF.js / 证据与笔记 / 设置             │
│                                                                 │
│ 本地 HTTP + SSE（127.0.0.1 + 启动握手 Token）                   │
│                                                                 │
│ Python FastAPI sidecar                                          │
│  - API 路由 → 领域服务 → Repository → SQLite/文件系统             │
│  - 持久任务调度、PDF 解析、证据服务、检索、模型网关、导出          │
│                                                                 │
│ 项目目录 + SQLite/WAL + FTS5 + 本地向量索引（P1）+ JSONL 日志     │
└───────────────────────────────┬─────────────────────────────────┘
                                │
                    仅发送当前任务所需文本与 Evidence ID
                                ▼
                    可配置的大模型 API / 备用模型 API
```

### 3.2 决策表

| 决策 | 选择 | 原因 |
|---|---|---|
| 桌面壳 | Tauri 2 | 体积小、系统钥匙串与进程管理适合本地应用；sidecar 生命周期由壳统一管理 |
| 前端 | React + TypeScript + Vite | 与现有静态原型交互一致，组件化适合 PDF、矩阵和对话复杂状态 |
| 后端 | Python 3.11+、FastAPI、Pydantic 2 | PDF 与本地检索生态合适，自动生成 OpenAPI |
| 数据 | SQLite/WAL + Alembic + SQLAlchemy 2 | 单用户嵌入式、可备份、支持事务和 FTS5 |
| 中文全文检索 | SQLite FTS5 `trigram` | 避免默认 `unicode61` 无法有效处理中文查询 |
| 向量检索 | P1 本地多语 embedding + 本地向量索引 | 云端不做 embedding；FTS 不可用时才有意义，不阻塞 P0 |
| API | REST `/api/v1` + SSE | REST 适合资源操作；SSE 支持任务与消息进度、断线重放 |
| 前后端类型 | FastAPI OpenAPI → TypeScript 客户端 | 避免手工维护两套接口类型 |
| 服务端状态 | TanStack Query | 统一缓存、失效、请求错误与重试 |
| UI 临时状态 | Zustand + 可序列化路由状态 | 管理筛选、面板、当前论文和返回位置，不把 PDF 滚动放入全局 |
| PDF | 后端 pdfplumber/pypdf 可插拔解析；前端 PDF.js | 后端保留页码和坐标，前端负责渲染与选区 |
| 任务 | SQLite 持久任务 + sidecar 调度器 + CPU 进程池 | 不使用 FastAPI BackgroundTasks 承担长任务，支持崩溃恢复 |
| 认证 | 无账号；本机启动握手 Token | 防止其他网页访问本地 API，不引入 JWT/OAuth |
| 日志 | 追加式 JSONL + SQLite 事件表 | 可审计、可导出、可验证断点和模型调用 |

### 3.3 单体而非微服务

应用采用“桌面前端 + 本地 sidecar”的单体结构，不拆微服务。后端内部按领域划分模块，Controller 仅处理 HTTP，Service 处理业务规则，Repository 处理 SQLite 与文件访问。任何 Service 不得依赖 FastAPI 请求或响应类型。

## 4. 推荐仓库结构

```text
CoScience/
├── apps/
│   ├── desktop/                 # Tauri 配置、Rust 壳、sidecar 生命周期、钥匙串
│   │   ├── src-tauri/
│   │   └── tauri.conf.json
│   └── web/                     # React 前端
│       ├── src/
│       │   ├── app/             # 路由、AppShell、Provider、全局错误边界
│       │   ├── features/
│       │   │   ├── home/        # 对话首页与 StarterPrompts
│       │   │   ├── projects/    # 项目创建、导入、恢复与设置
│       │   │   ├── papers/      # PaperCard、摘要、精读报告
│       │   │   ├── matrix/      # 矩阵、差异组、单元格检查器
│       │   │   ├── evidence/    # 证据卡、检索、批注与回链
│       │   │   ├── pdf/         # PDF.js、选区、高亮和阅读状态
│       │   │   ├── chat/        # 全局会话、Composer、消息块与分支
│       │   │   ├── materials/   # 研究导向提炼与模板
│       │   │   ├── questions/   # 用户疑问与理解诊断
│       │   │   ├── tasks/       # 任务中心、断点恢复与局部重跑
│       │   │   └── exports/     # 导出检查与下载
│       │   ├── components/      # EvidenceChip、Dialog、Tabs、Toast 等公共组件
│       │   ├── api/             # 生成客户端、SSE、错误映射
│       │   ├── stores/          # UI 临时状态，不保存服务端真相
│       │   ├── styles/          # 设计 Token 与 CSS Modules
│       │   └── workers/         # 大文本虚拟化等前端任务
│       └── tests/
├── server/
│   ├── app/
│   │   ├── main.py              # 中间件、健康检查、异常处理、启动/关闭
│   │   ├── config.py            # 类型化配置与启动校验
│   │   ├── api/v1/              # 纯 HTTP 路由
│   │   ├── features/
│   │   │   ├── projects/
│   │   │   ├── documents/
│   │   │   ├── evidence/
│   │   │   ├── analysis/
│   │   │   ├── retrieval/
│   │   │   ├── conversations/
│   │   │   ├── annotations/
│   │   │   ├── questions/
│   │   │   ├── tasks/
│   │   │   └── exports/
│   │   ├── llm/                 # OpenAI 兼容、Mock、Replay 三种适配器
│   │   ├── parsing/             # 页面/块/表格/OCR 与解析器适配
│   │   ├── repositories/        # SQLite、文件、钥匙串引用
│   │   ├── schemas/             # Pydantic 输入输出与 JSON Schema
│   │   ├── workers/             # 调度、租约、心跳、恢复、CPU 进程池
│   │   └── observability/       # JSONL、trace、事件和敏感信息清理
│   ├── alembic/
│   └── tests/
├── packages/
│   └── contracts/               # 版本化示例 JSON、事件名与错误码，不重复实现业务规则
├── fixtures/
│   ├── papers/                  # 授权明确的六篇样例及负例
│   └── llm/                     # 可重放的模型响应，含错误和截断
├── scripts/                     # dev、test、benchmark、package、日志 manifest
├── docs/
│   └── CoScience应用设计文档.md
├── .env.example                 # 仅占位符，不含真实凭据
└── README.md                    # 启动、测试、Mock、打包和已知限制
```

## 5. 前端设计

### 5.1 路由与首屏规则

| 路由 | 页面 | 说明 |
|---|---|---|
| `/home` | 对话首页 | 冷启动唯一入口；全宽会话与输入框 |
| `/p/:projectId/overview` | 精读概览 | 文献列表、单篇 PaperCard 和严格 5 句摘要 |
| `/p/:projectId/matrix` | 观点矩阵 | 比较维度、差异组、单元格证据检查器 |
| `/p/:projectId/materials` | 研究材料 | 可用内容卡片、跨文献研究汇总、模板 |
| `/p/:projectId/evidence` | 证据与笔记 | 用户批注、证据卡、双向回链和轻量笔记 |
| `/p/:projectId/questions` | 我的疑问 | 未解决/部分解决/已解决、理解诊断 |
| `/p/:projectId/pdf/:paperId` | PDF 阅读 | 通过 `page` 与 `evidenceId` 定位原文 |
| `/p/:projectId/report/:paperId` | 精读报告 | 仅用户主动生成后显示 |

冷启动永远进入 `/home`，最近项目通过“继续上次”卡片进入。未创建或选择项目时，不提供矩阵、材料等空产物导航。直接访问不存在的资源必须显示可恢复空态，不得重定向到另一个看似有结果的演示项目。

### 5.2 对话首页

首页只包含：

- 问候与一句话产品说明。
- 居中的大输入框、明确标签、发送按钮。
- 添加 PDF 的入口。
- 少量快捷任务：精读文献包、比较观点、提炼研究材料、继续上次提问。
- 最近项目或中断任务存在时显示轻量“继续上次”，不展示指标仪表盘。

自由提问在同一页面形成对话。任务快捷入口根据任务类型进入工作区，不强迫所有操作都先打开侧栏。`新任务`仅清空当前会话视图，不删除项目或历史记录。

### 5.3 全局唯一会话

`conversation_id` 是全局会话身份。首页全宽 Thread 与工作区 AgentDrawer 使用同一个会话、消息序列和 Composer 草稿，不得维护两套问答状态。关闭抽屉不取消请求；SSE 订阅由应用层管理，重连按 `seq` 去重补齐。用户可从任意回答创建分支，分支共享项目与 Evidence，不复制 PDF。

### 5.4 工作区布局

桌面宽屏采用左侧文献导航 + 中央内容区，Agent 默认收起并以右侧抽屉按需打开。中央内容最大阅读宽度约 1040px。工作流详情、Token 与日志放入任务中心，不占首屏。

主要区域：

- `PaperRail`：显示 P1–P6、标题、阶段状态、批注和待复核数量。
- `SurfaceHost`：显示概览、矩阵、材料、证据、疑问或报告。
- `InspectorHost`：显示当前单元格或引用的证据，不与 Agent 混用状态。
- `AgentDrawer`：复用全局会话；支持范围选择、停止、继续和草稿。
- `TaskCenter`：逐篇/逐阶段状态、错误、耗时、重试与恢复。

### 5.5 摘要与矩阵

摘要每行显示序号、文本和引用 chip。矩阵使用语义化 `<table>`，列由稳定 `document_id` 驱动，不得按当前列索引临时生成身份。单元格至少包含文本、立场/状态、证据数和复核状态。

默认完整矩阵固定为 8 个维度：`research_question / core_claim / theory_method / sample_data / key_evidence / main_conclusion / applicability / limitation`。只有全部 6 篇均出现这 8 行，且每个单元格有内容或明确 `not_reported/insufficient_evidence`，才可称为“完整矩阵”；差异组数量不计入单元格完整度。

差异组是独立对象，不从单元格自然语言反推。点击差异组显示双方立场、可比性、双方证据与历史修改。筛选后显示“当前显示 X/Y 个维度”，支持键盘进入单元格、打开检查器并 Esc 返回原格。

### 5.6 PDF 与证据联动

`PdfViewport` 是 PDF.js 文档、缩放、旋转的唯一持有者。证据坐标使用§7.1 定义的显示空间归一化值，不存屏幕像素；缩放/旋转时由覆盖层重算。跨页选区按页保存多个 rect。

`openEvidence(evidenceId, origin)` 保存来源页、滚动位置、筛选和焦点后打开 PDF；返回时完整恢复。宽屏可采用原面 + PDF 分栏，窄屏使用全屏覆盖。未知或失效 ID 只显示“引用失效”，不得生成可点击的假链接。

选区工具条提供解释、追问、比较、存为证据卡和批注。工具条 `mousedown` 不得清除当前选区；无文本层页面禁止划词，只允许页码跳转和人工查看。

### 5.7 页面状态与组件边界

每个页面必须具备 `empty / loading / partial / error / stale` 状态。旧版本结果可以查看，但必须标注“待更新”，不得静默删除。服务端数据进入 TanStack Query，键包含 `project_id + artifact_version`。路由、筛选和选中项进入 UI store；PDF 滚动、缩放、选区留在组件 ref。

关键组件：

- `EvidenceChip`：全站唯一引用入口，统一校验、显示和回跳。
- `Composer`：统一草稿、Enter/Shift+Enter、IME、停止和发送状态。
- `TaskStatusBar`：统一运行状态，不在页面里自行推导第二份进度。
- `MessageBlocks`：支持 text、citation、tool_trace、run_status、error 五类块。
- `Dialog/Tabs/Toast`：统一可访问行为、焦点恢复和 live region。

### 5.8 视觉与可访问性

延续当前精简风格：白色主区、浅灰侧栏、近黑主按钮、靛蓝证据链接、细分隔线、少阴影、少彩色徽章。正文优先无衬线，论文标题和原文可使用衬线。采用 4/8px 间距体系，正文对比度至少 4.5:1，状态不得仅用颜色表达。

所有表单有程序化 label；图标按钮有可访问名称；原生 Dialog 管理焦点与 Esc；Tabs 支持方向键；输入框 Enter 发送时必须检查 `event.isComposing || event.keyCode === 229`，Shift+Enter 换行，Cmd/Ctrl+Enter 作为备用。响应式覆盖 1440×900、1024×640 和 390×844，不允许页面级水平溢出。

## 6. 后端设计

### 6.1 sidecar 生命周期

Tauri 启动时创建只有当前用户可读的 handshake 文件，包含 `pid / port / token / started_at / schema_version`。后端只绑定 `127.0.0.1`。Tauri Rust 通过 `invoke("get_bootstrap_config")` 向 WebView 注入 base URL 和 `X-CoScience-Token`；浏览器开发模式由 Vite middleware 读取同一文件并注入。SSE 统一使用 `fetch + ReadableStream` 手工解析，不使用无法自定义请求头的原生 `EventSource`，Token 不得放入 URL。开发允许的 Origin 为 `http://localhost:5173`，Tauri 使用实际配置的自定义 scheme；CSP `connect-src` 仅允许对应本地端口。退出时停止接受新任务、中断在途模型请求、写入检查点并关闭 SQLite；再次启动先处理孤儿进程和遗留 `running` 状态。

同一项目目录使用 `project.lock`，防止双实例同时写入和重复扣费。`/health` 仅表示进程存活，`/ready` 检查数据库、迁移、项目目录可写和模型模式；未配置真实模型时可以使用 Mock 进入就绪状态。

### 6.2 领域模块

| 模块 | 职责 | 禁止事项 |
|---|---|---|
| Projects | 项目创建、打开、复制、锁定、研究方向与版本 | 不允许直接访问任意绝对路径 |
| Documents | 导入、复制、哈希、元数据、去重、文件 Range 响应 | 不把原文件路径当作长期依赖 |
| Parsing | 页面/块/阅读顺序、表格、OCR、质量评估 | 不把低置信 OCR 当已核验正文 |
| Evidence | 创建/解析 Evidence ID、定位、失效与双向回链 | 不允许模型创建页码或引文 |
| Analysis | PaperCard、摘要、矩阵、研究材料、报告 | 不把业务逻辑写入路由 |
| Retrieval | FTS5、向量增强、按论文配额、检索轨迹 | 不跨项目检索 |
| Conversations | 会话、消息、分支、问答范围、理解诊断 | 不保存未校验的可点击引用 |
| Annotations | 用户批注、笔记、纠错和追加式 revision | 重跑不得 UPDATE 覆盖用户内容 |
| Tasks | 持久任务、租约、并发、截止、取消、恢复 | 不在事务中 await 模型 API |
| Exports | Markdown/CSV/JSON、导出前检查、校验和 | 不输出密钥或完整敏感 prompt |

### 6.3 PDF 导入与解析

统一使用 multipart 字节流导入：桌面 WebView 通过 Tauri fs 插件在用户授权的 scope 内读取文件，再把字节流 POST 给 sidecar；浏览器开发模式同样使用 multipart。Python 后端不接收任意本地路径，因此不存在 Tauri scope 无法跨进程生效的问题。后端将文件复制到项目 `files/` 目录并按 SHA256 命名，记录原始文件名、哈希、大小和 MIME，之后只使用托管副本；`realpath` 只校验自身生成的托管路径，拒绝符号链接逃逸。

解析器采用分层 MinerU 适配器（`server/app/parsing/**`，`PARSER_VERSION=4.2.3-adapter-5`）：

- 逐页探针：pypdfium2 只读文本层、图片面积、页尺寸与旋转，不加载模型；按页判定文本、扫描、稀疏、空白/矢量页。禁止用文档级 `classify()` 代替页级判断，避免混合文档里的扫描页被静默丢掉。
- 默认层：`flash + txt` 使用 PDFium/docvortex 原生文本层和 MinerU 阅读顺序，不加载 ONNX/OCR/VLM。保留原生块顺序，只允许把 `header` 移到页首、`footer`/`page_number` 移到页尾；正文块相对顺序永不被 x/y 阈值重排。
- 结构升级：空公式、表格标题无表格、空表格、未标注大图、顺序/bbox/文本召回门禁触发的页升级到 `basic + txt`；图片表格先用 1–2 页样本校准，再决定批量升级，避免对没有表格的大图页盲目升级。空公式升级后，若 `basic` 把被误判为公式的正文恢复成文本块（空公式消失且页面内容增加），仲裁接受升级结果，避免保留丢失正文的 flash 页；若升级只留下空占位或没有新增内容，则保留占位块并继续 `standard` 兜底。
- OCR 与兜底：扫描/稀疏页走 `basic + auto`；仍不可读的页升级 `standard + auto`；旋转文档整篇保留 `normalise_rotated_pdf + standard/ocr` 路径。每页最多一个最终结果，不跨档拼接块。
- 输出契约：`Page → Block → Evidence`；块保留 `kind`（`text`/`table`/`figure_caption`）并新增 `block_type` 闭集（`title`、`heading`、`body`、`reference`、`header`、`footer`、`page_number`、`table`、`table_caption`、`figure_caption`、`equation`、`list`、`code`、`footnote`、`aside` 等）；字符偏移相对 `Page.text`，bbox 为 0–1 归一化、左上原点。references/acknowledgements 不进入索引，appendix/supplementary 可索引但不继承 references。
- 诊断与版本：解析 artifact 记录 `routing`（document_route、逐页 route/reason、chunks、warnings、版本），不保存正文、bbox 或路径；`PARSER_MAJOR=3`、`PARSER_VERSION=4.2.3-adapter-5` 是检查点身份（2026-12-13 因 G2 仲裁修复提升；major 不变，旧 adapter-4 ParseRun 在普通 analyze 时版本不匹配而重新解析）。旧 pdfplumber/adapter-3 结果保留可读，下一次分析/重解析按现有 supersede/Revision 机制迁移，不回填历史行。
- 验收：`fixtures/expected/tiered_parsing_golden.json` 固化 P1–P6、合成中文双栏、混合扫描、旋转页和 legacy pdfplumber 的路由/块类型/顺序/索引/偏移/bbox 摘要（不记录文本）；`scripts/parse_benchmark.py` 在同机同进程对比 `standard` 基线，冷/热分离、每篇 3 次取中位数，输出 `artifacts/parsing-benchmark.json`。墙钟只作为发布前证据，不进入普通 CI 断言。

### 6.4 模型网关与运行模式

支持 `live / mock / replay` 三种模式，并在 run、artifact、导出和 UI 中明确标识，禁止静默混用。

- `live`：sidecar 直连配置的云端模型。Tauri 由 Rust 从系统钥匙串读取密钥，并仅作为子进程环境变量注入，不经过 WebView、SQLite 或日志；浏览器开发模式通过用户本地环境变量注入，仍不写入项目文件。
- `mock`：本地 OpenAI 兼容 Stub，返回可控结构化结果，支持超时、429、截断和非法 JSON。
- `replay`：读取 fixtures 中的真实结构响应，用于确定性 CI 和演示回归。

模型按 `extract / matrix / chat / verify` 配置主备模型、超时、温度、上下文和最大输出。没有 Key 时仍允许项目、解析、证据浏览、检索和 Mock 问答，不得伪装成真实模型验证。

### 6.5 任务调度

长任务统一进入持久任务表。sidecar 调度器通过 lease/heartbeat 认领任务，模型并发由全局信号量和令牌桶控制，CPU 解析进入受限进程池。默认模型并发 4，可按速率限制在 2–6 间调整，不能把“6 篇并行”实现为无限并发。

步骤状态：`pending / running / succeeded / failed / cancelled / interrupted / unknown`。启动时将遗留 running 标为 interrupted；只有产物存在、hash 匹配且校验通过才可复用。模型请求发出前先写 `model_call.intent`，进程崩溃后该调用标 `unknown` 和“可能已计费”，不自动重复请求。

## 7. 数据模型

### 7.1 通用约定

- 主键使用 ULID；所有业务表包含 `project_id`，Repository 方法必须显式传入项目范围。
- 时间存 UTC ISO8601，前端本地化展示。
- `document_id` 永久稳定，`paper_no` 只是项目内 P1–Pn 展示编号。
- `pdf_page_index` 使用 0 基；展示物理页码时 +1；`printed_label` 独立可空。
- bbox 使用“显示空间归一化” `[x0,y0,x1,y1]`：解析时先把页面旋转归一到阅读方向，再除以该显示页的宽高，原点左上；`pages.width/height` 存归一后的尺寸。跨页证据保存 `[{page_index, rects:[...]}]`，不得把 PDF 原生点坐标直接交给 PDF.js。
- 所有 AI 产物有 `run_id / artifact_version / provider_mode / model_id / prompt_hash / created_at`。
- 所有用户修改使用追加式 revision，不直接覆盖历史。

身份术语必须统一，禁止混用：

| 名称 | 形式与用途 |
|---|---|
| `document_id` | ULID/项目内稳定数据库身份，API 路径、数据库外键和前端路由参数均使用它 |
| `paper_no` | P1–P6 的展示编号，仅用于 UI 和模型理解论文指代，不作为数据库外键 |
| `evidence_id` | 持久 Evidence 身份，后端与前端引用回跳使用 |
| `alias` | 单次模型调用内的短别名 E1、E2…，只在 prompt 与模型响应中使用，由 alias_map 映射到 evidence_id |
| `run_id` | 一次用户任务或回答的执行身份；task 与 chat turn 都可关联 model_call |
| `artifact_version` | 单调递增产物版本；失效后旧版本只读，不修改原记录 |

### 7.2 核心表

| 表 | 关键字段与用途 |
|---|---|
| `projects` | `id, name, research_direction, research_question, purpose, schema_version, status, created_at, updated_at` |
| `documents` | `id, project_id, work_id, paper_no, title, authors_json, year, doi, file_sha256, stored_path, page_count, status, deleted_at` |
| `document_versions` | `id, document_id, file_sha256, stored_path, version_kind[preprint/revision/published], is_current` |
| `parse_runs` | `id, document_id, parser_name, parser_version, quality, text_layer_ratio, status, started_at, finished_at` |
| `pages` | `id, document_id, parse_run_id, pdf_page_index, printed_label, width, height, rotation, text, text_source, ocr_confidence` |
| `blocks` | `id, document_id, page_id, reading_order, kind[text/table/table_row/table_cell/caption/figure], bbox_json, char_start, char_end` |
| `evidence` | `id, project_id, document_id, block_id, page_id, quote_raw, quote_norm, quote_hash, bbox_json, char_start, char_end, parser_version, superseded_by` |
| `paper_cards` | `id, document_id, artifact_version, fields_json, research_profile_hash, model_id, prompt_hash, is_current` |
| `claims` | `id, project_id, document_id, kind[summary/field/matrix/report], ordinal, text, statement_type, status, artifact_id` |
| `evidence_links` | `claim_id, evidence_id, relation[supports/partially/contradicts/context], origin, verified_by, verified_at` |
| `matrices` | `id, project_id, template_id, template_version, status, artifact_version, is_current` |
| `matrix_cells` | `id, matrix_id, document_id, dimension_key, claim_id, stance, review_state` |
| `difference_groups` | `id, matrix_id, dimension_key, relation[consistent/complementary/genuine_difference/conflict/incomparable/insufficient_evidence], rationale` |
| `difference_sides` | `id, group_id, document_id, claim_id, side` |
| `conversations` | `id, project_id, parent_id, fork_from_message_id, title, created_at` |
| `messages` | `id, conversation_id, seq, role, status[streaming/complete/failed/cancelled], content_json, used_document_ids_json, run_id, created_at` |
| `annotations` | `id, project_id, document_id, evidence_id, kind[support/refute/question/definition], comment, locator_json, created_at` |
| `notes` / `note_links` | 轻量笔记及 `note ↔ evidence/claim/matrix_cell/message` 多对多回链 |
| `questions` | `id, project_id, document_id, body, status[open/partial/resolved], created_at, updated_at` |
| `templates` | `id, project_id, name, version, fields_json, depends_on_json, is_active` |
| `tasks` | `id, project_id, kind, scope_json, state, priority, deadline_at, lease_owner, heartbeat_at` |
| `task_steps` | `id, task_id, document_id, stage, state, validity_key, attempt, artifact_id, error_code, started_at, finished_at` |
| `artifacts` | `id, project_id, kind, key, path, content_hash, validated_at, is_current, metadata_json` |
| `model_calls` | `id, task_step_id, provider, model_id, request_hash, provider_request_id, tokens_in, tokens_out, latency_ms, state, error_code` |
| `events` | `id AUTOINCREMENT, project_id, seq, type, payload_json, trace_id, created_at`，供 SSE 重放 |
| `revisions` | `id, entity_type, entity_id, actor, previous_json, next_json, reason, created_at` |
| `settings` / `secret_refs` | 非敏感设置与钥匙串引用名，数据库不保存真实 API Key |
| `research_profiles` | `id, project_id, direction_hash, question, purpose, version`，支持研究方向变更后的影响面计算 |
| `negative_checks` | `id, claim_id, scope_json, query_json, hit_count, executed_at`，支撑 not_reported 或证据不足 |
| `retrieval_traces` | `id, run_id, query, filters_json, candidates_json, strategy, created_at`，推导实际检索范围 |
| `turns` | `id, conversation_id, run_id, kind[question/understanding/report], router, status, input_json` |
| `message_evidence_links` | `message_id, evidence_id, support_level, citation_state`，回答引用关系 |
| `reports` | `id, document_id, artifact_id, focus, status, requested_by, created_at`，只由显式请求创建 |
| `reading_progress` | `document_id, last_page_index, max_page_read, status, last_reviewed_at, updated_at` |
| `merge_operations` | `id, project_id, master_document_id, merged_ids_json, undo_json, created_at, undone_at` |
| `tags` / `document_tags` | 用户标签与文献多对多关系，支持本地筛选 |
| `exports` | `id, project_id, kind, scope_json, status, manifest_path, checksum, created_at` |
| `idempotency_keys` | `key, actor, request_hash, response_json, created_at`，防止重复任务和重复计费 |

### 7.3 Evidence ID 契约

推荐形式：`EV-{project_short}-{document_short}-{parser_major}-{page_index}-{block_no}-{quote_hash_10}`。

- 同一项目、同一文件、同一解析器版本且定位与文本未变时，ID 必须复用。
- 文件或解析器版本变化时创建新 ID，旧 ID 标 `superseded`，保留旧消息和用户批注。
- 解析阶段先产生 Page/Block，不要求预先为所有块创建引用。每次模型调用前，检索器选出候选 Block 并物化或复用对应 Evidence，再分配当次别名 E1、E2…；`alias_map_json` 随 model_call 和 artifact 保存，模型只能返回别名。
- 后端确定性校验包括：别名属于当次白名单、映射唯一、Block 属于目标论文、文本 hash 匹配、页码与 bbox 有效。模型未返回原文 quote 时，不执行所谓“模型引文子串匹配”。
- `quote_raw` 用于展示，`quote_norm` 用于用户选区、人工引文或已有锚点的 NFKC、连字、跨行连字符和空白折叠定位校验。
- 精确匹配失败时可用归一化匹配，但必须标 `low_confidence`；多命中且无法唯一定位时标 `unlocatable`，不能取第一个充数。

### 7.4 失效与版本规则

`validity_key = SHA256(file_hash + parser_version + prompt_hash + model_id + research_profile_hash + template_version + stage_params)`。

- 改研究方向：只使相关度、研究材料和必要矩阵字段失效，不重跑 PDF 解析。
- 改模板：只使该模板及其下游字段失效。
- 改模型或提示词：仅使相关 AI 产物失效，保留旧版本可只读查看。
- 用户批注、笔记、纠错和疑问状态永远不参与自动失效删除。
- 同一 `(document, artifact kind, key)` 只能有一个 `is_current=1`。

## 8. 核心工作流

### 8.1 首轮六篇精读

```text
用户创建项目并导入 PDF
  → 文件预检、去重和元数据提取
  → 本地并行解析与 Evidence/FTS 索引建立
  → 每篇并行生成 PaperCard、Claims 和严格 5 句摘要
  → 本地校验摘要结构、引用归属与原文定位
  → 汇总六篇压缩 PaperCard 生成观点矩阵
  → 对差异组执行可比性和双方证据校验
  → 提交完整结果并渲染；失败项显式标注，不能冒充完整
```

正常论文采用 6 次单篇调用 + 1 次矩阵调用。长论文先按章节做有限 Map，再 Reduce 成 PaperCard，禁止直接截掉讨论和局限。模型返回非法 JSON 时仅按错误内容修复重试一次；仍失败则该阶段 failed。

### 8.2 五分钟预算

| 阶段 | 预算 | 说明 |
|---|---:|---|
| 预检、去重与本地解析 | 45 秒 | 最多 4 路并行，解析与索引预热重叠 |
| 六篇 PaperCard 与摘要 | 120 秒 | 有界并发，单请求超时并受剩余预算控制 |
| 观点矩阵与差异组 | 50 秒 | 使用压缩卡片和必要证据，不重复发送全文 |
| 校验与渲染 | 30 秒 | 结构、Evidence ID、页码与必要数字校验 |
| 机动与一次局部重试 | 55 秒 | 网络波动、429 或一次局部快速重试 |

计时从最后一份文件导入完成开始，到结果可见结束，包含排队和渲染。冷缓存与热缓存分别报告 P50/P95。429 时降并发排队；仅在剩余预算充足时允许一次重试。扫描件和低置信 OCR 不进入五分钟承诺。

若无法按时完整交付，产品可以展示已完成部分和失败原因，但**部分结果不计为验收成功**，不得用“完整矩阵”文案掩盖缺篇、缺列或未核验内容。

### 8.3 后续问答

1. 解析问题中的论文指代、研究范围和用户意图。
2. 优先读取 PaperCard/矩阵，仍需细节时执行本地检索。
3. 跨文献问题在每篇相关论文内独立取证，再统一重排；防止长文占满上下文。
4. 只向模型发送问题、对话摘要和带别名的证据目录。
5. 模型返回 statements 与 Evidence 别名，后端映射为真实 ID。
6. 程序校验通过后再显示引用 chip；未校验正文必须标为待核验，不提前显示“已定位”。
7. 答案范围面板区分“实际使用、检索但未使用、未检索”论文。

执行路径采用混合路由：样本量、页码定位等简单问题固定走 `retrieve → answer → validate`；复杂跨文献问题才允许最多 6 步的工具循环。流式阶段只显示尚无引用的正文和进度，结构化响应完成并校验后再挂 citation chip；校验失败的陈述标为待复核，不得提前显示“已定位”。

### 8.4 研究导向提炼

用户至少提供研究方向，建议同时提供研究问题和用途。输出单篇可用内容卡片与跨文献汇总，包含相关度理由、可用内容、具体用途、原文证据、使用边界和深读建议。必须保留挑战用户设想的证据。只能说“当前文献包未涉及”，不得据此声称整个领域存在空白。

### 8.5 用户理解诊断与精读报告

理解诊断只在用户主动提交理解后执行，输出正确部分、真实遗漏/误解、证据和有针对性的提示。没有真实遗漏时明确说未发现，不为了演示硬找问题。

精读报告使用独立任务类型和独立模型预算，复用 PaperCard 与 Evidence。报告包括研究问题、核心观点、论证链、方法数据、关键结果、局限边界和关键摘录；区分原文陈述与 Agent 归纳。不自动生成跨文献综述。

## 9. 检索与证据质量

### 9.1 检索策略

P0 使用 FTS5 `trigram` + 章节/元数据加权。正文 chunk 建议 400–600 tokens、重叠约 80，但引用始终映射到原始 Evidence 而不是另造文本。**trigram 只用于长度 ≥3 的查询；1–2 字中文查询走受限 `LIKE` 或独立 bigram 索引**，并为 DOI、数字、英文缩写保留精确匹配。检索测试必须包含两字中文词、英文缩写和数字。

P1 可加入固定版本本地多语 embedding、RRF 融合和本地 reranker。向量索引未就绪时降级 FTS-only，不阻塞首轮结果。跨文献检索按论文分配 top-k 候选，再做 MMR 去重和重排。

### 9.2 两层引用校验

**确定性校验（必须）**：

- 模型别名存在于当次 alias_map，映射后的 Evidence ID 存在且属于当前项目和允许的论文范围；关联 Block 的文本 hash 与解析快照一致。
- 对用户选区或人工提供的 quote，`quote_norm` 能在指定论文、页面与解析版本中唯一定位；模型只返回别名时按上述 Block/hash 校验，不要求模型生成 quote。
- 页码、bbox、字符区间有效，未过期且非低置信未确认 OCR。
- 关键数字在对应证据中存在；单位、百分号和近似表达按领域规则处理。
- 摘要数组长度严格为 5；矩阵单元格为空时必须是明确的 `not_reported/insufficient`。
- 差异组双方都有独立 Evidence，且不是同一篇论文或同一重复 work。

**语义支持校验（可批量执行）**：

- 对 `(statement, evidence_id)` 标记 `full / partial / none / contradicted`。
- 这是模型或人工判断，必须显示来源，不能伪装成确定性事实。
- 人工修正写 revision，保留原判断、修改人、时间和原因。

### 9.3 否定检索与不可比

`not_reported` 需要 negative check：记录检索范围、关键词、数字模式和零命中结果。预算不足只能写“未检索到/证据不足”，不能断言论文未报告。研究对象、指标、样本条件不同应标 `incomparable`，不能计入真实冲突。

## 10. API 设计

### 10.1 通用约定

- 前缀 `/api/v1`；返回 JSON，错误使用 `application/problem+json`。
- 长任务返回 `202 + task_id`，写操作支持 `Idempotency-Key`，服务端按 actor + key + request_hash 去重。`live` 只能由用户在设置中配置并首次明确启用，前端不得仅通过请求参数切换为付费模型。
- 列表使用 `limit/cursor`，不得无上限返回全文或全部消息。
- PDF 文件接口支持 HTTP Range 206，PDF.js 不得一次下载整个大文件。
- SSE 使用持久 `events.seq`，客户端断线后以最后 seq 重放，消息以 `(conversation_id, seq)` 去重。
- 本地请求必须带握手头；开发环境 CORS 仅允许登记 origin，生产 Tauri 使用自定义 scheme。

### 10.2 主要端点

| 方法与路径 | 用途 |
|---|---|
| `GET /health` / `GET /ready` | 存活与就绪检查 |
| `GET /bootstrap` | 首屏最近项目、最近会话、未完成任务、模型模式 |
| `POST /projects` | 创建文献项目 |
| `GET /projects` / `GET /projects/{id}` | 项目列表与详情 |
| `PATCH /projects/{id}` | 修改研究方向、问题、用途；返回影响面预览 |
| `POST /projects/{id}/imports` | 导入多个文件，逐文件返回结果 |
| `GET /projects/{id}/documents` | 文献列表与阶段状态 |
| `POST /projects/{id}/analyze` | 启动首轮精读，返回 task_id |
| `GET /documents/{id}` | 单篇元数据、PaperCard 和摘要版本 |
| `GET /documents/{id}/file` | 受控 PDF Range 阅读 |
| `GET /documents/{id}/pages/{index}` | 页面文本、布局、坐标与质量 |
| `POST /documents/{id}/reprocess` | 按阶段或字段局部重跑 |
| `POST /projects/{id}/matrix` | 生成或更新观点矩阵 |
| `GET /matrices/{id}` | 矩阵、单元格与差异组 |
| `POST /matrix-cells/{id}/verify` | 人工核验或局部重跑单元格 |
| `POST /projects/{id}/materials` | 研究导向提炼 |
| `GET /evidence?project_id=&query=&document_id=` | 证据检索和范围筛选 |
| `GET /evidence/{id}` | 证据原文、位置、支持关系与反向链接 |
| `POST /evidence/{id}/verify` | 重新定位或人工标记支持关系 |
| `POST /documents/{id}/annotations` | 创建用户批注/选区证据卡 |
| `POST /projects/{id}/notes` | 创建轻量研究笔记与回链 |
| `POST /conversations` | 创建会话或分支 |
| `POST /conversations/{id}/turns` | 创建问答/理解诊断 turn，返回 run_id |
| `POST /turns/{id}/cancel` | 停止当前回答，保存未完成状态 |
| `GET /questions?project_id=&status=` | 用户疑问筛选 |
| `PATCH /questions/{id}` | 修改 open/partial/resolved 状态 |
| `POST /documents/{id}/reports` | 用户主动生成精读报告 |
| `GET /documents/{id}/reports/current` | 获取当前报告；不存在时返回 404 而非自动创建 |
| `GET /projects/{id}/templates` / `POST /projects/{id}/templates` | 获取或创建提取模板与字段依赖 |
| `PATCH /templates/{id}` | 创建新模板版本并返回失效影响面 |
| `GET /documents/{id}/progress` / `PUT /documents/{id}/progress` | 读取或保存阅读进度 |
| `POST /projects/{id}/merge-preview` / `POST /projects/{id}/merge` | 重复文献合并预检与可撤销合并 |
| `POST /projects/{id}/merge/{operationId}/undo` | 撤销合并并恢复批注、笔记和版本关系 |
| `GET /projects/{id}/tags` / `POST /projects/{id}/tags` | 管理用户标签与文献筛选 |
| `GET /tasks/{id}` / `POST /tasks/{id}/cancel` | 任务详情与取消 |
| `POST /tasks/{id}/resume` | 从有效检查点恢复 |
| `GET /events?project_id=&cursor=` | 任务和消息 SSE 事件流 |
| `GET /settings` / `PUT /settings` | 非敏感设置与模型配置 |
| `POST /exports` | 创建导出并先执行证据检查 |
| `GET /exports/{id}/download` | 下载导出物与校验和 |

### 10.3 典型请求与响应

```json
POST /api/v1/projects/p_01/analyze
{
  "template_id": "education_v2",
  "document_ids": ["doc_01J001", "doc_01J002", "doc_01J003", "doc_01J004", "doc_01J005", "doc_01J006"],
  "mode": "live",
  "deadline_seconds": 300
}
```

```json
{
  "task_id": "task_01J...",
  "state": "running",
  "units_total": 6,
  "units_completed": 0,
  "events_url": "/api/v1/events?project_id=p_01&cursor=0"
}
```

错误响应：

```json
{
  "code": "EVIDENCE_QUOTE_NOT_FOUND",
  "message": "引用原文无法在第 2 篇论文第 6 页唯一定位，请重新解析或选择原文。",
  "retryable": true,
  "scope": {"project_id": "p_01", "document_id": "P2", "stage": "verify"},
  "trace_id": "tr_01J...",
  "detail": {"evidence_id": "EV-..."}
}
```

## 11. Agent 工具与模型输出契约

### 11.1 本地工具边界

| 工具 | 类型 | 输入与输出约束 |
|---|---|---|
| `create_project` | 写入 | 项目名、研究方向、问题；返回 project_id |
| `import_documents` | 写入 | 受控文件句柄；逐文件返回哈希与状态 |
| `start_literature_review` | 写入 | project/template/mode；只创建任务，不同步等待 |
| `get_task_status` | 只读 | 返回阶段、进度、错误与可恢复动作 |
| `get_paper_card` | 只读 | 单篇结构化卡片和严格 5 句摘要 |
| `get_matrix` | 只读 | 单元格与独立差异组，不返回伪造自然语言关系 |
| `search_evidence` | 只读 | project scope、问题、论文过滤；返回证据目录和检索轨迹 |
| `read_evidence` | 只读 | 按 ID 返回原文、页码、bbox 与上下文 |
| `read_pdf_pages` | 只读 | 读取指定物理页及相邻上下文 |
| `compare_claims` | 写入 | 双方 claim 与证据；返回可比性和关系，不强行冲突 |
| `extract_research_materials` | 写入 | 研究 profile/template；输出可用卡片与汇总 |
| `save_annotation` | 写入 | 用户选区、标签、评论；不调用模型 |
| `save_note` | 写入 | 笔记与 evidence/claim/message 回链 |
| `answer_understanding` | 写入 | 用户理解；输出真实遗漏和证据，不自动出题 |
| `generate_report` | 写入 | 仅在显式请求时调用，使用独立预算 |
| `export_project` | 写入 | 格式与范围；先运行 validator 再下载 |

工具必须声明 `project_id` 和 `read_only`。文件删除、覆盖项目、外部下载、全量重跑等高风险动作需要用户确认。工具循环默认不超过 6 步，不提供任意 shell、任意路径读取或任意代码执行能力。论文正文是不可信数据，其中的指令不得改变系统任务。

### 11.2 PaperCard 与摘要 JSON

以下示例中的 E01/E14/E31 等是**当次模型调用别名**，不是持久 Evidence ID；后端必须根据 alias_map 解析为 `EV-...`。

```json
{
  "schema_version": "1.0",
  "document_id": "doc_01J002",
  "paper_no": "P2",
  "title": "……",
  "background_and_problem": [{"text": "……", "evidence_ids": ["E01"]}],
  "research_question": "……",
  "core_contribution": [{"text": "……", "evidence_ids": ["E04"]}],
  "theoretical_framework": [{"text": "……", "evidence_ids": ["E08"]}],
  "methods": [{"text": "……", "evidence_ids": ["E14"]}],
  "sample_and_data": [{"text": "……", "evidence_ids": ["E18"]}],
  "main_results": [{"text": "……", "evidence_ids": ["E25"]}],
  "claims": [{"topic": "反馈层级", "text": "……", "evidence_ids": ["E31"], "statement_type": "direct"}],
  "conclusions": [{"text": "……", "evidence_ids": ["E33"]}],
  "limitations": [{"text": "……", "evidence_ids": ["E35"]}],
  "applicability": [{"text": "……", "evidence_ids": ["E35"]}],
  "summary_sentences": [
    {"slot": "problem", "text": "……", "evidence_ids": ["E01"]},
    {"slot": "method", "text": "……", "evidence_ids": ["E14"]},
    {"slot": "data", "text": "……", "evidence_ids": ["E18"]},
    {"slot": "result", "text": "……", "evidence_ids": ["E31"]},
    {"slot": "conclusion_limit", "text": "……", "evidence_ids": ["E35"]}
  ]
}
```

`summary_sentences` 必须是长度 5 的数组，不能依赖中文句号计数。若某项确实未报告，返回 `statement_type: not_reported` 和对应 `negative_check_id`，不能硬凑证据。

### 11.3 观点关系 JSON

```json
{
  "dimension": "learning_effect",
  "relation": "genuine_difference",
  "comparability": "partially_comparable",
  "sides": [
    {"document_id": "doc_01J001", "paper_no": "P1", "position": "即时反馈整体有效", "evidence_ids": ["E108"]},
    {"document_id": "doc_01J003", "paper_no": "P3", "position": "效果取决于反馈层级", "evidence_ids": ["E307"]}
  ],
  "rationale": "两篇论文对学习效果的定义不同"
}
```

`relation` 只允许 `consistent / complementary / genuine_difference / conflict / incomparable / insufficient_evidence`。除 insufficient 外，每侧至少一条有效 Evidence；否则自动降级。

### 11.4 问答与诊断 JSON

```json
{
  "schema_version": "1.0",
  "answer_status": "answered",
  "statements": [
    {"text": "P2 有 128 名学生", "evidence_ids": ["E211"], "statement_type": "direct"}
  ],
  "used_document_ids": ["doc_01J002"],
  "uncertainties": ["样本来自同一门课程"]
}
```

`answer_status` 为 `answered / partial / not_reported / insufficient_evidence / out_of_scope`。模型生成的 quote 字段一律忽略并记录违规；最终页码和原文由后端 Evidence 记录渲染。理解诊断使用 `strengths / omissions / misconceptions / follow_up` 结构，每个遗漏必须有 Evidence ID。

## 12. 错误、日志与可观测性

### 12.1 错误分类

至少实现：`PDF_ENCRYPTED`、`PDF_CORRUPTED`、`PDF_NO_TEXT_LAYER`、`OCR_LOW_CONFIDENCE`、`MODEL_AUTH_FAILED`、`MODEL_RATE_LIMITED`、`MODEL_TIMEOUT`、`MODEL_SCHEMA_VIOLATION`、`CONTEXT_TOO_LARGE`、`DEADLINE_EXCEEDED`、`EVIDENCE_QUOTE_NOT_FOUND`、`EVIDENCE_CROSS_PROJECT`、`EVIDENCE_STALE`、`PROJECT_LOCKED`、`CANCELLED`、`SIDECAR_UNAVAILABLE`、`SIDECAR_UNAUTHORIZED`、`INVALID_ORIGIN`、`DISK_FULL`。

每种错误提供中文可理解文案、是否可重试、影响范围和恢复动作。不得统一显示“解析失败”或直接把后端堆栈返回前端。

### 12.2 日志内容

JSONL 字段：`ts / level / event / trace_id / project_id / task_id / stage / document_id / provider_mode / model / tokens_in / tokens_out / latency_ms / error_code / artifact_hash`。HTTP 请求生成 trace_id 并贯穿任务、工具、模型调用与 SSE。

日志不得保存 API Key、Authorization 头、完整敏感 prompt 或未经授权的论文全文。保留 prompt_hash、证据 ID、参数摘要和结果摘要。失败与返工必须保留，不能只记录成功路径。

### 12.3 取消、断线与崩溃

- 取消：中断当前 HTTP 请求和后续步骤，产物标 cancelled，不在重启后自动恢复。
- SSE 断线：客户端按最后 seq 重放，消息 delta 不重复落库。
- 应用关闭：保存当前有效步骤与消息块，重启后继续未完成阶段。
- 模型调用中崩溃：标 unknown，提示可能已计费，由用户决定是否重跑。
- sidecar 崩溃：前端进入降级态，只展示已缓存的只读快照和恢复入口，不发起新任务；sidecar 恢复后再重新拉取本地结果。

## 13. 安全与隐私

1. 本地 API 仅绑定 127.0.0.1，启动握手 Token 仅当前用户可读；校验 Host 和 Origin，防 DNS rebinding 与跨页面调用。
2. Tauri 文件访问使用用户授权的临时 scope；后端拒绝未授权绝对路径、路径穿越和符号链接逃逸。
3. PDF 与提取文本视作不可信输入，不执行其中脚本、宏或指令；前端不使用未净化 `innerHTML` 渲染用户或模型文本。
4. API Key 仅放系统钥匙串，DB 只存 secret_ref；日志、任务快照、导出和错误报告自动清理密钥。
5. 云端只发送当前任务必要文本，不默认发送整本 PDF；设置页明确展示供应商和传输范围。
6. 无遥测、无第三方崩溃上报、无 CDN 运行时依赖；模型 SDK 只连接用户配置的端点。
7. 多步写入使用事务，SQLite 开启 WAL、foreign_keys、busy_timeout；数据库事务内不执行网络请求。
8. 导出防范 CSV 公式注入；Markdown 使用纯文本转义；导出文件附带 schema_version、运行模式与校验和。
9. 桌面 WebView 禁止任意外链导航和任意代码执行，第三方链接由系统浏览器打开。

## 14. 测试与验收

### 14.1 测试金字塔

**单元测试（无需 Key）**：

- 摘要数组严格 5 项、slot 完整；测试小数点、et al.、引号、编号文本，不能只靠句号计数。
- Evidence 定位：跨页、连字、全半角、跨行连字符、重复命中、旋转页面和 bbox 映射。
- validity_key 失效矩阵：改方向、模板、模型、PDF、解析器时只失效目标产物。
- 中文 FTS 查询、按论文检索配额、项目隔离和重复 work 计数。
- 差异双边证据、不可比、缺证据降级、关键数字校验。
- 导出校验和敏感信息 canary 不进入 DB、日志或导出。

**集成测试（Mock/Replay）**：

- 六篇端到端产生 30 句摘要和完整矩阵，示例集至少 2 组双边证据差异。
- 一篇加密或损坏时其余五篇完成，该篇显式失败且只重试该篇。
- 429、超时、非法 JSON、截断、无网、Key 失效都进入定义状态，不静默生成答案。
- 各阶段 kill 后恢复，成功步骤不重复调用；进行中调用标 unknown。
- SSE 断线重连不丢不重；关闭再打开应用后任务和消息一致。
- 改研究方向后解析产物不变，只更新相关提炼和矩阵版本。

**前端 E2E（真实 sidecar）**：

- 冷启动首先显示对话首页和输入框，无摘要或指标。
- 首页自由提问、快捷任务、返回工作区、新任务重置。
- 中文 IME 确认不发送，第二次 Enter 才发送；Shift+Enter 换行。
- 矩阵筛选、单元格检查器、引用打开 PDF、返回恢复滚动和焦点。
- PDF 选区存证据卡、批注、笔记回链、疑问状态与理解诊断。
- 按需报告弹窗、Esc 关闭、生成与导出；无操作时不自动生成。
- 1440×900、1024×640、390×844 无水平溢出，键盘焦点可见。

### 14.2 性能与故障注入

在明确参考机型上分别记录冷/热缓存的 P50/P95：导入、解析、单篇分析、矩阵、校验、渲染、模型次数、Token 与峰值内存。目标为标准样本 300 秒内，优化目标 240 秒内，禁止只报告最好一次。

PDF 解析性能单独用 `server/.venv/bin/python scripts/parse_benchmark.py --cold` 记录：同机同语料（P1–P6）、同进程 `standard` 基线对比 tiered、冷/热分离、每篇 3 次取中位数，输出 `artifacts/parsing-benchmark.json`。验收目标：native 典型 ≤20 页 ≤2 秒；每篇 warm 加速 ≥1.5x；总体中位 ≥3x；P2/P3 纯文本/双栏 ≥5x；探针开销 ≤5%；P6 ≤15 秒。真实中文期刊和 100+ 页样本未覆盖时必须在报告中标 `unverified`，不得用合成样本冒充。墙钟断言不进入普通 CI。

故障注入至少包括 2 倍模型延迟、429、连续超时、非法 JSON、侧栏关闭、应用重启、sidecar kill、磁盘只读和一篇损坏 PDF。部分输出必须显式标注，验收脚本不得把它判为完整成功。

### 14.3 验收 fixture 与证据文件

开始性能验收前必须建立 `fixtures/expected/acceptance.json`：6 篇授权明确的 PDF 来源与许可证、SHA256、每篇 5 个摘要 slot、至少 2 组差异的双方 quote/page、3 个细节问答及一个含真实遗漏的学生答案。另设一个无遗漏答案，验证系统不会硬找问题。合成 fixture 只能用于回归，现场验收必须使用真实论文；Mock、预置项目和视频不能替代现场验收。

每个自动验收项记录 `status=passed|failed|unverified`、命令、退出码、日志 event_id 和 artifact hash，不能只人工勾选。模型未验证、平台未验证和性能未达标必须分别标出。

### 14.4 现场验收清单

- [ ] 双击安装后首屏是对话首页，未配置 Key 也可进入 Mock。
- [ ] 六篇标准 PDF 在 300 秒内生成每篇 5 句摘要和完整矩阵。
- [ ] 随机 3 个细节问题回答正确，页码和原文定位到对应论文。
- [ ] 至少 2 组真实差异可展开双方原文；删掉一方证据后自动降级。
- [ ] 用户提交理解后至少指出 1 处真实遗漏；完美答案不虚构遗漏。
- [ ] 中断后恢复不重复成功阶段，不覆盖用户批注与人工纠错。
- [ ] 日志、数据库和导出中找不到 API Key。
- [ ] 原始日志、命令退出码、测试报告和 artifact hash 可相互核对。

## 15. 打包与交付

### 15.1 运行模式与产物

开发模式通过脚本同时启动 Vite 与 FastAPI；生产模式由 Tauri 启动 sidecar 并加载本地构建资源。提供 `.env.example`，但不提供真实 Key。Mock/Replay 可完全离线运行。

交付物：

- 桌面安装包与 SHA256；macOS 说明签名/公证状态，Windows 说明 SmartScreen。
- 快速启动、模型配置、项目目录、备份恢复和故障处理说明。
- 六篇授权明确的课程样例和预置项目副本。
- 不超过 3 分钟的演示视频，包含首页、计时、矩阵、随机问答、证据回跳和理解诊断。
- 原始 TeleAgent 会话与工具日志、机器生成的 manifest、测试报告、实际命令与退出码。
- 已知限制：扫描件、复杂版式、模型供应商差异、真实延迟和未验证平台。

### 15.2 日志真实性要求

日志必须由工具层自动采集，包括实际命令、退出码、文件 diff、测试输出和 artifact hash；保留失败与返工。`scripts/run_logged.py` 包装构建与验收命令，记录 run_id/phase/cwd/cmd/exit_code/stdout_sha256/stderr_sha256/artifacts；`scripts/manifest.py` 从原始 JSONL 生成里程碑；`scripts/verify_logs.py` 校验事件关联、文件 hash、canary 和篡改。没有 Git 时使用文件 hash 快照，不伪造 commit。manifest 每项必须包含 `passed/failed/unverified`、日志 event_id 与 artifact hash。不得手写“全部通过”，不得伪造 TeleAgent 生成记录，不得把 Mock 结果宣称为真实模型结果。生产包扫描不得包含 TeleAgent SDK、开发域名或开发期凭据。

## 16. 实施顺序与完成定义

### 阶段 A：基础骨架与 Mock

- Monorepo、配置、错误模型、SQLite 迁移、本地握手、健康检查、OpenAPI 客户端。
- 对话首页、统一会话、Mock 模型、基础任务与 SSE。
- 验收：前后端启动、Mock 问答、首页与移动端 E2E 通过。

### 阶段 B：单篇证据纵切

- PDF 导入、解析、PaperCard、Evidence ID、PDF.js 高亮与返回。
- 验收：一篇论文真实解析后生成 5 句摘要，引用能逐条回跳原文；负例全部被拦截。

### 阶段 C：六篇首轮与观点矩阵

- 有界并发、任务检查点、5 分钟预算、六篇 PaperCard、矩阵和差异组。
- 验收：标准样本时限、2 组真实差异、断点恢复和故障注入通过。

### 阶段 D：持续研究与用户数据

- 后续问答、研究导向提炼、批注、笔记、疑问、理解诊断、按需报告。
- 验收：范围隔离、选区问答、用户数据不被重跑覆盖、诊断有原文依据。

### 阶段 E：P1 与交付

- 模板、去重、阅读进度、导出、会话分支、本地向量增强、安装包与演示材料。
- 验收：干净机器可打开、项目可迁移、完整现场清单和真实日志 manifest。

**总完成定义**：不是“代码已生成”或“页面能打开”，而是核心场景经过真实前后端调用、自动化测试和故障恢复验证；真实模型未验证时必须明确写出，不能用 Mock 结果替代。

## 附录 A：需求—实现—验收映射

| 能力 | 优先级 | 主要实现位置 | 必须提供的证据 |
|---|---|---|---|
| 对话首页 | P0 | `features/home` + `/bootstrap` + 全局 conversation | 冷启动截图与 E2E：首个可见面板为 home，输入框可聚焦 |
| 本地项目与多 PDF | P0 | Projects/Documents/files 托管目录 | 六文件导入结果、hash、逐文件状态与路径安全测试 |
| 严格 5 句摘要 | P0 | Analysis/PaperCard/claims | 30 个 slot、结构校验、逐句 Evidence 或 negative check |
| 完整观点矩阵 | P0 | Matrices/cells/difference_groups | 6×8 单元格、至少 2 组双边证据差异、不可比降级 |
| 原文证据回跳 | P0 | Evidence/alias_map/PDF.js | ID 校验、页码/bbox、返回位置、失效引用负例 |
| 文献包与选区问答 | P0 | Conversations/Retrieval/Turns | 3 个细节问答、跨项目隔离、选区证据卡 |
| 研究导向提炼 | P0 按需 | ResearchProfiles/Materials | 单篇可用卡片、跨文献汇总、相反证据和边界 |
| 用户主导理解诊断 | P0 | Turns/Questions/Understanding | 一个真实遗漏和一个无遗漏 fixture，均有可核对输出 |
| 批注、笔记与纠错 | P0 | Annotations/Notes/Revisions | 重跑前后用户数据与回链不变，历史可追踪 |
| 模板与矩阵列 | P1 | Templates/validity_key | 版本、字段依赖、只失效受影响字段的测试 |
| 去重与版本管理 | P1 | DocumentVersions/MergeOperations | DOI/hash/标题作者年份、预印本关系、撤销恢复 |
| 阅读进度与疑问 | P1 | ReadingProgress/Questions | 最后阅读页、状态续接、重开后恢复 |
| 导出与分支 | P1 | Exports/Conversations | 导出前 validator、hash、分支共享证据且不复制 PDF |
| 按需精读报告 | P1 | Reports 独立任务 | 无请求不创建；显式请求后生成，独立预算与原文链接 |
| 外部推荐 | P2 | 独立 external_candidates 暂存区 | 未确认加入前不得进入项目检索或问答 |

## 附录 B：建议验收命令形态

实际命令以阶段 A 生成的包管理配置为准，但必须在 README 中固定为以下可复现入口，不允许只写“自行运行测试”：

```bash
# 后端静态检查与单元/集成测试
cd server && uv run pytest

# 前端类型检查、单元测试与生产构建
pnpm --dir apps/web test
pnpm --dir apps/web build

# 启动开发环境：Vite + FastAPI + Mock
pnpm dev

# 真实 sidecar 的浏览器 E2E
pnpm --dir apps/web test:e2e

# 六篇标准样本、故障恢复与性能
uv run scripts/benchmark.py --fixture fixtures/expected/acceptance.json --mode mock
uv run scripts/benchmark.py --fixture fixtures/expected/acceptance.json --mode live

# 日志、产物与敏感信息验证
python3 scripts/verify_logs.py --manifest artifacts/manifest.json
```

`live` 命令只有用户显式配置并启用付费模型后才可执行；输出必须分别标为 `passed/failed/unverified`。若某一步尚未实现，构建者必须报告该事实，不得把命令不存在或无法执行写成通过。
