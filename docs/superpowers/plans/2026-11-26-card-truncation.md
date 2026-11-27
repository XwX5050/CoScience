# Card Truncation Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 正确识别非空模型输出截断，并只在首轮卡片生成被截断时通过有界字段分组恢复，不再重复生成同一份超大 JSON。

**Architecture:** 三种模型适配器把供应商截断原因统一放入 `AdapterResponse.meta`。`ModelGateway` 在 JSON 修复前停止截断响应；`generate_paper_card` 只捕获首轮的 `MODEL_OUTPUT_TRUNCATED`，按摘要、三组固定字段、初始模板字段分组恢复，之后沿用现有校验和依赖字段流程。

**Tech Stack:** Python 3.12、FastAPI 服务层、pytest、既有 OpenAI Chat／Responses／Anthropic 适配器。

**约束：** 只修改 `server/app/llm/adapters.py`、`server/app/llm/gateway.py`、`server/app/services/paper_cards.py` 和后端测试。工作区没有 Git 元数据，不执行 commit。不修改默认 token 上限、证据校验、动态请求头或思考强度策略。

---

### Task 1: 统一三种协议的截断元数据

**Files:**
- Modify: `server/app/llm/adapters.py:16-23,102-128,181-205,246-266`
- Test: `server/tests/test_reasoning_output.py`

- [ ] **Step 1: 先写非空截断测试**

在 `test_reasoning_output.py` 保留现有测试，新增：

```python
@pytest.mark.asyncio
async def test_nonempty_chat_length_is_exposed_as_truncation(monkeypatch, tmp_path) -> None:
    async def fake_post(*args, **kwargs):
        return _response(content='{"summary_sentences": [', reasoning="", finish_reason="length")

    monkeypatch.setattr("app.llm.adapters.post_json", fake_post)
    settings = _settings(tmp_path)
    adapter = OpenAICompatAdapter(settings, "token", mode="live", base_url=settings.llm_base_url)
    response = await adapter.complete([], settings.llm_model, temperature=0.0, max_tokens=4000, timeout=1)
    assert response.content == '{"summary_sentences": ['
    assert response.meta["truncated"] is True
    assert response.meta["finish_reason"] == "length"
```

再分别覆盖 Responses 的 `status="incomplete", incomplete_details={"reason":"max_output_tokens"}` 和 Anthropic 的 `stop_reason="max_tokens"`，两者均返回非空文本，并断言 `meta["truncated"] is True`。正常 `stop`／`completed`／`end_turn` 必须断言为 `False`。

