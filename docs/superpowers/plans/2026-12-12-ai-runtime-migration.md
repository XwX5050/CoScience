# AI 生成内核一次性统一切换 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用独立 Bun/Pi AI runtime 承载全部线上生成，完成八类入口的新契约、分组检查点、桌面双 sidecar 生命周期，并在同一交付中删除旧 Python 自研 AI 内核。

**Architecture:** `pi-ai` 是唯一 provider 传输，`pi-agent-core` 是唯一多轮工具循环；Python 只做契约、检索、证据校验、任务、账本与持久化。WebView 仍只访问 Python，Tauri 只把密钥注入 AI runtime。工作包可独立开发和测试，但只有全部生成路径完成、旧内核删除且全量验收通过才算完成。

**Tech Stack:** TypeScript 5.9、Bun 1.3.14、`@earendil-works/pi-ai@1.9.1`、`@earendil-works/pi-agent-core@1.9.1`、Python 3.12、FastAPI、Pydantic、pytest、Rust、Tauri 2。

**Source design:** `docs/superpowers/specs/2026-12-11-ai-runtime-migration-design.md`。协议、错误码和附录 Schema 是该设计的固定契约，不得另行设计第二套。

**版本控制:** 按用户要求直接实施；本计划不执行 Git commit、merge 或 push。所有修改留在当前工作区供统一验收。

---

### Task 1: AI runtime 工作区、协议类型与配置存储

**Files:**
- Create: `apps/ai-runtime/package.json`
- Create: `apps/ai-runtime/tsconfig.json`
- Create: `apps/ai-runtime/src/types.ts`
- Create: `apps/ai-runtime/src/config.ts`
- Create: `apps/ai-runtime/src/errors.ts`
- Create: `apps/ai-runtime/src/main.ts`
- Create: `apps/ai-runtime/test/config.test.ts`
- Modify: `pnpm-workspace.yaml`
- Modify: `pnpm-lock.yaml`

- [ ] **Step 1: 写配置与脱敏失败测试**

```ts
import { describe, expect, test } from "bun:test";
import { ConfigStore, redact } from "../src/config";

test("installs an immutable revision and never exposes secrets", () => {
  const store = new ConfigStore();
  const installed = store.install({
    protocol_version: 1,
    provider_profile_id: "p1",
    protocol: "openai-chat",
    base_url: "https://provider.example/v1",
    model: "m1",
    models: [{ id: "m1", display_name: "M1", context_window: 128000, max_output_tokens: 8192, reasoning: true, supports_tools: true, supports_strict_schema: false, input: ["text"] }],
    api_key: "sk-coscience-canary-config",
    headers: { "X-Secret": "header-canary" },
    reasoning_effort: "low",
    timeouts: { request_ms: 90000, idle_timeout_ms: 30000, max_retries: 1, max_retry_delay_ms: 2000 },
    previous_revision: null,
  });
  expect(installed.key_configured).toBe(true);
  expect(JSON.stringify(store.publicConfig())).not.toContain("canary");
  expect(store.get(installed.revision)?.modelId).toBe("m1");
  expect(redact("Bearer sk-coscience-canary-config")).not.toContain("canary");
});
```

另测：非法 URL、`model` 不在目录、`previous_revision` 不匹配、无 key 时为 degraded、旧 revision 在保留期内可读、超过保留期返回 `CONFIG_STALE`。

- [ ] **Step 2: 运行 RED**

Run: `corepack pnpm --dir apps/ai-runtime test`

Expected: 失败，模块和实现尚不存在。

- [ ] **Step 3: 建立精确依赖工作区**

`package.json` 固定 `pi-ai`/`pi-agent-core` 为 `1.9.1`，脚本为：

```json
{
  "name": "@coscience/ai-runtime",
  "private": true,
  "type": "module",
  "scripts": {
    "build": "bun build src/main.ts --target=bun --outdir=dist",
    "typecheck": "tsc --noEmit",
    "test": "bun test"
  },
  "dependencies": {
    "@earendil-works/pi-agent-core": "1.9.1",
    "@earendil-works/pi-ai": "1.9.1"
  },
  "devDependencies": { "@types/bun": "1.3.14", "typescript": "5.9.3" }
}
```

