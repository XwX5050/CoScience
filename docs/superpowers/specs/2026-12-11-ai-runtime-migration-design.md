# AI 生成内核统一迁移设计（Pi Runtime，AISPEC12）

| 项 | 值 |
|---|---|
| 状态 | 已定稿，可实施 |
| 日期 | 2026-12-11 |
| 依赖 | M11《AIRUNTIME11 generation kernel survey》 |
| 目标版本 | CoScience 0.2.0 |
| 范围 | 所有线上 AI 生成路径、独立 AI runtime、Python 集成、打包、迁移与验收 |
| 唯一需要修改的交付物 | `docs/superpowers/specs/2026-12-11-ai-runtime-migration-design.md` |

本文是实现契约，不是候选方案比较。所有架构选择已经确定；实现者不得再选择 provider 传输层、Agent 循环、结构化输出机制、密钥位置或迁移顺序。

## 0. 决策摘要

| 编号 | 决策 | 直接后果 |
|---|---|---|
| D1 | 使用 `@earendil-works/pi-ai@1.9.1` 作为唯一 provider 传输/流式/usage/retry/abort 内核 | Python 不再直接访问任何模型供应商 HTTP/SSE |
| D2 | 使用 `@earendil-works/pi-agent-core@1.9.1` 的 `Agent` 作为唯一多轮模型-工具循环 | runtime 与 Python 都不得再写 turn/tool 调度循环 |
| D3 | 用 Bun 编译独立可执行文件 `coscience-ai-runtime`，HTTP/SSE 只监听 `127.0.0.1` | 不依赖系统 Node；Tauri 同时管理 Python 与 AI 两个 sidecar |
| D4 | Python 保留文献、证据、SQLite 任务、调用账本、引用校验、缓存 identity 和最终持久化 | Python 仍是前端唯一 HTTP/SSE 入口 |
| D5 | 结构化生成统一用 Pi Tool + `constrainedSampling: {type:"json_schema", strict:"prefer"}`，Python 做领域校验 | 不再用提示词 + 手写 JSON 解析作为唯一契约；`strict:"require"` 只在能力已声明时使用 |
| D6 | 卡片、矩阵、材料改为预分组 + 组级检查点；不再依赖一次大输出 | 首次调用即分组；截断时递归二分；组失败不污染整张卡片/矩阵 |
| D7 | 密钥只进入 AI runtime 进程内存；Python、SQLite、日志、事件、导出、WebView 均不持有 | Tauri 启动 runtime 后用 admin token 通过 loopback 注入配置；Python 只拿到请求 token |
| D8 | 迁移分两层：先原子切换全部线上 provider I/O 到 runtime（保留旧契约），再逐阶段切换 Tool 契约 | 每个阶段可独立回退到 `legacy_json`，但回退仍走 runtime，不需要把密钥交回 Python |
| D9 | `ModelCall` 保留 intent-before-dispatch，并增加 runtime/usage/group 的可加字段 | 账本仍是计费与崩溃恢复的唯一权威 |
| D10 | 不在本迁移中让模型自主调用检索工具（M11 的 3b） | 聊天仍由 Python 预检索；Agent 的工具体只用于提交最终结构，避免新增 Python→runtime 回调与副作用面 |

### 0.1 非目标

- 不迁移 MinerU/PDF 解析、BGE 向量、FTS5 检索、引用定位与证据回跳；这些留在 Python。
- 不改变前端 `message.delta`、`message.completed`、任务事件和 REST 契约。
- 不改变卡片/矩阵的领域字段、证据白名单规则、差异组判定规则。
- 不把 SQLite、任务队列、账本或 artifacts 搬进 runtime。
- 不实现模型自主检索/读文件/shell/网络工具。
- 不承诺供应商真实可用性或固定延迟；只定义可验证的本机行为。

### 0.2 已排除方案

- **DeepSeek Harness 不作为底座**：M11 已核对官方 SDK/JSON-RPC，缺少 per-prompt cancel、session close 和 per-prompt result；0.3.0-alpha.1 为 developer preview；DSH_HOME 会话存储与 SQLite 形成第二套持久化；完整 profile 的文件/shell/浏览器/沙箱工具面过大。若未来要采用，必须同时补上 SDK 级取消/关闭、稳定 1.0、可裁剪最小 research profile 和与 SQLite 的明确边界，另立设计。
- **不保留 Python 自研 provider 内核**：`adapters/transport/streaming/cancellation` 的 provider 部分在 P1 停止使用、P7 删除；不得以“兼容/回退”为名继续维护第二套传输。
- **不自写替代 Agent 循环**：任何 turn 计划、消息累积、工具结果回填、并行工具调度都不允许在 runtime 或 Python 重写；需要多轮时只用 `pi-agent-core` 的 `Agent`。

## 1. 不变量

实现必须同时满足以下不变量；任何测试或代码审查发现违反即为阻断缺陷。

1. **I1 前端单入口**：WebView 只访问 Python 的 loopback HTTP/SSE。AI runtime 不向 WebView 暴露，不配置 CORS。
2. **I2 唯一 provider 出口**：线上 `live` 模式下，只有 `coscience-ai-runtime` 可以向模型供应商发起 HTTP/WebSocket 请求。Python 中不得存在构造 provider URL、Authorization 或解析 provider SSE 的生产代码。
3. **I3 密钥边界**：provider API key 和可能含密钥的自定义 header 只存在于 Tauri 钥匙串、Tauri 进程内存、AI runtime 进程内存。Python 环境变量、SQLite、日志、事件、导出、错误详情、WebView 存储中不得出现。
4. **I4 账本先行**：每个顶层生成请求在发出前写 `model_calls.intent`；失败、取消、崩溃后状态可判定。账本只记录元数据，不记录 prompt、响应正文或密钥。
5. **I5 领域校验不可绕过**：runtime 只做传输、工具参数结构校验和至多一次纠错；证据别名、跨项目/跨论文归属、引用方向、数字一致性、`not_reported` 规则一律由 Python 校验。runtime 通过的结果也必须经过 Python `clean_and_validate` 和阶段校验。
6. **I6 不自写 Agent 循环**：唯一的多轮模型-工具调度是 `pi-agent-core` 的 `Agent.prompt/continue/finishTurn/prepareNextTurn/abort`。runtime 的 `while` 只允许用于固定次数的传输重试、一次结构纠错、一次长度恢复；不得实现消息累积、工具结果回填、turn 计划或工具并行调度。
7. **I7 单一协议**：Python 与 runtime 之间只有本文第 5 节的 `protocol_version=1`。不得新增 stdio、Unix socket、WebSocket 或第二套 JSON-RPC。
8. **I8 缓存兼容**：materials/report 的 identity、card/matrix 的 validity key 公式保持不变；只通过显式的 logic/stage version 升级触发一次可解释的失效，不把 runtime 版本、临时 prompt 文本或 provider revision 偷偷混入旧键。
9. **I9 可取消/可截止**：用户取消、任务截止、Python 退出、runtime 退出、HTTP 连接断开都必须能停止在途 provider 请求；取消后 1 秒内不得继续产生可见输出。
10. **I10 runtime 无持久化**：runtime 不读写 SQLite、不写 artifacts、不写请求/响应文件；只允许 stderr 结构化日志和最多 10 分钟的内存请求状态。

## 2. 现状基线

### 2.1 生成入口清单

M11 已确认全仓 11 个 `complete_json/complete_text` 引用（gateway 内 2 个定义，业务 9 处），归并为 7 类生成阶段：

| 阶段 | 当前入口 | 输出契约 | 流式 | 当前恢复 | 持久化 |
|---|---|---|---|---|---|
| `query_rewrite` | `server/app/services/query_rewrite.py:27/:52` | `{keywords: string[]}` | 否 | 任意非取消错误降级本地关键词 | 仅 `ModelCall` |
| `chat_text`（smalltalk） | `server/app/services/chat.py:1280` 调 `gateway.complete_text` | 纯文本 | 是 | 截断恢复 1 次 | `Turn/Message` |
| `chat` | `server/app/services/chat.py:876` | `statements[]/answer_status/uncertainties` | 是（raw JSON 经 `StatementTextStream`） | 截断恢复 1 次 + JSON 修复 1 次 | `Turn/Message/MessageEvidenceLink/Event` |
| `understanding` | 同路由，`chat.py:852/:876` | 同 chat + `student_answer` | 否 | 同上 | 同上 |
| `paper_card` | `server/app/services/paper_cards.py:664`，首次 `:768`，分组 `:581`，依赖字段 `:850` | 5 句摘要 + 9 字段 + `template_fields` | 否 | 首次截断后才分组；组内截断不再恢复 | `PaperCard/Claim/EvidenceLink` |
| `matrix` | `server/app/services/matrices.py:474`，单次调用 `:668` | 单个大 JSON `cells`（N×8）+ `difference_groups` | 否 | 仅 gateway 截断 1 次；无分组 | `Matrix/MatrixCell/DifferenceGroup/Claim` |
| `materials` | `server/app/services/materials_reports/materials_generation.py:163` | `cards[] + summary + challenges` | 否 | gateway 截断 1 次；无分组 | `Artifact` |
| `report` | `server/app/services/materials_reports/report_generation.py:123` | `sections[] + key_quotes` | 否 | gateway 截断 1 次；无分组 | `Report/Artifact` |

非生成型本地 AI（MinerU 解析、BGE 向量）不在本迁移范围。

### 2.2 现有缺口（迁移必须修复）

- 矩阵一次请求承载 6×8=48 个 cell，默认输出预算 4000；缺 cell 只标 `partial + MATRIX_INCOMPLETE`，没有恢复路径（`server/app/llm/gateway.py:177`、`server/app/services/matrices.py:668`）。
- 卡片先尝试整卡，截断后才分组；大模板会先支付一次必然失败的调用（`paper_cards.py:768` → `:581`）。
- materials/report 调用未传 `deadline_at/cancel_event`，客户端断开后仍可能继续计费（`materials_generation.py:163`、`report_generation.py:123`）。
- JSON 契约主要靠提示词和手写解析；字段名错误、假别名、缺字段只能 `MODEL_SCHEMA_VIOLATION` 后人工重试。
- 错误分类有两套映射；5xx 被映射成 `MODEL_TIMEOUT`；`MODEL_SCHEMA_VIOLATION` 默认 retryable 会诱导重复付费（`server/app/llm/transport.py:127`、`server/app/errors.py:12`）。
- 自研 LLM 层约 2,797 行（gateway 922 + adapters 969 + streaming 554 + transport 232 + cancellation 88 + validation 32），另有 smalltalk 路由约 275 行。

### 2.3 现有兼容面（不得破坏）

- 前端事件：`message.delta` 携带累计快照、`message.completed` 携带最终 `content`；`turn.started/turn.completed`、任务事件保持原样。
- 错误码：`ERROR_CATALOG` 中的用户可见 code 与 HTTP 状态保持；新增内部 code 只在 Python 内映射，不直接暴露。
- 账本：`ModelCall` 的 intent/succeeded/failed/cancelled/unknown 语义保持。
- 缓存：`server/app/services/validity.py` 与 `server/app/services/materials_reports/identity.py` 的公式保持；只允许显式版本升级。
- 产品行为：桌面仅 `live`；mock/replay 只用于测试。

## 3. 目标架构

### 3.1 进程与职责

```
┌──────────────────────────── Tauri desktop shell ────────────────────────────┐
│  settings.json (non-secret profiles)        OS Keychain (API key / headers)  │
│  admin token ──PUT /v1/config──┐             request token                    │
│                                │                                             │
│   spawn + health + restart     ▼                                             │
│  ┌──────────────────────┐   ┌──────────────────────────────┐                 │
│  │ coscience-ai-runtime │   │ Python FastAPI sidecar        │                 │
│  │ Bun-compiled TS      │◄──│ AiRuntimeClient (HTTP/SSE)    │                 │
│  │ pi-ai + agent-core   │   │ 文献/证据/SQLite/任务/账本/校验 │                 │
│  │ key in memory only   │   │ 不持有 key                     │                 │
│  └──────────┬───────────┘   └──────────────┬───────────────┘                 │
│             │ HTTPS/WSS                     │ HTTP/SSE 127.0.0.1              │
│             ▼                               ▼                                │
│        Model provider                  WebView (只连 Python)                  │
└──────────────────────────────────────────────────────────────────────────────┘
```

| 组件 | 负责 | 明确不负责 |
|---|---|---|
| Tauri | 钥匙串、provider profiles、两个 sidecar 生命周期、端口/token、启动顺序、健康与重启、签名/打包 | 生成、领域校验、SQLite |
| AI runtime | provider 鉴权、HTTP/SSE、text/thinking/tool-call 事件、Pi Agent 循环、重试/退避、AbortSignal、超时、usage/cost、错误归一化、工具参数结构校验 | 检索、证据、引用校验、SQLite、任务、持久化、密钥落盘 |
| Python | 检索、证据别名白名单、prompt/JSON Schema 构建、领域校验、任务/检查点、账本、artifacts、缓存 identity、前端 API/SSE | 任何 provider 传输或密钥持有 |
| WebView | 展示、输入、取消 | 直连 runtime、读取密钥 |

### 3.2 启动与关闭顺序

**启动（Tauri）**：

1. 选择空闲端口 `ai_port`（从 8876 起）与 `py_port`（从 8765 起）；生成 256-bit `ai_token`、`ai_admin_token`、`py_token`。
2. 启动 AI runtime：`COSCIENCE_AI_PORT`、`COSCIENCE_AI_TOKEN`、`COSCIENCE_AI_ADMIN_TOKEN`、`COSCIENCE_AI_LOG=info`。**不通过命令行或环境传 API key。**
3. 轮询 `GET /health`（无 token，最多 15 秒），要求 `protocol_version=1`。
4. 从 settings.json 读取活动 provider profile，从钥匙串读取 key 与动态 header；`PUT /v1/config`（admin token）提交完整配置；得到 `config_revision`。若 key 缺失，仍接受配置但 `key_configured=false`，runtime `degraded`，Tauri 记录 warning。
5. 启动 Python sidecar：`COSCIENCE_TOKEN`、`COSCIENCE_AI_BASE_URL`、`COSCIENCE_AI_TOKEN`、`COSCIENCE_AI_CONFIG_REVISION`，以及非密钥元数据 `COSCIENCE_LLM_PROVIDER/PROTOCOL/MODEL/BASE_URL/REASONING_EFFORT`。**不传 `COSCIENCE_LLM_API_KEY`、`COSCIENCE_LLM_HEADERS`。**
6. 轮询 Python `GET /ready`；`/ready` 内含 `ai_runtime` 状态，但 runtime 不可用不阻止 Python 就绪（只读数据仍可用）。
7. 若 runtime 或 Python 启动失败，`get_sidecar_status` 返回 `degraded` 与可操作错误；前端显示重试横幅。

**关闭**：先 SIGTERM Python（停止任务、释放 SQLite），等待最多 5 秒；再 SIGTERM runtime（中止所有请求、最多 3 秒），最后 kill 进程组。macOS 用 process group；Windows 用 Job Object（kill-on-close）。

**重启**：

- provider 热切换：`PUT /v1/config` 成功 → `PUT /api/v1/settings/provider`（仅非密钥元数据）→ 完成。旧 `config_revision` 保留 10 分钟供在途请求使用。
- runtime 崩溃或协议不兼容：重启 runtime → 重新注入配置 → 重启 Python（因为 URL/token/revision 变化），再恢复任务。
- Python 崩溃：runtime 检测 SSE/HTTP 连接断开后 1 秒内 abort 在途 provider 请求；下次启动按现有恢复逻辑把 intent 标 `unknown`。

### 3.3 仓库布局

```
apps/ai-runtime/
  package.json                 # private, type: module, 精确依赖 pi 1.9.1
  tsconfig.json
  src/
    main.ts                    # 入口、--self-check、SIGTERM/SIGINT
    server.ts                  # Bun.serve、路由、认证、SSE 编码、限额
    config.ts                  # RuntimeConfig、revision、provider/model 构建
    runtime.ts                 # 单次/结构化/agent 生成、纠错、超时、取消
    agent.ts                   # 仅对 pi-agent-core Agent 的薄适配
    tools.ts                   # 终止工具、validateToolCall、参数捕获
    errors.ts                  # 内部错误码、HTTP 映射、redaction
    types.ts                   # 协议类型（与本文第 5 节一一对应）
  test/
    protocol.test.ts
    structured.test.ts
    agent.test.ts
    cancel.test.ts
    retry.test.ts
    config.test.ts
server/app/ai/
  __init__.py
  client.py                    # AiRuntimeClient / FakeAiRuntimeClient
  contracts.py                 # GenerationContract 注册表与阶段开关
  schemas.py                   # JSON Schema 构建器（无 $ref/oneOf）
  errors.py                    # runtime code -> CoScienceError
  grouping.py                  # 卡片/矩阵/材料预分组算法
  checkpoints.py               # TaskStep.detail_json 组检查点
server/app/llm/gateway.py      # 保留为 facade：账本/信号量/期限/校验入口
server/app/llm/streaming.py    # 仅保留 SSEDecoder；StatementTextStream 移出
dist-ai/coscience-ai-runtime/  # 构建产物（不提交）
```

根 `pnpm-workspace.yaml` 增加 `apps/ai-runtime`。`apps/ai-runtime/package.json` 使用精确版本（不是 `^`）：

```json
{
  "name": "@coscience/ai-runtime",
  "private": true,
  "type": "module",
  "dependencies": {
    "@earendil-works/pi-ai": "1.9.1",
    "@earendil-works/pi-agent-core": "1.9.1"
  },
  "devDependencies": {
    "typescript": "5.9.3",
    "@types/bun": "1.3.14"
  },
  "scripts": {
    "typecheck": "tsc --noEmit",
    "test": "bun test",
    "build": "bun build src/main.ts --target=bun --outdir=dist"
  }
}
```

Bun 版本固定为 `1.3.14`（构建机与 CI 一致）。Pi 1.9.1 的 `engines.node >=22.19.0` 只用于 Node 生态；Bun 编译产物不需要系统 Node。

### 3.4 数据流

**结构化阶段（query_rewrite/paper_card/matrix/materials/report）**：

1. Python 检索/组装证据，生成 alias 白名单。
2. Python 从 `contracts.py` 取 `GenerationContract`，构建 system prompt、user message、工具 JSON Schema（evidence enum 已注入）。
3. Python 写 `ModelCall.intent`（含 `request_id`、`group_key`、`contract_version`、`config_revision`）。
4. Python `POST /v1/generate`（`stream=false`）。
5. runtime 选中 `config_revision` 对应的不可变配置，调用 Pi `completeSimple`，最多一次结构纠错。
6. runtime 返回 `structured.arguments` 或 `text`（`json_text` 降级）。
7. Python `clean_and_validate` + 阶段结构校验；通过后写检查点/artifact；失败按组重试或抛 `MODEL_SCHEMA_VIOLATION`。
8. Python 更新 `ModelCall`（usage/attempts/stop_reason/cost）。

**聊天阶段（chat/understanding）**：

1. Python 预检索，构建证据目录和 `submit_answer/submit_understanding` schema。
2. Python 写 intent，`POST /v1/generate`（`stream=true`，`mode=agent`）。
3. runtime 创建 `Agent`（system prompt + user message + 一个终止工具），订阅 Pi 事件并映射为 SSE。
4. Python 把 `tool_call_delta` 的 JSON 片段喂给 `StatementTextStream`，形成 provisional 快照；`reset` 时清空。
5. runtime `done` 返回最终 arguments；Python 校验、持久化、发 `message.completed`。
6. 取消时 Python 调 `POST /v1/requests/{id}/cancel`；runtime abort，返回 `error{code:"ABORTED"}` 与 partial/usage。

## 4. 安全边界与密钥隔离

### 4.1 密钥流

1. 用户在设置页输入 key；Tauri 写入系统钥匙串，账号为 `keychain_account(provider_id)`。settings.json 只保存 provider id、名称、协议、base_url、模型列表、非密钥 header **名称/模板**（如果有）与 reasoning。
2. Tauri 启动 runtime 时只传两个 token 与端口，不传 key。
3. runtime `/health` 就绪后，Tauri 读取钥匙串与解析后的 headers，构建 `PUT /v1/config` 请求体（含 `api_key`/`headers`），用 `X-CoScience-AI-Admin-Token` 发送。
4. runtime 在内存中构造不可变 `RuntimeConfig`；key 只被 provider auth resolver 读取；配置对象不序列化到磁盘。
5. Python 只收到 `COSCIENCE_AI_TOKEN`（请求 token）与非密钥元数据；Python 的 `AiRuntimeClient` 用该 token 调 `/v1/generate`。
6. 任何 GET/健康/错误响应都不返回 key 或 header 值；`GET /v1/config` 只返回 `key_configured`、header 名称集合（值 `"[redacted]"`）。

### 4.2 两个 token

| token | 持有者 | 用途 | 传递 |
|---|---|---|---|
| `ai_token` | Tauri、Python、runtime | `/v1/generate`、cancel、GET request | `X-CoScience-AI-Token` |
| `ai_admin_token` | Tauri、runtime | `PUT/GET /v1/config` | `X-CoScience-AI-Admin-Token` |
| `py_token` | Tauri、WebView bootstrap、Python | 现有 Python 握手 | 保持现状 |

Python 进程即使被读取环境变量，也只能发起生成请求，不能改配置或读 key。runtime 对 token 使用 `crypto.timingSafeEqual`；缺失/错误返回 401，不区分“不存在”与“错误”。

### 4.3 配置 revision 与在途一致性

- 每次 `PUT /v1/config` 生成新的 `config_revision`，格式 `cfg_<单调递增整数>_<4位随机>`。
- runtime 维护 `Map<revision, RuntimeConfig>`；`activeRevision` 指向最新。旧 revision 保留 10 分钟或直到无在途请求，软上限 8 个；超出时先淘汰最旧且无在途的。若 8 个 revision 都仍有在途请求，`PUT /v1/config` 返回 409 `CONFIG_CONFLICT`（`detail.reason="too_many_revisions"`），旧配置保持不变；不得在仍有请求使用时强制淘汰。
- Python 每个请求带 `config_revision`；runtime 只接受存在的 revision。revision 不存在返回 `CONFIG_STALE`（409），Python 映射 `SIDECAR_UNAVAILABLE`（可重试）。
- `PUT /v1/config` 可带 `previous_revision` 做 CAS；不匹配返回 `CONFIG_CONFLICT`（409）。Tauri 重读当前 revision 后重试一次。
- 每次请求同时带 `provider_profile_id` 与 `model`；runtime 校验它们与该 revision 的配置一致，不一致返回 `CONFIG_STALE`，防止 Python 元数据与 runtime 配置混用。
- runtime 重启后只保留最新 revision；Tauri 必须用新 revision 重启 Python。