- [ ] **Step 2: 运行测试确认旧实现缺少该状态**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_reasoning_output.py`
Expected: 新用例失败，因为 `meta` 没有 `truncated`。

- [ ] **Step 3: 只扩展响应元数据**

Chat 在 `AdapterResponse.meta` 中加入：

```python
finish_reason = first.get("finish_reason")
meta={
    "mock_mode": data.get("x_mock_mode"),
    "mode": self.mode,
    "endpoint": url,
    "truncated": finish_reason == "length",
    "finish_reason": finish_reason,
}
```

Responses 使用：

```python
incomplete = data.get("status") == "incomplete" and (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
meta={
    "mode": self.mode,
    "endpoint": url,
    "truncated": incomplete,
    "finish_reason": (data.get("incomplete_details") or {}).get("reason") or data.get("status"),
}
```

Anthropic 使用：

```python
stop_reason = data.get("stop_reason")
meta={"mode": self.mode, "endpoint": url, "truncated": stop_reason == "max_tokens", "finish_reason": stop_reason}
```

保留现有“空内容且 length 直接抛错”的行为，不读取或保存 reasoning 正文。

- [ ] **Step 4: 重跑适配器测试**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_reasoning_output.py`
Expected: 全部通过。

### Task 2: Gateway 在相同 JSON 修复之前终止截断响应

**Files:**
- Modify: `server/app/llm/gateway.py:153-191`
- Test: `server/tests/test_reasoning_output.py`

- [ ] **Step 1: 写“不得用相同输入再修复”的失败测试**

```python
@pytest.mark.asyncio
async def test_gateway_does_not_repeat_full_prompt_for_truncated_json(monkeypatch, tmp_path) -> None:
    from unittest.mock import AsyncMock
    from app.llm.adapters import AdapterResponse
    from app.llm.gateway import ModelGateway

    settings = _settings(tmp_path)
    gateway = ModelGateway(settings, object(), "token")
    monkeypatch.setattr(gateway, "_write_call", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway, "_finish_call", lambda *args, **kwargs: None)
    response = AdapterResponse(
        content='{"summary_sentences": [', model_id=settings.llm_model,
        tokens_in=100, tokens_out=4000,
        meta={"truncated": True, "finish_reason": "length"},
    )
    call = AsyncMock(return_value=response)
    monkeypatch.setattr(gateway, "_call_with_cancel", call)

    with pytest.raises(CoScienceError) as caught:
        await gateway.complete_json(stage="paper_card", payload={}, alias_map={}, project_id="prj")

    assert caught.value.code == "MODEL_OUTPUT_TRUNCATED"
    assert caught.value.detail["finish_reason"] == "length"
    assert call.await_count == 1
```

另写一个非截断的非法 JSON 用例，让两次 `_call_with_cancel` 分别返回 `AdapterResponse(content="not-json", model_id="m", meta={})` 和 `AdapterResponse(content='{}', model_id="m", meta={})`，断言第二次发生且最终 JSON 对象为 `{}`（允许 Gateway 附加 `_meta`）。

- [ ] **Step 2: 运行并确认旧逻辑错误地发起第二次请求**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_reasoning_output.py -k 'repeat_full_prompt or ordinary_invalid_json'`
Expected: 截断用例失败，`call.await_count == 2`；普通非法 JSON 仍应通过。

- [ ] **Step 3: 在 `_parse_json` 之前增加截断分支**

在第一次 `record_usage(response)` 后插入：

```python
if response.meta.get("truncated"):
    raise CoScienceError(
        "MODEL_OUTPUT_TRUNCATED",
        detail={"stage": stage, "finish_reason": response.meta.get("finish_reason")},
    )
data = _parse_json(response.content)
```

在修复请求后的 `record_usage(response)` 后插入同样分支。这样只有 `data is None` 且未截断时才走原有唯一一次 JSON 修复。

- [ ] **Step 4: 重跑 Gateway 测试**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_reasoning_output.py`
Expected: 全部通过，思考强度测试不变。

### Task 3: 首轮卡片截断时按有界字段组恢复

**Files:**
- Modify: `server/app/services/paper_cards.py:536-674`
- Test: `server/tests/test_refactor_cards.py`

- [ ] **Step 1: 写分组恢复和二次截断失败测试**

新增 `_TruncatedInitialGateway(_CardGateway)`：首次没有 `generation_fields` 的调用抛 `MODEL_OUTPUT_TRUNCATED`；后续调用读取 `payload["generation_fields"]`，只返回 `_valid_card_payload` 中对应键。然后：

```python
class _TruncatedInitialGateway(_CardGateway):
    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        if "generation_fields" not in payload:
            raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"finish_reason": "length"})
        raw = await super().complete_json(
            stage=stage, payload=payload, alias_map=alias_map, project_id=project_id, **kwargs,
        )
        keys = payload["generation_fields"]
        return {
            **{key: raw[key] for key in keys},
            "_meta": raw["_meta"],
            "document_id": raw["document_id"],
        }


class _AlwaysTruncatedGateway(_CardGateway):
    async def complete_json(self, *, stage, payload, alias_map, project_id, **kwargs):
        raise CoScienceError("MODEL_OUTPUT_TRUNCATED", detail={"finish_reason": "length"})
```

```python
async def test_truncated_initial_card_is_recovered_in_bounded_groups(client, live_server, corpus) -> None:
    gateway = _TruncatedInitialGateway()
    _project, _document_id, result = await _generate(client, live_server, corpus, gateway)
    requested = [
        key
        for call in gateway.calls
        for key in call["payload"].get("generation_fields", [])
    ]
    assert "summary_sentences" in requested
    assert "template_fields" in requested
    assert set(CARD_FIELDS).issubset(set(requested))
    assert len(result["card"]["summary_sentences"]) == 5
    assert result["card"]["document_id"] == _document_id
```

实现 `_AlwaysTruncatedGateway`，让首轮及每个分组都抛 `MODEL_OUTPUT_TRUNCATED`；断言最终错误码不变且数据库没有新增 `PaperCard`。再增加一个正常首轮成功用例，断言 `generation_fields` 不出现在调用中，防止无截断时增加请求。

- [ ] **Step 2: 运行并确认旧实现没有恢复路径**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_refactor_cards.py -k 'truncated_initial or bounded_groups or second_truncation'`
Expected: 新用例失败，仍返回截断错误或调用路径不包含 `generation_fields`。

- [ ] **Step 3: 增加分组恢复helper**

在 `_card_payload` 后新增：

```python
_CARD_RECOVERY_GROUPS = [
    ("summary_sentences",),
    tuple(CARD_FIELDS[:3]),
    tuple(CARD_FIELDS[3:6]),
    tuple(CARD_FIELDS[6:]),
    ("template_fields",),
]


def _recovery_schema(keys: list[str]) -> str:
    return (
        PAPER_CARD_SCHEMA
        + "\n上述契约仅用于说明字段形状。本轮只能输出 document_id 和 generation_fields 列出的字段，"
        + "不得输出其他字段；只有本轮明确包含 summary_sentences 时才生成恰好 5 句摘要。\n"
        + "本轮字段：" + ", ".join(keys)
    )
```

新增 `_complete_card_in_groups(gateway, *, payload, alias_map, document_id, project_id, run_id, task_step_id, fault, deadline_at, cancel_event)`：

1. 从 `raw = {"document_id": document_id}` 开始。
2. 遍历 `_CARD_RECOVERY_GROUPS`。`keys == ["template_fields"]` 且 `payload["template"]["fields"]` 为空时，直接写 `raw["template_fields"] = []`，不发请求。
3. 每组复制 payload，写入 `generation_fields=list(keys)`。模板字段组保留初始 `payload.template.fields`；其他组把 `payload.template.fields` 置为空数组，避免模型额外生成模板字段。
4. 调用同一个 `gateway.complete_json`，`stage="paper_card"`，`extra_system=_recovery_schema(list(keys))`，其余 run、deadline、cancel、alias 参数原样传递。
5. 弹出 `_meta` 保存最后一次模型元数据；若响应含 `document_id` 且不等于目标，抛 `MODEL_SCHEMA_VIOLATION`。
6. 只合并本轮 `keys`。缺少必需键时抛 `MODEL_SCHEMA_VIOLATION`，`detail={"errors": [f"分组输出缺少字段: {key}"]}`；不要把缺字段伪装成成功。
7. 返回 `(raw, meta, actual_call_count)`。任一组再次抛 `MODEL_OUTPUT_TRUNCATED` 时直接向上传递，不再重试同一组。

把首轮调用改为：

```python
try:
    raw = await gateway.complete_json(
        stage="paper_card", payload=payload, alias_map=alias_map.as_dict(), project_id=project_id,
        run_id=run_id, task_step_id=task_step_id, fault=fault, deadline_at=deadline_at,
        cancel_event=cancel_event, extra_system=PAPER_CARD_SCHEMA,
    )
    meta = raw.pop("_meta", {})
    dependency_call_count = 1
except CoScienceError as exc:
    if exc.code != "MODEL_OUTPUT_TRUNCATED":
        raise
    raw, meta, recovered_calls = await _complete_card_in_groups(
        gateway,
        payload=payload,
        alias_map=alias_map,
        document_id=document_id,
        project_id=project_id,
        run_id=run_id,
        task_step_id=task_step_id,
        fault=fault,
        deadline_at=deadline_at,
        cancel_event=cancel_event,
    )
    dependency_call_count = 1 + recovered_calls
```

`_alias_map` 参数使用 `alias_map.as_dict()` 调用 Gateway。helper 必须返回新字典，不能修改原 `payload` 或其嵌套 `template.fields`。保留现有模板依赖阶段、摘要顺序、证据校验、模型身份和 `request_model_id` 逻辑。

- [ ] **Step 4: 运行卡片回归和静态检查**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_refactor_cards.py tests/test_reasoning_output.py tests/test_quality_llm.py && .venv/bin/python -m ruff check app tests`
Expected: 全部通过；正常首轮仍是一次生成，只有截断进入分组。

### Task 4: 交付边界验证

**Files:**
- Test only: no new production files

- [ ] **Step 1: 运行相关服务回归**

Run: `cd server && .venv/bin/python -m pytest -q tests/test_quality_cards.py tests/test_review_card_summary_edges.py tests/test_refactor_tasks.py`
Expected: 全部通过，证据校验和任务恢复语义不变。

- [ ] **Step 2: 运行完整后端回归**

Run: `cd server && .venv/bin/python -m pytest -q`
Expected: 全部通过。记录实际测试数量，不把旧计数当作本次结果。

- [ ] **Step 3: 报告尚未直接验证的供应商状态**

明确记录：协议截断测试使用真实适配器代码和模拟响应；未保存的旧响应无法反推 `finish_reason`，真实供应商表现需要在重建后用用户已授权配置做一次受控调用，不输出密钥。