运行 `corepack pnpm install --ignore-scripts` 更新锁文件，不升级项目其他依赖。

- [ ] **Step 4: 实现协议与配置**

`types.ts` 定义 `ProtocolVersion=1`、`RuntimeConfig`、`GenerateRequest`、`AiUsage`、`AiResult` 和设计的 20 个稳定生成错误码。`ConfigStore.install()` 先完整验证并构建新 revision，再原子替换 active；失败不得污染旧 revision。删除自定义 `authorization`、`x-api-key`、`x-coscience-*` 请求头，所有 public config 的 header 值固定为 `[redacted]`。

`main.ts --self-check` 只导入依赖、检查协议常量并退出，不读取 key、不访问网络。

- [ ] **Step 5: 运行 GREEN**

Run: `corepack pnpm --dir apps/ai-runtime typecheck && corepack pnpm --dir apps/ai-runtime test`

Expected: 配置、revision、认证头过滤与 canary 测试全部通过。

### Task 2: HTTP/SSE 服务、请求状态与取消

**Files:**
- Create: `apps/ai-runtime/src/server.ts`
- Create: `apps/ai-runtime/src/requests.ts`
- Create: `apps/ai-runtime/test/protocol.test.ts`
- Create: `apps/ai-runtime/test/cancel.test.ts`
- Modify: `apps/ai-runtime/src/main.ts`

- [ ] **Step 1: 写协议失败测试**

用 `Bun.serve` 的随机端口和 `fetch` 覆盖：

```ts
expect(await fetch(`${base}/health`).then(r => r.status)).toBe(200);
expect(await post("/v1/generate", body, "")).toMatchObject({ status: 401 });
expect(await postWithOrigin("/v1/generate", body)).toMatchObject({ status: 403 });
expect(await putConfig(validBody, "wrong-admin")).toMatchObject({ status: 401 });
```

再写请求体 16 MiB、schema 64 KiB、SSE 单帧 1 MiB、并发 8、重复 request_id、请求体重用 hash 不一致、无终止 SSE 和客户端断开的测试。

- [ ] **Step 2: 实现认证、限额与生命周期**

`server.ts` 只绑定 `127.0.0.1`，实现 `/health`、`PUT/GET /v1/config`、`POST /v1/generate`、`POST /v1/requests/:id/cancel`、`GET /v1/requests/:id`。所有 `/v1/*` 校验 protocol version；生成层错误按设计以 HTTP 200 的 `ok:false` 或 SSE `error` 返回，传输/认证/限额错误保留 HTTP 状态。

`RequestState` 包含 `AbortController`、总期限、idle timer、usage、attempts、终态锁和 10 分钟 LRU；`terminate()` 必须幂等：

```ts
terminate(kind: "done" | "error", payload: unknown): boolean {
  if (this.terminal) return false;
  this.terminal = true;
  this.clearTimers();
  this.storeTerminal(kind, payload);
  return true;
}
```

- [ ] **Step 3: 实现流式协议与取消**

SSE 每 10 秒发送 `: keep-alive`；正常顺序为 `start → delta* → done|error`。`cancel(user|deadline|shutdown)` 幂等，并同时 abort 当前 provider signal 与 `Agent`。连接关闭立即停止 provider 请求。终态最多保存 100 条、64 MiB，超过 1 MiB 的单条 payload 只保存 `completed_no_payload`。

- [ ] **Step 4: 运行协议测试**

Run: `corepack pnpm --dir apps/ai-runtime test test/protocol.test.ts test/cancel.test.ts`

Expected: 认证、Origin、限额、事件唯一终止、取消幂等、客户端断开与对账全部通过。

### Task 3: Pi provider、结构化/文本生成与 Agent