### 4.4 脱敏

runtime 返回或记录任何 provider 文本前执行：

- 掩码 `Bearer <token>`、`Authorization: ...`、`api_key=...`、`x-api-key: ...`、`sk-...`。
- JSON 中键名去掉分隔符后属于 `{apikey,xapikey,authorization,xcosciencetoken}` 的值一律 `[redacted]`。
- 截断到 500 字符。
- 不记录请求体、系统提示、工具 schema、证据文本、模型输出、tool arguments。

Python 侧 `redact_provider_text` 保留为第二道防线；即使 runtime 已脱敏，Python 仍再次清洗 provider message。

### 4.5 密钥 canary 验收

使用唯一值 `sk-cosience-canary-<uuid>` 作为 key，并设置一个唯一 header 值；跑完整流程（启动、切换、chat、card、matrix、materials、report、取消、崩溃恢复）后扫描：

- `SQLite` 全库（包括 WAL）、`data/logs/**`、`artifacts/**`、事件表、导出文件、`settings.json`、`*.log`、Python/runtime stderr。
- Python 进程环境：`ps eww` 或 `/proc/<pid>/environ`（Linux CI）；断言无 canary。
- runtime `GET /v1/config` 响应；断言无 canary。
- 允许命中的位置只有：Tauri 钥匙串读取路径（测试 mock）与 runtime 内存（不可外部读取）。

## 5. Loopback 协议 v1

### 5.1 传输与通用规则

- 协议：HTTP/1.1；生成流为 SSE（`text/event-stream`）；非流式为 JSON。
- 地址：`127.0.0.1:<ai_port>`；禁止 `0.0.0.0`、IPv6 外网、Unix socket。
- 认证：`/v1/*` 必须带 `X-CoScience-AI-Token`；config 路由必须带 `X-CoScience-AI-Admin-Token`。`/health` 不需要 token。
- 版本：所有请求带 `protocol_version: 1`；不匹配返回 426 `PROTOCOL_MISMATCH`。
- Origin：如果请求带 `Origin` 头，返回 403 `FORBIDDEN`（浏览器不应访问 runtime）。
- 限额：请求体 ≤16 MiB；单条 message ≤4 MiB；schema ≤64 KiB；单 SSE 事件 ≤1 MiB；最终文本 ≤8 MiB；tool arguments ≤4 MiB。超出返回 413 `PAYLOAD_TOO_LARGE`。
- 并发：runtime 同时最多 8 个在途请求；超出返回 429 `OVERLOADED`（`retryable=true`，不发起 provider 调用）。Python 全局信号量保持 4，normal 情况不会触发。
- 超时：`timeout_ms` 范围 100–900000；runtime 从收到请求到终止的总时限，包含重试、纠错、agent 多轮。Python 另加 5 秒本地保护。
- 空闲：runtime 每 10 秒发 `: keep-alive` SSE 注释；provider 事件间隔超过 `idle_timeout_ms`（默认 30000）时 abort 为 `TIMEOUT`。
- 响应头：`Cache-Control: no-store`、`X-CoScience-AI-Protocol-Version: 1`、`X-CoScience-AI-Request-Id: <request_id>`。

### 5.2 端点

| 方法 | 路径 | 认证 | 用途 |
|---|---|---|---|
| GET | `/health` | 无 | 就绪、版本、活动 revision、能力、并发 |
| PUT | `/v1/config` | admin | 安装/切换 provider 配置，返回 revision |
| GET | `/v1/config` | admin | 读取脱敏后的当前配置 |
| POST | `/v1/generate` | request | 生成；`stream=false` 返回 JSON，`stream=true` 返回 SSE |
| POST | `/v1/requests/{request_id}/cancel` | request | 取消；幂等 |
| GET | `/v1/requests/{request_id}` | request | 对账：running/completed/failed/cancelled/unknown |

### 5.3 `/health`

```json
{
  "status": "ready",
  "version": "0.2.0",
  "protocol_version": 1,
  "revision": "cfg_7_a1b2",
  "provider_profile_id": "provider-deepseek",
  "model": "deepseek-chat",
  "key_configured": true,
  "capabilities": {
    "tools": true,
    "strict_json_schema": false,
    "reasoning": true,
    "streaming": true,
    "agent": true,
    "max_concurrency": 8
  },
  "limits": {"context_window": 128000, "max_output_tokens": 8192},
  "active_requests": 0,
  "uptime_ms": 12345
}
```

- 无活动配置时 `status="degraded"`、`revision=null`、`key_configured=false`；仍返回 200，便于 Tauri 继续注入配置。
- `status="ready"` 只表示 runtime 可接受请求，不表示 provider key 一定有效。

### 5.4 `PUT /v1/config`

请求：

```json
{
  "protocol_version": 1,
  "provider_profile_id": "provider-deepseek",
  "protocol": "openai-chat",
  "base_url": "https://api.deepseek.com",
  "model": "deepseek-chat",
  "models": [
    {
      "id": "deepseek-chat",
      "display_name": "DeepSeek Chat",
      "context_window": 128000,
      "max_output_tokens": 8192,
      "reasoning": false,
      "supports_tools": true,
      "supports_strict_schema": false,
      "input": ["text"],
      "cost": {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0}
    }
  ],
  "api_key": "sk-...",
  "headers": {"X-Custom": "..."},
  "reasoning_effort": "",
  "timeouts": {"request_ms": 90000, "idle_timeout_ms": 30000, "max_retries": 1, "max_retry_delay_ms": 2000},
  "previous_revision": null
}
```

规则：

- `protocol` 只允许 `openai-chat | openai-responses | anthropic`，分别映射 Pi API `openai-completions | openai-responses | anthropic-messages`。
- `base_url` 必须是 http(s)、无用户名密码；产品 live 不允许 `/mock/`。
- `model` 必须出现在 `models[].id` 中；当前请求模型取该条目。
- `api_key` 可省略；省略时 `key_configured=false`，runtime 保持 `degraded`，所有生成请求在发出 provider 请求前返回 `NOT_CONFIGURED`（不是 `AUTH_FAILED`）。Tauri 仍会显示“未配置密钥”警告。
- `headers` 的值可为任意字符串；runtime 不记录值。runtime 必须删除 `authorization`、`x-api-key`、`x-coscience-*` 等认证/握手头，避免与 Pi 的 auth 重复；需要自定义网关鉴权时，把值放在 `api_key` 或 provider 支持的专用 header 白名单中（白名单由 Tauri 维护）。
- `supports_tools=false` 时，结构化请求降级 `json_text`；`supports_strict_schema=false` 时 `strict:"require"` 被拒绝。
- `previous_revision` 非空且不等于当前 active revision → 409 `CONFIG_CONFLICT`。
- 成功：`{"ok":true,"revision":"cfg_8_c3d4","provider_profile_id":"...","model":"...","key_configured":true,"capabilities":{...}}`。
- 失败：400 `INVALID_CONFIG` 或 409 `CONFIG_CONFLICT`；runtime 保持旧配置不变。

`GET /v1/config` 返回同一结构，但 `api_key` 省略，`headers` 的值全部替换为 `"[redacted]"`。

### 5.5 `POST /v1/generate` 请求

```json
{
  "protocol_version": 1,
  "request_id": "air_01JABCDEF",
  "stage": "paper_card",
  "contract_version": "paper_card.tool_v1",
  "mode": "structured",
  "config_revision": "cfg_7_a1b2",
  "provider_profile_id": "provider-deepseek",
  "model": "deepseek-chat",
  "stream": false,
  "system_prompt": "你是 CoScience 的文献分析引擎……",
  "messages": [
    {"role": "user", "content": "{\"task\":\"paper_card\",\"payload\":{...}}"}
  ],
  "tools": [
    {
      "name": "submit_card_group",
      "description": "提交本组提取结果。必须且只能调用一次。",
      "parameters": {"type": "object", "additionalProperties": false, "required": ["document_id", "fields"], "properties": {"document_id": {"type": "string", "enum": ["doc_1"]}, "fields": {"type": "object"}}},
      "constrained_sampling": {"type": "json_schema", "strict": "prefer"}
    }
  ],
  "json_schema": null,
  "max_tokens": 4000,
  "temperature": 0.0,
  "reasoning": "low",
  "timeout_ms": 90000,
  "idle_timeout_ms": 30000,
  "max_retries": 1,
  "max_retry_delay_ms": 2000,
  "length_recovery": {"enabled": false},
  "repair": {"enabled": true, "max_attempts": 1},
  "agent": null,
  "metadata": {"group_key": "card:fields:0", "trace_id": "tr_..."}
}
```

字段约束：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `mode` | enum | 是 | `structured`/`agent`/`text`/`json_text` |
| `tools` | array | `structured`/`agent` 必填 | 1–8 个；每个 `name` 唯一；本设计只允许终止工具（`execute` 由 runtime 捕获，无副作用）。`mode=json_text/text` 时必须为空 |
| `json_schema` | object | `json_text` 通常必填 | 用于 tool_v1 能力降级的 JSON 输出提示；≤64 KiB。`legacy_json` 允许 `null`（旧 prompt 已含格式要求）；`structured` 用 `tools[].parameters`，不使用此字段 |
| `tool.constrained_sampling` | object/false | 否 | `{type:"json_schema",strict:"prefer"|"require"}`；默认 `prefer` |
| `messages` | array | 是 | 本设计所有阶段恰好一条 `user` 文本消息；不得传 `assistant`、`toolResult`、图片或系统消息。历史已压缩进 content。runtime 补 `timestamp` |
| `system_prompt` | string | 是 | 与 messages 分离；runtime 不添加任何领域提示 |
| `max_tokens` | int | 是 | 1–65536；runtime 还会按模型 `max_output_tokens` 截断 |
| `reasoning` | string | 否 | `""/minimal/low/medium/high/xhigh/max`；映射 Pi `thinkingLevel`；不支持时忽略 |
| `length_recovery` | object | 否 | `text`/`agent`/`structured` 可用；`structured` 只应由单字段/单 cell 组启用；一次无可见输出时的长度恢复 |
| `repair` | object | 否 | 结构/JSON 纠错；`max_attempts` 只能是 0 或 1 |
| `agent` | object | agent 必填 | `{"max_steps":3,"finish_tool":"submit_answer","nudge":"..."}` |

`stream=true` 只允许 `mode=text|agent|json_text`；`mode=structured` 必须 `stream=false`。这是为了保持非流式阶段简单、可重试；聊天由 agent 流式。

### 5.6 非流式响应

生成结果（包括模型层失败）一律 HTTP 200，便于 Python 统一解析：

```json
{
  "protocol_version": 1,
  "request_id": "air_01JABCDEF",
  "ok": true,
  "result": {
    "kind": "structured",
    "arguments": {"document_id": "doc_1", "fields": {}},
    "text": null,
    "degraded": null,
    "json_valid": null,
    "stop_reason": "toolUse",
    "tool_name": "submit_card_group",
    "tool_calls": 1,
    "agent_steps": 0
  },
  "usage": {
    "input": 1200,
    "output": 320,
    "cache_read": 0,
    "cache_write": 0,
    "reasoning": 0,
    "total_tokens": 1520,
    "cost_usd": 0.00042
  },
  "model": "deepseek-chat",
  "provider": "provider-deepseek",
  "provider_request_id": "req_abc",
  "provider_status": 200,
  "request_attempted": true,
  "attempts": 1,
  "latency_ms": 2345,
  "config_revision": "cfg_7_a1b2",
  "finish_reason": "toolUse"
}
```

- `result.kind=structured`：`arguments` 是唯一一次终止工具调用参数；`tool_calls` 必须为 1。
- `result.kind=text`：`text` 为完整文本；`degraded=null` 表示原生 text 模式，`degraded="json_text"` 表示 provider 不支持工具、由 JSON 文本降级；`json_valid` 只在 `json_text` 非流式修复时给出，否则为 `null`。
- `usage` 是本次顶层请求所有 provider 尝试/agent 轮次的聚合；`cost_usd` 在模型目录无价格时为 `null`。
- `attempts` 是实际发起的 provider HTTP 请求数（含 Pi 内部重试、结构纠错、长度恢复）；`agent_steps` 是 `turn_end` 数；普通单次调用为 0。
- `request_attempted` 为 true 表示至少有一次 provider 请求已发出（即使失败）。`provider_status` 是最后一次 HTTP 状态，未收到响应时为 `null`。
- `model` 是实际服务模型 id；`provider` 是配置的 `provider_profile_id`。

错误（仍 HTTP 200）：

```json
{
  "protocol_version": 1,
  "request_id": "air_01JABCDEF",
  "ok": false,
  "error": {
    "code": "RATE_LIMITED",
    "message": "模型接口触发限流，请稍后重试。",
    "retryable": true,
    "detail": {"provider_status": 429, "retry_after_ms": 5000},
    "request_attempted": true,
    "provider_status": 429,
    "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0, "total_tokens": 0, "cost_usd": null},
    "attempts": 2,
    "latency_ms": 1800
  }
}
```

传输/认证/协议层错误使用 HTTP 4xx/5xx：

| HTTP | code | 说明 |
|---|---|---|
| 400 | `INVALID_REQUEST` | JSON/字段/模式不合法 |
| 401 | `UNAUTHORIZED` | 缺失/错误 token |
| 403 | `FORBIDDEN` | Origin 或 admin token 不匹配 |
| 404 | `REQUEST_NOT_FOUND` | GET/cancel 未知 request_id |
| 409 | `CONFIG_STALE` / `CONFIG_CONFLICT` / `REQUEST_IN_FLIGHT` | revision 或重复请求冲突 |
| 413 | `PAYLOAD_TOO_LARGE` | 超过 §5.1 限额 |
| 426 | `PROTOCOL_MISMATCH` | protocol_version 不是 1 |
| 429 | `OVERLOADED` | runtime 并发已满 |
| 503 | `NOT_READY` | 无活动配置或正在关闭 |

`stream=true` 的**生成层**错误（含 `NOT_CONFIGURED`、`STRICT_SCHEMA_UNSUPPORTED`、`TOOL_*`、`LENGTH`、`ABORTED`、`TIMEOUT`、`INTERNAL`）一律 HTTP 200：生成已开始的发 `start`→`error`；配置/key/能力预检失败的可以只发 `error`（无 `start`），不发任何 delta。传输/认证/限额错误仍用上表 4xx/5xx。Python 的流式客户端必须接受“`error` 作为首事件”。

### 5.7 SSE 事件

每个事件使用标准 SSE：

```
event: text_delta
id: 12
data: {"request_id":"air_01JABCDEF","delta":"研究问题","content_index":0}

```

事件顺序：正常情况下 `start` → 若干增量 → 恰好一个 `done` 或 `error`；配置/key/能力预检失败允许 `error` 作为首事件（无 `start`）。`done/error` 之后不得再发事件。事件类型：

| event | data 字段 | 用途 |
|---|---|---|
| `start` | `request_id, stage, mode, effective_mode, degraded, model, provider, config_revision, ts` | 请求已开始；`effective_mode` 可能是 `json_text`（能力降级），Python 据此选择回调通道 |
| `text_delta` | `request_id, delta, content_index` | 普通文本增量（smalltalk/json_text/agent 的正文） |
| `thinking_delta` | `request_id, delta, content_index` | 思考增量；Python 只计数，不转发 WebView |
| `tool_call_start` | `request_id, tool_call_id, tool_name, content_index` | 终止工具开始 |
| `tool_call_delta` | `request_id, tool_call_id, tool_name, delta, content_index` | 工具参数 JSON 的原始片段；供 Python provisional 提取 |
| `tool_call_end` | `request_id, tool_call_id, tool_name, arguments, content_index` | 参数完整（未做领域校验） |
| `reset` | `request_id, reason` | 纠错/重试前清空已显示片段；reason=`correction|retry|repair` |
| `done` | `request_id, ok:true, result, usage, model, provider, provider_request_id, provider_status, request_attempted, attempts, agent_steps, latency_ms, config_revision, finish_reason` | 成功终止 |
| `error` | `request_id, ok:false, error` | 失败终止；error 结构同 §5.6 |

- `tool_call_delta.delta` 是 Pi `toolcall_delta` 的原始 JSON 参数片段，不保证可独立解析；Python 只把它喂给 `StatementTextStream`。
- `tool_call_end.arguments` 与 `done.result.arguments` 应一致；Python 以 `done` 为准，`tool_call_end` 可用于调试。
- 心跳为注释行 `: keep-alive`，不属于事件表。
- runtime 在写 SSE 失败/连接关闭时立即 abort 对应 provider 请求。

### 5.8 取消与对账

`POST /v1/requests/{request_id}/cancel`：

```json
{"protocol_version": 1, "reason": "user"}
```

`reason` 允许 `user | deadline | shutdown`。响应：

```json
{"ok": true, "request_id": "air_01JABCDEF", "state": "cancelling", "accepted": true}
```

- 已知在途：`accepted=true`、`state="cancelling"`；随后的 SSE/JSON 终止为 `ABORTED`，`detail.cancel_reason` 保留原因，并带 partial 文本与 usage（若 provider 已报告）。
- 已完成：`accepted=false`、`state="completed"`。
- 未知：`accepted=false`、`state="unknown"`；Python 视为已结束，不重发。
- 幂等：重复取消返回当前状态，不重复 abort。

`GET /v1/requests/{request_id}` 返回：

```json
{"state":"completed","result":{...},"usage":{...},"error":null,"created_at":...,"finished_at":...}
```

状态保留 10 分钟、最多 100 条，且内存结果总量 ≤64 MiB。单条最终结果序列化后 >1 MiB 时不保存 payload，GET 返回 `state="completed_no_payload"` 与 usage，Python 不能重放正文、只能按已完成计费处理；这是对账的边界，不是正常生成路径。Python 在 HTTP/SSE 传输中断时用它判定：`completed` 则采用结果；`running` 则标 `unknown`（可能已计费）并停止等待；`failed/cancelled` 采用错误；`unknown`/`completed_no_payload` 视为 runtime 已丢失正文状态。

同一 `request_id` 的重复 POST：

- 仍在运行 → 409 `REQUEST_IN_FLIGHT`（不发起第二次 provider 请求）；
- 已完成 → 200 返回内存中的最终结果，`replayed=true`（流式请求只回放最终 `done`，不回放增量）；
- 已失败/取消 → 200 返回内存中的错误；
- 请求体 hash 与首次不同 → 409 `REQUEST_IN_FLIGHT`，`detail.reason="request_id_reused"`。

Python 正常路径每次生成都生成新 `request_id`；只有传输对账/重放会复用。

### 5.9 取消/期限/重试的协议语义

- 用户取消：Python 发 cancel(reason=user)，继续读 SSE 最多 2 秒以取得终止事件与 usage；超时则本地结束，`ModelCall.state=cancelled`。
- 任务截止：Python 在发请求前算 `remaining_ms`，`timeout_ms=min(stage_timeout, remaining)`；若 `remaining<=100ms`，直接抛 `DEADLINE_EXCEEDED`，不发请求。`remaining<stage_timeout` 时标记 `deadline_limited=true`（Python 侧），runtime 超时错误映射为 `DEADLINE_EXCEEDED`。
- 请求超时：runtime 自己的总计时器先到 → `error.code="TIMEOUT"`；Python 若 `deadline_limited` 映射 `DEADLINE_EXCEEDED`，否则 `MODEL_TIMEOUT`。
- 传输重试：runtime 把 `max_retries`、`max_retry_delay_ms` 传给 Pi；Pi 对 408/409/429/5xx 重试，尊重 `Retry-After`/`retry-after-ms`，退避可被 AbortSignal 中断。超过 `max_retry_delay_ms` 的 Retry-After 立即失败为 `RATE_LIMITED`，并带 `retry_after_ms`。
- 禁止 Python 层再自动重试同一生成请求；阶段级 fallback 仅 query_rewrite（本地关键词）。
- 纠错：结构化最多一次（`repair.max_attempts=1`）；agent 由 Pi 处理工具错误，runtime 最多 3 个 turn；长度恢复最多一次。三者都受同一个 `timeout_ms` 约束。

### 5.10 内部错误码

runtime 只返回以下稳定 code：

`AUTH_FAILED`、`NOT_CONFIGURED`、`RATE_LIMITED`、`TIMEOUT`、`ABORTED`、`LENGTH`、`PROVIDER_REJECTED`、`CONTEXT_TOO_LARGE`、`EMPTY_RESPONSE`、`INVALID_JSON`、`TOOL_NOT_CALLED`、`TOOL_ARGUMENTS_INVALID`、`TOOL_PROTOCOL_VIOLATION`、`STRICT_SCHEMA_UNSUPPORTED`、`DEFERRED_UNSUPPORTED`、`OVERLOADED`、`CONFIG_STALE`、`CONFIG_CONFLICT`、`INVALID_REQUEST`、`INTERNAL`。

这些是**生成结果**的稳定 code；传输层另有 `UNAUTHORIZED`、`FORBIDDEN`、`REQUEST_NOT_FOUND`、`REQUEST_IN_FLIGHT`、`PAYLOAD_TOO_LARGE`、`PROTOCOL_MISMATCH`、`NOT_READY`。Python 的映射见附录 B。

## 6. AI runtime 实现规范

### 6.1 不可变配置与 provider 构建

每次 `PUT /v1/config` 创建一个不可变 `RuntimeConfig`：

```ts
interface RuntimeConfig {
  revision: string;
  providerProfileId: string;
  protocol: "openai-chat" | "openai-responses" | "anthropic";
  api: "openai-completions" | "openai-responses" | "anthropic-messages";
  baseUrl: string;
  modelId: string;
  models: ModelDefinition[];
  apiKey?: string;
  headers: Record<string, string>;
  reasoningEffort: string;
  timeouts: { requestMs: number; idleTimeoutMs: number; maxRetries: number; maxRetryDelayMs: number };
  capabilities: { tools: boolean; strictJsonSchema: boolean; reasoning: boolean; streaming: boolean };
  createdAt: number;
}
```

构建方式（`config.ts`）：

```ts
import { createModels, createProvider } from "@earendil-works/pi-ai/models";
import { openAICompletionsApi } from "@earendil-works/pi-ai/api/openai-completions.lazy";
import { openAIResponsesApi } from "@earendil-works/pi-ai/api/openai-responses.lazy";
import { anthropicMessagesApi } from "@earendil-works/pi-ai/api/anthropic-messages.lazy";

const models = createModels();
models.setProvider(createProvider({
  id: cfg.providerProfileId,
  name: cfg.providerProfileId,
  baseUrl: cfg.baseUrl,
  headers: cfg.headers,
  auth: {
    apiKey: {
      name: "CoScience provider key",
      resolve: async () => ({ auth: { apiKey: cfg.apiKey } }),
    },
  },
  models: cfg.models.map((m) => ({
    id: m.id,
    name: m.displayName,
    api: cfg.api,
    provider: cfg.providerProfileId,
    baseUrl: cfg.baseUrl,
    input: ["text"],
    reasoning: m.reasoning,
    contextWindow: m.contextWindow,
    maxTokens: m.maxOutputTokens,
    cost: m.cost ?? { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    compat: cfg.api.startsWith("openai") ? { supportsStrictMode: cfg.capabilities.strictJsonSchema } : undefined,
  })),
  api: cfg.api === "openai-completions"
    ? openAICompletionsApi()
    : cfg.api === "openai-responses"
      ? openAIResponsesApi()
      : anthropicMessagesApi(),
}));
const model = models.getModel(cfg.providerProfileId, cfg.modelId);
if (!model) throw new Error("configured model not found");
```

要点：

- 每个 revision 有独立的 `Models` 实例；请求只使用自己 revision 的实例。这样 provider key、headers、model 列表和 model 对象在请求生命周期内不变，避免热切换混用。
- 不使用 Pi 内置 provider factory 的环境变量鉴权；统一用 `createProvider` + 显式 `baseUrl`/`auth`，因为产品支持任意 OpenAI-compatible 端点与自定义 headers。
- `compat.supportsStrictMode` 必须来自配置的 `supports_strict_schema`；对于未知自定义端点默认 `false`。
- 不导入 Bedrock/Google/Vertex 等未使用 API 模块；`lazyApi` 保证按需加载，控制二进制体积。
- 若 `model` 找不到，`PUT /v1/config` 直接 400，不切换配置。

### 6.2 请求生命周期

`POST /v1/generate` 的 runtime 处理顺序固定：

1. 校验 token、`protocol_version`、JSON 结构、`mode/stream/tools` 组合、限额。
2. 按 `config_revision` 取配置；不存在 → `CONFIG_STALE`；`provider_profile_id`/`model` 不一致 → `CONFIG_STALE`。
3. 若 `cfg.apiKey` 为空（或 provider 需要而配置缺失），直接返回 `NOT_CONFIGURED`；`request_attempted=false`，不发起 provider 请求。
4. 建立 `RequestState`：`request_id`、abort controller、超时/空闲计时器、usage 累加器、`request_attempted=false`、`attempts=0`、`agent_steps=0`、终态锁（保证只终止一次）。
5. 生成开始（SSE 发 `start`，含 `effective_mode`/`degraded`；非流式不预发）。
6. 按 mode 执行 §6.3/§6.4/§6.5。
7. 归一化终止：成功发 `done`/JSON；失败发 `error`/JSON；释放并发槽；把终态放入内存表 10 分钟。
8. 无论成功失败，停止计时器、移除 abort 监听、关闭 provider 流。

`RequestState.terminate()` 必须是幂等的：取消、超时、provider error、客户端断开可能竞争，只有第一个终止生效。

协议中的 `messages` 不要求 `timestamp`；runtime 在送入 Pi 前为每条消息补 `timestamp=Date.now()`（`completeSimple` 的 `Context.messages` 和 `Agent.prompt` 都需要 Pi 的完整 message 类型）。

### 6.3 `structured` 单次结构化生成

这是**一次模型请求 + 至多一次纠错**，不是 Agent 循环。伪代码（`callOnce` 负责把 `req.messages` 补 `timestamp`、构造 `{systemPrompt, messages, tools}`，并设置 `onPayload`/`onResponse`/`maxRetries`/`timeoutMs`）：

```ts
async function generateStructured(req, cfg, state) {
  if (!cfg.capabilities.tools) {
    if (requestedStrict(req) === "require") throw strictUnsupported();
    return generateJsonText(req, cfg, state); // §6.5，返回 kind=text,degraded=json_text
  }
  const tools = req.tools.map((t) => ({
    name: t.name,
    description: t.description,
    parameters: t.parameters,
    constrainedSampling: t.constrained_sampling === false
      ? false
      : { type: "json_schema", strict: resolveStrict(t, cfg) },
  }));
  let messages = req.messages;
  let lastError: ToolFailure | null = null;

  for (let attempt = 0; attempt <= req.repair.max_attempts; attempt++) {
    state.checkBudget();
    const response = await callOnce({ system: req.system_prompt, messages, tools, options: optionsFor(req, cfg, state) });
    state.recordAssistant(response);

    if (response.stopReason === "aborted") throw aborted(response);
    if (response.stopReason === "length") {
      if (req.length_recovery.enabled && state.attempts < 2 && !state.hasCapturedToolArgs()) {
        response = await retryWithLengthRecovery(...); // §6.7，计一次 attempt，随后继续校验
      } else {
        throw lengthError(response);
      }
    }
    if (response.stopReason === "error") throw classify(response, state);

    const toolCalls = response.content.filter((b) => b.type === "toolCall");
    if (toolCalls.length === 1 && toolCalls[0].name === req.tools[0].name) {
      const call = toolCalls[0];
      try {
        const args = validateToolCall(tools, call); // pi-ai, throws with path:message
        return { kind: "structured", arguments: args, tool_name: call.name, tool_calls: 1 };
      } catch (error) {
        lastError = { kind: "arguments", message: String(error), arguments: call.arguments };
      }
    } else {
      lastError = { kind: toolCalls.length === 0 ? "not_called" : "protocol", message: describe(toolCalls) };
    }

    if (attempt >= req.repair.max_attempts) break;
    if (state.hasVisibleOutput()) state.emit({ type: "reset", reason: "correction" });
    messages = correctionMessages(req, response, lastError);
  }
  throw toolFailure(lastError);
}
```

规则：

- `resolveStrict`：
  - `requested = tool.constrained_sampling?.strict ?? "prefer"`.
  - `require` 且 `cfg.capabilities.strictJsonSchema=false` → 抛 `STRICT_SCHEMA_UNSUPPORTED`（尚未发 provider 请求，`request_attempted=false`）。
  - 否则 `prefer`；`supports_tools=false` 时不进入本函数，走 §6.5 的 `json_text`。
- 工具数量必须为 1（`structured`）；多个工具只允许 `agent`。工具名必须匹配请求的唯一名称。
- 工具参数用 `validateToolCall` 校验；它做 schema 校验和宽松类型强制转换（数字字符串、`"true"`、单值数组）。runtime 不检查 evidence 是否真实存在。
- 模型返回文本 + 工具调用时，工具调用优先；文本忽略。
- 模型返回多个工具调用、错误工具名、`stopReason=toolUse` 但无工具调用，都进入一次纠错。
- 纠错消息固定为：
  ```
  你刚才没有提交必需的 {tool_name} 工具调用，或参数未通过结构校验。
  错误：{error}
  请立即调用 {tool_name} 且只调用一次，提交完整结果；不要输出解释、Markdown 或代码块。
  ```
  同时保留原 system prompt 与原 user message；不把超长错误全文放入（≤2000 字符）。
- 第二次仍失败：
  - 无工具调用 → `TOOL_NOT_CALLED`，`detail.reason="tool_not_called"`。
  - 参数不合法 → `TOOL_ARGUMENTS_INVALID`。
  - 多调用/错工具 → `TOOL_PROTOCOL_VIOLATION`。
- 结构化阶段必须 `stream=false`；runtime 不发送 `tool_call_delta`。
- 不使用 `tool_choice:"required"`。Pi 的 `SimpleStreamOptions.toolChoice` 只有 `auto|none`，跨 provider 强制工具调用的支持不一致；用系统提示 + 一次纠错保证可移植。

### 6.4 `agent` 聊天生成（pi-agent-core）

只用于 `chat` 与 `understanding`。runtime 不实现循环，只配置 `Agent` 并订阅事件。伪代码：

```ts
import { Agent } from "@earendil-works/pi-agent-core";

const submitted: { name: string; args: unknown }[] = [];
const submitTool = {
  name: req.agent.finish_tool,
  label: "提交最终回答",
  description: "提交最终结构化结果。必须且只能调用一次。",
  parameters: req.tools[0].parameters,
  constrainedSampling: { type: "json_schema", strict: resolveStrict(req.tools[0], cfg) },
  execute: async (_id, params) => {
    submitted.push({ name: req.agent.finish_tool, args: params });
    return { content: [{ type: "text", text: "accepted" }], details: {}, terminate: true };
  },
};

const agent = new Agent({
  initialState: {
    systemPrompt: req.system_prompt,
    model: cfg.model,
    thinkingLevel: toPiThinking(req.reasoning),
    tools: [submitTool],
    messages: [],
  },
  streamFn: (model, context, options) => cfg.models.streamSimple(model, context, {
    ...options,
    maxRetries: req.max_retries,
    maxRetryDelayMs: req.max_retry_delay_ms,
    timeoutMs: Math.max(1000, state.remainingMs()),
  }),
  toolExecution: "sequential",
  maxRetryDelayMs: req.max_retry_delay_ms,
  finishTurn: ({ message }) => {
    if (submitted.length > 0) return { action: "end" };
    if (message.stopReason === "error" || message.stopReason === "aborted") return;
    if (state.agentSteps >= req.agent.max_steps) return { action: "end" };
    return { action: "continue" };
  },
  prepareNextTurn: () => {
    if (!nudged && submitted.length === 0) {
      nudged = true;
      return { messages: [{ role: "user", content: `${req.agent.nudge}\n你还没有调用 ${req.agent.finish_tool}。`, timestamp: Date.now() }] };
    }
    return undefined;
  },
});

agent.subscribe((event) => {
  // turn_start 先计数，finishTurn 看到的是当前 turn 的序号。
  if (event.type === "turn_start") state.agentSteps++;
  if (event.type === "message_update") mapAssistantEvent(event.assistantMessageEvent);
  if (event.type === "tool_execution_end") state.recordToolEnd(event);
});

await agent.prompt(req.messages.map((m) => ({ ...m, timestamp: Date.now() })));
await agent.waitForIdle();
```

规则：

- `initialState.messages` 必须为空；`systemPrompt` 单独传，用户消息通过 `agent.prompt(req.messages)` 传入。Pi 会把 prompt/tools 放进 transcript 的 leading system message。
- Agent 选项还必须设置 `onPayload: () => state.recordAttempt()` 与 `onResponse: (resp) => state.recordStatus(resp.status)`；`streamFn` 包装负责注入 `maxRetries/timeoutMs/maxRetryDelayMs`，因为 `AgentOptions` 本身没有 `maxRetries` 字段。
- `finishTurn` 是唯一的停止条件：成功提交 → `end`；否则在 `max_steps` 内 `continue`；`error/aborted` 是硬退出，不返回 continue。
- `prepareNextTurn` 只在第一次未提交时追加一次 nudge；避免无限循环。`max_steps` 默认 3，最大 5。
- `submitTool.execute` 只捕获参数，不写数据库、不调用 Python。返回 `terminate:true`；Pi 只在整批工具结果都 terminate 时提前结束。
- 多个 `submitTool` 调用：全部 execute 后 `submitted.length>1`，runtime 在 `agent_end` 后抛 `TOOL_PROTOCOL_VIOLATION`。
- 任何非 `finish_tool` 的 `tool_execution_start` 都计入 `unexpectedToolCalls`；即使同时成功 submit，agent 结束后仍抛 `TOOL_PROTOCOL_VIOLATION`，不把未知工具结果当作成功。
- 参数不合法：Pi 在 `beforeToolCall` 前用 `validateToolCall` 校验，失败会生成 `isError` tool result，模型可自行纠正；runtime 通过 `tool_execution_end.isError` 计数。连续 2 次参数错误 → 终止 `TOOL_ARGUMENTS_INVALID`。
- `message_update.assistantMessageEvent` 映射：
  - `text_delta` → SSE `text_delta`（Python 聊天忽略，smalltalk 使用）。
  - `thinking_delta` → SSE `thinking_delta`（Python 只计数）。
  - `toolcall_start` → `tool_call_start`（从 `partial.content[contentIndex]` 取 id/name）。
  - `toolcall_delta` → `tool_call_delta`（`delta` 原样；id/name 取 `partial.content[contentIndex]`）。
  - `toolcall_end` → `tool_call_end`。
- `agent.prompt()` 不会因为 provider error 抛异常；错误被存进 assistant message/`agent.state.errorMessage`。runtime 在 `agent_end`/`waitForIdle` 后检查：
  - 若有 `stopReason=aborted` 的 assistant message → `ABORTED`。
  - 若有 `stopReason=error` → `classify(errorMessage, state)`。
  - 若 `stopReason=length` → `LENGTH`（若允许长度恢复且无可见输出，走 §6.7）。
  - 若 `submitted.length===1` → 成功；否则 `TOOL_NOT_CALLED`。
- `understanding` 使用同一条路径，只切换 `finish_tool=submit_understanding` 和 schema。
- **禁止**在 runtime 中写 `for (turn...)`、`while (toolCalls)`、消息数组管理、tool result 构造或并行工具调度；这些都交给 `Agent`。

### 6.5 `text` / `json_text` 模式

- `text`：无 tools；`models.completeSimple` 或 `streamSimple`；返回文本。用于 smalltalk；也是 `legacy` 聊天之外的普通文本路径。
- `json_text`：无 tools；system prompt 末尾追加：
  ```
  【输出格式】不要调用工具。只输出一个 JSON 对象，不要 Markdown 代码块、解释或前后缀。
  必须严格符合以下 JSON Schema：{schema}
  ```
  - `schema` 来自请求的 `json_schema`；若 `mode=structured` 且 provider 不支持 tools，则取唯一 `tools[0].parameters`。tool_v1 降级时必填（≤64 KiB），`legacy_json` 允许 `null`（旧 prompt 已含格式要求）。runtime 只把 schema 作为提示，不做领域校验。
  - 用于 `legacy_json` 迁移期，以及 provider `supports_tools=false` 时的结构化降级。
- `json_text` 的 `repair.enabled=true` 且 `stream=false` 时，runtime 用 `JSON.parse` 做一次通用语法检查；失败则发一次纠正请求：
  ```
  上面的输出不是合法 JSON 对象。错误：{error}
  请只输出一个合法 JSON 对象，不要任何其他文字。
  ```
  仍失败则返回文本并置 `result.json_valid=false`（非流式）。流式 `json_text` 不做 runtime 语法修复，始终以 `done` 返回原始文本；由 Python 的旧解析/修复逻辑决定，避免在流末尾丢失 partial。
- `json_text` 不做领域字段/枚举校验；schema 只用于提示，最终由 Python 校验。
- `legacy_json` 是迁移期的契约名，不是独立 mode：Python 使用 `mode=json_text` + 旧 prompt + `json_schema`（可为空）+ 旧解析。runtime 不知道 `legacy` 的业务含义。

### 6.6 流式映射与输出上限

- Pi 事件到 SSE 的映射按 §6.4；对 `text` 模式只映射 `text_delta`/`thinking_delta`。
- 每个 SSE 事件写入前检查累计文本 ≤8 MiB、事件 ≤1 MiB；超限 abort 并返回 `LENGTH`/`INTERNAL`。
- `reset` 只在纠错/重试/修复前发送，且 runtime 已向客户端发送过可见 delta 时；Python 的清空逻辑负责持久化快照。
- `done` 是权威结果；`text_delta`/`tool_call_delta` 只用于 provisional。Python 在 `done` 后用最终结果覆盖 provisional。
- 若客户端在流式过程中断开：runtime 的 `request.signal`/SSE writer 失败触发 abort；不等待客户端确认。

### 6.7 超时、取消、长度恢复、重试

**计时器**：

- `deadline = now + timeout_ms`；请求开始即启动。`request.timeout_ms` 优先；config `timeouts` 只作为缺省值与上限（请求值不得超过配置上限，超过则按配置上限执行并记 `detail.clamped=true`）。
- `idleTimer`：每收到一个 provider 事件重置；超过 `idle_timeout_ms` → abort，code `TIMEOUT`，`detail.reason="idle_timeout"`。
- `abort(reason)` 调用当前 `AbortController.abort()`；Pi 的 provider 请求、SDK 退避 sleep、流读取都必须收到同一个 signal。agent 请求还必须调用 `agent.abort()`（`Agent` 有自己的运行控制器），不能只 abort HTTP/SSE。取消 API 与 deadline 共用 abort；`RequestState.cancelReason` 决定最终 code：
  - `user`/`shutdown` → `ABORTED`
  - `deadline`/`timeout`/`idle_timeout` → `TIMEOUT`

**重试**：

- 把 `timeoutMs`（剩余总时限的毫秒值）、`maxRetries`、`maxRetryDelayMs` 传给 Pi `SimpleStreamOptions`。
- Pi 内部对 408/409/429/5xx 重试；每次重试都计入 `attempts`（用 `onPayload` 计数，失败时用 `attempts=1+重试次数` 兜底）。
- 401/403/400/404/413/context-overflow 不重试。
- Retry-After 超过 `maxRetryDelayMs`：Pi 抛出；runtime 映射 `RATE_LIMITED`，`detail.retry_after_ms` 保留服务端要求，Python 不再等待。
- 任何取消/超时都中断退避；不得在 abort 后继续 sleep 或发请求。

**长度恢复（`text`/`agent`/`structured`）**：

- 条件：`length_recovery.enabled=true`、`stopReason=length`、尚未向客户端发送可见文本/tool delta（`structured` 非流式天然满足）、`attempts` 未超过 2、未取消。
- `structured` 只允许在 Python 明确标记的“单字段/单 cell”组启用；多字段/多 cell 组必须由 Python 拆组，runtime 不擅自重试大输出。
- 动作：`max_tokens = min(16000, max(requested*2, requested+2000, 8000))`；`reasoning` 降一档（`max→high→low→""`）；发一次新请求；计一次 attempt。
- 若已有可见文本：不重试，返回 `LENGTH` + partial；Python 对 smalltalk 追加截断提示。
- 多字段/多 cell 的 structured 组默认 `length_recovery.enabled=false`；由 Python 分组/二分处理；单字段/单 cell 组才可设 true。

**客户端断开**：

- 非流式：若请求体已完整读取但响应未写，`request.signal` abort 时取消 provider。
- 流式：SSE 写失败或 `request.signal` abort 时立即 abort。
- 连接断开不写账本（runtime 无账本）；Python 侧按传输失败处理。

### 6.8 错误分类

runtime 的 `classify(error, state)` 按以下优先级：

1. `state.cancelReason` 存在 → `ABORTED`/`TIMEOUT`。
2. Pi `stopReason=aborted` 且无 cancelReason → `ABORTED`（`detail.reason="provider_aborted"`）。
3. 上下文溢出：`isContextOverflow(message, model.contextWindow)` → `CONTEXT_TOO_LARGE`。
4. `stopReason=length` → `LENGTH`。
5. 有 HTTP 状态（来自 `onResponse`）：
   - 401/403 → `AUTH_FAILED`
   - 408 → `TIMEOUT`
   - 429 → `RATE_LIMITED`（带 `retry_after_ms`）
   - 413 → `CONTEXT_TOO_LARGE`
   - 400/404/422 → `PROVIDER_REJECTED`（若 message 命中 context 关键词则 `CONTEXT_TOO_LARGE`）
   - 5xx → `PROVIDER_REJECTED`，message="模型服务暂时不可用"，`retryable=true`；Python 映射 `MODEL_TIMEOUT` 以保持现有用户提示与 retryable 语义。
6. 错误文本包含 auth/key/permission/unauthorized → `AUTH_FAILED`。
7. 错误文本包含 rate/quota/overloaded/too many → `RATE_LIMITED`。
8. 错误文本包含 timeout/ETIMEDOUT/ECONNRESET/ECONNREFUSED/socket hang up → `TIMEOUT`。
9. 无内容（只有 thinking）→ `EMPTY_RESPONSE`（`detail.has_reasoning_content=true`）。
10. 其余 → `INTERNAL`，`detail.message` 为脱敏后的 ≤500 字符。

分类只依赖状态码、Pi 稳定字段（`stopReason`、`errorMessage`、`diagnostics`、`usage`）和明确的文本模式；不依赖供应商特定 error code。

### 6.9 usage / cost 聚合

- 每个 assistant message（含失败/取消的 partial message）的 `usage` 累加：
  `input`、`output`、`cacheRead`、`cacheWrite`、`reasoning`（若存在）、`cost.total`。
- `total_tokens = input + output`（与 Pi `Usage.totalTokens` 一致；不重复加 cache）。
- `cost_usd`：若所有被计费消息都有 `cost.total`，求和；否则 `null`（不伪造 0）。
- `attempts`：实际 provider 请求数；`agent_steps`：`turn_end` 数。
- `provider_request_id`：最后一条非空 `AssistantMessage.responseId`。
- `provider_status`：最后一次 `onResponse` 的 HTTP status；无响应则 null。
- 取消/错误时也返回已获得的 usage；Python 照常写账本。
- runtime 不把 usage 写入任何持久化介质。

### 6.10 并发、关闭、日志

- 并发上限 8；用计数器 + 队列拒绝（不排队）。超过返回 429 `OVERLOADED`。
- `SIGTERM`/`SIGINT`：
  1. 停止接受新请求（server.stop）。
  2. 对所有活动请求 `abort("shutdown")`。
  3. 等待最多 3 秒让 provider 停止、SSE 终止。
  4. `process.exit(0)`；若 3 秒后仍有活动请求，`process.exit(1)`。
- 日志为 stderr JSON lines，字段仅：`ts, level, request_id, stage, mode, contract_version, config_revision, provider_profile_id, model, event, stop_reason, status, attempts, agent_steps, tokens_in, tokens_out, cost_usd, latency_ms, error_code`。禁止 prompt/响应/args/headers/key。
- `COSCIENCE_AI_DEBUG_PAYLOADS=1` 只在 `COSCIENCE_AI_TEST=1` 时允许，输出到 stderr 且仅测试使用；生产构建忽略该变量。
- `--self-check`：导入所有依赖、验证协议常量、创建一次 faux provider、退出 0；不读 key、不发网络。