**Files:**
- Create: `apps/ai-runtime/src/providers.ts`
- Create: `apps/ai-runtime/src/tools.ts`
- Create: `apps/ai-runtime/src/runtime.ts`
- Create: `apps/ai-runtime/src/agent.ts`
- Create: `apps/ai-runtime/test/structured.test.ts`
- Create: `apps/ai-runtime/test/agent.test.ts`
- Create: `apps/ai-runtime/test/retry.test.ts`

- [ ] **Step 1: 写 structured 与 json_text 失败测试**

用 Pi faux provider 队列覆盖：一次工具提交、文本加工具、无工具后一次纠错、两次无工具、非法参数、错工具、多工具、只有 thinking、length、strict require 不支持、supports_tools=false 降级。

核心断言：

```ts
const result = await generateStructured(request, config, state);
expect(result.kind).toBe("structured");
expect(result.arguments).toEqual({ document_id: "doc1", fields: {} });
expect(state.requestAttempted).toBe(true);
expect(state.terminal).toBe(true);
```

`strict=require` 且能力缺失时必须 `requestAttempted=false`。

- [ ] **Step 2: 实现 provider 与 structured/text**

按设计 §6.1 用 `createModels/createProvider` 和三个 lazy API；每个 revision 独立 Models。structured 只允许一个终止工具，使用 `validateToolCall`，最多 `1 + repair_max_attempts` 次 provider 请求。`json_text` 的 schema 只用于提示，不替代 Python 领域校验。

实现长度恢复固定公式：

```ts
const recovered = Math.min(16000, Math.max(requested * 2, requested + 2000, 8000));
```

多字段 structured 组默认不重试；已有可见 delta 时不重试。所有重试共享同一个总期限与 AbortSignal。

- [ ] **Step 3: 写 Agent 失败测试**

覆盖文本后 nudge 再 submit、3 步未 submit、参数错误后纠正、多 submit、未知工具、abort、length、provider error 和 usage 聚合。断言最终只接受一次 `submit_answer`/`submit_understanding`。

- [ ] **Step 4: 只用 pi-agent-core 实现 Agent**

`agent.ts` 只能配置 `Agent.prompt/continue/finishTurn/prepareNextTurn/abort` 与订阅事件。submit tool 的 execute 只捕获参数并返回：

```ts
return { content: [{ type: "text", text: "accepted" }], details: {}, terminate: true };
```

禁止新增 `for (turn...)`、`while(toolCalls)`、toolResult 构造或消息历史管理。映射 text/thinking/toolcall delta，`done` 是权威结果。

- [ ] **Step 5: 运行 runtime 全量测试**

Run: `corepack pnpm --dir apps/ai-runtime typecheck && corepack pnpm --dir apps/ai-runtime test`

Expected: structured、agent、429/408/500/401/400、Retry-After、idle timeout、usage/cost、取消和长度恢复全绿。

### Task 4: Python 契约、Schema、客户端与账本

**Files:**
- Create: `server/app/ai/__init__.py`
- Create: `server/app/ai/client.py`
- Create: `server/app/ai/contracts.py`
- Create: `server/app/ai/schemas.py`
- Create: `server/app/ai/errors.py`
- Create: `server/app/ai/grouping.py`
- Create: `server/app/ai/checkpoints.py`
- Create: `server/app/services/sse.py`
- Create: `server/app/services/streaming_text.py`
- Create: `server/tests/test_ai_contracts.py`
- Create: `server/tests/test_ai_client.py`
- Create: `server/tests/test_ai_error_mapping.py`
- Create: `server/tests/test_ai_grouping.py`
- Create: `server/tests/test_ai_checkpoints.py`
- Create: `server/tests/test_ai_ledger.py`
- Create: `server/alembic/versions/0007_ai_runtime_ledger.py`
- Modify: `server/app/models.py`
- Modify: `server/app/main.py`
- Modify: `server/app/llm/gateway.py`
- Modify: `server/tests/test_stream08_protocols.py`
- Modify: `server/tests/test_stream08_gateway.py`