### 6.11 禁止自写 Agent 循环的代码审查清单

审查者必须在 runtime 中确认：

- 只有 `Agent` 的 `prompt/continue/finishTurn/prepareNextTurn/abort` 驱动多轮；没有手写 `turn`/`toolResults`/`messages.push(toolResult)`。
- `structured` 的 `for` 最多执行 `1 + repair.max_attempts`（≤2）；`text` 的长度恢复最多 2 次 provider 请求；没有按模型输出动态扩张的循环。
- `tools` 只包含终止工具；runtime 不执行检索/文件/网络/数据库工具。
- Python 的卡片/矩阵分组循环是**独立数据分片**循环：每组只调用一次 runtime，组间无模型上下文传递；不得把上一组输出作为下一组 assistant/tool 消息拼成一个长对话。

## 7. 结构化生成契约

### 7.1 GenerationContract 注册表

Python `server/app/ai/contracts.py` 定义：

```python
@dataclass(frozen=True)
class GenerationContract:
    stage: str
    version: str                 # e.g. "paper_card.tool_v1"
    mode: Literal["structured", "agent", "text", "json_text"]
    tool_name: str | None
    stream: bool
    max_tokens: int
    temperature: float
    reasoning: str
    timeout_seconds: float
    strict: Literal["prefer", "require"]
    repair_max_attempts: int
    length_recovery: bool
    build_schema: Callable[[ContractContext], dict]
    system_prompt: Callable[[ContractContext], str]
    validate: Callable[[dict, ContractContext], dict]
```

- `ContractContext` 包含：`stage`、`project_id`、`document_id(s)`、`alias_map`、`allowed_document_ids`、`payload`、`group_key`、`template`、`evidence_index`、`prior_group_values`。
- 注册表按 `(stage, version)` 查找；`settings.ai_contract_overrides` 可按 stage 覆盖版本，仅允许 §8 表中定义的 `tool_v1/agent_v1/text_v1` 与 `legacy_json`；不得使用其他别名。
- `contract_hash(stage) = sha256(canonical({stage, version, tool_names, system_prompt, schema_skeleton}))`；`schema_skeleton` 是把所有动态 enum（`ALIASES/DOC_IDS/...`）替换为空数组后的 canonical JSON。P5/P6 的 `stage_fingerprint` 使用该 hash；不要把实际证据 alias 混入缓存 identity。
- 每个 stage 默认版本在迁移阶段由配置决定；phase 7 后只保留 `tool_v1`，未知版本启动失败。

### 7.2 JSON Schema 构建规则

所有工具 schema 必须满足：

1. 根是 `type:"object"`，每个 object 都有 `additionalProperties:false`。
2. 所有属性都列入 `required`；可选语义用空字符串/空数组/`NULL` 表达，不省略字段。这样对 OpenAI strict 模式最兼容，也避免“缺字段”歧义。
3. 不使用 `$ref`、`definitions`、`oneOf`、`anyOf`、`allOf`、`not`、`patternProperties`、`format`、`pattern`。动态模板字段用 `key` enum + 固定 items 形状，由 Python 校验唯一性/归属。
4. 单值常量用 `{"enum":["value"]}`，不用 `const`。
5. 证据别名：`{"type":"array","items":{"type":"string","enum":[...]},"maxItems":N}`；`enum` 按字典序排序，保证 schema hash 稳定。
6. 字符串长度上限明确（`maxLength`）；数组有 `maxItems`；数值有 `minimum`/`maximum`。
7. schema 总量 ≤64 KiB；超过时 Python 必须拆组，不得发送。

Python 构建器（`schemas.py`）至少提供：

```python
def obj(properties: dict[str, dict], *, description: str = "") -> dict
def arr(items: dict, *, min_items: int = 0, max_items: int | None = None) -> dict
def enum(values: Iterable[str]) -> dict
def evidence_ids(aliases: Iterable[str], *, max_items: int = 6) -> dict
def string(*, min_length: int = 0, max_length: int) -> dict
```

`obj()` 默认 `additionalProperties:false` 且 `required=list(properties)`；需要“可空”时显式使用 `{"type":["string","null"]}` 或空串约定。

### 7.3 一次生成在 Python 的固定流程

`ModelGateway.complete_structured(contract, payload, context, ...)`：

1. 取配置快照（`ai_config_revision`、model、provider profile、timeouts）。
2. 计算 `prompt_hash = sha256(system_prompt + canonical(messages))`、`schema_hash`。`canonical(value)` 固定为 `json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`；`schema_hash=sha256(canonical(schema))`。
3. 写 `ModelCall.intent`（含 `request_id`、`contract_version`、`group_key`、`config_revision`、`model`）。
4. 检查取消/期限；计算 `timeout_ms`。
5. `AiRuntimeClient.generate` → 结果。
6. 对 `structured.arguments` 或 `text` 做阶段结构校验 + `clean_and_validate`；失败抛 `MODEL_SCHEMA_VIOLATION`（带 `violations`）。
7. 更新账本（成功/失败/取消/unknown）。
8. 返回 `ValidatedResult`（含 `data`、`meta`、`usage`、`model_call_id`、`degraded`）。

`complete_text` 用于 smalltalk/legacy text；`run_agent` 用于 chat/understanding；三者共享账本与取消/期限逻辑。

### 7.4 provider 能力与降级矩阵

| 配置 | `strict=prefer` | `strict=require` | 行为 |
|---|---|---|---|
| `supports_tools=true`, `supports_strict_schema=true` | Pi strict | Pi strict | 工具调用；参数结构校验 |
| `supports_tools=true`, `supports_strict_schema=false` | 普通 tool calling | 拒绝：`STRICT_SCHEMA_UNSUPPORTED` | 普通工具调用 + 一次纠错 |
| `supports_tools=false` | `json_text` 降级 | 拒绝：`STRICT_SCHEMA_UNSUPPORTED` | 无工具；schema 写入提示；Python 解析 |
| provider 运行时忽略 strict | 由 Pi/供应商回退 | 无法保证 | runtime 仍用 `validateToolCall` 校验，失败纠错 |

- `degraded="json_text"` 必须随结果返回；Python 在账本/日志记录 `degraded`，但不得因此改变缓存 identity。
- 若 `json_text` 的 schema 超过 64 KiB，直接 `INVALID_REQUEST`；Python 拆组后重试。
- 若 provider 返回 tool call 但参数 `argumentsError`（非合法 JSON），视为 `TOOL_ARGUMENTS_INVALID`，进入一次纠错。

### 7.5 模型不调用工具/参数非法的有界处理

| 情况 | structured | agent |
|---|---|---|
| 无工具调用、只文本 | 一次纠错；仍无 → `TOOL_NOT_CALLED` | `finishTurn` continue + 一次 nudge；`max_steps` 后 → `TOOL_NOT_CALLED` |
| 错误工具名 | 一次纠错；仍错 → `TOOL_PROTOCOL_VIOLATION` | Pi error tool result；runtime 记 `unexpectedToolCalls`；agent 结束后 → `TOOL_PROTOCOL_VIOLATION` |
| 多个工具调用 | 一次纠错；仍多 → `TOOL_PROTOCOL_VIOLATION` | 多个 submit → 批结束后 `TOOL_PROTOCOL_VIOLATION` |
| 参数 schema 不合法 | 一次纠错；仍错 → `TOOL_ARGUMENTS_INVALID` | Pi 自动 error tool result；模型可改；连续 2 次 → `TOOL_ARGUMENTS_INVALID` |
| 只有 thinking | 一次纠错；仍空 → `EMPTY_RESPONSE` | 同左，`detail.has_reasoning_content=true` |
| 长度截断 | 默认 `LENGTH` 由 Python 拆组；单字段/单 cell 启用 `length_recovery` 时先恢复一次，仍失败 `LENGTH` | 无可见输出时一次长度恢复；否则 `LENGTH` + partial |

“一次纠错”是同一个 `timeout_ms` 内的第二次 provider 请求，计入 `attempts` 与账本；不是新的顶层 `ModelCall`。

### 7.6 两层校验边界

| 层 | 位置 | 检查 | 失败处理 |
|---|---|---|---|
| L1 工具参数 | runtime `validateToolCall` | JSON 类型、必填、enum、额外字段、长度/数量 | 一次纠错；仍失败 `TOOL_ARGUMENTS_INVALID` |
| L2 阶段结构 | Python `validate_*_payload` | 顶层字段、slot 覆盖、document_id、sections、cells 形状 | `MODEL_SCHEMA_VIOLATION`；组级重试/拆分 |
| L3 证据 | Python `clean_and_validate` | alias 白名单、项目/论文归属、证据 active、stripped quote/page | 记录 violations；有 violation 则拒绝写入 |
| L4 语义 | Python 现有检查 | 摘要 5 slot、数字一致性、引用方向、差异组双侧 | 拒绝/标 unverified；不静默通过 |

runtime 不导入任何 Python 领域规则，也不知道 evidence alias 的真实含义；它只看到字符串 enum。

### 7.7 legacy_json 迁移契约

- `legacy_json` 不是“旧 Python adapter”；它是 runtime 的 `mode=json_text` + Python 旧 prompt/解析。
- Python 保留旧 `SYSTEM_PROMPT`、各 stage `extra_system`、旧 `_parse_json`/一次修复逻辑，直到 phase 7。
- legacy 请求的 `json_schema` 为空，`repair.enabled=false`；JSON 解析与一次修复仍由 Python 旧逻辑负责，避免 runtime 与 Python 各修一次造成重复请求。`json_text` 能力降级（tool_v1 使用）可设 `repair.enabled=true`，因为 Python 只解析、不再发第二次请求。
- legacy 的 `ModelCall.contract_version="legacy_json"`；验收统计中不允许出现于默认配置。
- 阶段开关示例：`COSCIENCE_AI_CONTRACT_PAPER_CARD=paper_card.tool_v1|legacy_json`；默认值按迁移阶段设定，phase 7 删除 legacy 选项。smalltalk 用 `chat_text.text_v1`，chat 用 `chat.agent_v1`，understanding 用 `understanding.agent_v1`。

## 8. 各生成阶段契约

以下每个阶段都给出：模式、工具、schema 形状、分组/检查点、Python 校验/持久化、错误与验收。完整 schema 文本见附录 A；实现必须使用附录 A 的字段名与 enum，不得改名。

固定的 `contract_version` 字符串：

| 阶段 | tool/agent 版本 | legacy 版本 |
|---|---|---|
| `query_rewrite` | `query_rewrite.tool_v1` | `legacy_json` |
| `chat_text` | `chat_text.text_v1` | `legacy_json` |
| `chat` | `chat.agent_v1` | `legacy_json` |
| `understanding` | `understanding.agent_v1` | `legacy_json` |
| `paper_card` | `paper_card.tool_v1` | `legacy_json` |
| `matrix` | `matrix.tool_v1` | `legacy_json` |
| `materials` | `materials.tool_v1` | `legacy_json` |
| `report` | `report.tool_v1` | `legacy_json` |

这些字符串写入 `ModelCall.contract_version` 和 runtime 请求的 `contract_version`；不得在阶段开关里使用其他别名。

### 8.1 query_rewrite

- **模式**：`structured`，`stream=false`，`max_tokens=400`，`temperature=0`，`reasoning=""`，`timeout=20s`，`strict=prefer`，`repair=1`。
- **工具**：`submit_keywords`。
- **schema 形状**：
  ```json
  {
    "type": "object",
    "additionalProperties": false,
    "required": ["keywords"],
    "properties": {
      "keywords": {"type": "array", "minItems": 2, "maxItems": 6, "items": {"type": "string", "minLength": 1, "maxLength": 60}}
    }
  }
  ```
- **system**：现有 `query_rewrite.py:60` 的中文约束 + “必须调用 submit_keywords，且只调用一次。”
- **输入**：`question`、`research_direction`、最多 12 篇 `documents[{paper_no,title}]`、可选 `conversation_summary`（≤8000 字符）。不发送 evidence 文本。
- **分组**：无。
- **Python 校验**：`sanitize_model_keywords`；2–6 个、去重、排除页码/证据 ID/答案数字；与本地 `expand_local` 合并，保留前 6 个。
- **失败/降级**：任何非 `CANCELLED` 的 runtime 错误 → `RewriteResult(local, "local_fallback", reason)`；不重试、不阻塞检索。取消必须向上抛。
- **持久化**：仅 `ModelCall`（stage=`query_rewrite`）。
- **验收**：关键词与旧路径 parity；runtime 不可用时本地 fallback；strict 不支持时仍产出；取消不产生 fallback 继续。

### 8.2 smalltalk（chat_text）

- **模式**：`text`，`stream=true`，`max_tokens=400`，`temperature=0`，`reasoning=""`，`timeout=60s`，`length_recovery=true`。
- **工具**：无。
- **system**：`SMALLTALK_SYSTEM_PROMPT`（`server/app/llm/smalltalk.py:16`）原样；不得改写成 JSON。
- **输入**：`question`、`conversation_summary`、可选项目 `{has_documents,research_direction}`；由 Python 拼成 user 文本。
- **流式**：runtime `text_delta` → Python `_ProvisionalAnswer.feed`；首个 delta 必须早于 `done`。
- **截断**：若 `done.finish_reason=length` 且有 partial：追加现有提示“（回答达到长度上限……）”，`answer_status=partial`；若无文本：`MODEL_OUTPUT_TRUNCATED`。
- **取消**：保存已生成 prefix，状态 `cancelled`，内容 `answer_status=cancelled`。
- **持久化**：`Turn/Message`，内容 `reply_mode=smalltalk`、空 citation 列表。
- **验收**：不出现 JSON/Markdown 代码块/引用编号；首 token 流式；取消 1 秒内停；错误码 parity。

### 8.3 chat（研究问答）

- **模式**：`agent`，`stream=true`，`max_tokens=4000`，`temperature=0`，`reasoning=settings.llm_reasoning_effort`，`timeout=90s`，`length_recovery=true`，`agent.max_steps=3`，`finish_tool=submit_answer`。
- **工具**：`submit_answer`。
- **schema 形状**（完整见附录 A.1）：
  - `answer_status`：`answered | not_reported | insufficient_evidence`
  - `statements[]`：`text`、`evidence_ids`（本次检索 alias enum，最多 6）、`statement_type`（`direct|unverified|not_reported`）、`verification_note`（string，可为空）
  - `uncertainties[]`：string（≤300）
  - 所有字段 required；`statements` 0–12 项。
- **system**：现有 `gateway.SYSTEM_PROMPT` 的硬性规则 + “必须调用 submit_answer 提交最终结果；不要直接输出 JSON 文本。”
- **输入**：`question`、`conversation_summary`、`evidence[{alias,document_id,paper_no,page_index,text}]`（最多 12 条）。
- **流式**：Python 只把 `tool_call_delta` 喂给 `StatementTextStream`，形成 `statements[].text` 的 provisional；`text_delta` 忽略；`reset` 清空。
- **Agent 纠错**：无工具 → nudge + continue；参数错误 → Pi error tool result + 继续；最多 3 steps。
- **Python 校验/持久化**：`clean_and_validate` → `_build_answer_content` → `Turn/Message/MessageEvidenceLink/Event`；引用方向/数字校验保持。
- **取消/失败**：provisional prefix 保留；`_fail_turn`/`_cancelled_result` 不变；不得覆盖 cancelled 状态。
- **验收**：首段可见文本早于最终完成；`submit_answer` 恰好一次；假 alias 被拒绝；无工具时有一次可见纠错且不重复计费；取消后 provider 1 秒内停；`answer_status`/引用/错误码 parity。

### 8.4 understanding

- **模式**：`agent`，`stream=false`，`max_tokens=4000`，`timeout=90s`，`length_recovery=true`，`max_steps=3`，`finish_tool=submit_understanding`。
- **工具**：`submit_understanding`。
- **schema**（附录 A.2）：
  - `strengths[]`、`omissions[]`：`{text,evidence_ids}`（`evidence_ids` enum）
  - `misconceptions[]`：`{text,evidence_ids}`
  - `follow_up[]`：string（≤300，0–4）
  - 所有字段 required；数组可有 0 项。
- **system/input**：同 chat，但 user 内容包含 `student_answer`；证据最多 12 条。
- **Python 校验/持久化**：`_build_understanding_content`；`omissions` 无证据则丢弃；`strengths`/`misconceptions` 按现有逻辑；写入 `Turn/Message`。
- **验收**：不流式（保持现有 UI）；引用/遗漏规则 parity；无工具/参数错误的有界处理；取消/期限。

### 8.5 paper_card

#### 8.5.1 模式与工具

- **模式**：`structured`，`stream=false`，`max_tokens=4000`，`temperature=0`，`reasoning="low"`（沿用旧 matrix/card 强制 low），`timeout=90s`，`strict=prefer`，`repair=1`。
- **长度恢复**：默认 `length_recovery=false`；只有 `summary` 组和“已二分到单字段”的请求设为 `true`（均无流式可见输出）。
- **工具**：`submit_card_summary`、`submit_card_group`。每个请求只带一个工具，schema 只含当前组字段。
- **预分组**：从第一次调用起就分组；**不存在整卡请求**。

#### 8.5.2 分组算法

常量：

```python
CARD_FIELD_GROUPS = [
    ("background_and_problem", "core_contribution", "theoretical_framework"),
    ("methods", "sample_and_data", "main_results"),
    ("conclusions", "limitations", "applicability"),
]
PER_STANDARD_FIELD_TOKENS = 350
PER_TEMPLATE_FIELD_TOKENS = 250
PER_GROUP_OVERHEAD_TOKENS = 300
OUTPUT_SAFETY_RATIO = 0.6
MAX_TEMPLATE_FIELDS_PER_GROUP = 8
```

步骤：

1. `budget = floor(min(contract.max_tokens, model.max_output_tokens) * 0.6)`。
2. 先算 `carry_over_keys`（现有 `_template_value_reusable`）与 `completed_values`；被 carry 的字段不请求。
3. 组 `summary`：`summary_sentences` 恰好 5 个 slot（`problem,method,data,result,conclusion_limit`）。单独一次调用。
4. 标准字段：按 `CARD_FIELD_GROUPS` 逐组；只包含不在 `carry_over_keys` 的字段。每组一次调用。若某组估计 `len(fields)*350+300 > budget`，拆成更小片（最大 3，逐字段）。
5. 模板字段：按模板顺序、`source` 分组；每片最多 8 个字段且 `len(fields)*250+300 ≤ budget`；`depends_on` 字段不放入第一批。若预算连 1 个字段都放不下，仍取 1 个（`max(1, ...)`），由长度恢复/单字段失败处理。
6. 依赖字段：当某字段的所有 `depends_on` 都已在 `completed_values` 中，按深度分批（同一深度、同 source、最多 8 个/预算）调用；`depends_on_values` 按现有格式传入。
7. 每组输入带 `group_key`：`summary`、`fields:0`、`fields:1`、`fields:2`、`template:0`…、`deps:<depth>:<n>`。

组 schema：

- `submit_card_summary`：`{document_id: enum[document_id], summary_sentences: array exactly 5}`；slot enum + text/evidence_ids/statement_type/verification_note，所有字段 required。
- `submit_card_group`：`{document_id: enum[document_id], fields: object}`；`fields` 的 properties 恰好是本组字段，每个是 item 数组；每个 item `{text,evidence_ids,statement_type,verification_note}`。`additionalProperties:false`。
- 模板组：`{document_id, template_fields: array of {key: enum[group_keys], text, evidence_ids: enum[group allowed union], statement_type, verification_note}}`；`minItems=maxItems=len(group_keys)`，Python 校验 key 唯一且齐全。

#### 8.5.3 截断与重试

- 组内 `LENGTH`：
  - 字段组/模板组：把本组字段二分（按模板顺序），各发一次；递归直到单字段。
  - 单字段仍 `LENGTH`：该组 `failed`，`error_code=MODEL_OUTPUT_TRUNCATED`；卡片不发布。
  - `summary` 组：允许一次长度恢复（runtime `length_recovery=true`，仅在无可见输出时）；仍失败则卡片失败。
- 组内 `TOOL_NOT_CALLED`/`TOOL_ARGUMENTS_INVALID`/`MODEL_SCHEMA_VIOLATION`：该组重试一次（相同 group_key，新 request_id）；仍失败 → 组失败。
- 任何组失败：写入检查点 `failed`，`TaskStep.error_code` 为具体错误；已成功组保留。`generate_paper_card` 在所有组结束后若有 failed，必须抛出对应 `CoScienceError`（不再继续组装卡片）；任务重试只重跑失败组。
- 不允许用空的 `not_reported` 静默填充整组失败；只有模型明确提交的 `not_reported` 才有效。

#### 8.5.4 检查点

`TaskStep.detail_json["ai"]["paper_card"]`：

```json
{
  "contract_version": "paper_card.tool_v1",
  "model_id": "deepseek-chat",
  "document_id": "doc_1",
  "template_hash": "...",
  "groups": {
    "summary": {
      "state": "succeeded",
      "hash": "...",
      "request_id": "air_...",
      "model_call_id": "mc_...",
      "result": {
        "document_id": "doc_1",
        "summary_sentences": [
          {"slot": "problem", "text": "研究问题", "evidence_ids": ["E1"], "statement_type": "direct", "verification_note": ""},
          {"slot": "method", "text": "研究方法", "evidence_ids": ["E2"], "statement_type": "direct", "verification_note": ""},
          {"slot": "data", "text": "样本数据", "evidence_ids": ["E3"], "statement_type": "direct", "verification_note": ""},
          {"slot": "result", "text": "主要结果", "evidence_ids": ["E4"], "statement_type": "direct", "verification_note": ""},
          {"slot": "conclusion_limit", "text": "结论与局限", "evidence_ids": ["E5"], "statement_type": "direct", "verification_note": ""}
        ]
      }
    },
    "fields:0": {
      "state": "succeeded",
      "hash": "...",
      "result": {
        "document_id": "doc_1",
        "fields": {"background_and_problem": [], "core_contribution": [], "theoretical_framework": []}
      }
    },
    "template:0": {"state": "failed", "error_code": "MODEL_OUTPUT_TRUNCATED"}
  }
}
```

- `hash = sha256(canonical_json({stage, contract_version, group_key, document_id, template_hash, evidence_digest, model_id, prompt_hash, schema_hash}))`。
- 成功组写入结果（≤64 KiB/组）；超过则 `INTERNAL` 并保留 hash，要求实现者拆组。
- 只有带 `task_step_id` 的任务路径写 SQLite 检查点；无 task step 的直接调用只在内存保留组结果，失败不发布卡片，不假装可恢复。
- 重试/恢复时，若 `state=succeeded` 且 `hash` 相同，直接复用，不再调用 runtime；hash 不同则丢弃旧组。
- 最终成功时保留 `artifact_version`/`model_call_id` 顶层键（现有 tasks 代码读取），并写 `ai`。
- 所有 `_set_step(detail_json=...)` 必须 read-merge-write：先读当前 `detail_json`，只更新目标键，不得用新 dict 覆盖 `ai` 或其他阶段写入的键。检查点写入使用独立事务；组成功后立即持久化，避免进程退出丢结果。

#### 8.5.5 最终校验与持久化

- 合并所有组；`validate_summary_sentences` 仍要求 5 个唯一 slot；9 个字段数组齐全（缺失组即失败，不默认填充）。
- `clean_template_phase_entries`、`clean_and_validate`、跨论文/同论文归属、`Claim/EvidenceLink` 写入保持现有逻辑。
- 只有全部组成功且最终校验通过才写 `PaperCard`；旧卡片在成功写入时 demote，不提前删除。
- **缓存失效**：phase 5 将 `STAGE_LOGIC_VERSIONS["paper_card"]="2"`，`stage_fingerprint` 改用 `paper_card.tool_v1` 的 prompt+schema 哈希；旧卡仍可读，但不再被复用。`EXTRACTION_SEMANTICS_VERSION` 不变。

#### 8.5.6 验收

- 默认模板首次调用不是整卡；组数与算法一致（summary 1 + fields 3 + template 1–2 + deps）。
- 5 句/9 字段/`template_fields` 全覆盖；`depends_on` 值正确。
- 大模板（24 字段）按预算拆组，单组不超 64 KiB；组内截断二分；单字段失败只失败该组且不发布卡片。
- 任务重试复用成功组，不重复计费；证据/Claim 结果与旧路径一致。
- 旧卡在切换后不被复用，且不被删除。

### 8.6 matrix

#### 8.6.1 模式与工具

- **模式**：`structured`，`stream=false`，`max_tokens=8000`（若模型上限更低则取模型上限），`temperature=0`，`reasoning="low"`，`timeout=120s`，`strict=prefer`，`repair=1`。
- **长度恢复**：默认 `length_recovery=false`；只有“已二分到单篇论文 × 单维度”的请求设为 `true`（无流式可见输出）。
- **工具**：`submit_matrix_cells`、`submit_matrix_differences`。每个请求只带一个工具。
- **不变量**：任何单个响应都不得包含全部 `documents × dimensions`；矩阵必须分多次调用。

#### 8.6.2 分组算法

常量：

```python
MAX_DOCS_PER_BATCH = 8
MAX_CELLS_PER_CALL = 12
PER_CELL_OUTPUT_TOKENS = 220
PER_GROUP_OVERHEAD_TOKENS = 300
PER_DIFF_DIMENSION_TOKENS = 250
OUTPUT_SAFETY_RATIO = 0.6
```

单元组（cells）：

1. `budget = floor(min(contract.max_tokens, model.max_output_tokens) * 0.6)`。
2. `doc_batches = chunk(documents, MAX_DOCS_PER_BATCH)`（按 `paper_no` 排序）。
3. 对每个 `batch`：
   - `max_dims = min(MAX_CELLS_PER_CALL // len(batch), floor((budget-300)/(PER_CELL*len(batch))), len(dimensions))`；至少 1。
   - 把 `affected_dimensions` 按模板顺序切成 `max_dims` 大小的块；每块 × batch 是一组。
4. 每组 `group_key = "cells:<batch_index>:<dim_index>"`；只请求该 batch 的文档、该块的维度；不请求已 carry 的 cell。

差异组（differences）：

1. 当某维度的全部文档 cell 已成功检查点后，才可请求该维度的差异组。
2. `diff_budget = floor(min(2000, model.max_output_tokens) * 0.6)`；`dims_per_call = max(1, floor((diff_budget-200)/PER_DIFF_DIMENSION_TOKENS))`，最多 4。
3. 把已完成 cell 的维度按模板顺序分块；每块一次 `submit_matrix_differences`；输入是该块维度的全部 cell（`document_id, text, stance, evidence_ids`）。
4. `group_key = "diffs:<dim_index>"`；每维至少一次成功调用（返回空数组也合法）；调用失败 → 矩阵失败。

#### 8.6.3 schema 形状

`submit_matrix_cells`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["cells"],
  "properties": {
    "cells": {
      "type": "array",
      "minItems": 1,
      "maxItems": 12,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["document_id", "dimension_key", "text", "stance", "evidence_ids"],
        "properties": {
          "document_id": {"type": "string", "enum": ["doc_1", "..."]},
          "dimension_key": {"type": "string", "enum": ["research_question", "..."]},
          "text": {"type": "string", "maxLength": 1200},
          "stance": {"type": "string", "enum": ["reported", "not_reported", "insufficient_evidence"]},
          "evidence_ids": {"type": "array", "maxItems": 6, "items": {"type": "string", "enum": ["E1", "..."]}}
        }
      }
    }
  }
}
```

`submit_matrix_differences`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["groups"],
  "properties": {
    "groups": {
      "type": "array",
      "maxItems": 8,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["dimension_key", "relation", "comparability", "rationale", "sides"],
        "properties": {
          "dimension_key": {"type": "string", "enum": ["..."]},
          "relation": {"type": "string", "enum": ["consistent", "complementary", "genuine_difference", "conflict", "incomparable", "insufficient_evidence"]},
          "comparability": {"type": "string", "enum": ["comparable", "limited", "not_directly_comparable"]},
          "rationale": {"type": "string", "maxLength": 800},
          "sides": {
            "type": "array",
            "minItems": 2,
            "maxItems": 2,
            "items": {
              "type": "object",
              "additionalProperties": false,
              "required": ["document_id", "position", "evidence_ids"],
              "properties": {
                "document_id": {"type": "string", "enum": ["..."]},
                "position": {"type": "string", "maxLength": 800},
                "evidence_ids": {"type": "array", "maxItems": 6, "items": {"type": "string", "enum": ["..."]}}
              }
            }
          }
        }
      }
    }
  }
}
```

#### 8.6.4 Python 校验与覆盖

- `submit_matrix_cells` 必须恰好覆盖 `batch_documents × group_dimensions`：无缺失、无重复、无越界；缺失/重复 → `MODEL_SCHEMA_VIOLATION`（不发布矩阵）。
- `stance=reported` 要求非空 `text`；`not_reported`/`insufficient_evidence` 要求空 `text`、空 `evidence_ids`；否则 `MODEL_SCHEMA_VIOLATION`。
- 证据别名必须属于该 `document_id` 的 alias 集合；`clean_and_validate` 再做项目/论文/active 校验。
- 差异组：sides 必须来自不同文档；每侧有证据；单边/不可比按现有规则降级 `insufficient_evidence`；`relation` 用现有 `normalize_relation`。
- 最终覆盖：所有 active documents × all dimensions 恰好一次；否则 `MODEL_SCHEMA_VIOLATION`（不再产生 `MATRIX_INCOMPLETE`）；任务失败，部分 cell 保留用于诊断但不发布为完整矩阵。
- 最终 `DifferenceGroup/MatrixCell/Claim/EvidenceLink` 写入保持现有逻辑；carry-over 逻辑保留，只对未 carry 的 cell 分组请求。

#### 8.6.5 截断与重试

- `cells` 组 `LENGTH`：按维度二分；若单维度仍截断，按文档 batch 二分；若单 cell 仍截断，允许一次长度恢复（runtime `length_recovery=true`，无可见输出）；仍失败 → 矩阵失败（`MODEL_OUTPUT_TRUNCATED`），不得把该 cell 静默填成 `insufficient_evidence`。
- `diffs` 组 `LENGTH`：减少每块维度数；单维度仍截断 → 该维差异组失败 → 矩阵失败。
- 组内 `TOOL_NOT_CALLED`/`TOOL_ARGUMENTS_INVALID`/`MODEL_SCHEMA_VIOLATION`：该组重试一次；仍失败 → 矩阵失败。
- 任何组失败都不发布新矩阵；`generate_matrix` 必须抛出对应 `CoScienceError`，旧矩阵保持 `is_current`，任务标 failed，成功组保留检查点。

#### 8.6.6 检查点

`TaskStep.detail_json["ai"]["matrix"]`：

```json
{
  "contract_version": "matrix.tool_v1",
  "model_id": "deepseek-chat",
  "groups": {
    "cells:0:0": {"state": "succeeded", "hash": "...", "cells": []},
    "cells:0:1": {"state": "succeeded", "hash": "...", "cells": []},
    "diffs:0": {"state": "succeeded", "hash": "...", "groups": []}
  }
}
```

- `hash` 输入：`{stage, contract_version, group_key, document_ids, dimension_keys, card_versions, template_hash, model_id, prompt_hash, schema_hash}`；card 版本变化必须使相关 cell 组 hash 变化。
- 成功 cell 组保留 cells（≤64 KiB/组）；差异组保留 groups。
- 只有带 `task_step_id` 的任务路径写 SQLite 检查点；无 task step 的直接调用只在内存保留组结果，失败不发布矩阵。
- 任务重试复用成功组；失败组只重跑自身。
- 最终成功时保留现有 `status/difference_groups/genuine_difference_groups` 顶层键。
- 检查点写入同样必须 read-merge-write，不得覆盖 `TaskStep.detail_json` 的其他键；组成功后立即持久化。

#### 8.6.7 验收

- 6 篇 × 8 维：单元组 + 差异组的调用次数符合算法；没有任何单次响应包含全部 48 cell。
- 48 cell 全覆盖、每篇每维恰好一次；无 `MATRIX_INCOMPLETE`。
- faux provider 1000-token 截断下，维度/文档二分可完成；单 cell 仍截断时任务失败且不发布。
- 差异组双侧/证据/降级规则与旧路径一致；checkpoint 重试不重复计费。
- README:125 的“1 次矩阵调用”必须改为分组调用口径，并同步 `fixtures/expected/acceptance.json`/manifest 中的期望。

### 8.7 materials

- **模式**：`structured`，`stream=false`，`max_tokens=4000`，`temperature=0`，`reasoning=settings.llm_reasoning_effort`，`timeout=90s`，`strict=prefer`，`repair=1`。
- **工具**：`submit_materials_cards`（按文档批次）、`submit_materials_summary`（一次）。
- **分组**：
  - `budget = floor(min(4000, model.max_output_tokens)*0.6)`；每卡约 300 tokens；每组最多 4 篇或 `floor((budget-300)/300)` 篇，取较小值。
  - 文档按 `paper_no` 排序分批；每批带该批文档的证据目录（每篇最多 4 条）。
  - 汇总调用在所有卡片组成功后，输入是各卡的 `document_id/paper_no/relevance/relevance_level` 摘要与全局 alias 表，输出 `summary + challenges`。
- **schema**（附录 A.6）：
  - cards：`document_id`（批次 enum）、`paper_no`、`relevance`、`relevance_level`（`high|medium|low|""`）、`usable_content[{text,evidence_ids}]`、`purpose`、`boundary`、`deep_read`；所有字段 required。
  - summary：`{text,evidence_ids}`；challenges：`[{text,evidence_ids}]`。
- **Python 校验/持久化**：`materials_shape_violations`、`validate_materials_payload`、`clean_and_validate`；每卡证据必须属于本卡论文（现有 `EVIDENCE_OUT_OF_SCOPE` 规则）；`relevance_level=""` → `unrated`；最终 `write_artifact` 原子写，失败删除临时文件。
- **取消/期限**：从 API 路由把 `cancel_event/deadline_at` 传入；失败不写 artifact；取消/超时不得留下 `is_current` 产物。
- **缓存**：phase 3 将 `MATERIALS_LOGIC_VERSION="2"`、新 prompt hash；`materials_identity` 公式不变。旧 artifact 不再被 `current_materials` 命中，但保留可读。
- **验收**：全部文档恰好一张卡；同文档证据；summary/challenges；取消/超时无 artifact；同输入第二次复用；relevance 过滤不影响存储值。

### 8.8 report

- **模式**：`structured`，`stream=false`，`max_tokens=6000`，`temperature=0`，`reasoning=settings.llm_reasoning_effort`，`timeout=90s`，`strict=prefer`，`repair=1`。
- **工具**：`submit_report`。
- **schema**（附录 A.7）：
  - `document_id` enum；
  - `sections` 恰好 5 项，`key` enum `research_question,argument_chain,method_data,results,limitations`；每项 `{key,title,origin,paragraphs[{text,evidence_ids}]}`，`origin` enum `source_statement|agent_summary`；
  - `key_quotes[{evidence_ids}]`。
- **分组**：默认一次调用；`LENGTH` 时拆两组：前 3 个 section、后 2 个 section + key_quotes；两组成功后合并；每组单独校验。拆分时 Python 必须生成组专用 schema（`minItems=maxItems=3` 或 `2`，`key` enum 为对应子集），不能沿用固定 5 项的 schema。内存中记录组状态；不跨请求恢复。
- **Python 校验/持久化**：`validate_report_payload`、`clean_and_validate`；section key 齐全且唯一；无证据段落允许但标记？保持现有：段落 text 必填；最终 `Report.status=ready` + `Artifact` 原子写；失败 `Report.status=failed`、无 ready artifact。
- **取消/期限**：路由传入 cancel/deadline；取消后不写 ready；现有 `Report` running → failed 逻辑保留。
- **缓存**：phase 3 将 `REPORT_LOGIC_VERSION="2"`、新 prompt hash；identity 公式不变；旧报告不再复用。
- **验收**：5 个 section；证据归属；取消/超时无 ready；失败可重试；同输入复用；旧报告可读但不命中。

## 9. Python 集成

### 9.1 `AiRuntimeClient` 接口

新增 `server/app/ai/client.py`：

```python
@dataclass(frozen=True)
class AiRequest:
    request_id: str
    stage: str
    contract_version: str
    mode: Literal["structured", "agent", "text", "json_text"]
    config_revision: str
    provider_profile_id: str
    model: str
    system_prompt: str
    messages: list[dict[str, str]]
    tools: list[dict[str, Any]] = field(default_factory=list)
    json_schema: dict[str, Any] | None = None
    max_tokens: int = 4000
    temperature: float = 0.0
    reasoning: str = ""
    timeout_ms: int = 90000
    idle_timeout_ms: int = 30000
    max_retries: int = 1
    max_retry_delay_ms: int = 2000
    length_recovery: bool = False
    repair_max_attempts: int = 1
    agent: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class AiUsage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None

@dataclass(frozen=True)
class AiResult:
    kind: Literal["structured", "text"]
    arguments: dict[str, Any] | None
    text: str | None
    degraded: str | None
    json_valid: bool | None
    stop_reason: str
    tool_name: str | None
    usage: AiUsage
    model: str
    provider: str
    provider_request_id: str | None
    provider_status: int | None
    request_attempted: bool
    attempts: int
    agent_steps: int
    latency_ms: int

class AiRuntimeError(Exception):
    code: str
    message: str
    retryable: bool
    detail: dict[str, Any]
    request_attempted: bool
    provider_status: int | None
    usage: AiUsage | None
    attempts: int
    latency_ms: int

class AiRuntimeClient(Protocol):
    async def generate(
        self,
        request: AiRequest,
        *,
        deadline_at: datetime | None,
        cancel_event: asyncio.Event | None,
        on_text_delta: Callable[[str], bool | None] | None = None,
        on_tool_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
    ) -> AiResult: ...
    async def health(self) -> dict[str, Any]: ...
    async def close(self) -> None: ...
```

实现要求：

- `HttpAiRuntimeClient` 用 `httpx.AsyncClient`，loopback 请求 `trust_env=False`；连接超时 2s、写超时 10s、读超时由 `timeout_ms + 15s` 控制；另加 `asyncio.timeout(timeout_ms/1000 + 5)` 本地保护。
- 非流式：`POST /v1/generate`，解析 §5.6 的 200 响应；`ok=false` → 抛 `AiRuntimeError`。
- 流式：解析 SSE（复用 `server/app/llm/streaming.py` 的 `SSEDecoder`，迁移后移到 `server/app/services/sse.py`），处理 `start/text_delta/tool_call_delta/reset/done/error`；未知事件忽略并记 debug 计数。`error` 可以是首事件（配置/能力预检失败），客户端不得要求先有 `start`。
- `on_text_delta` 返回 bool 表示是否产生可见文本；用于 provisional 与长度恢复判定。
- `on_tool_delta` 只接收 `tool_call_delta.delta`；`on_reset` 调用 `_ProvisionalAnswer.reset`。
- 每个请求的 `request_id` 由 `ModelGateway` 在写 intent **之前**生成（`air_` + uuid），放入 `AiRequest`；client 不自行生成，保证账本与 runtime 使用同一个 id。
- 传输失败（连接拒绝、连接重置、SSE 无终止）时必须调用 `GET /v1/requests/{id}` 对账：
  - `completed`：采用结果；
  - `completed_no_payload`：视为 unknown（正文未保留），记录 usage 后抛传输错误，不重发；
  - `failed/cancelled`：采用错误；
  - `running`：抛 `AiRuntimeError(code="INTERNAL", detail={"outcome":"unknown"})`，Python 账本标 `unknown`，**不重发**；
  - `unknown`/HTTP 错误：同样按 unknown，除非连接在发送前就失败（`request_attempted=false`）。
- `health()` 不要求 token；其余请求带 token。token 缺失/空时构造 `SIDECAR_UNAVAILABLE`，不尝试连接。
- `close()` 关闭 httpx 客户端；不取消已交给账本的请求（取消由 turn/task 事件负责）。

### 9.2 Gateway facade

`server/app/llm/gateway.py` 保留 `ModelGateway` 名称与 `complete_json/complete_text` 签名，避免大面积改服务；内部替换：

- 移除 `resolve_target`、`_call_with_cancel`、`_request`、adapter 导入、`SYSTEM_PROMPT` 的传输角色（迁移期 legacy 仍用 prompt 常量）。
- 新增：
  - `complete_structured(contract, payload, *, alias_map, project_id, run_id, task_step_id, group_key, deadline_at, cancel_event, on_text_delta=None) -> dict`
  - `run_agent(contract, payload, *, alias_map, ..., stream, on_tool_delta, on_reset) -> dict`
  - `complete_text_contract(...)`
- `complete_json` 根据 stage 的 contract version 委托：
  - `tool_v1` → `complete_structured`；
  - `legacy_json` → `mode=json_text`，旧 prompt + 旧解析/一次修复；
- `complete_text` → `mode=text`（仅 smalltalk）；legacy 研究问答仍走 `complete_json` 的 `json_text`。
- 保留全局 `asyncio.Semaphore(settings.llm_max_concurrency)`、期限检查、信号量可取消等待、账本写入/完成。
- `settings` 仍用于 `llm_model`、`llm_max_output_tokens`、`llm_temperature`、`llm_timeout_seconds` 等非密钥参数；AI runtime 配置由 Tauri 提供，Gateway 不读取 key/headers。
- `ModelGateway` 不再 import `adapters`、`transport`；phase 7 删除这些模块。
- 所有 `complete_*`/`run_agent` 返回的 dict 保留现有 `_meta`（additive 字段允许增加）：`model_call_id`、`model_id`、`provider_mode`、`endpoint_mock`、`prompt_hash`、`request_hash`、`tokens_in`、`tokens_out`、`latency_ms`、`attempts`、`contract_version`、`config_revision`、`degraded`。服务层现有 `raw.pop("_meta")` 逻辑不变；不得把 `_meta` 合并进业务字段。

服务层改动最小化：

| 服务 | 改动 |
|---|---|
| `query_rewrite.py` | `complete_json` 改为 `complete_structured("query_rewrite", ...)`；fallback 保持 |
| `chat.py` | `_run_turn` 的 `complete_json` 改为 `run_agent("chat", stream=True, on_tool_delta=provisional.feed, on_reset=provisional.reset)`；`_run_smalltalk_turn` 用 `complete_text_contract`；`_run_understanding` 用 `run_agent(stream=False)` |
| `paper_cards.py` | 删除“整卡 + 截断后分组”；改为 §8.5 的 group planner；每组调 `complete_structured`；合并/校验 |
| `matrices.py` | 删除单次大 JSON；改为 §8.6 的 cell/diff planner；最终覆盖校验 |
| `materials_generation.py` | 文档分批 + summary；传 deadline/cancel |
| `report_generation.py` | `submit_report`；截断拆分；传 deadline/cancel |
| `tasks.py` | `_run_card/_run_matrix` 传 `task_step_id` 与 `group_key`；写/读 `detail_json.ai` 检查点；矩阵失败映射具体错误 |
| `analysis.py` | 仅 re-export，保持导入兼容 |

### 9.3 取消、期限、信号量

Python 侧固定顺序：

1. 检查 `cancel_event.is_set()`；已取消 → `CANCELLED`，不发请求。
2. 计算 `remaining = deadline_at - now`；`remaining <= 100ms` → `DEADLINE_EXCEEDED`，不发请求。
3. `await acquire_with_cancel(semaphore, cancel_event)`；等待期间可取消。
4. 再次检查取消/期限。
5. 写 `ModelCall.intent`（在获得信号量之后、发请求之前）。这比现有实现更晚，避免排队期间留下“可能已计费”的 intent；语义仍是 intent-before-dispatch。
6. 调 `client.generate`；`timeout_ms = min(stage_timeout*1000, remaining_ms)`。
7. 若 `cancel_event` 在等待中触发：
   - 立即 `POST /cancel reason=user`；
   - 继续读 SSE 最多 2 秒取得终止/usage；
   - 超时则取消本地读取任务，`ModelCall.state=cancelled`；
   - 保留 provisional prefix。
8. 任务 deadline 触发：Python 不主动设 `cancel_event`；由 `timeout_ms` 到期或任务 runner 取消；映射 `DEADLINE_EXCEEDED`。
9. 释放信号量（`finally`）。

用户取消与期限同时发生：取消优先，状态 `cancelled`；任务 runner 的 deadline 检查在生成返回后仍会把任务标 `DEADLINE_EXCEEDED` 的路径保持现有逻辑。

### 9.4 账本

#### 9.4.1 新增列（Alembic `0007_ai_runtime_ledger`，`down_revision="0006_merge_and_question_links"`）