- [ ] **Step 1: 写 Schema 与契约失败测试**

```python
def test_all_contract_schemas_are_strict_and_stable() -> None:
    for stage in ("query_rewrite", "chat", "understanding", "paper_card", "matrix", "materials", "report"):
        contract = get_contract(stage)
        schema = contract.build_schema(contract_context(stage))
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
        assert len(canonical(schema).encode()) <= 65536
        assert contract_hash(stage) == contract_hash(stage)
        assert "$ref" not in canonical(schema) and "oneOf" not in canonical(schema)
```

再测 evidence enum 排序、全部字段 required、八类入口版本只允许 `tool_v1/agent_v1/text_v1`、未知版本启动失败。

- [ ] **Step 2: 实现 Schema 构建器与注册表**

实现 `obj/arr/enum/evidence_ids/string`，所有 object 默认 `additionalProperties=False`。`GenerationContract` 和 `AiRequest/AiUsage/AiResult/AiRuntimeError` 签名使用设计 §7.1 与 §9.1，不改变字段名。按设计 §8 为八类入口定义固定版本、tool、stream、max_tokens、timeout 和 validator。

- [ ] **Step 3: 写 HTTP/SSE 客户端失败测试**

使用本地 `httpx.MockTransport` 与 SSE 帧覆盖：非流式成功/失败、error 作为首事件、半帧 UTF-8、tool delta、reset、done、连接拒绝、连接重置、无终止、GET 对账 completed/running/failed/cancelled/completed_no_payload。断言 client 不生成 request_id、不自动重发、loopback `trust_env=False`。

- [ ] **Step 4: 实现客户端与 Fake**

`HttpAiRuntimeClient.generate()` 使用 `asyncio.timeout(timeout_ms/1000+5)`；流式处理 `start/text_delta/tool_call_delta/reset/done/error`。传输失败先对账，不盲目重发。SSE 解码复用 `services/sse.py` 的 `SSEDecoder`；`StatementTextStream` 从 `services/streaming_text.py` 导入，`test_stream08_protocols.py`/`test_stream08_gateway.py` 改为新导入。`FakeAiRuntimeClient` 按 request_id 排队结果并记录请求，支持 fault 注入，供 mock/replay 和现有测试使用。

- [ ] **Step 5: 写分组、检查点与账本失败测试**

覆盖 card 默认/24 字段/依赖/截断二分，matrix 2/6/12 篇 × 8 维，materials 文档批次；每组 hash 变化重跑、成功组复用、失败组重试、64 KiB detail 上限。账本测试必须先 intent 后网络、组记录、agent usage 聚合、崩溃 unknown、无 prompt/key。

- [ ] **Step 6: 实现分组、检查点与 Gateway facade**

分组循环只能遍历独立数据片，不把前组输出作为 assistant/tool 历史。`ModelGateway` 保留信号量、期限与账本，新增 `complete_structured/run_agent/complete_text_contract`；`complete_json` 只按新 contract 委托。`_meta` 保留现有键并增加 contract/config/degraded。`main.py` 增加 client 生命周期与 `/ready` 的 `ai_runtime` 快照；runtime 不可用只标 degraded，不返回 5xx。