`model_calls` 追加（全部 nullable/default，兼容旧行）：

| 列 | 类型 | 默认 | 用途 |
|---|---|---|---|
| `contract_version` | String(40) | `""` | `paper_card.tool_v1` / `legacy_json` |
| `group_key` | String(120) | `""` | `summary/fields:0/cells:0:0/diffs:0` |
| `config_revision` | String(40) | `""` | runtime 配置 revision |
| `ai_request_id` | String(64) | `""` | 对账键，索引 |
| `requested_model` | String(120) | `""` | Python 请求模型（缓存 identity 用） |
| `attempt_count` | Integer | `0` | provider HTTP 尝试数 |
| `agent_steps` | Integer | `0` | agent `turn_end` 数 |
| `stop_reason` | String(20) | `""` | stop/length/toolUse/error/aborted |
| `provider_status` | Integer | `NULL` | 最后 HTTP 状态 |
| `cost_usd` | Float | `NULL` | 聚合成本；未知为 NULL |
| `cache_read_tokens` | Integer | `0` | usage.cacheRead |
| `cache_write_tokens` | Integer | `0` | usage.cacheWrite |
| `reasoning_tokens` | Integer | `0` | usage.reasoning |
| `request_attempted` | Boolean | `0` | 是否已发出 provider 请求 |
| `degraded` | String(20) | `""` | `json_text` 等 |

索引：`ix_model_calls_ai_request_id`、`ix_model_calls_stage_created`。

同一迁移把 `model_calls.provider` 从 `String(40)` 扩到 `String(120)`：Tauri 的 provider profile id 可能是 `provider-<uuid>`（约 45 字符），现有 40 会截断/报错。

#### 9.4.2 生命周期

- 写 intent：`state="intent"`、`model_id=request_model`、`requested_model=request_model`、`provider`、`provider_mode="live"`、`request_hash`、`prompt_hash`、`alias_map_json`、`contract_version`、`group_key`、`config_revision`、`ai_request_id`。
- 成功：`state="succeeded"`、`model_id=result.model`（服务模型）、`provider_request_id`、`tokens_in/out`、`cost_usd`、`attempt_count`、`agent_steps`、`stop_reason`、`provider_status`、`request_attempted=1`、`degraded`。
- 模型错误：`state="failed"`、`error_code` 映射、usage、attempts、status、`request_attempted`。
- 取消：`state="cancelled"`；若已发请求且无终止 usage，仍记 `request_attempted=1`，tokens 为已知值。
- 期限：`request_attempted=false` → `failed`；true → `unknown`（现有 `_failure_state` 语义）。
- 传输中断且对账 `running/unknown`：`state="unknown"`，`error_code` 为映射后的 code；不重发。
- 启动恢复：现有逻辑把 `intent` 标 `unknown`；若 `ai_request_id` 非空且 runtime `/health` revision 匹配，可调用 `GET /v1/requests/{id}` 做一次 best-effort 对账；`completed` 可补 usage/state，`unknown` 保持 unknown。
- agent 一次顶层请求一行；不按 turn 拆账。卡片/矩阵每个 group 一行；`group_key` 区分；顶层 stage 汇总可通过 SQL `SUM(cost_usd), SUM(tokens_*)`。
- `provider` 字段写 `provider_profile_id`；`provider_mode` 保持 `live`。mock/replay 由 `FakeAiRuntimeClient` 写 `mock/replay`。
- 账本不得写 prompt、响应正文、tool arguments、headers、key。

### 9.5 Python 配置与设置

`server/app/config.py` 变更：

- 保留非密钥字段：`llm_model`、`llm_base_url`、`llm_protocol`、`llm_provider`、`llm_reasoning_effort`、`llm_timeout_seconds`、`llm_max_concurrency`、`llm_temperature`、`llm_max_output_tokens`。
- 删除/停用：`llm_api_key`、`llm_headers`。迁移期字段可保留但必须恒为空；任何读取用于 provider 请求的代码视为缺陷。phase 7 删除。
- 新增：
  ```python
  ai_runtime_base_url: str = ""
  ai_runtime_token: str = ""
  ai_runtime_config_revision: str = ""
  ai_runtime_required: bool = True
  ai_contract_overrides: dict[str, str] = {}
  ```
- `live_configured` 改为：`ai_runtime_base_url`、`ai_runtime_token`、`llm_model` 非空；不再检查 key。
- `is_mock_endpoint` 仅用于拒绝产品 live 指向 mock；runtime 配置也做同样校验。

`server/app/services/settings_store.py` 变更：

- `save_provider_runtime` 参数改为：
  ```python
  provider_id, mode, protocol, base_url, model, reasoning_effort, config_revision
  ```
  不再接受 `headers`/`api_key`；传入时返回 `VALIDATION_FAILED`（消息：密钥/自定义 header 由桌面 AI runtime 管理）。
- SQLite `llm_runtime` 只保存 `mode/base_url/model`（现有白名单不变）；provider_id/protocol/reasoning/config_revision 存入 `Setting` 的新 JSON 键 `ai_runtime_meta`，全部非密钥。
- `ensure_transition_supported` 的 live 检查改为：AI runtime URL/token 配置存在、base_url/model 合法、非 mock endpoint；不检查 key。
- `PUT /api/v1/settings/provider` 只允许非密钥字段；返回的设置视图从 runtime `/health` 读取 `key_configured`/`revision`/能力，不读取本地 key。
- `GET /api/v1/settings` 增加：
  ```json
  "ai_runtime": {"status":"ready","revision":"cfg_7_a1b2","model":"deepseek-chat","key_configured":true,"tools":true,"strict_json_schema":false}
  ```
  原有字段保持不变；`key_configured` 语义改为“runtime 报告已配置 key”。

`server/app/main.py`：

- 启动时创建 `AiRuntimeClient`（live）或 `FakeAiRuntimeClient`（mock/replay），注入 `ModelGateway`；`app.state.ai_client`。
- 启动时调用一次 `health()` 并缓存 `capabilities/limits`；`AiRuntimeClient.model_limits()` 返回 `{context_window,max_output_tokens}`。卡片/矩阵分组预算使用 `min(contract.max_tokens, settings.llm_max_output_tokens, health.limits.max_output_tokens)`；health 不可用时用 `settings.llm_max_output_tokens`。
- `/ready` 增加 `ai_runtime` 健康快照；runtime 不可用不返回 5xx，只标 `degraded`。
- 关闭时 `await ai_client.close()`。
- `PUT /settings/provider` 不再把 key 写入 Settings；仅在 Tauri 已完成 runtime 配置后更新元数据。

### 9.6 mock / replay

- `Settings.mode == "mock"` 或 `"replay"` 时，`FakeAiRuntimeClient` 直接调用现有 `server/app/llm/mock_responses.py` / replay fixtures，返回同样的 `AiResult`/错误；不启动 runtime，不需要 key。
- 这保证现有单测、E2E、benchmark mock 仍可离线运行；它不是生产内核，不参与“所有生成入口”的线上路径。
- `live` 模式必须使用 `HttpAiRuntimeClient`；禁止 fallback 到 mock。
- runtime 自身测试用 Pi `fauxProvider`，不读 Python mock fixtures。

### 9.7 缓存与产物兼容

- `ModelCall`/`Artifact`/`Report` 表只加列，不重命名/删除。
- `provider_mode` 仍为 `live`；新增 `degraded` 只用于账本/日志，不进入 validity key。
- card/matrix/materials/report 的 identity/validity 公式不改；只通过 logic/stage version 升级：
  - phase 3：`MATERIALS_LOGIC_VERSION="2"`、`REPORT_LOGIC_VERSION="2"`；
  - phase 5：`STAGE_LOGIC_VERSIONS["paper_card"]="2"`；
  - phase 6：`STAGE_LOGIC_VERSIONS["matrix"]="2"`。
- 旧产物不删除、不改写；新 generation 成功时按现有 `demote_current` 替换。旧报告/材料在 identity 不匹配时表现为 `NOT_FOUND`，由前端提示重新生成。
- `stage_fingerprint` 在 P5/P6 改为对 `contracts.contract_hash(stage)`（system prompt + 规范化 schema + contract_version）取哈希，不再 import `gateway.SYSTEM_PROMPT`。`materials_identity`/`report_identity` 的 `SYSTEM_PROMPT_HASH` 在 P3 改为对应 Tool contract 的 prompt hash。
- 不允许把 runtime 版本、`config_revision`、临时 prompt 文本或 `degraded` 混入旧 validity key；contract hash 是唯一的 prompt/schema 身份，必须通过显式 logic/stage version 升级。

## 10. 流式与前端兼容

### 10.1 事件映射

| 阶段 | runtime 事件 | Python 动作 | 前端事件 |
|---|---|---|---|
| smalltalk | `text_delta` | `_ProvisionalAnswer.feed(delta)` | `message.delta` 累计快照 |
| chat | `tool_call_delta` | `provisional.feed(delta)`；`StatementTextStream` 提取 `statements[].text` | `message.delta` |
| chat（`json_text` 降级） | `text_delta` | `provisional.feed(delta)`（json_mode=True） | `message.delta` |
| chat | `reset` | `provisional.reset()` | 下一次 `message.delta` 覆盖空/新文本 |
| chat | `done` | 最终 arguments → 校验/持久化 | `message.completed` |
| understanding | 无流式 | 一次性结果 | `message.completed` |
| structured 阶段 | 无流式 | 一次性结果 | 任务事件/产物事件不变 |

- 在 chat 的 `tool_v1` 路径中，`text_delta` 被忽略（模型可能输出 preamble）；只有 `tool_call_delta` 进入 `StatementTextStream`。`json_text` 降级路径按上表使用 `text_delta`。这样用户不会看到原始 JSON 字段名。
- `StatementTextStream` 从 `server/app/llm/streaming.py` 移到 `server/app/services/streaming_text.py`；保留同名类与测试，Gateway 不再依赖 provider streaming 模块。
- `message.delta` 的 payload 字段、`stream_revision`、`stream_label`、`provisional`、事件上限/合并窗口保持不变；`_ProvisionalAnswer` 的 240 事件/字符上限不变。
- `reset` 必须遵守现有 `_ProvisionalAnswer.reset` 的预算：保留一个空快照槽，下一次可见文本原子替换。
- 取消/失败时 `_store_cancelled`/`_fail_turn` 保存的 prefix 逻辑不变；runtime `error.detail.partial_text` 可作为兜底（若 Python 未收到 delta），但不得重复拼接。

### 10.2 兼容的 SSE 时间线

```
POST /conversations/{id}/turns (Python)
  → turn.started
  → message.delta (provisional blank/检索状态)
  → [runtime start]
  → tool_call_delta ...（Python 提取 statements 文本）
  → message.delta ...（累计快照）
  → runtime done
  → Python 校验
  → message.completed（最终 blocks/citations）
```

- 若 Python 在 `done` 后校验失败：发 `message.completed` 失败状态/错误事件，行为与现有 `_fail_turn` 一致；不得把未校验的 arguments 发给前端。
- 若 runtime 返回 `degraded=json_text`：Python 用旧 `_parse_json`/结构校验；聊天契约在能力降级时，`start.effective_mode="json_text"`，Python 用 `text_delta` 的原始 JSON 文本喂 `_ProvisionalAnswer.feed`（json_mode=True），而不是 `tool_call_delta`。实现必须按 `start.effective_mode` 选择回调通道，不能同时喂两路。
- 前端无需修改；`/api/v1/settings` 新增字段是 additive。

### 10.3 错误展示

- Python 将 runtime code 映射为现有 `CoScienceError`（附录 B）；HTTP 状态/`retryable`/中文消息保持。
- `MODEL_SCHEMA_VIOLATION` 的 `detail` 增加 `reason`（`tool_not_called`/`tool_arguments_invalid`/`tool_protocol_violation`/`empty_response`/`invalid_json`），前端仍显示原 catalog 消息；不得暴露 provider 原始错误或 key。
- `MODEL_OUTPUT_TRUNCATED` 的 `detail` 包含 `stage/group_key/finish_reason/attempts`；组级失败时任务事件显示具体 stage，不显示整个 prompt。
- `SIDECAR_UNAVAILABLE` 用于 runtime 不可用/配置切换中/超载；用户可重试。
- `MODEL_AUTH_FAILED` 只在 provider 401/403 或 key 缺失时出现；Python 不再因为自身无 key 而误报。

## 11. 打包、分发与生命周期

### 11.1 构建

新增 `scripts/build_ai_runtime.py`：

```
1. corepack pnpm --dir apps/ai-runtime install --frozen-lockfile
2. corepack pnpm --dir apps/ai-runtime typecheck
3. corepack pnpm --dir apps/ai-runtime test
4. corepack pnpm --dir apps/ai-runtime build   # bun build → dist/main.js
5. bun build --compile --no-compile-autoload-bunfig --no-compile-autoload-dotenv \
     --compile-autoload-package-json --target=<bun-target> \
     apps/ai-runtime/dist/main.js \
     --outfile dist-ai/coscience-ai-runtime/coscience-ai-runtime[.exe]
6. 写入 dist-ai/coscience-ai-runtime/build.json（version/protocol/pi versions/bun version/sha256）
```

目标映射：

| 平台 | Bun target | 产物 |
|---|---|---|
| macOS arm64 | `bun-darwin-arm64` | `coscience-ai-runtime` |
| macOS x64 | `bun-darwin-x64-baseline` | `coscience-ai-runtime` |
| Windows x64 | `bun-windows-x64-baseline` | `coscience-ai-runtime.exe` |
| Windows arm64 | `bun-windows-arm64` | `coscience-ai-runtime.exe`（后续） |

- 先在 macOS arm64 + Windows x64 交付；Linux 不在本轮产品范围。
- 产物目录整体作为 Tauri resource：`tauri.conf.json` 的 `bundle.resources` 增加 `"../../../dist-ai/coscience-ai-runtime": "coscience-ai-runtime"`。
- macOS：Tauri 打包后对 `Contents/Resources/coscience-ai-runtime/coscience-ai-runtime` 做嵌套签名/深签；签名身份与现有 app 一致。
- Windows：当前不签名；用 Job Object 确保子进程随 app 退出。签名/公证列入后续发布计划，不阻塞本轮功能验收。
- 运行时不需要系统 Node/Bun；只依赖可执行文件本身。若未来引入 native 依赖，必须把同目录依赖文件一并纳入 resources 和 provenance。

### 11.2 启动/健康/重启（Tauri）

`apps/desktop/src-tauri/src/lib.rs`：

- 新增 `AiRuntimeState { child, port, token, admin_token, revision, status }`，与 `SidecarState` 并列。
- `pick_port(8876)`；`spawn_ai_runtime` 在 `spawn_sidecar` 之前；`probe_ai_health` 带 `protocol_version` 校验。
- `apply_ai_config`：读取活动 profile + 钥匙串 key + 解析 headers，构造 §5.4 body，`PUT /v1/config`；保存返回 revision。
- `apply_provider_runtime` 改为：先 `apply_ai_config`，再 `PUT /api/v1/settings/provider`（非密钥元数据）；失败时按 §4.3/§11.3 回滚/重启。
- `spawn_sidecar` 环境变量移除 `COSCIENCE_LLM_API_KEY`、`COSCIENCE_LLM_HEADERS`；新增 `COSCIENCE_AI_BASE_URL`、`COSCIENCE_AI_TOKEN`、`COSCIENCE_AI_CONFIG_REVISION`。
- `get_sidecar_status` 增加 `ai_runtime` 字段（additive）；前端可显示“AI 内核未就绪”。
- `restart_sidecar` 改为“重启 runtime + Python”，顺序同启动；`retry_sidecar` 同样。
- 关闭时先停 Python 再停 runtime；Windows 用 Job Object。

### 11.3 热切换与失败回滚

`save_model_provider` 固定顺序：

1. 校验 provider profile（protocol/base_url/model/headers 语法/key 存在）。
2. `PUT /v1/config`（含 key/headers，admin token），得到 `new_revision`。
3. 写入钥匙串（若用户提供新 key）与 settings.json。
4. `PUT /api/v1/settings/provider`（provider_id/mode/protocol/base_url/model/reasoning/config_revision）。
5. 成功返回 `hot_applied=true`。

失败处理：

- 步骤 2 被 runtime 拒绝（400/409）：不写钥匙串/settings，返回具体错误；旧配置仍有效。
- 步骤 2 网络失败：重启 runtime + Python，重新应用当前 settings/key；若仍失败，返回 degraded。
- 步骤 3 失败：尝试用旧配置 `PUT /v1/config` 回滚到旧 revision；返回错误；旧 Python 元数据未变。
- 步骤 4 失败：重启 Python（用新 revision）或重试一次；runtime 已切新配置，Python 不能长期停在旧 revision。
- 删除活动 provider：先选下一个可用 profile，`PUT /v1/config` 成功后再删除钥匙串/settings，最后更新 Python 元数据。
- 旧 revision 保留 10 分钟，保证在途请求完成；新请求使用新 revision。

### 11.4 开发、构建记录与发布

- `scripts/dev.py`：
  - `--mode mock/replay`：不启动 runtime，Python 用 `FakeAiRuntimeClient`；保持当前开发体验。
  - `--mode live`：`dev.py` 不支持；live 开发使用桌面 Tauri（它负责钥匙串、启动 runtime、注入配置）。`dev.py` 永不读取、传递或打印 key。
- `scripts/build_release.py`：新增 `build_ai_runtime()`，在 `build_sidecar()`/`build_app()` 之前；`--skip-ai-runtime` 必须与 `provenance` 指纹一致，否则拒绝跳过。
- `scripts/provenance.py`：新增 `AI_RUNTIME_GLOBS = ["apps/ai-runtime/**", "pnpm-lock.yaml", "dist-ai/**"]`；记录 `ai_runtime` 的 fingerprint/sha256/version/protocol/pi versions；`verify_fingerprint` 同时校验 runtime 与 sidecar。
- `scripts/preflight.py`：检查 `dist-ai/coscience-ai-runtime` 存在、可执行、`--self-check` 退出 0；检查 `protocol_version=1`。
- `scripts/manifest.py` / `scripts/verify_logs.py`：加入 `ai-runtime-tests`、`ai-runtime-build`、`ai-runtime-smoke` 阶段；manifest 记录二进制 sha。
- `scripts/verify_bundle.py`：从 app bundle 路径启动 runtime `--self-check`；再启动真实 runtime + Python 跑一次 mock/read-only workflow（不调用真实 provider）。
- CI：macOS arm64 与 Windows x64 各构建一次 runtime；Python 单测在无 runtime 时用 fake；至少一条 CI job 使用真实 runtime 二进制 + faux provider 跑 contract tests。
- 体积/启动：记录 `dist-ai` 大小、冷启动到 `/health`、首 token 延迟、6 篇任务总时长；与当前基线对比，超过 20% 需在发布说明中解释。

### 11.5 进程与端口细节

- AI runtime 只绑定 `127.0.0.1`；Tauri 在启动前检测端口占用并顺延（与 Python 相同策略）。
- `/health` 无 token 用于 Tauri probe；不返回任何配置秘密。
- runtime 不打开文件选择器、不上报 telemetry、不访问网络 except provider base URL（以及自定义 base URL）。禁止在 runtime 中发起任何非 provider 的 HTTP。
- Python 的 `SIDECAR_UNAVAILABLE` 横幅文案区分“AI 内核未启动/正在切换/超载”，但统一 code。

## 12. 迁移计划

迁移分两层，顺序不可颠倒：

- **第 1 层（transport cutover）**：所有线上生成阶段一次性改走 AI runtime；仍使用旧 prompt/旧 JSON 契约（`legacy_json`）。这一层完成后，Python 不再持有 key，也不再直接访问 provider。
- **第 2 层（contract migration）**：按阶段把旧 JSON 契约换成 Pi Tool/Agent 契约，并启用卡片/矩阵预分组。每阶段有独立开关，可回退到 `legacy_json`；回退仍走 runtime。

### 12.1 阶段表

| 阶段 | 内容 | 发布门 | 退出条件 |
|---|---|---|---|
| P0 | runtime 骨架、协议、配置、faux 测试、Python client/fake、账本迁移、contract registry | 仅开发，不发布 | runtime contract tests 全绿；Python fake 全绿；迁移可回滚 |
| P1 | **transport cutover**：7 阶段全部走 runtime `legacy_json/text`；Tauri 不再向 Python 传 key/headers；打包 runtime | 发布门 | 现有后端/前端/E2E/benchmark 全绿；live 基准；canary；取消/期限 parity |
| P2 | query_rewrite + smalltalk 切 `tool_v1/text` | 可独立发布 | 关键词/闲聊 parity；fallback；流式/取消 |
| P3 | report + materials 切 `tool_v1`；补 deadline/cancel；materials 分批 | 可独立发布 | 报告/材料结构、证据、缓存、取消/期限 |
| P4 | chat + understanding 切 `agent` + `submit_answer/submit_understanding` | 可独立发布 | 流式先于完成、引用/错误码 parity、取消 1s |
| P5 | paper_card 预分组 + 检查点 | 可独立发布 | 首次不整卡、组二分、检查点恢复、旧卡失效可解释 |
| P6 | matrix 预分组 + 检查点 + 覆盖校验；删除 `MATRIX_INCOMPLETE` 新路径 | 可独立发布 | 6×8 全覆盖、无单次全量响应、faux 截断恢复 |
| P7 | legacy 清理、打包/发行加固、全量验收 | 最终发布 | §14 退出标准全部满足 |

### 12.2 P0：runtime 骨架

交付：

- `apps/ai-runtime` 包、`/health`、`PUT/GET /v1/config`、`POST /v1/generate`（text/json_text/structured/agent 骨架）、cancel/GET、SSE 编码、限额、日志脱敏。
- Python `AiRuntimeClient`/`FakeAiRuntimeClient`、`GenerationContract` 注册表、`schemas.py`、`grouping.py` 骨架、`checkpoints.py`。
- Alembic `0007_ai_runtime_ledger`。
- 所有阶段仍走旧 Python 路径；contract registry 预置 `legacy_json` 默认值，P1 才启用 runtime 路由。
- runtime faux provider 测试：工具调用、无工具、非法参数、长度、取消、429/500、strict 降级。

退出：runtime contract tests、Python fake tests、迁移 up/down 测试、`--self-check` 全绿。P0 不发布；旧路径只在开发机运行。发布版从 P1 起不再向 Python 注入 key。

### 12.3 P1：transport cutover（关键发布）

改动：

- `ModelGateway` 内部改为 `AiRuntimeClient`；`complete_json/complete_text` 用 `legacy_json`/`text` contract，把旧 `SYSTEM_PROMPT` + 旧 user JSON envelope 原样传给 runtime；Python 保留旧解析/一次修复。
- 删除/停用 Python provider adapter 路径（`adapters.py`、`transport.py`、provider streaming、`OpenAICompat/Anthropic/Responses` 分支）；`StatementTextStream` 移到领域模块。
- Tauri：
  - 先启动 runtime，`PUT /v1/config` 注入 key/headers；
  - Python 环境删除 `COSCIENCE_LLM_API_KEY`/`COSCIENCE_LLM_HEADERS`；
  - 传 `COSCIENCE_AI_BASE_URL/TOKEN/CONFIG_REVISION`；
  - provider 保存先切 runtime，再更新 Python 非密钥元数据。
- `Settings.live_configured` 改为 runtime 配置；`key_configured` 从 runtime health 读取。
- `build_release.py`/`preflight.py`/`provenance.py` 纳入 runtime 二进制。

验收：

- 7 阶段全部 live 走 runtime（账本 `contract_version=legacy_json`，`provider_mode=live`，`ai_request_id` 非空）。
- 现有 `test_*`、前端单测/构建、E2E、Tauri cargo test 全绿；mock/replay 仍离线。Python 直接测 provider HTTP 的用例（`test_model_protocols.py`、`test_model01_http.py` 的 provider 部分）在 P1 迁移为 runtime contract tests，不保留为“必须有 Python adapter”的理由。
- live benchmark：同一 fixture 与旧版本对比输出/错误码/耗时；允许质量差异需记录。
- 取消/期限：turn cancel 1s 内停；task cancel/deadline 不再继续计费。
- canary key 扫描通过；Python 环境无 key/headers。
- 打包：macOS app 能启动 runtime + Python；`--self-check`/`/health`/`/ready` 正常。

回滚：发布前保留上一版 app；发布后若 runtime 不可用，用户可回退上一版（旧版仍持有 key 的 Python 路径）。P1 之后不再提供“Python 直连 provider”的回退。

### 12.4 P2：query_rewrite + smalltalk

- `query_rewrite` 切 `submit_keywords`；保留本地 fallback；错误不阻塞检索。
- `chat_text` 切 `text` mode（`chat_text.text_v1`）；保持 system prompt、流式、截断提示。
- 开关：`COSCIENCE_AI_CONTRACT_QUERY_REWRITE=query_rewrite.tool_v1|legacy_json`、`..._CHAT_TEXT=chat_text.text_v1|legacy_json`。

验收：关键词 parity、fallback、闲聊首 token/取消/截断；账本 stage/usage 正确；不产生 evidence 调用。

### 12.5 P3：report + materials

- `report` 切 `submit_report`；截断拆 section；deadline/cancel 从路由传入；失败不写 ready artifact。
- `materials` 切 `submit_materials_cards`（分批）+ `submit_materials_summary`；同文档证据、relevance、summary；deadline/cancel。
- `MATERIALS_LOGIC_VERSION`/`REPORT_LOGIC_VERSION` 升 2；旧产物保留但不复用。

验收：结构/证据/缓存/取消/期限；组失败不写 artifact；同输入复用；旧产物可读。

### 12.6 P4：chat + understanding

- `chat`/`understanding` 切 Agent + `submit_answer`/`submit_understanding`；`finishTurn`/`prepareNextTurn` 处理无工具。
- 保留 Python 预检索、alias 白名单、`StatementTextStream` provisional、`_build_*_content`、引用校验。
- 开关：`COSCIENCE_AI_CONTRACT_CHAT=chat.agent_v1|legacy_json`、`..._UNDERSTANDING=understanding.agent_v1|legacy_json`。

验收：

- 首段可见文本早于 `done`；`submit_answer` 恰好一次；无工具/非法参数有一次有界纠正；假 alias/跨论文被拒。
- 取消 1s 内停、partial 持久化、cancelled 不被晚到结果覆盖。
- 错误码/引用/`answer_status`/understanding 输出 parity。
- 长对话 context 截断由现有 `build_conversation_context` 控制，不由 runtime 做对话裁剪。

### 12.7 P5：paper_card

- 实现 §8.5 的预分组/检查点；删除“整卡 + 截断后分组”。
- `STAGE_LOGIC_VERSIONS["paper_card"]="2"`；`stage_fingerprint` 使用 tool contract hash；旧卡 demote 但保留。
- `TaskStep.detail_json.ai.paper_card` 检查点；任务重试复用成功组。

验收：默认/大模板、5+9+template、依赖字段、组截断二分、单字段失败不发布、重试不重复计费、证据/Claim parity。

### 12.8 P6：matrix

- 实现 §8.6 的 cell/diff 预分组/检查点；删除单次大 JSON；矩阵缺 cell 直接失败，不再 `MATRIX_INCOMPLETE`。
- `STAGE_LOGIC_VERSIONS["matrix"]="2"`；旧矩阵 demote 但保留。
- README:125、`fixtures/expected/acceptance.json`、manifest 的“1 次矩阵调用/48 cell”与“6 次单篇调用”口径更新为：每篇卡片多次分组调用、矩阵多次 cell/差异组调用、48 cell 全覆盖。

验收：6×8 全覆盖；无单次全量；faux 1000-token 截断递归；差异组；检查点恢复；无 `MATRIX_INCOMPLETE`。

### 12.9 P7：清理与发行

- 删除 `legacy_json` 模式、旧 prompt 常量、旧解析/修复、`llm_api_key`/`llm_headers` 字段、Python provider adapter 残留。
- 删除 runtime 中 legacy/迁移分支；只保留 `tool_v1` + `json_text` 能力降级。
- 全量回归、live benchmark、canary、打包 smoke、macOS 嵌套签名、Windows 进程组。
- 更新 README、验收文档、manifest；发布 0.2.0。

### 12.10 回退策略

| 时点 | 回退方式 | 密钥影响 |
|---|---|---|
| P0 | 删除 runtime 分支；旧 Python 路径仍在 | 无（未发布） |
| P1-P6 | stage 开关切回 `legacy_json`（runtime 仍接管传输） | 无；key 始终只在 runtime |
| P1-P6 runtime 崩溃 | 重启 runtime + Python；重试当前任务 | 无 |
| 发布后严重问题 | 回退上一版 app（旧架构） | 旧版 Python 持有 key，仅回退版本存在 |
| P7 后 | 只能回退上一版 app；没有 legacy_json | 旧版持有 key，仅回退版本存在 |

禁止在 P1-P6 把 key 重新注入 Python 作为“快速修复”；这违反 I3，且 canary 测试会失败。

## 13. 验证与验收

### 13.1 测试层级

| 层级 | 位置 | 覆盖 |
|---|---|---|
| L0 runtime 单元/契约 | `apps/ai-runtime/test/**`（bun test） | 协议、配置 revision、structured/agent、faux provider、错误分类、取消、retry、SSE |
| L1 Python 单元 | `server/tests/test_ai_*.py` | contract/schema 构建、分组算法、检查点、错误映射、账本、fake client |
| L2 Python 集成 | `server/tests/test_*` 现有套件 | 7 阶段输出/持久化/缓存/任务/取消/期限 |
| L3 真实 runtime 二进制 | `server/tests/test_ai_runtime_binary.py` | 启动/health/config/generate/SSE/cancel/对账；faux provider；无网络 |
| L4 桌面 E2E | `apps/web/tests/e2e` + Tauri | 启动两 sidecar、聊天流、任务、设置热切换、退出 |
| L5 打包 | `scripts/verify_bundle.py` | app bundle 内 runtime 可执行、--self-check、真实工作流 |
| L6 安全 | `scripts/security_canary.py`（新增） | key/header canary 全链路扫描 |

### 13.2 runtime contract tests（必须写）

用 Pi `fauxProvider` 的 `setResponses` 队列，至少覆盖：

1. `structured` 一次工具调用成功；`text + toolCall` 成功（文本忽略）。
2. 无工具调用 → 一次纠错 → 成功；两次无 → `TOOL_NOT_CALLED`。
3. 参数非法 → 纠错 → 成功；两次非法 → `TOOL_ARGUMENTS_INVALID`；`argumentsError` 路径。
4. 多工具/错工具 → `TOOL_PROTOCOL_VIOLATION`。
5. `strict="require"` + `supports_strict_schema=false` → `STRICT_SCHEMA_UNSUPPORTED`，`request_attempted=false`。
6. `supports_tools=false` + `prefer` → `json_text` 降级，`degraded="json_text"`，Python 可解析。
7. agent：文本→tool call（nudge）、无工具 3 steps、参数错误后纠正、多 submit、abort、length。
8. `stopReason=length`：结构化默认返回 `LENGTH`；单字段/单 cell 启用恢复时测试恢复成功与仍失败两条路径；text/agent 无可见输出时一次恢复；有可见文本不重试。
9. `fauxAssistantMessage([fauxThinking(...)])` → `EMPTY_RESPONSE`/`has_reasoning_content`。
10. 429 + `Retry-After`：重试一次；超 `max_retry_delay_ms` 立即 `RATE_LIMITED`；408/500/401/400 映射。
11. SSE 事件顺序/`reset`/`done` 唯一终止；半帧/无终止/超大事件/非法 UTF-8 → 协议错误或重新连接策略。
12. cancel：user/deadline/shutdown；取消后不再有 delta；usage/partial 保留。
13. config revision：旧 revision 在保留期内可用；超期 `CONFIG_STALE`；CAS 冲突。
14. 并发 8 上限/429；请求体/schema/文本限额。
15. `/health` 无 token；`/v1/*` 无 token 401；Origin 403；admin token 保护 config。

### 13.3 Python 测试（必须写/改）

- `test_ai_contracts.py`：每个 stage 的 schema 符合 §7.2（无 `$ref/oneOf`、全 required、additionalProperties false、enum 白名单、hash 稳定）。
- `test_ai_grouping.py`：card 分组（默认/24 字段/依赖/截断二分）、matrix 分组（2/6/12 篇 × 8 维、预算变化）、materials 分批；覆盖/无重复。
- `test_ai_checkpoints.py`：成功组复用、hash 变化重跑、失败组重试、detail_json 保留现有键、64 KiB 限制。
- `test_ai_error_mapping.py`：附录 B 每一行；`request_attempted`/state/retryable。
- `test_ai_ledger.py`：intent 先行、agent 聚合、group 行、cost/usage、unknown 恢复、不写 prompt/key。
- `test_ai_client.py`：fake/HTTP 响应解析、SSE、cancel 对账、传输中断、`config_revision` 传递。
- 现有 `test_model01_*`、`test_stream08_*`、`test_quality_*`、`test_refactor_*`、`test_faults_and_recovery.py`、`test_materials_report_persistence.py` 全量保留并适配 fake/真实 runtime 两种模式；`test_model_protocols.py`/`test_model01_http.py` 的 provider HTTP 断言在 P1 迁移到 runtime contract tests。
- `test_ai_runtime_binary.py`：设置 `AI_RUNTIME_BIN` 时启动真实二进制；否则 `pytest.skip`；CI 必须设置。

### 13.4 阶段验收矩阵

| 阶段 | 必测 |
|---|---|
| query_rewrite | 2–6 关键词；本地 fallback；取消向上抛；无证据；strict 降级 |
| smalltalk | 首 delta 早于 done；纯文本；截断提示；取消 partial |
| chat | 流式先于完成；submit 一次；无工具纠错；假 alias；跨论文；数字/方向；取消 1s；错误码 |
| understanding | strengths/omissions/misconceptions/follow_up；无证据；不流式；取消 |
| paper_card | 5 slot；9 字段；默认/24 字段模板；depends_on；组二分；单字段失败；检查点恢复；旧卡失效 |
| matrix | 6×8=48；无单次全量；cell 覆盖/重复；差异组双侧；faux 1000-token；检查点；无 MATRIX_INCOMPLETE |
| materials | 全部文档一卡；同文档证据；relevance；summary/challenges；取消/期限无 artifact；缓存 |
| report | 5 section；证据；取消/期限无 ready；拆分；缓存 |
| 全阶段 | 账本 intent/usage/state；config revision；key canary；SSE 兼容 |

### 13.5 故障注入清单

| 类别 | 注入 |
|---|---|
| HTTP | 401/403、429 + Retry-After（秒/日期/毫秒）、408、500/502/503、连接拒绝、DNS 失败、连接中途重置 |
| SSE | 半帧、无终止帧、非法 UTF-8、超大事件、慢 drip、错误 Content-Type、纯 JSON 回退 |
| 模型输出 | 空响应、reasoning-only、length（有/无 partial）、非法 JSON、字段名错误、假 alias、缺字段、重复 cell、跨论文证据、多工具、无工具 |
| 取消 | 用户取消、任务取消、deadline、Python kill、runtime kill、Tauri 退出、客户端断开 |
| 配置 | strict require 不支持、tools 不支持、config revision stale、admin token 错误、key 缺失、header 含 canary |
| 数据 | 生成中文档删除/合并、证据 supersede、模板变更、旧产物、并发同输入任务 |
| 打包 | 缺 runtime 二进制、不可执行、 protocol mismatch、macOS 签名缺失、Windows 进程残留 |

### 13.6 安全验收

1. canary key/header 全链路扫描（§4.5），零命中。
2. Python 进程环境无 `COSCIENCE_LLM_API_KEY`/`COSCIENCE_LLM_HEADERS`；代码 `rg` 无生产读取。
3. runtime `/v1/*` 无 token → 401；Origin → 403；admin 路由用 request token → 403。
4. 错误/日志/事件/导出中的 provider message 已脱敏；`sk-`/Bearer/Authorization 不可见。
5. 导出/DB/artifacts 不含 prompt 全文或 key；账本不含正文。
6. runtime 不写文件；检查临时目录/数据目录无 runtime 产物。
7. 只绑定 `127.0.0.1`；`lsof`/netstat 断言无 `0.0.0.0`。

### 13.7 性能/容量验收

- 记录基线：6 篇 mock 任务总时长、chat 首 token、单次 card/matrix 调用数、runtime 冷启动、二进制大小。
- P1 后：transport 引入的额外延迟（本地 loopback）<50ms P95；首 token 不晚于旧路径 +100ms。
- P5/P6 后：卡片调用数约为每篇 5–7 次（默认模板），矩阵 6 篇约 6–8 次；记录实际 token/成本；若总时长 >1.5× 基线，需在发布说明中解释并考虑调大 `max_tokens`/合并组。
- runtime 常驻内存 <200MB（不含 Bun 运行时开销）；空闲 CPU 接近 0；无请求泄漏。
- 并发 4 个 chat + 1 个 matrix 不触发 429；8 个以上按协议 429。

### 13.8 命令

```bash
# runtime
corepack pnpm --dir apps/ai-runtime typecheck
corepack pnpm --dir apps/ai-runtime test
python3 scripts/build_ai_runtime.py
dist-ai/coscience-ai-runtime/coscience-ai-runtime --self-check

# Python
cd server && uv run pytest -q
cd server && uv run ruff check app tests

# Web / desktop
corepack pnpm --dir apps/web test
corepack pnpm --dir apps/web build
corepack pnpm --dir apps/web test:e2e
cd apps/desktop/src-tauri && cargo test

# 构建/打包
python3 scripts/build_release.py
python3 scripts/preflight.py
python3 scripts/verify_bundle.py
python3 scripts/benchmark.py --fixture fixtures/expected/acceptance.json --mode mock --runs 3
python3 scripts/run_logged.py --phase A --name backend-tests -- bash -lc "cd server && uv run pytest -q"
```

所有验收命令通过 `scripts/run_logged.py` 记录；manifest 只能由原始日志生成。新增阶段名：`ai-runtime-typecheck`、`ai-runtime-tests`、`ai-runtime-build`、`ai-runtime-smoke`。

## 14. 旧内核退出标准

只有同时满足以下条件，才允许删除 Python 自研 provider 内核与 `legacy_json`：

1. **入口覆盖**：7 个阶段全部默认 `tool_v1/agent_v1/text_v1`（smalltalk 为 `chat_text.text_v1`）；全量验收运行中 `ModelCall.contract_version` 不含 `legacy_json`。
2. **代码清除**：
   - 删除 `server/app/llm/adapters.py`、`transport.py`、provider streaming（`SSEDecoder` 保留并迁移）、`OpenAICompat/Responses/Anthropic` 分支、`ModelGateway._request/_call_with_cancel/resolve_target`。
   - 删除 `Settings.llm_api_key`、`llm_headers` 及所有读取；`rg -n "llm_api_key|llm_headers|COSCIENCE_LLM_API_KEY|COSCIENCE_LLM_HEADERS" server apps` 无生产命中。
   - 删除 runtime `legacy_json` 分支；只保留 `tool_v1` + `json_text` 能力降级。
   - 删除旧 prompt/schema 常量与旧 JSON 修复；`stage_fingerprint` 只引用新 contract hash。
3. **行为 parity**：现有后端/前端/E2E/benchmark 全绿；9 个原有错误码路径有测试；取消/期限/unknown 账本语义不变。
4. **结构化可靠性**：卡片/矩阵/材料/报告在 faux 1000-token 截断、无工具、参数非法、strict 不支持、reasoning-only 下均有明确结果；无 `MATRIX_INCOMPLETE` 新行。
5. **数据迁移**：logic/stage version 已升；旧 artifacts 可读、不被复用、不被删除；回归证明新生成会 demote 旧产物。
6. **安全**：canary 零命中；Python 环境无 key/headers；runtime 只监听 loopback；错误脱敏测试通过。
7. **打包**：macOS arm64 + Windows x64 的 app 包含可执行 runtime；`--self-check`、启动顺序、健康、重启、退出、签名（macOS）通过；`preflight/provenance/manifest` 覆盖 runtime。
8. **文档/验收**：README:125 的矩阵口径已更新；验收 fixture/manifest 期望调用数已更新；本文与实现无偏差。
9. **无自写循环**：代码审查清单 §6.11 通过；runtime 中不存在第二套 Agent/工具调度。
10. **回退说明**：发布说明明确“P7 后只能回退上一版 app”；不再保留 Python 直连 provider 的运行时开关。

任何一项未满足，保留 `legacy_json` 作为迁移期兼容层；不得以“测试通过”为由提前删除。

## 15. 风险、假设与自审

### 15.1 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| Pi 1.9.1 仍为 1.x，API 可能变动 | runtime 编译/行为变化 | 精确 pin；contract tests；升级需单独 PR；禁止浮动 `^` |
| Bun 编译 native/optional 依赖 | 二进制缺模块/平台失败 | 只导入 `openai-completions/openai-responses/anthropic-messages` lazy API；CI 两平台；`--self-check` |
| provider strict/tool 支持不一致 | 结构化失败/降级 | capability 声明；`prefer` 默认；`require` 预检；`json_text` 降级；一次纠错 |
| 预分组增加调用数/成本 | 任务更慢/更贵 | 按预算合并组；记录 calls/tokens；必要时调大 `max_tokens` 或合并小模板 |
| tool-call 流式片段不如文本平滑 | 聊天 provisional 体验 | `StatementTextStream` 增量提取；`reset`；最终 done 覆盖 |
| Agent 不调用工具/循环 | 延迟/费用 | max_steps=3；一次 nudge；无工具终止；超时 |
| 配置 revision/热切换竞态 | 请求混用配置 | 每 revision 独立 Models；旧 revision 10 分钟；CAS；Tauri 顺序 |
| Pi 错误文本不稳定 | 错误分类偏差 | 优先 HTTP status/stopReason；文本仅兜底；映射测试 |
| Windows 进程/签名 | 残留进程/安装包 | Job Object；macOS 深签；Windows 签名列入后续；CI smoke |
| 旧产物一次性失效 | 用户看到需重新生成 | 保留旧产物可读；只在成功新生成时 demote；发布说明 |
| runtime 内存中的 key | 进程 dump/内存读取 | 不写文件/日志；不启用 debug payload；OS 进程隔离；退出清理 |
| 无 `response_format` | json_text 依赖提示 | 结构化最终用工具；json_text 只作降级/legacy；Python 解析/校验 |
| 迁移期双契约 | 维护成本 | P1 后所有 transport 已统一；P7 删除 legacy；每阶段独立开关 |

### 15.2 假设

- 产品保持 live-only；mock/replay 只用于测试与开发。
- 前端不新增直连 runtime 的入口；设置页继续通过 Tauri 命令。
- 本轮不实现 M11 的 3b（模型自主检索工具）；如后续要做，另立协议（Python 回调/工具执行）与安全设计。
- provider profile 的 `supports_tools/supports_strict_schema` 由 Tauri 预设/用户高级设置提供；未知自定义端点默认 `tools=true, strict=false`。
- 模型 `context_window/max_output_tokens` 由 provider profile 提供；缺失时用 128k/4k 的保守默认，分组会更多但不会超限。
- Windows x64 是本轮第二平台；Windows arm64、Linux 后续。
- Pi 1.9.1 的 `Agent`/`Models` API 以实际安装包为准；若 1.9.1 与本文类型不一致，以 pin 版本的类型声明为准并更新本文，不升级大版本。

### 15.3 自审结果

- 架构决策无候选式分支：provider/loop/结构化/密钥/迁移顺序均已定。
- 协议字段均有类型、必填性、限额或错误码；7 个阶段均有模式/工具/schema/分组/校验/持久化/验收。
- 密钥路径唯一：Tauri 钥匙串 → runtime 内存；Python 只拿 request token；canary 验收明确。
- 无自写 Agent 循环：唯一多轮循环是 `pi-agent-core`；structured 的纠错循环固定 ≤2 次；Python 分组是数据分片。
- 迁移与回退自洽：P1 原子 transport cutover；P2-P6 阶段开关可回退到 runtime `legacy_json`；P7 删除。
- 兼容面明确：前端事件/错误码/账本/缓存公式保持不变；一次性失效通过 logic/stage version 解释。
- 范围受控：只改本文；未把解析/检索/导出/前端迁入 runtime。
- 未发现常见占位词（用 `T[B]D|TO[D]O|待[定]|暂[定]|二选[一]|可选方[案]` 扫描）；附录 A 的动态 enum 符号 `ALIASES/DOC_IDS/DIMENSION_KEYS/TEMPLATE_KEYS/GROUP_SIZE/CELL_COUNT` 均在第 A.0 节定义。
- 交叉引用检查：§5 协议字段与 §9 client、§11 Tauri、§13 测试一致；§8 分组常量与 §12 验收一致。