- [ ] **Step 7: 运行 Python 工作包测试**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_ai_contracts.py tests/test_ai_client.py tests/test_ai_error_mapping.py tests/test_ai_grouping.py tests/test_ai_checkpoints.py tests/test_ai_ledger.py`

Expected: 全部通过；无网络、无真实 key。

### Task 5: 聊天、理解与查询改写切换

**Files:**
- Modify: `server/app/services/query_rewrite.py`
- Modify: `server/app/services/chat.py`
- Modify: `server/app/llm/smalltalk.py`
- Create: `server/tests/test_ai_chat_contract.py`
- Modify: `server/tests/test_model01_chat_output.py`
- Modify: `server/tests/test_model01_http.py`
- Modify: `server/tests/test_model01_recovery.py`
- Modify: `server/tests/test_reasoning_output.py`
- Modify: `server/tests/test_refactor_chat.py`
- Modify: `server/tests/test_refactor_http_integration.py`
- Modify: `server/tests/test_stream08_chat.py`

- [ ] **Step 1: 写入口与流式失败测试**

断言 query rewrite 调 `submit_keywords` 且 2–6 个关键词；chat 使用 `run_agent`；正常工具路径 provisional 只消费 `tool_call_delta`，当 `start.effective_mode="json_text"`（provider 不支持 tools）时只消费 `text_delta` 且以 `json_mode=True` 喂 `_ProvisionalAnswer`，两路互斥；understanding 非流式；smalltalk 只走 text。覆盖 tools=false 降级：`json_text` 路径首 delta 来自 `text_delta` 且忽略 `tool_call_delta`；正常路径忽略 `text_delta`；`reset` 后下一次 delta 覆盖；`done` 用最终文本覆盖 provisional。保留本地关键词 fallback、引用校验、取消 partial、数字与方向检查。

- [ ] **Step 2: 实现切换**

删除这些服务对旧 SYSTEM_PROMPT、JSON 修复与 adapter 行为的依赖。chat 的 Python 预检索和 evidence alias 构建保持，runtime 只收到 submit schema；按 `start.effective_mode` 选择唯一 provisional 通道：`agent`/工具路径只绑定 `on_tool_delta`，`json_text` 路径只绑定 `on_text_delta`（`json_mode=True`），两路不得同时喂；`on_reset` 清空，`done` 用最终结果覆盖。smalltalk 的截断提示与取消行为保持。`test_model01_recovery.py`、`test_reasoning_output.py`、`test_model01_http.py` 的 adapter/provider 断言迁入 runtime contract tests，保留的业务恢复断言改用 Fake/new contract；`test_refactor_chat.py`/`test_refactor_http_integration.py` 用 `AiResult`/新错误映射替换 `AdapterResponse`/`provider_error`。

- [ ] **Step 3: 运行 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_ai_chat_contract.py tests/test_model01_chat_output.py tests/test_model01_http.py tests/test_model01_recovery.py tests/test_reasoning_output.py tests/test_refactor_chat.py tests/test_refactor_http_integration.py tests/test_stream08_chat.py`

Expected: 首 delta 早于 done、最终覆盖 provisional、错误码与账本正确、取消后 1 秒无新可见输出。

### Task 6: 卡片、矩阵、材料与报告切换

**Files:**
- Modify: `server/app/services/paper_cards.py`
- Modify: `server/app/services/matrices.py`
- Modify: `server/app/services/materials_reports/materials_generation.py`
- Modify: `server/app/services/materials_reports/report_generation.py`
- Modify: `server/app/services/tasks.py`
- Modify: `server/app/services/validity.py`
- Modify: `server/app/services/materials_reports/identity.py`
- Create: `server/tests/test_ai_card_matrix_integration.py`
- Create: `server/tests/test_ai_materials_report_integration.py`
- Modify: `server/tests/test_refactor_cards.py`
- Modify: `server/tests/test_faults_and_recovery.py`
- Modify: `server/tests/test_materials_report_persistence.py`

- [ ] **Step 1: 写预分组与恢复失败测试**

卡片从第一次调用即分摘要/字段/template 组；矩阵按维度与论文批次；materials 按文档批次；report 默认一次、length 后 3+2 sections。断言缺组、假 alias、跨论文、非法参数、无工具、reasoning-only、strict 不支持、取消和超时均不发布当前产物。

- [ ] **Step 2: 实现卡片与矩阵**

删除整卡先试和矩阵单次大 JSON。每组独立 schema、intent、结果校验和 `TaskStep.detail_json.ai` 检查点；最终原子合并。矩阵必须覆盖全部 document×dimension，不新增 `MATRIX_INCOMPLETE` 行，错误保留具体 runtime code。