## 附录 A：工具 JSON Schema

### A.0 符号

以下 schema 中的大写符号是**运行时替换的 JSON 值**，不是文本占位：

| 符号 | 替换 |
|---|---|
| `ALIASES` | 本次请求允许的证据别名排序数组，如 `["E1","E2","E3"]` |
| `DOC_IDS` | 本组允许的 document id 排序数组 |
| `DIMENSION_KEYS` | 本组允许的维度 key 排序数组 |
| `TEMPLATE_KEYS` | 本组允许的模板字段 key 排序数组 |
| `GROUP_SIZE` | 本组字段/模板项的确切数量（`minItems=maxItems=GROUP_SIZE`） |
| `CELL_COUNT` | 本组 `documents × dimensions` 的确切 cell 数（`minItems=maxItems=CELL_COUNT`） |
| `CARD_ITEM_ARRAY` | §A.4 中 `background_and_problem` 的完整数组 schema；每个卡字段按它内联展开 |
| `DOC_ID` | 单个 document id，如 `["doc_1"]` 的单值 enum |
| `SECTION_KEYS` | 本组允许的 section key 排序数组 |

所有 object 的 `additionalProperties` 都是 `false`；所有列出的属性都在 `required` 中。所有字符串/数组上限按 §7.2。`ALIASES` 为空时，`evidence_ids` 用 `{"type":"array","maxItems":0,"items":{"type":"string"}}`，不要发送空 `enum`（空 enum 不是合法 JSON Schema）。

附录中的 `json` 代码块是 schema 结构，不是可直接解析的 JSON；`ALIASES/DOC_IDS/.../CARD_ITEM_ARRAY` 必须替换或内联后才能发送给 runtime。

### A.1 `submit_answer`（chat）

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["answer_status", "statements", "uncertainties"],
  "properties": {
    "answer_status": {"type": "string", "enum": ["answered", "not_reported", "insufficient_evidence"]},
    "statements": {
      "type": "array",
      "minItems": 0,
      "maxItems": 12,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["text", "evidence_ids", "statement_type", "verification_note"],
        "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 1200},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}},
          "statement_type": {"type": "string", "enum": ["direct", "unverified", "not_reported"]},
          "verification_note": {"type": "string", "minLength": 0, "maxLength": 300}
        }
      }
    },
    "uncertainties": {
      "type": "array",
      "minItems": 0,
      "maxItems": 6,
      "items": {"type": "string", "minLength": 0, "maxLength": 300}
    }
  }
}
```

### A.2 `submit_understanding`

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["strengths", "omissions", "misconceptions", "follow_up"],
  "properties": {
    "strengths": {
      "type": "array", "minItems": 0, "maxItems": 8,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["text", "evidence_ids"],
        "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 800},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
        }
      }
    },
    "omissions": {
      "type": "array", "minItems": 0, "maxItems": 8,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["text", "evidence_ids"],
        "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 800},
          "evidence_ids": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
        }
      }
    },
    "misconceptions": {
      "type": "array", "minItems": 0, "maxItems": 8,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["text", "evidence_ids"],
        "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 800},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
        }
      }
    },
    "follow_up": {
      "type": "array", "minItems": 0, "maxItems": 4,
      "items": {"type": "string", "minLength": 1, "maxLength": 300}
    }
  }
}
```

### A.3 `submit_keywords`

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["keywords"],
  "properties": {
    "keywords": {
      "type": "array", "minItems": 2, "maxItems": 6,
      "items": {"type": "string", "minLength": 1, "maxLength": 60}
    }
  }
}
```

### A.4 卡片

`submit_card_summary`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["document_id", "summary_sentences"],
  "properties": {
    "document_id": {"type": "string", "enum": DOC_ID},
    "summary_sentences": {
      "type": "array", "minItems": 5, "maxItems": 5,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["slot", "text", "evidence_ids", "statement_type", "verification_note"],
        "properties": {
          "slot": {"type": "string", "enum": ["problem", "method", "data", "result", "conclusion_limit"]},
          "text": {"type": "string", "minLength": 1, "maxLength": 800},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}},
          "statement_type": {"type": "string", "enum": ["direct", "unverified", "not_reported"]},
          "verification_note": {"type": "string", "minLength": 0, "maxLength": 300}
        }
      }
    }
  }
}
```

`submit_card_group`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["document_id", "fields"],
  "properties": {
    "document_id": {"type": "string", "enum": DOC_ID},
    "fields": {
      "type": "object",
      "additionalProperties": false,
      "required": ["background_and_problem", "core_contribution", "theoretical_framework"],
      "properties": {
        "background_and_problem": {
          "type": "array", "minItems": 0, "maxItems": 8,
          "items": {
            "type": "object", "additionalProperties": false,
            "required": ["text", "evidence_ids", "statement_type", "verification_note"],
            "properties": {
              "text": {"type": "string", "minLength": 1, "maxLength": 800},
              "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}},
              "statement_type": {"type": "string", "enum": ["direct", "unverified", "not_reported"]},
              "verification_note": {"type": "string", "minLength": 0, "maxLength": 300}
            }
          }
        },
        "core_contribution": CARD_ITEM_ARRAY,
        "theoretical_framework": CARD_ITEM_ARRAY
      }
    }
  }
}
```

`<group keys>`/`<group key>` 由 Python 生成本组字段名（标准字段或模板字段 key），不是占位；生成时必须替换为真实 key，并保持 `additionalProperties:false`。上面展示默认模板的 `fields:0` 组（`background_and_problem/core_contribution/theoretical_framework`）；`fields:1/fields:2` 和模板组按同一 item 形状替换字段名与 `required`。`CARD_ITEM_ARRAY` 是本文的 schema 变量，实际请求必须把三份数组 schema 完整内联；不得把符号名或任何 `$ref`/`$same` 发给 provider。

`submit_card_group` 的模板模式：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["document_id", "template_fields"],
  "properties": {
    "document_id": {"type": "string", "enum": DOC_ID},
    "template_fields": {
      "type": "array", "minItems": GROUP_SIZE, "maxItems": GROUP_SIZE,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["key", "text", "evidence_ids", "statement_type", "verification_note"],
        "properties": {
          "key": {"type": "string", "enum": TEMPLATE_KEYS},
          "text": {"type": "string", "minLength": 1, "maxLength": 800},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}},
          "statement_type": {"type": "string", "enum": ["direct", "unverified", "not_reported"]},
          "verification_note": {"type": "string", "minLength": 0, "maxLength": 300}
        }
      }
    }
  }
}
```

### A.5 矩阵

`submit_matrix_cells` 见 §8.6.3（`DOC_IDS`→`document_id` enum，`DIMENSION_KEYS`→`dimension_key` enum，`ALIASES`→`evidence_ids` enum，`minItems=maxItems=CELL_COUNT` 为本组 cell 数）。`submit_matrix_differences` 见 §8.6.3；`dimension_key` enum 为本块维度，`document_id` enum 为全部文档，`evidence_ids` enum 为全部 aliases。

### A.6 材料

`submit_materials_cards`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["cards"],
  "properties": {
    "cards": {
      "type": "array", "minItems": 1, "maxItems": 4,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["document_id", "paper_no", "relevance", "relevance_level", "usable_content", "purpose", "boundary", "deep_read"],
        "properties": {
          "document_id": {"type": "string", "enum": DOC_IDS},
          "paper_no": {"type": "string", "minLength": 0, "maxLength": 20},
          "relevance": {"type": "string", "minLength": 1, "maxLength": 600},
          "relevance_level": {"type": "string", "enum": ["high", "medium", "low", ""]},
          "usable_content": {
            "type": "array", "minItems": 0, "maxItems": 6,
            "items": {
              "type": "object", "additionalProperties": false,
              "required": ["text", "evidence_ids"],
              "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 600},
                "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
              }
            }
          },
          "purpose": {"type": "string", "minLength": 0, "maxLength": 400},
          "boundary": {"type": "string", "minLength": 0, "maxLength": 400},
          "deep_read": {"type": "string", "minLength": 0, "maxLength": 400}
        }
      }
    }
  }
}
```

`submit_materials_summary`：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["summary", "challenges"],
  "properties": {
    "summary": {
      "type": "object", "additionalProperties": false,
      "required": ["text", "evidence_ids"],
      "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 800},
        "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 8, "items": {"type": "string", "enum": ALIASES}}
      }
    },
    "challenges": {
      "type": "array", "minItems": 0, "maxItems": 8,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["text", "evidence_ids"],
        "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 600},
          "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
        }
      }
    }
  }
}
```

### A.7 报告

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["document_id", "sections", "key_quotes"],
  "properties": {
    "document_id": {"type": "string", "enum": DOC_ID},
    "sections": {
      "type": "array", "minItems": 5, "maxItems": 5,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["key", "title", "origin", "paragraphs"],
        "properties": {
          "key": {"type": "string", "enum": ["research_question", "argument_chain", "method_data", "results", "limitations"]},
          "title": {"type": "string", "minLength": 1, "maxLength": 80},
          "origin": {"type": "string", "enum": ["source_statement", "agent_summary"]},
          "paragraphs": {
            "type": "array", "minItems": 1, "maxItems": 8,
            "items": {
              "type": "object", "additionalProperties": false,
              "required": ["text", "evidence_ids"],
              "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 1200},
                "evidence_ids": {"type": "array", "minItems": 0, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
              }
            }
          }
        }
      }
    },
    "key_quotes": {
      "type": "array", "minItems": 0, "maxItems": 8,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["evidence_ids"],
        "properties": {
          "evidence_ids": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"type": "string", "enum": ALIASES}}
        }
      }
    }
  }
}
```

拆分时 Python 生成组专用 `sections` schema：`minItems=maxItems=3`（前 3）或 `2`（后 2），`key` enum 为对应子集；合并后仍按 5 个 key 校验。`key_quotes` 跟随第二组。

## 附录 B：错误映射

| runtime code | Python `CoScienceError` | HTTP | retryable | 说明 |
|---|---|---|---|---|
| `AUTH_FAILED` | `MODEL_AUTH_FAILED` | 502 | false | provider 401/403 或 key 缺失 |
| `NOT_CONFIGURED` | `MODEL_AUTH_FAILED` | 502 | false | 无 key 或无活动配置 |
| `RATE_LIMITED` | `MODEL_RATE_LIMITED` | 503 | true | 429/Retry-After 超上限 |
| `TIMEOUT` | `MODEL_TIMEOUT` 或 `DEADLINE_EXCEEDED` | 504 | true | Python `deadline_limited` 决定后者 |
| `ABORTED` | `CANCELLED` 或 `DEADLINE_EXCEEDED` | 409/504 | true | `detail.cancel_reason` 决定 |
| `LENGTH` | `MODEL_OUTPUT_TRUNCATED` | 422 | true | 保留 partial/attempts |
| `PROVIDER_REJECTED` | `MODEL_REQUEST_REJECTED`；5xx 用 `MODEL_TIMEOUT` | 422/504 | 按现有 | 400/404/422；5xx 保持旧提示 |
| `CONTEXT_TOO_LARGE` | `CONTEXT_TOO_LARGE` | 422 | false | 413 或上下文关键词 |
| `EMPTY_RESPONSE` | `MODEL_SCHEMA_VIOLATION` | 422 | true | `detail.reason=empty_response` |
| `INVALID_JSON` | `MODEL_SCHEMA_VIOLATION` | 422 | true | `detail.reason=invalid_json` |
| `TOOL_NOT_CALLED` | `MODEL_SCHEMA_VIOLATION` | 422 | true | `detail.reason=tool_not_called` |
| `TOOL_ARGUMENTS_INVALID` | `MODEL_SCHEMA_VIOLATION` | 422 | true | `detail.reason=tool_arguments_invalid` |
| `TOOL_PROTOCOL_VIOLATION` | `MODEL_SCHEMA_VIOLATION` | 422 | true | `detail.reason=tool_protocol_violation` |
| `STRICT_SCHEMA_UNSUPPORTED` | `MODEL_REQUEST_REJECTED` | 422 | false | 配置/能力错误 |
| `DEFERRED_UNSUPPORTED` | `MODEL_REQUEST_REJECTED` | 422 | false | Pi deferred 不使用 |
| `OVERLOADED` | `SIDECAR_UNAVAILABLE` | 503 | true | runtime 并发满 |
| `CONFIG_STALE` | `SIDECAR_UNAVAILABLE` | 503 | true | revision 过期/切换中 |
| `CONFIG_CONFLICT` | `SIDECAR_UNAVAILABLE` | 503 | true | Tauri 应重试/重启 |
| `INVALID_REQUEST` | `INTERNAL_ERROR` | 500 | false | Python 构建了非法协议请求 |
| `INTERNAL` | `INTERNAL_ERROR` | 500 | true | 未分类；不暴露细节 |
| 传输失败（连接拒绝/重置/SSE 中断） | `SIDECAR_UNAVAILABLE` | 503 | true | 若已发请求且对账 running/unknown，账本 `unknown` |
| runtime HTTP 401 | `SIDECAR_UNAUTHORIZED` | 401 | false | token 配置错误 |
| runtime HTTP 403 | `SIDECAR_UNAUTHORIZED` | 401 | false | Origin/admin token 错误或协议误用 |
| runtime HTTP 404 | `SIDECAR_UNAVAILABLE` | 503 | true | request 状态已丢失；账本按 unknown/传输失败处理 |
| runtime HTTP 409 `REQUEST_IN_FLIGHT` | `SIDECAR_UNAVAILABLE` | 503 | true | 重复 request_id；不重发 |
| runtime HTTP 413 | `PAYLOAD_TOO_LARGE` | 413 | false | 请求体/事件超限 |
| runtime HTTP 429 `OVERLOADED` | `SIDECAR_UNAVAILABLE` | 503 | true | runtime 并发满 |
| runtime HTTP 503 `NOT_READY` | `SIDECAR_UNAVAILABLE` | 503 | true | 无配置/正在关闭 |
| runtime HTTP 426 | `SIDECAR_UNAVAILABLE` | 503 | false | 协议不兼容，需更新 app |

映射必须集中在 `server/app/ai/errors.py`；不得在服务层重复 if/else。`request_attempted=false` 的错误不得写 `unknown`；已发请求的传输中断写 `unknown`。

## 附录 C：文件变更清单

### C.1 新增

| 路径 | 阶段 | 用途 |
|---|---|---|
| `apps/ai-runtime/package.json`、`tsconfig.json`、`src/**`、`test/**` | P0 | Bun runtime |
| `server/app/ai/client.py` | P0 | HTTP/fake client |
| `server/app/ai/contracts.py`、`schemas.py`、`errors.py` | P0/P2+ | 契约/映射 |
| `server/app/ai/grouping.py`、`checkpoints.py` | P3/P5/P6 | 分组/检查点 |
| `server/app/services/streaming_text.py`、`server/app/services/sse.py` | P1 | `StatementTextStream` 与 `SSEDecoder` 新家 |
| `server/alembic/versions/0007_ai_runtime_ledger.py` | P0 | 账本列 |
| `scripts/build_ai_runtime.py`、`scripts/security_canary.py` | P0/P1 | 构建/安全 |
| `server/tests/test_ai_*.py` | P0+ | 测试 |

### C.2 修改

| 路径 | 阶段 | 改动 |
|---|---|---|
| `server/app/llm/gateway.py` | P0/P1 | facade + client + 账本；删除 provider 传输 |
| `server/app/services/query_rewrite.py` | P2 | tool contract |
| `server/app/services/chat.py` | P4 | agent + provisional 通道 |
| `server/app/services/paper_cards.py` | P5 | 预分组/检查点 |
| `server/app/services/matrices.py` | P6 | cell/diff 分组 |
| `server/app/services/materials_reports/materials_generation.py`、`report_generation.py` | P3 | 分批 + deadline/cancel |
| `server/app/services/tasks.py` | P5/P6 | 检查点、矩阵错误 |
| `server/app/models.py` | P0 | `ModelCall` 新列 |
| `server/app/config.py` | P1 | AI runtime 配置；删除 key/headers |
| `server/app/services/settings_store.py`、`server/app/api/v1/userdata.py` | P1 | 非密钥元数据 |
| `server/app/main.py` | P1 | client 生命周期、`/ready` |
| `server/app/services/validity.py`、`materials_reports/identity.py` | P3/P5/P6 | logic/stage version |
| `apps/desktop/src-tauri/src/lib.rs`、`tauri.conf.json` | P1 | runtime 生命周期/资源/环境 |
| `scripts/build_release.py`、`preflight.py`、`provenance.py`、`manifest.py`、`verify_logs.py`、`verify_bundle.py` | P1/P7 | 构建/记录 |
| `README.md:125`、`fixtures/expected/acceptance.json` | P6 | 矩阵验收口径 |
| `package.json`、`pnpm-workspace.yaml`、`pnpm-lock.yaml` | P0 | 增加 `apps/ai-runtime` 工作区与锁定依赖 |
| `apps/web/src/api/types.ts` | P1 | 可选：`SidecarStatus.ai_runtime` additive 类型 |

### C.3 删除（P7）

- `server/app/llm/adapters.py`
- `server/app/llm/transport.py`
- `server/app/llm/streaming.py` 的 provider 部分（`SSEDecoder` 迁出后删除）
- `ModelGateway` 的 `_request/_call_with_cancel/resolve_target` 与 adapter imports
- `Settings.llm_api_key`、`llm_headers`
- runtime `legacy_json` 分支与旧 prompt/解析
- 旧 `MATRIX_INCOMPLETE` 生成路径（错误码保留用于历史行）

## 附录 D：协议示例

### D.1 配置

```bash
curl -sS -X PUT "http://127.0.0.1:8876/v1/config" \
  -H "X-CoScience-AI-Admin-Token: $AI_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"protocol_version":1,"provider_profile_id":"deepseek","protocol":"openai-chat","base_url":"https://api.deepseek.com","model":"deepseek-chat","models":[{"id":"deepseek-chat","display_name":"DeepSeek Chat","context_window":128000,"max_output_tokens":8192,"reasoning":false,"supports_tools":true,"supports_strict_schema":false,"input":["text"],"cost":{"input":0,"output":0,"cache_read":0,"cache_write":0}}],"api_key":"'"$KEY"'","headers":{},"reasoning_effort":"","timeouts":{"request_ms":90000,"idle_timeout_ms":30000,"max_retries":1,"max_retry_delay_ms":2000},"previous_revision":null}'
```

### D.2 非流式生成

```bash
curl -sS -X POST "http://127.0.0.1:8876/v1/generate" \
  -H "X-CoScience-AI-Token: $AI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"protocol_version":1,"request_id":"air_demo","stage":"query_rewrite","contract_version":"query_rewrite.tool_v1","mode":"structured","config_revision":"cfg_1_abcd","provider_profile_id":"deepseek","model":"deepseek-chat","stream":false,"system_prompt":"只输出检索关键词。必须调用 submit_keywords。","messages":[{"role":"user","content":"{\"question\":\"反馈延迟如何影响学习？\"}"}],"tools":[{"name":"submit_keywords","description":"提交关键词","parameters":{"type":"object","additionalProperties":false,"required":["keywords"],"properties":{"keywords":{"type":"array","minItems":2,"maxItems":6,"items":{"type":"string","maxLength":60}}}},"constrained_sampling":{"type":"json_schema","strict":"prefer"}}],"max_tokens":400,"temperature":0,"reasoning":"","timeout_ms":20000,"idle_timeout_ms":30000,"max_retries":1,"max_retry_delay_ms":2000,"length_recovery":{"enabled":false},"repair":{"enabled":true,"max_attempts":1},"agent":null,"metadata":{}}'
```

### D.3 流式 SSE

```
event: start
data: {"request_id":"air_demo","stage":"chat","mode":"agent","effective_mode":"agent","degraded":null,"model":"deepseek-chat","provider":"deepseek","config_revision":"cfg_1_abcd","ts":1760000000}

event: tool_call_start
data: {"request_id":"air_demo","tool_call_id":"call_1","tool_name":"submit_answer","content_index":1}

event: tool_call_delta
data: {"request_id":"air_demo","tool_call_id":"call_1","tool_name":"submit_answer","delta":"{\"answer_status\":\"answered\",\"statements\":[{\"text\":\"研究", "content_index":1}

event: done
data: {"request_id":"air_demo","ok":true,"result":{"kind":"structured","arguments":{"answer_status":"answered","statements":[]},"text":null,"degraded":null,"stop_reason":"toolUse","tool_name":"submit_answer","tool_calls":1,"agent_steps":1},"usage":{"input":100,"output":20,"cache_read":0,"cache_write":0,"reasoning":0,"total_tokens":120,"cost_usd":0.00001},"model":"deepseek-chat","provider":"deepseek","provider_request_id":"req_1","provider_status":200,"request_attempted":true,"attempts":1,"agent_steps":1,"latency_ms":900,"config_revision":"cfg_1_abcd","finish_reason":"toolUse"}

```

## 附录 E：自审记录

本节由交付前实际执行的检查生成；结果如下。

| 检查 | 命令/方法 | 结果 |
|---|---|---|
| 占位符 | `rg -n "T[B]D|TO[D]O|待[定]|暂[定]|二选[一]|可选方[案]"` | 通过：零命中（不含本表命令自身） |
| 协议字段闭环 | 手工对照 §5.5/§5.6/§5.7/§9.1/§11.2 | 通过：请求字段均有类型/必填/限额；响应/SSE/客户端一一对应 |
| 阶段覆盖 | 对照 §2.1 的 7 阶段与 §8 的 8 个小节 | 通过：query_rewrite/smalltalk/chat/understanding/card/matrix/materials/report 全覆盖 |
| 错误映射 | 对照 §5.10/附录 B/`ERROR_CATALOG` | 通过：20 个 runtime code、传输失败、401/426 均映射到现有 code/HTTP/retryable |
| 密钥边界 | 对照 §4/§9.5/§11.4/§13.6 | 通过：key/header 只进 runtime；Python 只拿 request token；canary 验收明确 |
| 范围 | `git diff --name-only main...HEAD` | 通过：仅 `docs/superpowers/specs/2026-12-11-ai-runtime-migration-design.md` |
| 交叉引用 | 手工检查章节号/路径/常量 | 通过：§5↔§9↔§11↔§13 一致；分组常量与验收一致；无 `$ref`/`$same` 进入 provider schema |