- [ ] **Step 3: 实现材料与报告**

从 API 到 generation 全程传 `deadline_at/cancel_event/task_step_id`。materials/report 一次性升级 logic version，旧 artifact 可读但不命中。失败或取消不得留下 ready/current artifact。

- [ ] **Step 4: 运行 GREEN**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_ai_card_matrix_integration.py tests/test_ai_materials_report_integration.py tests/test_refactor_cards.py tests/test_faults_and_recovery.py tests/test_materials_report_persistence.py`

Expected: 所有生成走新 contract；组级恢复成功；任务与产物原子性通过。

### Task 7: Tauri 双 sidecar、配置与打包

**Files:**
- Modify: `apps/desktop/src-tauri/src/lib.rs`
- Modify: `apps/desktop/src-tauri/tauri.conf.json`
- Modify: `apps/web/src/api/types.ts`
- Modify: `scripts/dev.py`
- Create: `scripts/build_ai_runtime.py`
- Create: `scripts/security_canary.py`
- Modify: `scripts/build_release.py`
- Modify: `scripts/preflight.py`
- Modify: `scripts/provenance.py`
- Modify: `scripts/manifest.py`
- Modify: `scripts/verify_logs.py`
- Modify: `scripts/verify_bundle.py`
- Modify: `server/tests/test_build_provenance.py`

- [ ] **Step 1: 写 Rust 生命周期与构建失败测试**

Rust 测试覆盖端口顺延、health、admin config、非密钥 Python env、热切换 revision、关闭顺序与 runtime 崩溃。构建测试断言 runtime 在 sidecar/app 前构建、目录/文件哈希稳定、skip 指纹不匹配拒绝、包内 `--self-check`。

- [ ] **Step 2: 实现桌面与构建**

Tauri 从 Keychain 读 key/header，仅通过 admin loopback 注入 runtime；Python 只收到 AI base URL/request token/config revision 和非密钥模型元数据。`dev.py` mock/replay 使用 Fake，live 只由桌面启动。Bun 可执行文件进入 resources，provenance/manifest/preflight 记录版本、协议与 SHA，`verify_logs.py` 增加 ai-runtime-tests/build/smoke 阶段。

- [ ] **Step 3: 实现 canary 扫描**

使用唯一 `sk-coscience-canary-<uuid>` 和 header canary，扫描 SQLite/WAL、日志、事件、导出、settings、Python 环境和 runtime public config；唯一允许位置为 Tauri 测试钥匙串与 runtime 内存。

- [ ] **Step 4: 运行桌面与构建测试**

Run: `cd apps/desktop/src-tauri && cargo test --lib && cd ../../.. && server/.venv/bin/python -m pytest -q server/tests/test_build_provenance.py && python3 scripts/build_ai_runtime.py && dist-ai/coscience-ai-runtime/coscience-ai-runtime --self-check`（Windows 为 `dist-ai/coscience-ai-runtime/coscience-ai-runtime.exe`）

Expected: 全绿；self-check 无网络、无 key。

### Task 8: 删除旧内核与单次交付验收

**Files:**
- Delete: `server/app/llm/adapters.py`
- Delete: `server/app/llm/transport.py`
- Delete: `server/app/llm/streaming.py`
- Modify: `server/app/llm/gateway.py`
- Modify: `server/app/config.py`
- Modify: `server/app/services/settings_store.py`
- Modify: `server/app/api/v1/userdata.py`
- Modify: `README.md`
- Modify: `fixtures/expected/acceptance.json`
- Modify: `server/tests/test_quality_llm.py`
- Modify: `server/tests/test_refactor_llm.py`
- Modify: `server/tests/test_review_llm_edges.py`
- Modify: `server/tests/test_runtime_provider_switch.py`
- Modify: `server/tests/test_model01_http.py`
- Modify: `server/tests/test_model01_recovery.py`
- Modify: `server/tests/test_reasoning_output.py`
- Modify: `server/tests/test_refactor_chat.py`
- Modify: `server/tests/test_refactor_http_integration.py`
- Delete: `server/tests/test_model_protocols.py`
- Create: `server/tests/test_ai_runtime_binary.py`

- [ ] **Step 1: 写无旧路径审计**

断言生产源码不存在 `legacy_json`、provider adapter import、Python Authorization/provider SSE、`COSCIENCE_AI_CONTRACT_`、`llm_api_key/llm_headers` 和旧 JSON 修复；测试代码不得 import/monkeypatch `app.llm.adapters`/`transport`/`streaming`，`pytest --collect-only` 通过。测试替身可以存在，但 live 不得回退 mock/replay/Python transport。

- [ ] **Step 2: 删除旧实现并更新文档**

移除旧 provider/恢复代码与秘密设置字段；`SSEDecoder`/`StatementTextStream` 已迁出，删除 `llm/streaming.py` 的 provider 传输部分（整个文件移除）。测试迁移按设计 §13.3：`test_quality_llm.py`、`test_refactor_llm.py`、`test_review_llm_edges.py`、`test_runtime_provider_switch.py` 的 provider HTTP/SSE/header/timeout 断言迁入 Task 2–3 的 runtime contract tests，账本/业务断言改用 `FakeAiRuntimeClient`/`AiResult`；`test_model_protocols.py` 删除（用例由 runtime contract tests 覆盖）；Task 5 已迁移 `test_model01_recovery.py`、`test_reasoning_output.py`、`test_model01_http.py`、`test_refactor_chat.py`、`test_refactor_http_integration.py`，并适配 `test_model01_chat_output.py`、`test_stream08_chat.py`；Task 4 已迁移 `test_stream08_protocols.py`、`test_stream08_gateway.py`；Task 6 已迁移 `test_refactor_cards.py`、`test_faults_and_recovery.py`、`test_materials_report_persistence.py`。所有仍直接构造 `Settings(llm_api_key/llm_headers/llm_protocol/...)` 的测试改用 Fake/new config；provider 字段断言只保留在 runtime contract tests。README 和 acceptance fixture 改为预分组与新 contract 口径。旧产物仍可读，新 logic version 不复用旧生成产物。

- [ ] **Step 3: 全量自动验证**

Run: `cd server && .venv/bin/python -m pytest -q && cd .. && server/.venv/bin/python -m ruff check server/app server/tests && corepack pnpm --dir apps/ai-runtime typecheck && corepack pnpm --dir apps/ai-runtime test && corepack pnpm --dir apps/web test && corepack pnpm --dir apps/web build && corepack pnpm --dir apps/web test:e2e && cd apps/desktop/src-tauri && cargo test --lib`

Expected: 全部通过；不存在跳过的相关新测试，真实 binary job 必须设置 `AI_RUNTIME_BIN`。

- [ ] **Step 4: 发布与真实场景验收**

Run: `python3 scripts/build_release.py && python3 scripts/verify_bundle.py && python3 scripts/security_canary.py`（仓库根目录执行）

在本机 macOS 包内验证启动、health、聊天流、取消、六篇任务、材料、报告、设置热切换和退出；Windows x64 构建与包内 smoke 必须实际执行后才能标记该部分完成。真实供应商能力矩阵记录 tools/strict/stream/reasoning 实测结果，未运行的平台或供应商明确标 unverified。

---

## 自审覆盖

- W0：Task 1–3；W1：Task 4；W2：Task 5–6；W3：Task 7；W4：Task 8 Steps 1–2；W5：Task 8 Steps 3–4。
- 设计 §4 安全：Task 1、7、8；§5 协议：Task 1–4；§6 runtime：Task 2–3；§7/8 契约：Task 4–6；§9 Python：Task 4–6；§10 前端兼容：Task 5；§11 打包：Task 7；§12 一次交付：Task 8；§13/14 验收：Task 8。
- 无 `legacy_json` 生产路径、无阶段开关、无自写 Agent 循环、无部分生成路径单独交付。
