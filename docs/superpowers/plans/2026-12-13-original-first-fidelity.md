# 原文优先保真与阅读器实现计划（FIDELITY37）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复表格/正文保真缺陷，增加可执行的原文 golden 与运行时门禁，把阅读器改成 PDF.js 原文主视图，并修复候选/数字/状态/核验说明与标签展示。

**Architecture:** 解析侧先修 `image_body` 表格保留、图注表格门控和“表格增益优先”的整页仲裁；再用纯函数 `fidelity.py` 以 PDFium 文本层评估最终页文本，失败时整篇 `standard` 回退（方案 B），仍失败则拒绝写入新解析。阅读器侧用现有 `pdfjs-dist@4.10.38` 的 `TextLayer` 渲染原生文本层，主区显示原始页，重排移到可选辅助抽屉；证据映射改为 `block_id` 优先、quote/bbox 兜底。

**Tech Stack:** Python 3.11+、FastAPI、SQLAlchemy 2、MinerU 4.2.3、pypdfium2、pytest；React 18、TypeScript 5.6、pdfjs-dist 4.10.38、Vitest、Playwright、Tauri（构建验收）。

---

## 实施前提

在 `wt-37` 工作树执行。该工作树没有 `.venv`/`node_modules` 时，先建立本地工具链（不提交）：

```bash
cd /Users/xiongweini/workspace/CoScience/.tower/worktrees/wt-37
corepack pnpm install --frozen-lockfile
# 只在本工作树使用主 checkout 的 Python 环境；不要把该软链加入 git
ln -s /Users/xiongweini/workspace/CoScience/server/.venv server/.venv
```

所有 `pytest` 命令都在 `server/` 下执行；所有前端命令都在仓库根执行。测试失败时先读失败断言，不要先改实现。

验收语料：`fixtures/open-papers/P1..P6` 六篇公开论文；私有样本只在本机用 `--documents` 路径运行，输出到 `artifacts/`（已 gitignore），不得提交或上传。

---

## Phase 0：保真指标与正文 golden

### Task 1：表格文本工具与保真指标模块

**Files:**
- Create: `server/app/parsing/table_text.py`
- Create: `server/app/parsing/fidelity.py`
- Test: `server/tests/test_fidelity_metrics.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_fidelity_metrics.py`:

```python
from __future__ import annotations

from app.parsing.fidelity import evaluate_fidelity
from app.parsing.pdf_probe import PageProbe


def _probe(text: str, page_index: int = 0) -> PageProbe:
    return PageProbe(
        page_index=page_index,
        width=600.0,
        height=800.0,
        rotation=0,
        char_count=sum(1 for char in text if char.isalnum()),
        max_image_area=0.0,
        image_count=0,
        text=text,
    )


def _page(text: str, blocks: list[dict] | None = None, page_index: int = 0) -> dict:
    return {"page_index": page_index, "text": text, "blocks": blocks or []}


def _image_page(body: str, caption: str = "Table 1. Model Fit Summaries.") -> dict:
    return {
        "blocks": [
            {
                "type": "image",
                "content": [
                    {"type": "image_caption", "content": [{"type": "text", "content": caption}]},
                    {"type": "image_body", "content": body},
                ],
            }
        ]
    }


def test_word_glue_is_a_fidelity_failure() -> None:
    source = (
        "datasets with up to 10,000 samples and 500 features were used in the experiment "
        "and the results were compared across both conditions for all participants in the study"
    )
    parsed = (
        "datasetswithupto10,000samplesand500featureswereusedintheexperiment"
        "andtheresultswerecomparedacrossbothconditionsforallparticipantsinthestudy"
    )
    report = evaluate_fidelity(
        [_page(parsed)],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert report.status == "failed"
    assert "word_glue" in report.pages[0].reasons
    assert report.failed_pages == (0,)


def test_proper_spacing_passes() -> None:
    text = (
        "datasets with up to 10,000 samples and 500 features were used in the experiment "
        "and the results were compared across both conditions for all participants in the study"
    )
    report = evaluate_fidelity([_page(text)], [_probe(text)], {0: {"blocks": []}}, ["native"])
    assert report.status == "passed"
    assert report.failed_pages == ()


def test_dropped_image_table_body_is_a_table_loss() -> None:
    body = "Model\nSpiking Neuron Network 1 4319.86 4666.63 37.14 37.53\nBayes 0 6449.06 7052.62 35.81 36.26"
    parsed = "Table 1. Model Fit Summaries.\nFor the main experiment participants improved."
    report = evaluate_fidelity(
        [_page(parsed)],
        [_probe("Model Spiking Neuron Network 4319.86 4666.63 Bayes 6449.06 7052.62")],
        {0: _image_page(body)},
        ["native"],
    )
    assert report.status == "failed"
    assert "table_loss" in report.pages[0].reasons


def test_flattened_table_rows_fail_table_structure() -> None:
    body = "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"
    parsed = "Model k Spiking 1"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "table", "text": parsed}])],
        [_probe("Model k Spiking 1")],
        {0: _image_page(body)},
        ["native"],
    )
    assert "table_structure" in report.pages[0].reasons


def test_table_text_with_rows_and_tabs_passes_structure() -> None:
    body = "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"
    parsed = "Model\tk\nSpiking\t1"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "table", "text": parsed}])],
        [_probe("Model k Spiking 1")],
        {0: _image_page(body)},
        ["native"],
    )
    assert report.status == "passed", report.pages[0].reasons


def test_scanned_page_without_text_layer_is_not_applicable() -> None:
    report = evaluate_fidelity([_page("")], [_probe("")], {0: {"blocks": []}}, ["ocr"])
    assert report.status == "not_applicable"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_metrics.py -q`

Expected: FAIL，`ModuleNotFoundError: No module named 'app.parsing.fidelity'`。

- [ ] **Step 3: 写表格文本工具**

Create `server/app/parsing/table_text.py`:

```python
"""Table-cell text extraction shared by the adapter and fidelity gates."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

_TABLE_TAG = re.compile(r"<table\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def html_table_text(value: str) -> str:
    """Render an HTML table as tab-separated rows, preserving row boundaries."""
    if not _TABLE_TAG.search(value or ""):
        return ""
    soup = BeautifulSoup(value, "html.parser")
    rows: list[str] = []
    for row in soup.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]
        if any(cells):
            rows.append("\t".join(cells))
    return "\n".join(rows)


def looks_like_table_body(text: str) -> bool:
    """True for HTML tables and plain text with at least two numeric rows."""
    if _TABLE_TAG.search(text or ""):
        return True
    lines = [line for line in (text or "").splitlines() if line.strip()]
    numeric_rows = sum(1 for line in lines if len(_NUMBER.findall(line)) >= 2)
    return len(lines) >= 2 and numeric_rows >= 2
```

- [ ] **Step 4: 写保真指标模块**

Create `server/app/parsing/fidelity.py`:

```python
"""Original-text fidelity gates for the tiered parser (FIDELITY37).

The gates compare the adapted page text with the PDFium text layer of the same
physical page. They never load a model and never touch the database, so a
parser change that drops or glues text fails here even when routing reports
success.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .pdf_probe import PageProbe
from .table_text import html_table_text, looks_like_table_body

MIN_SOURCE_WORDS = 20
MIN_SOURCE_TOKENS = 30
MIN_WORD_BOUNDARY = 0.98
MIN_TEXT_RECALL = 0.97
MIN_TABLE_RECALL = 0.98
MIN_IMAGE_BODY_RECALL = 0.95
MIN_TABLE_SHAPE = 0.80

_WORD = re.compile(r"[A-Za-z]{3,}")
_TOKEN = re.compile(r"[a-z0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_TAG = re.compile(r"<[^>]+>")
_TABLE_CAPTION = re.compile(r"^\s*(?:table|表)\s*\d+", re.I)
_SPACE = re.compile(r"\s+")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _TAG.sub(" ", value)
    if isinstance(value, list):
        return "\n".join(part for part in (_text(item) for item in value) if part)
    if isinstance(value, dict):
        return _text(value.get("content"))
    return ""


def _normalise(text: str) -> str:
    out = unicodedata.normalize("NFKC", text or "")
    out = out.replace("\u00ad", "")
    out = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", out)
    return _SPACE.sub(" ", out).strip()


def _words(text: str) -> list[str]:
    return [match.group(0).lower() for match in _WORD.finditer(unicodedata.normalize("NFKC", text or ""))]


def _tokens(text: str) -> list[str]:
    normalised = _normalise(text).lower()
    tokens = _TOKEN.findall(normalised)
    for run in _CJK.findall(normalised):
        tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def word_boundary_ratio(source: str, parsed: str) -> float | None:
    """Fraction of source words that survive as whole words in parsed text."""
    words = _words(source)
    if len(words) < MIN_SOURCE_WORDS:
        return None
    parsed_words = set(_words(parsed))
    return sum(1 for word in words if word in parsed_words) / len(words)


def text_recall(source: str, parsed: str) -> float | None:
    """Fraction of source alphanumeric tokens present in parsed text."""
    tokens = _tokens(source)
    if len(tokens) < MIN_SOURCE_TOKENS:
        return None
    haystack = "".join(_tokens(parsed))
    if not haystack:
        return 0.0
    return sum(1 for token in tokens if token in haystack) / len(tokens)


def _token_recall(expected: str, parsed: str) -> float | None:
    tokens = _tokens(expected)
    if len(tokens) < 5:
        return None
    haystack = "".join(_tokens(parsed))
    if not haystack:
        return 0.0
    return sum(1 for token in tokens if token in haystack) / len(tokens)


def _shape(text: str) -> tuple[int, int]:
    rows = [line for line in (text or "").splitlines() if line.strip()]
    if not rows:
        return 0, 0
    return len(rows), max(len(row.split("\t")) for row in rows)


def _page_table_shape(blocks: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    rows = 0
    columns = 0
    for block in blocks:
        if block.get("block_type") != "table":
            continue
        block_rows, block_columns = _shape(str(block.get("text") or ""))
        rows += block_rows
        columns = max(columns, block_columns)
    return rows, columns


def _expected_table_and_image_text(raw_page: Mapping[str, Any]) -> tuple[str, str]:
    table_parts: list[str] = []
    image_parts: list[str] = []
    for block in raw_page.get("blocks") or []:
        if not isinstance(block, Mapping) or block.get("type") not in {"image", "chart", "table"}:
            continue
        children = [child for child in (block.get("content") or []) if isinstance(child, Mapping)]
        caption_is_table = any(
            child.get("type") in {"image_caption", "chart_caption", "table_caption"}
            and _TABLE_CAPTION.match(_text(child.get("content")))
            for child in children
        )
        for child in children:
            child_type = str(child.get("type") or "")
            if child_type == "table_body":
                raw = child.get("content")
                text = html_table_text(raw) if isinstance(raw, str) else _text(raw)
                if text.strip():
                    table_parts.append(text)
            elif child_type in {"image_body", "chart_body"}:
                text = _text(child.get("content"))
                if not text.strip():
                    continue
                if caption_is_table or looks_like_table_body(text):
                    raw = child.get("content")
                    table_parts.append(html_table_text(raw) if isinstance(raw, str) else text)
                else:
                    image_parts.append(text)
    return "\n".join(table_parts), "\n".join(image_parts)


@dataclass(frozen=True)
class PageFidelity:
    page_index: int
    word_boundary: float | None
    text_recall: float | None
    table_recall: float | None
    image_body_recall: float | None
    reasons: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.reasons

    def as_dict(self) -> dict[str, Any]:
        return {
            "page_index": self.page_index,
            "word_boundary": _round(self.word_boundary),
            "text_recall": _round(self.text_recall),
            "table_recall": _round(self.table_recall),
            "image_body_recall": _round(self.image_body_recall),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class DocumentFidelity:
    status: str
    pages: tuple[PageFidelity, ...]
    failed_pages: tuple[int, ...]
    source_pages: int
    reason_counts: Mapping[str, int]

    @property
    def score(self) -> float:
        if not self.pages:
            return 1.0
        return sum(1 for page in self.pages if page.ok) / len(self.pages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "score": round(self.score, 4),
            "source_pages": self.source_pages,
            "failed_pages": list(self.failed_pages),
            "reason_counts": dict(self.reason_counts),
            "pages": [page.as_dict() for page in self.pages if not page.ok][:20],
        }


def evaluate_fidelity(
    pages: Sequence[Mapping[str, Any]],
    probes: Sequence[PageProbe],
    raw_by_page: Mapping[int, Mapping[str, Any]],
    routes: Sequence[str],
) -> DocumentFidelity:
    by_index = {int(page["page_index"]): page for page in pages}
    results: list[PageFidelity] = []
    for probe in probes:
        page = by_index.get(probe.page_index)
        route = routes[probe.page_index] if probe.page_index < len(routes) else "native"
        if page is None or route in {"unavailable", "ocr", "rotated"}:
            continue
        blocks = [block for block in (page.get("blocks") or []) if isinstance(block, Mapping)]
        has_equation = any(
            block.get("block_type") == "equation" and str(block.get("text") or "").strip()
            for block in blocks
        )
        parsed = str(page.get("text") or "")
        raw = raw_by_page.get(probe.page_index) or {}
        table_text, image_text = _expected_table_and_image_text(raw)
        reasons: list[str] = []

        boundary = None if has_equation else word_boundary_ratio(probe.text, parsed)
        if boundary is not None and boundary < MIN_WORD_BOUNDARY:
            reasons.append("word_glue")
        recall = None if has_equation else text_recall(probe.text, parsed)
        if recall is not None and recall < MIN_TEXT_RECALL:
            reasons.append("text_loss")
        table_recall = _token_recall(table_text, parsed) if table_text else None
        if table_recall is not None and table_recall < MIN_TABLE_RECALL:
            reasons.append("table_loss")
        image_recall = _token_recall(image_text, parsed) if image_text else None
        if image_recall is not None and image_recall < MIN_IMAGE_BODY_RECALL:
            reasons.append("image_body_loss")

        expected_rows, expected_columns = _shape(table_text)
        page_rows, page_columns = _page_table_shape(blocks)
        if expected_rows >= 2 and page_rows < max(2, int(expected_rows * MIN_TABLE_SHAPE)):
            reasons.append("table_structure")
        elif expected_columns >= 2 and page_columns < max(2, int(expected_columns * MIN_TABLE_SHAPE)):
            reasons.append("table_structure")

        if (
            boundary is None
            and recall is None
            and table_recall is None
            and image_recall is None
            and not table_text
            and not image_text
            and not reasons
        ):
            continue
        results.append(
            PageFidelity(
                page_index=probe.page_index,
                word_boundary=boundary,
                text_recall=recall,
                table_recall=table_recall,
                image_body_recall=image_recall,
                reasons=tuple(reasons),
            )
        )

    failed = tuple(page.page_index for page in results if page.reasons)
    counts = Counter(reason for page in results for reason in page.reasons)
    status = "not_applicable" if not results else ("failed" if failed else "passed")
    return DocumentFidelity(status, tuple(results), failed, len(results), dict(counts))
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_metrics.py -q`

Expected: PASS（9 passed）。

- [ ] **Step 6: 提交**

```bash
git add server/app/parsing/table_text.py server/app/parsing/fidelity.py server/tests/test_fidelity_metrics.py
git commit -m "feat(fidelity37): add original-text fidelity metrics"
```

### Task 2：表格增益仲裁与图片图注门控

**Files:**
- Modify: `server/app/parsing/pdf_router.py:515-518, 621-653`
- Test: `server/tests/test_pdf_router.py`

- [ ] **Step 1: 写失败测试**

在 `server/tests/test_pdf_router.py` 末尾追加：

```python
def _score(**overrides):
    values = {
        "recall": 0.9,
        "body_chars": 2000,
        "table_chars": 0,
        "equation_chars": 0,
        "caption_chars": 100,
        "content_chars": 2100,
        "order_violations": 0,
        "bbox_invalid": 0,
        "tables": 0,
        "nonempty_tables": 0,
        "equations": 0,
        "nonempty_equations": 0,
        "alnum_chars": 1800,
    }
    values.update(overrides)
    return PageScore(**values)


def test_table_gain_with_none_recall_is_accepted() -> None:
    original = _score(recall=0.8373, content_chars=2948, tables=0, nonempty_tables=0)
    upgraded = _score(recall=None, content_chars=3279, tables=1, nonempty_tables=1, table_chars=343)
    decision = arbitrate(original, upgraded, ["low_text_recall"])
    assert decision.accepted
    assert decision.outcome == "kept_higher"


def test_table_gain_with_content_loss_is_rejected() -> None:
    original = _score(recall=0.8373, content_chars=3000)
    upgraded = _score(recall=None, content_chars=2500, tables=1, nonempty_tables=1, table_chars=343)
    assert not arbitrate(original, upgraded, ["low_text_recall"]).accepted


def test_image_caption_with_table_label_is_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Table 1. Model Fit Summaries.", bbox=(0.1, 0.1, 0.9, 0.12))
    reason = _table_gate_reason([caption])
    assert reason == "table_caption_without_table"


def test_figure_caption_without_table_label_is_not_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Figure 2. Learning curves.", bbox=(0.1, 0.1, 0.9, 0.12))
    assert _table_gate_reason([caption]) is None
```

需要把 `_table_gate_reason` 和 `PageScore` 加入现有 import（文件顶部已有 `arbitrate`、`GateBlock`，补 `PageScore, _table_gate_reason`）。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_pdf_router.py -q`

Expected: FAIL：`test_table_gain_with_none_recall_is_accepted` 得到 `kept_lower`；`test_image_caption...` 得到 `None`。

- [ ] **Step 3: 修改 `_is_table_caption`**

```python
def _is_table_caption(block: GateBlock) -> bool:
    if block.native_type == "table_caption":
        return True
    if block.native_type in {"text", "image_caption", "chart_caption"}:
        return len(block.text.strip()) <= 300 and bool(TABLE_CAPTION_TEXT.match(block.text.strip()))
    return False
```

- [ ] **Step 4: 修改 `arbitrate` 的 recall 分支**

在 `arbitrate` 的非结构分支开头、现有 `if original.recall is None or upgraded.recall is None:` 之前插入：

```python
    # A table page disables G1 in both tiers, so recall is None on both sides.
    # Accept the upgrade only when it adds real table content without losing
    # body text; this is the difference between "cheaper" and "faithful".
    table_gain = (
        upgraded.nonempty_tables > original.nonempty_tables
        or upgraded.table_chars > original.table_chars + 20
    )
    if (
        upgraded.recall is None
        and table_gain
        and upgraded.content_chars >= original.content_chars * 0.95
        and upgraded.order_violations <= original.order_violations
        and upgraded.bbox_invalid <= original.bbox_invalid
    ):
        return Arbitration(True, "kept_higher")
```

保留原有 `if original.recall is None or upgraded.recall is None: return Arbitration(False, "kept_lower")` 作为兜底。

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_pdf_router.py -q`

Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add server/app/parsing/pdf_router.py server/tests/test_pdf_router.py
git commit -m "fix(fidelity37): accept table gains when recall is unavailable"
```

### Task 3：适配器保留图片中的表格正文

**Files:**
- Modify: `server/app/parsing/mineru_adapter.py:156-243`
- Test: `server/tests/test_adapter_table_body.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_adapter_table_body.py`:

```python
from __future__ import annotations

from app.parsing.mineru_adapter import _block_records


def _image_block(body: str, caption: str = "Table 1. Model Fit Summaries.") -> dict:
    return {
        "type": "image",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": [
            {"type": "image_caption", "bbox": [0.05, 0.09, 0.4, 0.1], "content": [{"type": "text", "content": caption}]},
            {"type": "image_body", "bbox": [0.05, 0.1, 0.95, 0.3], "content": body},
            {"type": "image_footnote", "bbox": [0.05, 0.3, 0.4, 0.31], "content": [{"type": "text", "content": "Note."}]},
        ],
    }


def test_image_body_under_table_caption_becomes_table_body() -> None:
    body = "Model\nSpiking Neuron Network 1 4319.86 4666.63\nBayes 0 6449.06 7052.62"
    records = _block_records(_image_block(body))
    assert [record.native_type for record in records] == ["image_caption", "table_body", "image_footnote"]
    table = records[1]
    assert "Spiking Neuron Network" in table.text
    assert "\n" in table.text
    assert table.bbox == [0.05, 0.1, 0.95, 0.3]


def test_image_body_without_table_signal_is_not_promoted() -> None:
    block = _image_block("a photograph of a maze", caption="Figure 1. Maze.")
    records = _block_records(block)
    assert [record.native_type for record in records] == ["image_caption", "image_footnote"]


def test_table_body_html_keeps_rows_and_columns() -> None:
    block = {
        "type": "table",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": [
            {"type": "table_caption", "content": [{"type": "text", "content": "Table 1. Fit."}]},
            {
                "type": "table_body",
                "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
            },
        ],
    }
    records = _block_records(block)
    table = next(record for record in records if record.native_type == "table_body")
    assert table.text == "Model\tk\nSpiking\t1"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_adapter_table_body.py -q`

Expected: FAIL：image body 被丢弃；HTML 表格被压成 `Model k Spiking 1`。

- [ ] **Step 3: 引入共享表格工具并保留图片正文**

在 `mineru_adapter.py` 顶部加入：

```python
from .pdf_router import TABLE_CAPTION_TEXT
from .table_text import html_table_text, looks_like_table_body
```

把 `_block_records` 的 `image/chart` 分支替换为：

```python
    if parent_type in {"image", "chart"}:
        if not isinstance(content, list):
            return []
        children = [child for child in content if isinstance(child, Mapping)]
        caption_is_table = any(
            str(child.get("type") or "") in {"image_caption", "chart_caption", "table_caption"}
            and bool(TABLE_CAPTION_TEXT.match(_content_text(child.get("content"))))
            for child in children
        )
        records: list[AdapterRecord] = []
        for child in children:
            child_type = str(child.get("type") or "")
            if child_type in {"image_caption", "chart_caption", "image_footnote", "chart_footnote"}:
                text = _content_text(child.get("content"))
                if text:
                    bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
                    records.append(AdapterRecord(child_type, text, bbox, not valid))
                continue
            if child_type not in {"image_body", "chart_body"}:
                continue
            raw = child.get("content")
            text = html_table_text(raw) if isinstance(raw, str) and "<table" in raw.lower() else _content_text(raw)
            if not text.strip():
                continue
            if not (caption_is_table or looks_like_table_body(text)):
                continue
            bbox, valid = _resolve_bbox(child.get("bbox"), parent_bbox)
            records.append(AdapterRecord("table_body", text, bbox, not valid))
        return records
```

- [ ] **Step 4: 让 `table_body` 文本保留行列**

修改 `_content_text` 中 table_body 分支：

```python
        if value.get("type") == "table_body" and isinstance(content, str):
            return html_table_text(content) if "<table" in content.lower() else content.strip()
```

修改 `_table_body_text`：

```python
def _table_body_text(child: Mapping[str, Any]) -> str:
    content = child.get("content")
    if isinstance(content, str):
        return html_table_text(content) if "<table" in content.lower() else content.strip()
    return _content_text(content)
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_adapter_table_body.py -q`

Expected: PASS（3 passed）。

- [ ] **Step 6: 提交**

```bash
git add server/app/parsing/mineru_adapter.py server/tests/test_adapter_table_body.py
git commit -m "fix(fidelity37): keep table bodies embedded in image blocks"
```

### Task 4：保真门禁接入解析流程与标准回退

**Files:**
- Modify: `server/app/parsing/pdf_router.py:20-35, 36-76`（原因码）
- Modify: `server/app/parsing/mineru_adapter.py:744-1216, 1303-1423`
- Modify: `server/app/parsing/pdf.py:57-59`
- Test: `server/tests/test_fidelity_fallback.py`
- Test: `server/tests/test_tiered_parsing_real.py`

- [ ] **Step 1: 写失败测试（候选选择）**

Create `server/tests/test_fidelity_fallback.py`:

```python
from app.parsing.fidelity import choose_fidelity_candidate, fidelity_rank


def _report(status: str, failed: list[int], score: float) -> dict:
    return {"status": status, "failed_pages": failed, "score": score}


def test_pass_standard_beats_failed_fast() -> None:
    fast = _report("failed", [5], 0.9)
    standard = _report("passed", [], 1.0)
    assert choose_fidelity_candidate(fast, standard) == "standard"


def test_fast_stays_when_both_pass() -> None:
    fast = _report("passed", [], 1.0)
    standard = _report("passed", [], 1.0)
    assert choose_fidelity_candidate(fast, standard) == "fast"


def test_standard_wins_when_both_fail_but_fewer_pages() -> None:
    fast = _report("failed", [3, 5, 8], 0.6)
    standard = _report("failed", [5], 0.9)
    assert choose_fidelity_candidate(fast, standard) == "standard"


def test_rank_prefers_pass_then_fewer_failures() -> None:
    assert fidelity_rank(_report("passed", [], 0.8)) < fidelity_rank(_report("failed", [], 1.0))
    assert fidelity_rank(_report("failed", [1], 0.8)) < fidelity_rank(_report("failed", [1, 2], 1.0))
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_fallback.py -q`

Expected: FAIL，`ImportError: cannot import name 'choose_fidelity_candidate'`。

- [ ] **Step 3: 实现候选排序**

在 `server/app/parsing/fidelity.py` 末尾加入：

```python
def fidelity_rank(payload: Mapping[str, Any]) -> tuple[int, int, float]:
    """Lower is better: pass first, then fewer failed pages, then higher score."""
    status = payload.get("status")
    status_rank = 0 if status == "passed" else 1 if status == "not_applicable" else 2
    failed = len(payload.get("failed_pages") or [])
    score = float(payload.get("score") or 0.0)
    return (status_rank, failed, -score)


def choose_fidelity_candidate(fast: Mapping[str, Any], standard: Mapping[str, Any]) -> str:
    """Return ``standard`` only when it is strictly better than ``fast``."""
    return "standard" if fidelity_rank(standard) < fidelity_rank(fast) else "fast"
```

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_fallback.py -q`

Expected: PASS（4 passed）。

- [ ] **Step 4: 增加 fidelity 原因码**

`pdf_router.py` 的 `REASON_CODES` 加入 `"fidelity_failed"`，`UNRESOLVED_REASONS` 加入 `"fidelity_failed"`；`documents_persist.py` 的 `_ROUTING_WARNING_CODES` 通过 `REASON_CODES` 自动获得，无需另改。

- [ ] **Step 5: `_parse_tiered` 支持强制标准并写入 fidelity**

在 `_parse_tiered` 签名加入 `force_standard: bool = False`。把开头的 plan 选择改成：

```python
    all_pages = list(range(page_count))
    if force_standard:
        classes = initial_plan(probes).page_classes if probes and not probe_failed else ()
        plan = RoutePlan(
            "standard",
            tuple("standard" for _ in all_pages),
            (RouteGroup(tuple(all_pages), "standard", "auto"),),
            {},
            classes,
        )
        warnings: dict[str, int] = {"forced_standard": 1}
    elif probe_failed or not probes:
        plan = RoutePlan(
            "scan",
            tuple("ocr" for _ in all_pages),
            (RouteGroup(tuple(all_pages), "basic", "auto"),),
            {},
            (),
        )
        warnings = {"probe_failed": 1}
    else:
        plan = initial_plan(probes)
        warnings = {}
```

在 `unresolved` 集合初始化之后、`readable` 计算之前加入（此时 `chosen_raw` 和 `final_route_list` 都已存在）：

```python
    from .fidelity import evaluate_fidelity

    fidelity = evaluate_fidelity(pages, probes, chosen_raw, final_route_list)
    routing["fidelity"] = fidelity.as_dict()
    if fidelity.status == "failed":
        unresolved.add("fidelity_failed")
```

注意 `chosen_raw` 已在函数上方定义为 `{page_index: state.raw ...}`；直接把该变量传入。不要在此之前引用 `unresolved`。

- [ ] **Step 6: `parse_pdf_file` 增加一次标准回退**

把 `_parse_tiered` 调用改成：

```python
        else:
            pages, routes, routing, info = _parse_tiered(
                probes, probe_failed, page_count, page_sizes, executor
            )
            fast_fidelity = routing.get("fidelity") or {}
            if fast_fidelity.get("status") == "failed":
                standard_pages, standard_routes, standard_routing, standard_info = _parse_tiered(
                    probes, probe_failed, page_count, page_sizes, executor, force_standard=True
                )
                from .fidelity import choose_fidelity_candidate

                if choose_fidelity_candidate(fast_fidelity, standard_routing.get("fidelity") or {}) == "standard":
                    standard_routing.setdefault("fidelity", {})["fallback"] = "standard"
                    pages, routes, routing, info = (
                        standard_pages,
                        standard_routes,
                        standard_routing,
                        standard_info,
                    )
```

若快速结果没有 fidelity（不应发生），保持原结果。

- [ ] **Step 7: 提升解析版本**

`server/app/parsing/pdf.py`：

```python
PARSER_VERSION = "4.2.3-adapter-6"
```

`PARSER_MAJOR` 保持 `3`，避免证据主版本整体失效。

- [ ] **Step 8: 给真实解析测试加断言**

在 `server/tests/test_tiered_parsing_real.py` 追加：

```python
def test_p1_page_six_keeps_the_image_table_body(papers: dict[str, dict]) -> None:
    page = papers["P1"]["pages"][5]
    assert papers["P1"]["routing"]["fidelity"]["status"] == "passed"
    tables = [block for block in page["blocks"] if block["block_type"] == "table" and block["text"].strip()]
    assert tables, [(block["block_type"], block["text"][:60]) for block in page["blocks"]]
    table_text = "\n".join(block["text"] for block in tables)
    assert "Spiking Neuron Network" in table_text
    assert "\t" in table_text
    assert len(table_text) >= 300
    routes = {entry["page_index"]: entry for entry in papers["P1"]["routing"]["pages"]}
    assert routes[5]["route"] in {"native", "structured"}
```

- [ ] **Step 9: 运行真实解析测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_tiered_parsing_real.py -q`

Expected: PASS。若 P1 第 6 页仍无 table block，回到 Task 3 检查 `_block_records`；若 fidelity failed，先看 `routing["fidelity"]["pages"][0]["reasons"]`，不要放宽阈值。

- [ ] **Step 10: 提交**

```bash
git add server/app/parsing/pdf_router.py server/app/parsing/mineru_adapter.py server/app/parsing/pdf.py server/tests/test_fidelity_fallback.py server/tests/test_tiered_parsing_real.py
git commit -m "feat(fidelity37): gate parses on original-text fidelity with standard fallback"
```

### Task 5：拒绝未过门禁的新解析，保留旧结果

**Files:**
- Modify: `server/app/services/documents_persist.py:50-58, 204-257, 811-825`
- Test: `server/tests/test_fidelity_rejection.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_fidelity_rejection.py`:

```python
from __future__ import annotations

import pathlib

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.models import Base, Document, Page, ParseRun, Project
from app.services import documents_persist


def test_failed_fidelity_does_not_replace_the_previous_parse(tmp_path: pathlib.Path, monkeypatch) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_fidelity", name="保真测试", research_direction="解析"))
        session.flush()
        document = Document(
            id="doc_fidelity",
            project_id="prj_fidelity",
            paper_no="P1",
            title="旧解析",
            file_sha256="hash",
            stored_path="synthetic.pdf",
            page_count=1,
            status="ready",
            quality="good",
        )
        session.add(document)
        session.flush()
        run = ParseRun(
            id="pr_old",
            document_id=document.id,
            status="succeeded",
            parser_version="4.2.3-adapter-5",
        )
        session.add(run)
        session.flush()
        session.add(
            Page(
                id="pg_old",
                document_id=document.id,
                parse_run_id=run.id,
                pdf_page_index=0,
                width=600,
                height=800,
                text="旧正文",
            )
        )
        session.commit()

    failed = {
        "page_count": 1,
        "quality": "low",
        "parser_version": "4.2.3-adapter-6",
        "routing": {
            "version": "tiered-1",
            "document_route": "native",
            "page_routes": ["native"],
            "fidelity": {"status": "failed", "score": 0.0, "failed_pages": [0], "reason_counts": {"table_loss": 1}},
        },
        "pages": [{"page_index": 0, "width": 600, "height": 800, "text": "新正文", "blocks": []}],
    }
    monkeypatch.setattr(documents_persist, "parse_sync", lambda path: failed)
    monkeypatch.setattr(
        documents_persist,
        "document_path",
        lambda session, settings, document_id: pathlib.Path("/tmp/synthetic.pdf"),
    )

    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.parse_document(session, settings, "doc_fidelity")
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        session.commit()
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fidelity")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        page = session.execute(select(Page).where(Page.document_id == "doc_fidelity")).scalars().one()
        assert page.text == "旧正文"
```

该测试自己创建数据库，不使用不存在的 `db`/`settings` fixture；`Settings`/`Database`/`Base` 的用法与 `server/tests/test_parse_migration.py:115-116` 一致。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_rejection.py -q`

Expected: FAIL：新解析被写入，旧 Page 被替换或异常未抛出。

- [ ] **Step 3: 在 `parse_document` 中拒绝失败结果**

```python
def parse_document(session: Session, settings: Settings, document_id: str, run_id: str | None = None) -> dict[str, Any]:
    path = document_path(session, settings, document_id)
    try:
        parsed = parse_sync(path)
    except PermissionError as exc:
        mark_parse_failed(session, document_id, "PDF_ENCRYPTED")
        raise CoScienceError("PDF_ENCRYPTED", scope={"document_id": document_id}) from exc
    except ValueError as exc:
        mark_parse_failed(session, document_id, "PDF_CORRUPTED")
        raise CoScienceError("PDF_CORRUPTED", detail={"reason": str(exc)[:120]}, scope={"document_id": document_id}) from exc

    fidelity = (parsed.get("routing") or {}).get("fidelity") or {}
    if fidelity.get("status") == "failed":
        mark_parse_failed(session, document_id, "PARSE_FIDELITY_FAILED")
        raise CoScienceError(
            "PARSE_FIDELITY_FAILED",
            message="新解析未通过原文保真门禁，已保留上一次可用结果；原 PDF 仍可阅读。",
            scope={"document_id": document_id},
            detail={
                "failed_pages": list(fidelity.get("failed_pages") or [])[:10],
                "reason_counts": dict(fidelity.get("reason_counts") or {}),
            },
        )

    result = persist_parse(session, settings, document_id, parsed, run_id=run_id)
    if parsed.get("quality") == "no_text_layer":
        result["warning"] = {"code": "PDF_NO_TEXT_LAYER", "message": "该 PDF 无文本层，已降级为仅可人工翻阅。"}
    return result
```

- [ ] **Step 4: 增加失败质量映射与 routing 白名单**

`_FAILED_QUALITY_BY_CODE` 加入：

```python
_FAILED_QUALITY_BY_CODE = {
    "PDF_CORRUPTED": "corrupted",
    "PDF_ENCRYPTED": "encrypted",
    "PARSE_FIDELITY_FAILED": "low",
}
```

`_sanitize_routing` 在 `pages` 之后加入 fidelity 白名单（只保留指标，不保留正文）：

```python
    raw_fidelity = routing.get("fidelity")
    if isinstance(raw_fidelity, Mapping):
        status = raw_fidelity.get("status")
        if status in {"passed", "failed", "not_applicable"}:
            reason_counts = {
                str(key): number
                for key, value in (raw_fidelity.get("reason_counts") or {}).items()
                if isinstance(key, str) and key in REASON_CODES and (number := _routing_int(value)) is not None
            }
            failed_pages = [
                page_index
                for value in (raw_fidelity.get("failed_pages") or [])
                if (page_index := _routing_int(value)) is not None
            ][:50]
            clean["fidelity"] = {
                "status": status,
                "score": _routing_float(raw_fidelity.get("score")) or 0.0,
                "source_pages": _routing_int(raw_fidelity.get("source_pages")) or 0,
                "failed_pages": failed_pages,
                "reason_counts": reason_counts,
                "truncated": bool(raw_fidelity.get("truncated")),
            }
            fallback = raw_fidelity.get("fallback")
            if fallback == "standard":
                clean["fidelity"]["fallback"] = "standard"
```

`documents_persist.py` 顶部已导入 `REASON_CODES`（`from ..parsing.pdf_router import DOCUMENT_ROUTE_VALUES, REASON_CODES, ROUTE_VALUES`），不需要新增 import。

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_rejection.py tests/test_parse_diagnostics.py -q`

Expected: PASS。旧 Page 仍为“旧正文”，ParseRun 只有旧的 succeeded，文档状态为 failed（旧内容仍可读）。

- [ ] **Step 6: 提交**

```bash
git add server/app/services/documents_persist.py server/tests/test_fidelity_rejection.py
git commit -m "fix(fidelity37): keep the previous parse when fidelity fails"
```

### Task 6：正文 golden 与公开语料回归

**Files:**
- Create: `scripts/original_fidelity.py`
- Create: `fixtures/expected/original_fidelity_golden.json`（由脚本生成）
- Create: `server/tests/test_original_fidelity.py`

- [ ] **Step 1: 写 golden 生成脚本**

Create `scripts/original_fidelity.py`:

```python
#!/usr/bin/env python3
"""Freeze and compare original-text fidelity for public fixtures (FIDELITY37).

Public fixtures only. Private PDFs are passed explicitly with ``--documents``
and written to ``artifacts/`` (gitignored); the committed golden never contains
a private path or text.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import platform
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

from app.parsing.mineru_adapter import parse_pdf_file  # noqa: E402

OPEN = ROOT / "fixtures/open-papers"
SOURCES = OPEN / "sources.json"
CONTROLLED = ROOT / "fixtures/expected/spaced_two_tables.pdf"
GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _document(path: pathlib.Path) -> dict:
    parsed = parse_pdf_file(str(path))
    return {
        "file": path.name,
        "sha256": _sha256(path),
        "parser_version": parsed["parser_version"],
        "fidelity": parsed["routing"].get("fidelity") or {},
        "pages": [
            {
                "page_index": page["page_index"],
                "text_source": page["text_source"],
                "blocks": [
                    {
                        "block_no": block["block_no"],
                        "reading_order": block["reading_order"],
                        "block_type": block["block_type"],
                        "bbox": block["bbox"],
                        "text": block["text"],
                    }
                    for block in page["blocks"]
                ],
            }
            for page in parsed["pages"]
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--documents", nargs="*", default=[], help="本机私有 PDF；输出到 artifacts/")
    parser.add_argument("--output", default=str(GOLDEN))
    parser.add_argument("--private-output", default=str(ROOT / "artifacts/original-fidelity-private.json"))
    args = parser.parse_args()

    public = [OPEN / entry["file"] for entry in json.loads(SOURCES.read_text(encoding="utf-8"))["papers"]]
    public.append(CONTROLLED)
    payload = {
        "schema_version": "1.0",
        "provenance": {
            "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
            "generator": "scripts/original_fidelity.py",
            "command": "python3 scripts/original_fidelity.py",
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "documents": {path.name: _document(path) for path in public},
    }
    output = pathlib.Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {output} ({output.stat().st_size} bytes)")

    if args.documents:
        private = {
            "schema_version": "1.0",
            "private": True,
            "documents": {pathlib.Path(path).name: _document(pathlib.Path(path)) for path in args.documents},
        }
        target = pathlib.Path(args.private_output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(private, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {target} (private; do not commit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 2: 写失败测试**

Create `server/tests/test_original_fidelity.py`:

```python
from __future__ import annotations

import json
import pathlib

from app.parsing.mineru_adapter import parse_pdf_file

ROOT = pathlib.Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"
P1 = ROOT / "fixtures/open-papers/P1_delayed_sparse_feedback.pdf"


def test_p1_parser_output_matches_frozen_block_text() -> None:
    parsed = parse_pdf_file(str(P1))
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["documents"]["P1_delayed_sparse_feedback.pdf"]
    assert [block["text"] for page in parsed["pages"] for block in page["blocks"]] == [
        block["text"] for page in golden["pages"] for block in page["blocks"]
    ]


def test_golden_contains_block_text_and_fidelity() -> None:
    assert GOLDEN.is_file(), "run: python3 scripts/original_fidelity.py"
    payload = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "1.0"
    p1 = payload["documents"]["P1_delayed_sparse_feedback.pdf"]
    assert p1["fidelity"]["status"] == "passed"
    page = p1["pages"][5]
    tables = [block for block in page["blocks"] if block["block_type"] == "table" and block["text"].strip()]
    assert tables, "P1 page 6 must keep the image table body"
    assert "Spiking Neuron Network" in "\n".join(block["text"] for block in tables)
    assert any("\t" in block["text"] for block in tables)


def test_golden_has_no_private_paths() -> None:
    payload = json.loads(GOLDEN.read_text(encoding="utf-8"))
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "/Users/" not in serialized
    assert "Library/Application Support" not in serialized
```

- [ ] **Step 3: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py -q`

Expected: FAIL，`AssertionError: run: python3 scripts/original_fidelity.py`。

- [ ] **Step 4: 生成 golden**

Run: `python3 scripts/original_fidelity.py`

Expected: 输出 `wrote fixtures/expected/original_fidelity_golden.json`；若 P1 第 6 页无表格，脚本仍会生成但测试会失败，回到 Task 3/4。

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py -q`

Expected: PASS（3 passed；`test_p1_parser_output_matches_frozen_block_text` 会重新解析 P1）。

- [ ] **Step 6: 提交**

```bash
git add scripts/original_fidelity.py fixtures/expected/original_fidelity_golden.json server/tests/test_original_fidelity.py
git commit -m "test(fidelity37): freeze original block text for public fixtures"
```

---

## Phase 1：候选、检索、数字、状态与核验说明

### Task 7：页面/块过滤与候选证据选择

**Files:**
- Create: `server/app/services/page_filters.py`
- Modify: `server/app/services/retrieval.py:167-207`
- Test: `server/tests/test_page_filters.py`
- Test: `server/tests/test_evidence_selection.py`

- [ ] **Step 1: 写过滤谓词测试**

Create `server/tests/test_page_filters.py`:

```python
from app.services.page_filters import cover_page, evidence_allowed, title_like, usable_evidence


def test_cover_page_requires_no_abstract_and_two_markers() -> None:
    cover = "引用本文：张三. 某研究. DOI: 10.1234/abc. 在线阅读 您可能感兴趣的其他文章"
    assert cover_page(cover)
    assert not cover_page("摘要：本文研究反馈。引用本文 DOI 在线阅读")
    assert not cover_page("Introduction. This paper studies feedback.")


def test_title_like_only_matches_explicit_headings() -> None:
    assert title_like("Discussion")
    assert title_like("4. Conclusion")
    assert title_like("Materials and Methods")
    assert title_like("3.2 Experimental Setup")
    assert title_like("Limitations and future work")
    assert title_like("摘要")
    assert title_like("结论。")
    assert not title_like("N = 87 participants")
    assert not title_like("87")
    assert not title_like("42.5")
    assert not title_like("Data availability")
    assert not title_like("The intervention improved learning outcomes.")


def test_usable_evidence_excludes_furniture_and_titles() -> None:
    assert not usable_evidence("header", "Human and Machine Learning")
    assert not usable_evidence("reference", "Smith J. 2020.")
    assert not usable_evidence("body", "Discussion")
    assert usable_evidence("body", "Participants were 96 children.")


def test_evidence_allowed_rejects_cover_and_page_start_header() -> None:
    cover = "引用本文 DOI 在线阅读 您可能感兴趣的其他文章"
    assert not evidence_allowed(
        block_type="body",
        text="引用本文 DOI 在线阅读",
        page_text=cover,
        page_index=0,
    )
    assert not evidence_allowed(
        block_type="body",
        text="Human and Machine Learning",
        page_text="Human and Machine Learning\nParticipants were 96 children.",
        page_index=1,
    )
    assert evidence_allowed(
        block_type="body",
        text="Participants were 96 children.",
        page_text="Human and Machine Learning\nParticipants were 96 children.",
        page_index=1,
    )
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_filters.py -q`

Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.page_filters'`。

- [ ] **Step 3: 写页面/块过滤模块**

Create `server/app/services/page_filters.py`:

```python
"""Page- and block-level filters for evidence selection (FIDELITY37)."""

from __future__ import annotations

import re

COVER_MARKERS = (
    "引用本文",
    "在线阅读",
    "您可能感兴趣",
    "related articles",
    "download citation",
    "journal homepage",
)

NON_EVIDENCE_BLOCK_TYPES = frozenset(
    {
        "title",
        "heading",
        "header",
        "footer",
        "page_number",
        "reference",
        "figure_caption",
        "figure_footnote",
        "table_caption",
        "table_footnote",
        "footnote",
    }
)

_SECTION_HEADING_WORDS = frozenset(
    {
        "abstract",
        "introduction",
        "background",
        "related work",
        "literature review",
        "methods",
        "method",
        "methodology",
        "materials and methods",
        "materials & methods",
        "experimental setup",
        "study design",
        "participants",
        "procedure",
        "measures",
        "data collection",
        "data analysis",
        "results",
        "result",
        "discussion",
        "conclusion",
        "conclusions",
        "limitations",
        "limitations and future work",
        "future work",
        "acknowledgements",
        "acknowledgments",
        "references",
        "appendix",
        "supplementary materials",
        "keywords",
        "summary",
    }
)
_SECTION_HEADING_ZH = frozenset(
    {
        "摘要",
        "引言",
        "前言",
        "绪论",
        "相关工作",
        "文献综述",
        "方法",
        "研究方法",
        "实验",
        "实验设计",
        "结果",
        "结果与分析",
        "分析",
        "讨论",
        "结论",
        "结语",
        "局限",
        "局限与展望",
        "不足",
        "展望",
        "致谢",
        "参考文献",
        "附录",
    }
)
_NUMBER_PREFIX = re.compile(
    r"^(?:\d+(?:\.\d+)*(?:[.)]\s*|\s+)|[IVXLC]+[.)]\s*|[A-Za-z]\)\s*|[（(][一二三四五六七八九十]+[)）]\s*)",
    re.I,
)
_TRAILING = re.compile(r"[.。:：—-]+\s*$")


def _normalise(text: str) -> str:
    return " ".join((text or "").split())


def cover_page(text: str) -> bool:
    """A journal cover/masthead page: no abstract and at least two markers."""
    lowered = _normalise(text).lower()
    if not lowered:
        return False
    if "摘要" in lowered or "abstract" in lowered:
        return False
    return sum(1 for marker in COVER_MARKERS if marker in lowered) >= 2


def title_like(text: str) -> bool:
    """True only for an explicit section heading, never a length guess."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    remainder = _TRAILING.sub("", stripped)
    if not remainder:
        return False
    remainder = _NUMBER_PREFIX.sub("", remainder).strip()
    if not remainder:
        return False
    lowered = remainder.lower()
    return lowered in _SECTION_HEADING_WORDS or remainder in _SECTION_HEADING_ZH


def usable_evidence(block_type: str | None, text: str) -> bool:
    if block_type in NON_EVIDENCE_BLOCK_TYPES:
        return False
    if title_like(text):
        return False
    compact = _normalise(text)
    # A short label without a sentence end or a number is a running header or
    # a label, not a fact. "N = 87 participants" and "42.5" stay evidence.
    if len(compact) < 48 and not re.search(r"[。！？!?]", compact) and not re.search(r"\d", compact):
        return False
    return True


def running_furniture(text: str, page_text: str) -> bool:
    text_norm = _normalise(text)
    page_norm = _normalise(page_text)
    return (
        bool(text_norm)
        and len(text_norm) <= 120
        and not re.search(r"[。！？!?]", text_norm)
        and page_norm.startswith(text_norm)
    )


def evidence_allowed(
    *,
    block_type: str | None,
    text: str,
    page_text: str,
    page_index: int,
) -> bool:
    if page_index == 0 and cover_page(page_text):
        return False
    if not usable_evidence(block_type, text):
        return False
    if running_furniture(text, page_text):
        return False
    return True
```

- [ ] **Step 4: 修改 `candidates_for_document`**

将 `retrieval.py` 的查询改为同时取 `Page`：

```python
from ..models import Block, Document, Evidence, Page
from .page_filters import evidence_allowed

def candidates_for_document(session: Session, project_id: str, document_id: str, limit: int = 12) -> list[Evidence]:
    rows = session.execute(
        select(Evidence, Block, Page)
        .join(Block, Evidence.block_id == Block.id)
        .join(Page, Page.id == Evidence.page_id)
        .join(Document, Document.id == Evidence.document_id)
        .where(
            Evidence.project_id == project_id,
            Evidence.document_id == document_id,
            Evidence.state == "active",
            Block.indexed.is_(True),
            Document.project_id == project_id,
            Document.deleted_at.is_(None),
        )
        .order_by(Evidence.page_index, Evidence.char_start)
    ).all()
    if not rows:
        return []
    kept: list[tuple[Evidence, Block]] = []
    for evidence, block, page in rows:
        if not evidence_allowed(
            block_type=block.block_type,
            text=block.text or "",
            page_text=page.text or "",
            page_index=evidence.page_index,
        ):
            continue
        kept.append((evidence, block))
    buckets: dict[str, list[Evidence]] = {}
    for evidence, block in kept:
        buckets.setdefault(block.section or "body", []).append(evidence)
    priority = ["abstract", "introduction", "methods", "results", "discussion", "conclusion", "limitation", "body"]
    selected: list[Evidence] = []
    seen: set[str] = set()
    while len(selected) < limit:
        progressed = False
        for section in priority:
            bucket = buckets.get(section, [])
            if not bucket:
                continue
            candidate = bucket.pop(0)
            if candidate.id in seen:
                continue
            seen.add(candidate.id)
            selected.append(candidate)
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:
            break
    return selected
```

- [ ] **Step 5: 写候选选择 DB 测试**

Create `server/tests/test_evidence_selection.py`:

```python
from __future__ import annotations

import pathlib

from app.config import Settings
from app.db import Database
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services.retrieval import candidates_for_document


def test_cover_page_evidence_is_not_a_candidate(tmp_path: pathlib.Path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_cand", name="候选", research_direction="反馈"))
        session.flush()
        session.add(
            Document(
                id="doc_cand",
                project_id="prj_cand",
                paper_no="P3",
                title="中文期刊",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=2,
                status="ready",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_cand", document_id="doc_cand", status="succeeded"))
        session.flush()
        cover = Page(
            id="pg_cover",
            document_id="doc_cand",
            parse_run_id="pr_cand",
            pdf_page_index=0,
            text="引用本文：张三. DOI: 10.1234/abc. 在线阅读 您可能感兴趣的其他文章",
        )
        body = Page(
            id="pg_body",
            document_id="doc_cand",
            parse_run_id="pr_cand",
            pdf_page_index=1,
            text="摘要：本研究共有 96 名儿童参与，结果显示反馈显著改善学习。",
        )
        session.add_all([cover, body])
        session.flush()
        cover_block = Block(
            id="blk_cover",
            document_id="doc_cand",
            page_id="pg_cover",
            page_index=0,
            block_no=0,
            reading_order=0,
            kind="text",
            section=None,
            indexed=True,
            text="引用本文 DOI 在线阅读 您可能感兴趣的其他文章",
        )
        body_block = Block(
            id="blk_body",
            document_id="doc_cand",
            page_id="pg_body",
            page_index=1,
            block_no=0,
            reading_order=0,
            kind="text",
            section="abstract",
            indexed=True,
            text="本研究共有 96 名儿童参与，结果显示反馈显著改善学习。",
        )
        session.add_all([cover_block, body_block])
        session.flush()
        for evidence_id, block in (("ev_cover", cover_block), ("ev_body", body_block)):
            session.add(
                Evidence(
                    id=evidence_id,
                    project_id="prj_cand",
                    document_id="doc_cand",
                    block_id=block.id,
                    page_id=block.page_id,
                    page_index=block.page_index,
                    quote_raw=block.text,
                    quote_norm=block.text.lower(),
                    quote_hash=evidence_id,
                    bbox_json=[0.1, 0.1, 0.9, 0.2],
                    char_start=0,
                    char_end=len(block.text),
                    parser_version="4.2.3-adapter-6",
                    state="active",
                    confidence="high",
                )
            )
        session.commit()
        selected = candidates_for_document(session, "prj_cand", "doc_cand", limit=12)
        assert [evidence.id for evidence in selected] == ["ev_body"]
```

- [ ] **Step 6: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_filters.py tests/test_evidence_selection.py -q`

Expected: PASS。

- [ ] **Step 7: 提交**

```bash
git add server/app/services/page_filters.py server/app/services/retrieval.py server/tests/test_page_filters.py server/tests/test_evidence_selection.py
git commit -m "fix(fidelity37): exclude cover pages and furniture from evidence candidates"
```

### Task 8：聊天与负向检索共用同一证据过滤

**Files:**
- Modify: `server/app/services/retrieval.py:85-164, 206-232`
- Modify: `server/app/services/retrieval_candidates.py:110-160`（`EvidenceContext` 与 `load_evidence_context` 在这里）
- Test: `server/tests/test_chat_evidence_filter.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_chat_evidence_filter.py`:

```python
from __future__ import annotations

import pathlib

from app.config import Settings
from app.db import Database
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services.retrieval import search


def test_search_skips_cover_page_evidence(tmp_path: pathlib.Path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_search", name="检索", research_direction="反馈"))
        session.flush()
        session.add(
            Document(
                id="doc_search",
                project_id="prj_search",
                paper_no="P3",
                title="中文期刊",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=2,
                status="ready",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_search", document_id="doc_search", status="succeeded"))
        session.flush()
        for page_index, text in (
            (0, "引用本文 DOI 在线阅读 您可能感兴趣的其他文章 反馈"),
            (1, "摘要：本研究共有 96 名儿童参与，反馈显著改善学习。"),
        ):
            page = Page(
                id=f"pg_search_{page_index}",
                document_id="doc_search",
                parse_run_id="pr_search",
                pdf_page_index=page_index,
                text=text,
            )
            session.add(page)
            session.flush()
            block = Block(
                id=f"blk_search_{page_index}",
                document_id="doc_search",
                page_id=page.id,
                page_index=page_index,
                block_no=0,
                reading_order=0,
                kind="text",
                section="abstract" if page_index == 1 else None,
                indexed=True,
                text=text,
            )
            session.add(block)
            session.flush()
            session.add(
                Evidence(
                    id=f"ev_search_{page_index}",
                    project_id="prj_search",
                    document_id="doc_search",
                    block_id=block.id,
                    page_id=page.id,
                    page_index=page_index,
                    quote_raw=text,
                    quote_norm=text.lower(),
                    quote_hash=f"hash-{page_index}",
                    bbox_json=[0.1, 0.1, 0.9, 0.2],
                    char_start=0,
                    char_end=len(text),
                    parser_version="4.2.3-adapter-6",
                    state="active",
                    confidence="high",
                )
            )
        session.commit()
        result = search(session, project_id="prj_search", query="反馈", document_ids=["doc_search"], limit=10)
        assert [item["evidence_id"] for item in result["results"]] == ["ev_search_1"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_evidence_filter.py -q`

Expected: FAIL：封面证据也命中。

- [ ] **Step 3: 扩展 `EvidenceContext` 并过滤**

在 `server/app/services/retrieval_candidates.py` 中给 `EvidenceContext` 增加 `blocks: dict[str, Block]` 和 `page_texts: dict[tuple[str, int], str]`。`load_evidence_context` 在加载 evidence 后：

```python
    block_ids = {evidence.block_id for evidence in evidence_rows.values()}
    blocks = {
        block.id: block
        for block in session.execute(select(Block).where(Block.id.in_(block_ids))).scalars()
    }
    page_ids = {evidence.page_id for evidence in evidence_rows.values()}
    pages = {
        page.id: page
        for page in session.execute(select(Page).where(Page.id.in_(page_ids))).scalars()
    }
    page_texts = {
        (evidence.document_id, evidence.page_index): pages[evidence.page_id].text
        for evidence in evidence_rows.values()
        if evidence.page_id in pages
    }
```

返回时带上 `blocks=blocks, page_texts=page_texts`。

在 `search` 的 `for evidence_id, score in rows:` 循环里，`scored.append` 之前加入：

```python
        block = context.blocks.get(evidence.block_id)
        if block is None:
            continue
        page_text = context.page_texts.get((evidence.document_id, evidence.page_index), "")
        if not evidence_allowed(
            block_type=block.block_type,
            text=block.text or "",
            page_text=page_text,
            page_index=evidence.page_index,
        ):
            continue
```

`retrieval_candidates.py` 顶部导入 `Page`；`retrieval.py` 顶部导入 `evidence_allowed`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_evidence_filter.py tests/test_evidence_selection.py -q`

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add server/app/services/retrieval.py server/tests/test_chat_evidence_filter.py
git commit -m "fix(fidelity37): apply evidence filters to chat and negative checks"
```

### Task 9：数字去粘连与小整数版本号

**Files:**
- Modify: `server/app/services/numeric.py:18-36, 62-111`
- Test: `server/tests/test_numeric_identifiers.py`

- [ ] **Step 1: 写失败测试**

在 `test_numeric_identifiers.py` 追加：

```python
def test_glued_sample_counts_are_recovered() -> None:
    evidence = "datasetswithupto10,000samplesand500features"
    assert verify_numbers("10,000 samples and 500 features were used.", [evidence]).ok


def test_model_version_numbers_are_not_measurements() -> None:
    assert verify_numbers(
        "CatBoost 9 and XGBoost 7 were compared on 10,000 samples.",
        ["CatBoost9 and XGB7 on 10,000 samples"],
    ).ok


def test_real_unsupported_count_is_still_flagged_after_deglue() -> None:
    assert not verify_numbers("999 samples", ["96 samples"]).ok


def test_decimal_effect_size_is_still_checked() -> None:
    assert not verify_numbers("effect size 0.42", ["effect size 0.31"]).ok
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_numeric_identifiers.py -q`

Expected: FAIL：两个新用例被误报。

- [ ] **Step 3: 增加去粘连函数并应用**

在 `NUMBER` 定义之后加入：

```python
_GLUED_UNIT = (
    r"(?:samples?|features?|participants?|subjects?|children|students?|years?|points?|"
    r"images?|classes?|groups?|conditions?|trials?|sites?|items?)"
)


def _deglue_measurements(text: str) -> str:
    """Insert spaces only around measurement numbers glued to prose/units.

    ``10,000samples`` -> ``10,000 samples``; ``to10,000`` -> ``to 10,000``.
    Model names such as ``CatBoost9``/``XGB7`` have no unit suffix and no
    thousands separator, so they stay opaque.
    """
    text = re.sub(rf"(?<=\d)(?={_GLUED_UNIT}\b)", " ", text)
    text = re.sub(r"(?<=[A-Za-z])(?=\d{1,3}(?:,\d{3})+(?![0-9]))", " ", text)
    text = re.sub(rf"(?<=[A-Za-z])(?=\d+(?={_GLUED_UNIT}\b))", " ", text)
    return text
```

在 `_values` 开头 `values: list...` 之前加：

```python
    text = _deglue_measurements(text)
```

在 `verify_numbers` 开头 `evidence_values = ...` 之前加：

```python
    text = _deglue_measurements(text)
```

- [ ] **Step 4: 修改 `_critical`**

```python
def _critical(value: float, unit: str, context: str) -> bool:
    if unit in CRITICAL_UNITS:
        return True
    if float(value).is_integer():
        # Model version labels (CatBoost 9, XGBoost 7) are short integers
        # without a unit; only integers >= 10 are treated as measurements.
        return value >= 10
    return bool(MEASURE_CONTEXT.search(context))
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_numeric_identifiers.py tests/test_quality_retrieval_chat.py -q`

Expected: PASS；`999 samples` 仍失败，`0.42` 仍失败。

- [ ] **Step 6: 提交**

```bash
git add server/app/services/numeric.py server/tests/test_numeric_identifiers.py
git commit -m "fix(fidelity37): recover glued measurements without flagging model versions"
```

### Task 10：干净 not_reported 不再标 needs_review

**Files:**
- Modify: `server/app/services/paper_cards.py:364-372, 1725-1745, 1780-1800`
- Test: `server/tests/test_review_status_filters.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_review_status_filters.py`:

```python
from app.services.paper_cards import _item_needs_review


def test_clean_not_reported_does_not_need_review() -> None:
    assert not _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported"}, [])


def test_not_reported_conflict_still_needs_review() -> None:
    assert _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported_conflict"}, [])


def test_unverified_still_needs_review() -> None:
    assert _item_needs_review({"text": "样本量较大。", "statement_type": "unverified"}, [])


def test_direct_without_evidence_still_needs_review() -> None:
    assert _item_needs_review({"text": "样本为 96 人。", "statement_type": "direct"}, [])


def test_blank_text_with_evidence_needs_review() -> None:
    assert _item_needs_review({"text": "", "statement_type": "direct"}, ["ev_1"])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_review_status_filters.py -q`

Expected: FAIL，干净 `not_reported` 返回 True。

- [ ] **Step 3: 修改谓词**

```python
def _item_needs_review(item: dict[str, Any], evidence_ids: list[str]) -> bool:
    statement_type = item.get("statement_type", "direct")
    if item.get("verification_note") or statement_type in ("unverified", "not_reported_conflict"):
        return True
    if statement_type == "not_reported":
        # not_reported deliberately carries no evidence; the negative check,
        # not the absence of links, decides whether it becomes a conflict.
        return False
    text = item.get("text")
    blank_text = isinstance(text, str) and not text.strip()
    return not evidence_ids or (blank_text and bool(evidence_ids))
```

- [ ] **Step 4: 字段/模板 claim 使用 not_reported 状态**

在 `_store_field_claims` 和 `_store_template_field_claims` 中，把：

```python
                status="needs_review" if needs_review else "ok",
```

改为：

```python
                status=(
                    "needs_review"
                    if needs_review
                    else ("not_reported" if statement_type == "not_reported" else "ok")
                ),
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_review_status_filters.py tests/test_quality_cards.py -q`

Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add server/app/services/paper_cards.py server/tests/test_review_status_filters.py
git commit -m "fix(fidelity37): keep clean not_reported claims out of needs_review"
```

### Task 11：模型说明与确定性检查分离

**Files:**
- Modify: `server/app/services/chat.py:1075-1155`
- Test: `server/tests/test_chat_verification_split.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_chat_verification_split.py`:

```python
from types import SimpleNamespace

from app.services.chat import _citation_block


def test_model_note_and_numeric_check_are_separate() -> None:
    evidence = SimpleNamespace(quote_raw="Participants were 96 children.")
    block = _citation_block("样本为 999 名儿童。", ["ev_1"], {"ev_1": evidence}, "模型不确定样本量")
    assert block["verification"]["model_note"] == "模型不确定样本量"
    assert [check["kind"] for check in block["verification"]["checks"]] == ["numeric"]
    assert block["citation_state"] == "unverified"
    assert not block["text"].startswith("（待核验")


def test_clean_citation_has_no_checks_or_note() -> None:
    evidence = SimpleNamespace(quote_raw="Participants were 96 children.")
    block = _citation_block("样本为 96 名儿童。", ["ev_1"], {"ev_1": evidence})
    assert block["verification"] == {"model_note": None, "checks": []}
    assert block["citation_state"] == "verified"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_verification_split.py -q`

Expected: FAIL，`verification` 字段不存在。

- [ ] **Step 3: 修改 `_citation_block`**

```python
def _citation_block(text, evidence_ids, evidence_rows, verification_note=None):
    quotes = [evidence_rows[item].quote_raw for item in evidence_ids]
    claim = re.sub(r"^ {0,3}\d{1,9}[.)][ \t]+", "", text, flags=re.M)
    claim = re.sub(r"^(?:\*\*P\d+\*\*|P\d+)[ \t]*[:：][ \t]*", "", claim, flags=re.I | re.M)
    numbers = verify_numbers(claim, quotes)
    direction_warning = citation_direction_warning(claim, quotes)
    checks = []
    if direction_warning:
        checks.append({"kind": "direction", "detail": direction_warning})
    if not numbers.ok:
        checks.append({"kind": "numeric", "detail": rationale(numbers)})
    model_note = (verification_note or "").strip() or None
    note = "；".join(
        dict.fromkeys(value for value in [model_note, *(check["detail"] for check in checks)] if value)
    ) or None
    return {
        "type": "citation",
        "text": text,
        "evidence_ids": evidence_ids,
        "citation_state": "unverified" if note else "verified",
        "verification": {"model_note": model_note, "checks": checks},
        "verification_note": note,
    }
```

- [ ] **Step 4: 去掉正文前缀并去重说明**

在 `_build_answer_content` 中删除：

```python
            block["text"] = f"（待核验：{note}）{text}"
```

保留 `verification_notes.append(note)`；函数返回前改成：

```python
        "verification_notes": list(dict.fromkeys(verification_notes)),
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_verification_split.py tests/test_model01_chat_output.py -q`

Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add server/app/services/chat.py server/tests/test_chat_verification_split.py
git commit -m "fix(fidelity37): separate model notes from deterministic citation checks"
```

### Task 12：统一状态标签 UI

**Files:**
- Create: `apps/web/src/features/status/StatusBadge.tsx`
- Modify: `apps/web/src/features/papers/OverviewPage.tsx:365-380`
- Modify: `apps/web/src/features/chat/Thread.tsx:145-170`
- Test: `apps/web/tests/status-badges.test.tsx`

- [ ] **Step 1: 写失败测试**

Create `apps/web/tests/status-badges.test.tsx`:

```tsx
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatusBadge } from "../src/features/status/StatusBadge";

describe("状态标签", () => {
  it("needs_review 显示待核验并给出原因", () => {
    render(<StatusBadge kind="needs_review" detail="引用原文中未找到可对应的数值 999" />);
    expect(screen.getByText("待核验")).toBeInTheDocument();
    expect(screen.getByTitle(/999/)).toBeInTheDocument();
  });

  it("clean not_reported 显示否定检索标签", () => {
    render(<StatusBadge kind="not_reported" />);
    expect(screen.getByText("未报告（已做否定检索）")).toBeInTheDocument();
  });

  it("自动检查通过不写成人工已验证", () => {
    render(<StatusBadge kind="checks_passed" />);
    expect(screen.getByText("自动检查通过（非人工）")).toBeInTheDocument();
    expect(screen.queryByText("已验证")).toBeNull();
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/status-badges.test.tsx`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写状态组件**

Create `apps/web/src/features/status/StatusBadge.tsx`:

```tsx
const LABELS = {
  needs_review: { text: "待核验", tone: "danger", title: "确定性检查失败或证据冲突" },
  not_reported: { text: "未报告（已做否定检索）", tone: "warn", title: "论文明确未报告该维度" },
  not_reported_conflict: { text: "待核验（否定检索命中）", tone: "danger", title: "模型称未报告，但正文检索到证据" },
  checks_passed: { text: "自动检查通过（非人工）", tone: "ok", title: "数字与方向检查通过，不代表人工确认" },
} as const;

export type StatusKind = keyof typeof LABELS;

export function StatusBadge({ kind, detail }: { kind: StatusKind; detail?: string | null }) {
  const spec = LABELS[kind];
  const title = detail ? `${spec.title}：${detail}` : spec.title;
  return (
    <span className={`badge badge-${spec.tone}`} title={title} data-status={kind}>
      {spec.text}
    </span>
  );
}
```

- [ ] **Step 4: 接入总览与聊天**

在两个文件顶部加入：

```tsx
import { StatusBadge } from "../status/StatusBadge";
```

`OverviewPage.tsx` 的摘要行把两个内联 `badge` 替换为：

```tsx
                      {sentence.status === "needs_review" ? (
                        <StatusBadge kind="needs_review" detail={detail.data.card?.summary_sentences[index]?.verification_note} />
                      ) : sentence.statement_type === "not_reported" ? (
                        <StatusBadge kind="not_reported" />
                      ) : null}
```

`Thread.tsx` 的 citation 块把“待核验”badge 替换为：

```tsx
                  {block.citation_state === "unverified" ? (
                    <StatusBadge kind="needs_review" detail={block.verification_note} />
                  ) : null}
```

并在 citation 块下方按 `block.verification` 渲染检查标签（数字/方向），不再把 note 塞进正文：

```tsx
                {block.verification?.model_note ? (
                  <span className="tiny muted">模型自述：{block.verification.model_note}</span>
                ) : null}
                {(block.verification?.checks ?? []).map((check) => (
                  <span key={check.kind} className="badge badge-warn" title={check.detail}>
                    {check.kind === "numeric" ? "数字未对上" : "方向冲突"}
                  </span>
                ))}
```

- [ ] **Step 5: 运行测试确认通过**

Run: `corepack pnpm --dir apps/web exec vitest run tests/status-badges.test.tsx tests/stream08-thread.test.tsx`

Expected: PASS；如类型缺 `verification`，在 `apps/web/src/api/types.ts` 的 citation block 类型补：

```ts
    verification?: { model_note?: string | null; checks?: Array<{ kind: "numeric" | "direction"; detail: string }> };
```

- [ ] **Step 6: 提交**

```bash
git add apps/web/src/features/status/StatusBadge.tsx apps/web/src/features/papers/OverviewPage.tsx apps/web/src/features/chat/Thread.tsx apps/web/src/api/types.ts apps/web/tests/status-badges.test.tsx
git commit -m "feat(fidelity37): unify evidence status labels"
```

---

## Phase 2：原文优先阅读器

### Task 13：页面证据 payload 增加 block_id

**Files:**
- Modify: `server/app/services/documents_query.py:304-306`
- Modify: `apps/web/src/api/types.ts:337-355`
- Test: `server/tests/test_page_payload_block_id.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_page_payload_block_id.py`:

```python
from __future__ import annotations

import pathlib

from app.config import Settings
from app.db import Database
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services.documents_query import page_payload


def test_page_payload_exposes_evidence_block_id(tmp_path: pathlib.Path) -> None:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_payload", name="页面", research_direction="反馈"))
        session.flush()
        session.add(
            Document(
                id="doc_payload",
                project_id="prj_payload",
                paper_no="P1",
                title="页面",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=1,
                status="ready",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_payload", document_id="doc_payload", status="succeeded"))
        session.flush()
        session.add(
            Page(
                id="pg_payload",
                document_id="doc_payload",
                parse_run_id="pr_payload",
                pdf_page_index=0,
                width=600,
                height=800,
                text="Participants were 96 children.",
            )
        )
        session.flush()
        session.add(
            Block(
                id="blk_payload",
                document_id="doc_payload",
                page_id="pg_payload",
                page_index=0,
                block_no=0,
                reading_order=0,
                kind="text",
                section="methods",
                indexed=True,
                text="Participants were 96 children.",
            )
        )
        session.flush()
        session.add(
            Evidence(
                id="ev_payload",
                project_id="prj_payload",
                document_id="doc_payload",
                block_id="blk_payload",
                page_id="pg_payload",
                page_index=0,
                quote_raw="Participants were 96 children.",
                quote_norm="participants were 96 children.",
                quote_hash="hash-ev",
                bbox_json=[0.1, 0.1, 0.9, 0.2],
                char_start=0,
                char_end=32,
                parser_version="4.2.3-adapter-6",
                state="active",
                confidence="high",
            )
        )
        session.commit()
        payload = page_payload(session, "doc_payload", 0)
        assert payload["evidence"][0]["block_id"] == "blk_payload"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_payload_block_id.py -q`

Expected: FAIL，`KeyError: 'block_id'`。

- [ ] **Step 3: 增加字段**

`documents_query.py` 的 evidence 列表：

```python
        "evidence": [
            {
                "id": e.id,
                "block_id": e.block_id,
                "bbox": e.bbox_json,
                "quote": e.quote_raw,
                "state": e.state,
            }
            for e in evidence
        ],
```

`apps/web/src/api/types.ts` 的 `PagePayload.evidence`：

```ts
  evidence: Array<{ id: string; block_id?: string | null; bbox: number[]; quote: string; state: string }>;
```

- [ ] **Step 4: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_payload_block_id.py tests/test_parse_migration.py -q`

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add server/app/services/documents_query.py apps/web/src/api/types.ts server/tests/test_page_payload_block_id.py
git commit -m "feat(fidelity37): expose evidence block ids to the reader"
```

### Task 14：PDF 文档加载与原生文本层

**Files:**
- Create: `apps/web/src/features/pdf/usePdfDocument.ts`
- Create: `apps/web/src/features/pdf/pdfTextLayer.ts`
- Test: `apps/web/tests/pdf-text-layer.test.ts`

- [ ] **Step 1: 写失败测试**

Create `apps/web/tests/pdf-text-layer.test.ts`:

```ts
import { describe, expect, it, vi } from "vitest";
import { renderTextLayer } from "../src/features/pdf/pdfTextLayer";

describe("pdfTextLayer", () => {
  it("sets the CSS scale factor and renders the native text layer", async () => {
    const container = document.createElement("div");
    const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
    const viewport = { scale: 2, width: 1224, height: 1584 };

    const handle = await renderTextLayer(
      { TextLayer } as never,
      page as never,
      container,
      viewport as never,
    );

    expect(container.style.getPropertyValue("--scale-factor")).toBe("2");
    expect(TextLayer).toHaveBeenCalledWith({
      textContentSource: { items: [] },
      container,
      viewport,
    });
    expect(layer.render).toHaveBeenCalledTimes(1);
    handle.cancel();
    expect(layer.cancel).toHaveBeenCalledTimes(1);
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/pdf-text-layer.test.ts`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `pdfTextLayer.ts`**

```ts
import type { PDFPageProxy, PageViewport } from "pdfjs-dist";

export interface TextLayerHandle {
  cancel: () => void;
}

export async function renderTextLayer(
  pdfjs: typeof import("pdfjs-dist"),
  page: PDFPageProxy,
  container: HTMLElement,
  viewport: PageViewport,
): Promise<TextLayerHandle> {
  container.replaceChildren();
  container.style.setProperty("--scale-factor", String(viewport.scale));
  container.style.width = `${viewport.width}px`;
  container.style.height = `${viewport.height}px`;
  const textContent = await page.getTextContent();
  const layer = new pdfjs.TextLayer({
    textContentSource: textContent,
    container,
    viewport,
  });
  await layer.render();
  return { cancel: () => layer.cancel() };
}
```

- [ ] **Step 4: 写 `usePdfDocument.ts`**

```ts
import { useEffect, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { apiUrl, authHeaders } from "../../api/runtime";
import { buildPdfDocumentOptions, describePdfLoadError } from "./pdfDocument";

export interface PdfDocumentState {
  doc: PDFDocumentProxy | null;
  error: string | null;
  retryToken: number;
  retry: () => void;
}

export function usePdfDocument(paperId: string): PdfDocumentState {
  const [doc, setDoc] = useState<PDFDocumentProxy | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let loaded: PDFDocumentProxy | null = null;
    setDoc(null);
    setError(null);
    (async () => {
      try {
        const pdfjs = await import("pdfjs-dist");
        const workerUrl = (await import("pdfjs-dist/build/pdf.worker.min.mjs?url")).default;
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
        const options = buildPdfDocumentOptions(
          apiUrl(`/api/v1/documents/${paperId}/file`),
          authHeaders(),
        );
        loaded = await pdfjs.getDocument(options).promise;
        if (cancelled) {
          await loaded.destroy();
          return;
        }
        setDoc(loaded);
      } catch (cause) {
        if (!cancelled) setError(describePdfLoadError(cause));
      }
    })();
    return () => {
      cancelled = true;
      if (loaded) void loaded.destroy();
    };
  }, [paperId, retryToken]);

  return { doc, error, retryToken, retry: () => setRetryToken((value) => value + 1) };
}
```

- [ ] **Step 5: 运行测试与类型检查**

Run: `corepack pnpm --dir apps/web exec vitest run tests/pdf-text-layer.test.ts && corepack pnpm --dir apps/web typecheck`

Expected: PASS；`TextLayer` 由 pdfjs-dist 4.10.38 类型导出，无新依赖。

- [ ] **Step 6: 提交**

```bash
git add apps/web/src/features/pdf/usePdfDocument.ts apps/web/src/features/pdf/pdfTextLayer.ts apps/web/tests/pdf-text-layer.test.ts
git commit -m "feat(fidelity37): render the native pdf.js text layer"
```

### Task 15：证据绑定：block_id 优先，quote/bbox 兜底

**Files:**
- Create: `apps/web/src/features/pdf/evidenceBinding.ts`
- Test: `apps/web/tests/original-evidence.test.ts`

- [ ] **Step 1: 写失败测试**

Create `apps/web/tests/original-evidence.test.ts`:

```ts
import { describe, expect, it } from "vitest";
import type { PagePayload } from "../src/api/types";
import { evidenceBlockId, evidenceHitsForRects, evidenceMapForBlocks } from "../src/features/pdf/evidenceBinding";

const blocks = [
  { id: "blk_a", text: "Shared running header", bbox: [0.1, 0.05, 0.9, 0.08] },
  { id: "blk_b", text: "Shared running header", bbox: [0.1, 0.2, 0.9, 0.23] },
];

describe("evidenceBinding", () => {
  it("prefers the persisted block_id over a duplicate quote", () => {
    const evidence = { id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "Shared running header" };
    expect(evidenceBlockId(evidence, blocks)).toBe("blk_b");
  });

  it("falls back to a unique normalized quote, then bbox", () => {
    const quoteOnly = { id: "ev_q", bbox: [0.1, 0.2, 0.9, 0.23], quote: "shared   running header" };
    expect(evidenceBlockId(quoteOnly, [blocks[1]])).toBe("blk_b");
    const bboxOnly = { id: "ev_x", bbox: [0.1, 0.201, 0.89, 0.229], quote: "different text" };
    expect(evidenceBlockId(bboxOnly, blocks)).toBe("blk_b");
  });

  it("returns every evidence whose bbox intersects the selection", () => {
    const page = {
      width: 600,
      height: 800,
      evidence: [
        { id: "ev_top", block_id: "blk_a", bbox: [0.1, 0.05, 0.9, 0.08], quote: "top" },
        { id: "ev_bottom", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "bottom" },
      ],
    } as PagePayload;
    const pageRect = { left: 0, top: 0, width: 600, height: 800 };
    const hits = evidenceHitsForRects(pageRect, [{ left: 50, top: 30, right: 550, bottom: 200 }], page.evidence);
    expect(hits.map((hit) => hit.evidenceId)).toEqual(["ev_top", "ev_bottom"]);
  });

  it("builds a single evidence id map for the reflow view", () => {
    const page = {
      evidence: [{ id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "x" }],
    } as PagePayload;
    expect(evidenceMapForBlocks(page, blocks).get("blk_b")).toBe("ev_b");
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-evidence.test.ts`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `evidenceBinding.ts`**

```ts
import type { PagePayload } from "../../api/types";

export interface RectLike {
  left: number;
  top: number;
  right?: number;
  bottom?: number;
  width?: number;
  height?: number;
}

export interface EvidenceHit {
  evidenceId: string;
  blockId: string | null;
  bbox: number[];
  overlap: number;
}

function normaliseQuote(text: string): string {
  return text.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
}

function rectOf(rect: RectLike) {
  const right = rect.right ?? rect.left + (rect.width ?? 0);
  const bottom = rect.bottom ?? rect.top + (rect.height ?? 0);
  return { left: rect.left, top: rect.top, right, bottom };
}

function overlapArea(a: ReturnType<typeof rectOf>, b: ReturnType<typeof rectOf>): number {
  const width = Math.min(a.right, b.right) - Math.max(a.left, b.left);
  const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
  return width > 0 && height > 0 ? width * height : 0;
}

export function evidenceBlockId(
  evidence: { block_id?: string | null; bbox: number[]; quote: string },
  blocks: Array<{ id: string; text: string; bbox: number[] }>,
): string | null {
  if (evidence.block_id) return evidence.block_id;
  const quote = normaliseQuote(evidence.quote);
  const exact = blocks.filter((block) => normaliseQuote(block.text) === quote);
  if (exact.length === 1) return exact[0].id;
  const [x0, y0, x1, y1] = evidence.bbox;
  const centerX = (x0 + x1) / 2;
  const centerY = (y0 + y1) / 2;
  const containing = blocks.filter(
    (block) =>
      centerX >= block.bbox[0] &&
      centerX <= block.bbox[2] &&
      centerY >= block.bbox[1] &&
      centerY <= block.bbox[3],
  );
  return containing.length === 1 ? containing[0].id : null;
}

export function evidenceHitsForRects(
  pageRect: RectLike,
  rects: RectLike[],
  evidence: PagePayload["evidence"],
): EvidenceHit[] {
  const page = rectOf(pageRect);
  const width = page.right - page.left;
  const height = page.bottom - page.top;
  if (width <= 0 || height <= 0) return [];
  return evidence
    .map((item) => {
      const [x0, y0, x1, y1] = item.bbox;
      const box = rectOf({
        left: page.left + x0 * width,
        top: page.top + y0 * height,
        right: page.left + x1 * width,
        bottom: page.top + y1 * height,
      });
      const overlap = rects.reduce((sum, rect) => sum + overlapArea(rectOf(rect), box), 0);
      return {
        evidenceId: item.id,
        blockId: item.block_id ?? null,
        bbox: item.bbox,
        overlap,
      };
    })
    .filter((hit) => hit.overlap > 0)
    .sort((left, right) => right.overlap - left.overlap);
}

export function evidenceMapForBlocks(
  page: PagePayload,
  blocks: Array<{ id: string; text: string; bbox: number[] }>,
): Map<string, string> {
  const map = new Map<string, string>();
  for (const evidence of page.evidence) {
    const blockId = evidenceBlockId(evidence, blocks);
    if (blockId && !map.has(blockId)) map.set(blockId, evidence.id);
  }
  return map;
}
```

- [ ] **Step 4: 运行测试确认通过**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-evidence.test.ts`

Expected: PASS（4 passed）。

- [ ] **Step 5: 提交**

```bash
git add apps/web/src/features/pdf/evidenceBinding.ts apps/web/tests/original-evidence.test.ts
git commit -m "feat(fidelity37): bind evidence by block id, quote and bbox"
```

### Task 16：原文连续页视图

**Files:**
- Create: `apps/web/src/features/pdf/OriginalPdfViewer.tsx`
- Test: `apps/web/tests/original-viewer.test.tsx`

- [ ] **Step 1: 写失败测试**

Create `apps/web/tests/original-viewer.test.tsx`:

```tsx
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { PagePayload } from "../src/api/types";
import { OriginalPdfViewer } from "../src/features/pdf/OriginalPdfViewer";

const renderTask = { promise: Promise.resolve(), cancel: vi.fn() };
const textLayer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
const page = {
  getViewport: vi.fn(({ scale }: { scale: number }) => ({
    scale,
    width: 600 * scale,
    height: 800 * scale,
    rotation: 0,
  })),
  render: vi.fn(() => renderTask),
  getTextContent: vi.fn().mockResolvedValue({ items: [] }),
};
const doc = { getPage: vi.fn().mockResolvedValue(page) };

vi.mock("pdfjs-dist", () => ({
  TextLayer: vi.fn(() => textLayer),
}));

vi.mock("../src/features/pdf/pdfTextLayer", () => ({
  renderTextLayer: vi.fn().mockResolvedValue({ cancel: vi.fn() }),
}));

const PAGES = new Map<number, PagePayload>([
  [
    0,
    {
      page_index: 0,
      width: 600,
      height: 800,
      rotation: 0,
      text: "Participants were 96 children.",
      text_source: "mineru_native",
      blocks: [],
      evidence: [{ id: "ev_0", block_id: "blk_0", bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants", state: "active" }],
    },
  ],
]);

describe("OriginalPdfViewer", () => {
  it("renders an original page canvas and evidence layer", async () => {
    render(
      <OriginalPdfViewer
        doc={doc as never}
        pageCount={1}
        pageIndex={0}
        zoom={1}
        pages={PAGES}
        focusEvidence="ev_0"
        scrollTo={{ index: 0, token: 0 }}
        onPageChange={vi.fn()}
        onSelection={vi.fn()}
      />,
    );
    await waitFor(() => expect(doc.getPage).toHaveBeenCalledWith(1));
    expect(document.querySelector('[data-page-index="0"] canvas')).not.toBeNull();
    expect(await screen.findByTestId("evidence-highlight")).toBeInTheDocument();
  });

  it("re-renders at a larger CSS width when zoom changes", async () => {
    const { rerender } = render(
      <OriginalPdfViewer
        doc={doc as never}
        pageCount={1}
        pageIndex={0}
        zoom={1}
        pages={PAGES}
        focusEvidence={null}
        scrollTo={{ index: 0, token: 0 }}
        onPageChange={vi.fn()}
        onSelection={vi.fn()}
      />,
    );
    await waitFor(() => expect(document.querySelector("canvas")).not.toBeNull());
    const first = document.querySelector<HTMLCanvasElement>("canvas")!;
    expect(first.style.width).toBe("600px");
    rerender(
      <OriginalPdfViewer
        doc={doc as never}
        pageCount={1}
        pageIndex={0}
        zoom={2}
        pages={PAGES}
        focusEvidence={null}
        scrollTo={{ index: 0, token: 0 }}
        onPageChange={vi.fn()}
        onSelection={vi.fn()}
      />,
    );
    await waitFor(() => expect(document.querySelector<HTMLCanvasElement>("canvas")!.style.width).toBe("1200px"));
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-viewer.test.tsx`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `OriginalPdfViewer.tsx`**

```tsx
import { useEffect, useRef } from "react";
import type { PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import type { PagePayload } from "../../api/types";
import { evidenceHitsForRects } from "./evidenceBinding";
import { renderTextLayer, type TextLayerHandle } from "./pdfTextLayer";

const RENDER_RADIUS = 2;

export interface ReaderSelection {
  text: string;
  pageIndex: number;
  evidenceIds: string[];
  blockId: string | null;
}

interface PageLayerProps {
  doc: PDFDocumentProxy;
  pageNumber: number;
  zoom: number;
  payload: PagePayload | undefined;
  focusEvidence: string | null;
  active: boolean;
}

function PageLayer({ doc, pageNumber, zoom, payload, focusEvidence, active }: PageLayerProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const textRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let cancelled = false;
    let renderTask: RenderTask | null = null;
    let textLayer: TextLayerHandle | null = null;
    (async () => {
      const page = await doc.getPage(pageNumber);
      if (cancelled) return;
      const viewport = page.getViewport({ scale: zoom });
      const canvas = canvasRef.current;
      const context = canvas?.getContext("2d");
      if (!canvas || !context) return;
      const ratio = window.devicePixelRatio || 1;
      canvas.width = Math.floor(viewport.width * ratio);
      canvas.height = Math.floor(viewport.height * ratio);
      canvas.style.width = `${viewport.width}px`;
      canvas.style.height = `${viewport.height}px`;
      renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0],
      });
      await renderTask.promise;
      if (cancelled || !textRef.current) return;
      const pdfjs = await import("pdfjs-dist");
      textLayer = await renderTextLayer(pdfjs, page, textRef.current, viewport);
    })().catch(() => undefined);
    return () => {
      cancelled = true;
      renderTask?.cancel();
      textLayer?.cancel();
    };
  }, [doc, pageNumber, zoom]);

  const evidence = payload?.evidence ?? [];
  return (
    <div
      className="pdf-page"
      data-page-index={pageNumber - 1}
      data-active={active ? "true" : undefined}
    >
      <canvas ref={canvasRef} aria-label={`PDF 第 ${pageNumber} 页`} />
      <div className="pdf-evidence-layer" aria-hidden="true">
        {evidence.map((item) => (
          <div
            key={item.id}
            className={`pdf-evidence${item.id === focusEvidence ? " is-active" : ""}`}
            data-testid={item.id === focusEvidence ? "evidence-highlight" : undefined}
            style={{
              left: `${item.bbox[0] * 100}%`,
              top: `${item.bbox[1] * 100}%`,
              width: `${(item.bbox[2] - item.bbox[0]) * 100}%`,
              height: `${(item.bbox[3] - item.bbox[1]) * 100}%`,
            }}
          />
        ))}
      </div>
      <div ref={textRef} className="pdf-text-layer" />
    </div>
  );
}

export interface OriginalPdfViewerProps {
  doc: PDFDocumentProxy;
  pageCount: number;
  pageIndex: number;
  zoom: number;
  pages: Map<number, PagePayload>;
  focusEvidence: string | null;
  scrollTo: { index: number; token: number };
  onPageChange: (index: number) => void;
  onSelection: (selection: ReaderSelection) => void;
}

export function OriginalPdfViewer({
  doc,
  pageCount,
  pageIndex,
  zoom,
  pages,
  focusEvidence,
  scrollTo,
  onPageChange,
  onSelection,
}: OriginalPdfViewerProps) {
  const viewerRef = useRef<HTMLDivElement>(null);
  const lastScrollToken = useRef(0);
  const onPageChangeRef = useRef(onPageChange);
  onPageChangeRef.current = onPageChange;

  useEffect(() => {
    const root = viewerRef.current;
    if (!root || pageCount === 0) return;
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top)[0];
        if (!visible) return;
        const next = Number((visible.target as HTMLElement).dataset.pageIndex);
        if (Number.isInteger(next)) onPageChangeRef.current(next);
      },
      { root, rootMargin: "-20% 0px -60% 0px", threshold: 0 },
    );
    root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [pageCount]);

  useEffect(() => {
    if (scrollTo.token === lastScrollToken.current) return;
    lastScrollToken.current = scrollTo.token;
    const target = viewerRef.current?.querySelector<HTMLElement>(`[data-page-index="${scrollTo.index}"]`);
    target?.scrollIntoView({ block: "start" });
  }, [scrollTo]);

  const onMouseUp = () => {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed) return;
    const text = selection.toString().trim();
    if (!text) return;
    const range = selection.getRangeAt(0);
    const node = range.commonAncestorContainer;
    const element = node instanceof Element ? node : node.parentElement;
    const pageElement = element?.closest<HTMLElement>("[data-page-index]");
    if (!pageElement) return;
    const index = Number(pageElement.dataset.pageIndex);
    const payload = pages.get(index);
    const hits = payload
      ? evidenceHitsForRects(pageElement.getBoundingClientRect(), Array.from(range.getClientRects()), payload.evidence)
      : [];
    onSelection({
      text,
      pageIndex: index,
      evidenceIds: hits.map((hit) => hit.evidenceId),
      blockId: hits[0]?.blockId ?? null,
    });
  };

  return (
    <div className="reader-viewer" ref={viewerRef} data-view="original" onMouseUp={onMouseUp}>
      {Array.from({ length: pageCount }, (_, index) => {
        const near = Math.abs(index - pageIndex) <= RENDER_RADIUS;
        return near ? (
          <PageLayer
            key={index}
            doc={doc}
            pageNumber={index + 1}
            zoom={zoom}
            payload={pages.get(index)}
            focusEvidence={focusEvidence}
            active={index === pageIndex}
          />
        ) : (
          <div
            key={index}
            className="pdf-page pdf-page-placeholder"
            data-page-index={index}
            style={{ minHeight: `${800 * zoom}px` }}
          />
        );
      })}
    </div>
  );
}
```

- [ ] **Step 4: 运行测试确认通过**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-viewer.test.tsx`

Expected: PASS。先在 `apps/web/tests/setup.ts` 末尾加入 jsdom 缺少的 `IntersectionObserver`：

```ts
class MockIntersectionObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.IntersectionObserver = MockIntersectionObserver as never;
```

- [ ] **Step 5: 提交**

```bash
git add apps/web/src/features/pdf/OriginalPdfViewer.tsx apps/web/tests/original-viewer.test.tsx apps/web/tests/setup.ts
git commit -m "feat(fidelity37): add continuous original PDF viewer"
```

### Task 17：PdfPage 改为原文主视图，重排移到辅助抽屉

**Files:**
- Replace: `apps/web/src/features/pdf/PdfPage.tsx`
- Modify: `apps/web/src/features/pdf/reader.css`
- Replace: `apps/web/tests/reader-continuous.test.tsx`（旧的“无翻页/画布侧栏”断言删除）
- Modify: `apps/web/tests/reader-block-types.test.tsx:396-460`（重排改为打开抽屉后再断言）
- Test: `apps/web/tests/original-reader.test.tsx`

- [ ] **Step 1: 写失败测试（原文默认）**

Create `apps/web/tests/original-reader.test.tsx`:

```tsx
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { DocumentDetail, PagePayload } from "../src/api/types";
import { PdfPage } from "../src/features/pdf/PdfPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({
  getDocument: vi.fn(),
  destroy: vi.fn(),
  workerOptions: { workerSrc: "" },
  TextLayer: vi.fn(),
}));
const uiMock = vi.hoisted(() => ({ setDrawerOpen: vi.fn(), pushToast: vi.fn() }));

vi.mock("../src/api/client", () => {
  class MockApiError extends Error {
    readonly code = "INTERNAL_ERROR";
    readonly retryable = false;
    readonly status = 500;
    readonly scope = {};
    readonly detail = {};
    readonly traceId = null;
  }
  return { api: apiMock, ApiError: MockApiError };
});

vi.mock("pdfjs-dist", () => ({
  GlobalWorkerOptions: pdfMock.workerOptions,
  getDocument: pdfMock.getDocument,
  TextLayer: pdfMock.TextLayer,
}));

vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));

vi.mock("../src/features/workspace/WorkspaceLayout", () => ({
  useWorkspace: () => ({
    project: {
      id: "prj_test",
      name: "测试项目",
      authors: [],
      documents: [
        {
          id: "doc_1",
          paper_no: "P1",
          title: "原文论文",
          authors: [],
          year: 2025,
          doi: null,
          status: "ready",
          quality: "high",
          page_count: 2,
          has_card: false,
          last_page_index: 0,
          reading_status: "unread",
        },
      ],
    },
  }),
}));

vi.mock("../src/features/chat/ChatContext", () => ({ useChat: () => ({ ask: vi.fn() }) }));
vi.mock("../src/stores/ui", () => ({
  useUiStore: (selector: (state: { setDrawerOpen: () => void; pushToast: () => void }) => unknown) => selector(uiMock),
}));

const DOCUMENT: DocumentDetail = {
  id: "doc_1",
  project_id: "prj_test",
  paper_no: "P1",
  title: "原文论文",
  authors: ["作者"],
  year: 2025,
  doi: null,
  status: "ready",
  quality: "high",
  page_count: 2,
  card: null,
  card_meta: null,
  summary: [],
};

function page(index: number): PagePayload {
  return {
    page_index: index,
    width: 600,
    height: 800,
    rotation: 0,
    text: "Participants were 96 children.",
    text_source: "mineru_native",
    blocks: [
      {
        id: `blk_${index}`,
        block_no: 0,
        kind: "text",
        block_type: "body",
        bbox: [0.1, 0.1, 0.9, 0.2],
        text: "Participants were 96 children.",
        section: "methods",
        indexed: true,
      },
    ],
    evidence: [
      { id: `ev_${index}`, block_id: `blk_${index}`, bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants were 96 children.", state: "active" },
    ],
  };
}

function renderReader() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/p/prj_test/pdf/doc_1?page=0"]}>
        <Routes>
          <Route path="/p/:projectId/pdf/:paperId" element={<PdfPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset();
  apiMock.post.mockReset();
  apiMock.put.mockReset();
  pdfMock.getDocument.mockReset();
  pdfMock.destroy.mockReset();
  pdfMock.TextLayer.mockReset();
  apiMock.get.mockImplementation((path: string) => {
    if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
    if (path.endsWith("/pages/0")) return Promise.resolve(page(0));
    if (path.endsWith("/pages/1")) return Promise.resolve(page(1));
    if (path.includes("/annotations")) return Promise.resolve({ items: [] });
    return Promise.reject(new Error(path));
  });
  const renderTask = { promise: Promise.resolve(), cancel: vi.fn() };
  const pdfPage = {
    getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 0 }),
    render: vi.fn(() => renderTask),
    getTextContent: vi.fn().mockResolvedValue({ items: [] }),
  };
  const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
  pdfMock.TextLayer.mockImplementation(() => layer);
  pdfMock.getDocument.mockReturnValue({
    promise: Promise.resolve({ numPages: 2, getPage: vi.fn().mockResolvedValue(pdfPage), destroy: pdfMock.destroy }),
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({}) as never);
});

describe("原文优先阅读器", () => {
  it("默认显示 PDF 原文而不是重排文章", async () => {
    renderReader();
    await waitFor(() => expect(document.querySelector('[data-view="original"]')).not.toBeNull());
    expect(screen.queryByText("RESEARCH ARTICLE")).toBeNull();
    expect(screen.getByLabelText("PDF 第 1 页")).toBeInTheDocument();
    expect(document.querySelector(".pdf-text-layer")).not.toBeNull();
  });

  it("上一页/下一页按钮更新当前页", async () => {
    renderReader();
    await screen.findByLabelText("PDF 第 1 页");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第 2 / 2 页");
  });

  it("重排只在辅助抽屉中打开", async () => {
    renderReader();
    await screen.findByLabelText("PDF 第 1 页");
    fireEvent.click(screen.getByRole("button", { name: /重排（辅助）/ }));
    const dialog = await screen.findByRole("dialog", { name: /重排（辅助，非原文）/ });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByText(/原文以主区 PDF 为准/)).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-reader.test.tsx`

Expected: FAIL：默认仍是重排文章，找不到 `[data-view="original"]`。

- [ ] **Step 3: 重写 `PdfPage.tsx`**

用下面内容整体替换 `apps/web/src/features/pdf/PdfPage.tsx`：

```tsx
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQueries, useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../../api/client";
import type { Annotation, DocumentDetail, PagePayload } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useChat } from "../chat/ChatContext";
import { useUiStore } from "../../stores/ui";
import { evidenceMapForBlocks } from "./evidenceBinding";
import { MarginNotes } from "./MarginNotes";
import { OriginalPdfViewer, type ReaderSelection } from "./OriginalPdfViewer";
import { arrangeReadingPages, type ReaderBlock } from "./readingOrder";
import { usePdfDocument } from "./usePdfDocument";
import { useWorkspace } from "../workspace/WorkspaceLayout";
import "./reader.css";

const PAGE_WINDOW_RADIUS = 2;
const PAGE_STALE_TIME = 5 * 60_000;

interface Selection extends ReaderSelection {
  x: number;
  y: number;
}

interface ReaderAnnotation extends Annotation {
  locator?: { page_index?: number; block_id?: string; evidence_ids?: string[] };
}

function toReaderBlock(block: PagePayload["blocks"][number]): ReaderBlock {
  return { id: block.id, text: block.text, section: block.section, blockType: block.block_type ?? null };
}

export function PdfPage() {
  const { projectId = "", paperId = "" } = useParams();
  const { project } = useWorkspace();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const requested = Number(params.get("page") ?? 0);
  const requestedPage = Number.isInteger(requested) && requested >= 0 ? requested : 0;
  const focusEvidence = params.get("evidence");
  const [zoom, setZoom] = useState(1);
  const [scrollTo, setScrollTo] = useState({ index: 0, token: 0 });
  const [readerMode, setReaderMode] = useState<"ai" | "notes">("ai");
  const [reflowOpen, setReflowOpen] = useState(false);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [noteOpen, setNoteOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const chat = useChat();
  const setDrawerOpen = useUiStore((state) => state.setDrawerOpen);
  const pushToast = useUiStore((state) => state.pushToast);

  const documentInfo = useQuery({
    queryKey: ["document", paperId],
    queryFn: () => api.get<DocumentDetail>(`/api/v1/documents/${paperId}`),
  });
  const pageCount = documentInfo.data?.page_count ?? 0;
  const pageIndex = pageCount > 0 ? Math.min(requestedPage, pageCount - 1) : 0;
  const pdf = usePdfDocument(paperId);

  const pageQueries = useQueries({
    queries: Array.from({ length: pageCount }, (_, index) => ({
      queryKey: ["page", paperId, index],
      queryFn: () => api.get<PagePayload>(`/api/v1/documents/${paperId}/pages/${index}`),
      retry: false,
      staleTime: PAGE_STALE_TIME,
      enabled: Math.abs(index - pageIndex) <= PAGE_WINDOW_RADIUS,
    })),
  });

  const pages = useMemo(() => {
    const map = new Map<number, PagePayload>();
    pageQueries.forEach((query, index) => {
      if (query.data) map.set(index, query.data);
    });
    return map;
  }, [pageQueries]);

  const annotations = useQuery({
    queryKey: ["annotations", projectId, paperId],
    queryFn: () => api.get<{ items: ReaderAnnotation[] }>(`/api/v1/projects/${projectId}/annotations?document_id=${paperId}`),
  });

  const saveProgress = useMutation({
    mutationFn: (index: number) => api.put(`/api/v1/documents/${paperId}/progress`, { page_index: index }),
    scope: { id: `reader-progress-${paperId}` },
    onError: (error) => pushToast(error instanceof Error ? `阅读进度保存失败：${error.message}` : "阅读进度保存失败", "error"),
  });

  const createNote = useMutation({
    mutationFn: (body: Record<string, unknown>) => api.post(`/api/v1/documents/${paperId}/annotations`, body),
    onSuccess: () => {
      void annotations.refetch();
      setNoteOpen(false);
      setDraft("");
      setSelection(null);
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "保存批注失败", "error"),
  });

  useEffect(() => {
    if (!documentInfo.isSuccess || pageCount === 0) return;
    const timer = window.setTimeout(() => saveProgress.mutate(pageIndex), 300);
    return () => window.clearTimeout(timer);
  }, [documentInfo.isSuccess, pageCount, paperId, pageIndex, saveProgress]);

  useEffect(() => {
    if (!documentInfo.isSuccess || pageCount === 0) return;
    if (params.get("page") === String(pageIndex)) return;
    const next = new URLSearchParams(params);
    next.set("page", String(pageIndex));
    setParams(next, { replace: true });
  }, [documentInfo.isSuccess, pageCount, pageIndex, params, setParams]);

  const goToPage = (index: number, explicit = true) => {
    const next = Math.max(0, Math.min(pageCount - 1, index));
    setParams((current) => {
      const updated = new URLSearchParams(current);
      updated.set("page", String(next));
      return updated;
    }, { replace: true });
    if (explicit) {
      setScrollTo((current) => ({ index: next, token: current.token + 1 }));
    }
  };

  useEffect(() => {
    if (!pdf.doc || scrollTo.token > 0) return;
    setScrollTo({ index: pageIndex, token: 1 });
  }, [pdf.doc, pageIndex, scrollTo.token]);

  const ask = async (mode: "explain" | "followup" | "compare") => {
    if (!selection) return;
    const question =
      mode === "explain"
        ? `请解释这段原文：${selection.text}`
        : mode === "compare"
          ? `这段原文与其他论文的观点是否一致？请比较：${selection.text}`
          : `基于这段原文，请回答：${selection.text}`;
    setDrawerOpen(true);
    await chat.ask(question, {
      projectId,
      scope: { evidence_ids: selection.evidenceIds, query: selection.text.slice(0, 40) },
    });
  };

  const submitNote = () => {
    if (!selection || !draft.trim()) return;
    createNote.mutate({
      evidence_id: selection.evidenceIds[0] ?? null,
      kind: "support",
      comment: draft.trim(),
      quote: selection.text,
      locator: {
        page_index: selection.pageIndex,
        block_id: selection.blockId,
        evidence_ids: selection.evidenceIds,
      },
    });
  };

  const reading = useMemo(
    () =>
      arrangeReadingPages(
        [...pages.entries()]
          .sort(([left], [right]) => left - right)
          .map(([index, payload]) => ({
            pageIndex: index,
            blocks: payload.blocks.map(toReaderBlock),
            textSource: payload.text_source,
          })),
      ),
    [pages],
  );
  const evidenceMaps = useMemo(() => {
    const map = new Map<number, Map<string, string>>();
    pages.forEach((payload, index) => {
      map.set(index, evidenceMapForBlocks(payload, payload.blocks));
    });
    return map;
  }, [pages]);

  const currentPage = pages.get(pageIndex);
  const pageError = pageQueries[pageIndex]?.error instanceof ApiError ? pageQueries[pageIndex].error : null;
  const currentEvidenceIds = new Set(
    [...pages.values()].flatMap((payload) => payload.evidence.map((evidence) => evidence.id)),
  );

  return (
    <div className="reader-layout">
      <section className="reader-document" aria-label="PDF 原文">
        <header className="reader-toolbar">
          <div className="reader-paper-control">
            <label htmlFor="reader-paper-select">当前文章</label>
            <select
              id="reader-paper-select"
              className="select select-sm"
              aria-label="切换当前阅读文章"
              value={paperId}
              onChange={(event) => navigate(`/p/${projectId}/pdf/${event.target.value}`)}
            >
              {project.documents.map((item, index) => (
                <option key={item.id} value={item.id}>
                  {item.paper_no ?? `P${index + 1}`} · {item.title}
                </option>
              ))}
            </select>
            <Link className="btn btn-ghost btn-sm" to={sessionStorage.getItem("coscience.pdf.return") ?? `/p/${projectId}/overview`}>
              <Icon name="arrow-left" size={14} />
              <span>返回</span>
            </Link>
          </div>
          <div className="reader-page-controls">
            <button type="button" className="btn btn-ghost btn-icon" aria-label="上一页" disabled={pageIndex <= 0} onClick={() => goToPage(pageIndex - 1)}>
              <Icon name="chevron-left" size={16} />
            </button>
            <span className="paper-no">第 {pageIndex + 1} / {pageCount || "…"} 页</span>
            <button type="button" className="btn btn-ghost btn-icon" aria-label="下一页" disabled={pageCount === 0 || pageIndex >= pageCount - 1} onClick={() => goToPage(pageIndex + 1)}>
              <Icon name="chevron-right" size={16} />
            </button>
            <label className="small row" style={{ gap: 6 }}>
              <span className="sr-only">页面缩放</span>
              <input
                type="range"
                min={0.5}
                max={3}
                step={0.1}
                value={zoom}
                onChange={(event) => setZoom(Number(event.target.value))}
                aria-label="页面缩放"
              />
              <span className="tiny mono">{Math.round(zoom * 100)}%</span>
            </label>
            <button type="button" className="btn btn-sm" onClick={() => setReflowOpen(true)}>
              重排（辅助）
            </button>
          </div>
        </header>

        <div className="reader-alerts">
          {pageError?.code === "NOT_PARSED" ? (
            <div className="card-quiet stack" role="status">
              <strong>尚未解析</strong>
              <p className="small" style={{ margin: 0 }}>PDF 原文可读；页内证据、批注与选中文字问 AI 需要先解析该文献。</p>
              <Link className="btn btn-sm" to={`/p/${projectId}/tasks`}>查看任务</Link>
            </div>
          ) : null}
          {pdf.error ? (
            <div className="error-block" role="alert">
              <span>{pdf.error}</span>
              <button type="button" className="btn btn-sm" onClick={pdf.retry}>重试渲染</button>
            </div>
          ) : null}
        </div>

        <header className="reader-document-meta">
          <h1>{documentInfo.data?.title ?? "文献原文"}</h1>
          <span className="small muted">{(documentInfo.data?.authors ?? []).join(" · ") || "本地文献"}</span>
        </header>

        {pdf.doc ? (
          <OriginalPdfViewer
            doc={pdf.doc}
            pageCount={pageCount}
            pageIndex={pageIndex}
            zoom={zoom}
            pages={pages}
            focusEvidence={focusEvidence}
            scrollTo={scrollTo}
            onPageChange={(index) => goToPage(index, false)}
            onSelection={(next) => {
              setSelection({ ...next, x: 24, y: 84 });
              setNoteOpen(false);
            }}
          />
        ) : (
          <p className="small muted" style={{ padding: "0 22px" }}>正在加载 PDF 原文…</p>
        )}
      </section>

      <aside className="reader-side" aria-label="阅读辅助">
        <div className="reader-tabs" role="tablist" aria-label="阅读辅助模式">
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "ai"} onClick={() => setReaderMode("ai")}>AI</button>
          <button className="reader-tab" type="button" role="tab" aria-selected={readerMode === "notes"} onClick={() => setReaderMode("notes")}>批注</button>
        </div>
        {readerMode === "ai" ? (
          <section className="reader-chat-view" aria-label="选中文字问答">
            <div className="reader-quote">
              <strong>当前引用的正文</strong>
              <blockquote>{selection?.text ?? "尚未选择正文。请先在主区 PDF 上选中一句话。"}</blockquote>
            </div>
            <div className="reader-chat-actions">
              <button className="btn btn-primary btn-sm" disabled={!selection} onClick={() => void ask("explain")}>解释</button>
              <button className="btn btn-sm" disabled={!selection} onClick={() => void ask("followup")}>追问</button>
              <button className="btn btn-sm" disabled={!selection} onClick={() => void ask("compare")}>比较</button>
            </div>
          </section>
        ) : (
          <section className="reader-notes" aria-label="当前文档批注">
            {(annotations.data?.items ?? []).map((note) => (
              <article className="margin-note" key={note.id}>
                <p>{note.comment}</p>
                {note.evidence_id && !currentEvidenceIds.has(note.evidence_id) ? (
                  <span className="tiny muted">基于旧解析</span>
                ) : null}
                <button className="btn btn-ghost btn-sm" type="button" onClick={() => goToPage(note.locator?.page_index ?? 0)}>
                  第 {(note.locator?.page_index ?? 0) + 1} 页
                </button>
              </article>
            ))}
          </section>
        )}
      </aside>

      {selection ? (
        <div className="reader-selection-menu" role="menu" aria-label="选区操作" style={{ left: selection.x, top: selection.y }}>
          <button role="menuitem" className="btn btn-sm" type="button" onClick={() => void ask("explain")}>问 AI</button>
          <button role="menuitem" className="btn btn-sm" type="button" disabled={!selection.blockId && selection.evidenceIds.length === 0} onClick={() => setNoteOpen(true)}>加批注</button>
          <button role="menuitem" className="btn btn-ghost btn-sm" type="button" onClick={() => { setSelection(null); setNoteOpen(false); }}>取消</button>
          {noteOpen ? (
            <div className="reader-selection-note">
              <textarea value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="写下批注…" aria-label="批注内容" />
              <button className="btn btn-primary btn-sm" type="button" disabled={!draft.trim() || createNote.isPending} onClick={submitNote}>保存</button>
            </div>
          ) : null}
        </div>
      ) : null}

      {reflowOpen ? (
        <div className="reader-reflow-backdrop" role="presentation" onClick={() => setReflowOpen(false)}>
          <section className="reader-reflow" role="dialog" aria-modal="true" aria-label="重排（辅助，非原文）" onClick={(event) => event.stopPropagation()}>
            <header className="row-between">
              <h2>重排（辅助，非原文）</h2>
              <button className="btn btn-sm" type="button" onClick={() => setReflowOpen(false)}>关闭</button>
            </header>
            <p className="small muted">这是解析后的重排文本，便于检索与批注；原文以主区 PDF 为准。</p>
            {reading.bodyPages.map((page) => (
              <MarginNotes
                key={page.pageIndex}
                heading={`第 ${page.pageIndex + 1} 页`}
                projectId={projectId}
                paperId={paperId}
                pageIndex={page.pageIndex}
                blocks={page.blocks}
                annotations={annotations.data?.items ?? []}
                evidenceByBlock={evidenceMaps.get(page.pageIndex) ?? new Map()}
                onCreated={() => void annotations.refetch()}
              />
            ))}
            {reading.references.length ? (
              <details className="reader-references">
                <summary>参考文献与附录（{reading.references.length}）</summary>
                {reading.references.map(({ pageIndex: referencePage, block }) => (
                  <MarginNotes
                    key={`${referencePage}:${block.id}`}
                    heading={`来源：第 ${referencePage + 1} 页`}
                    projectId={projectId}
                    paperId={paperId}
                    pageIndex={referencePage}
                    blocks={[block]}
                    annotations={annotations.data?.items ?? []}
                    evidenceByBlock={evidenceMaps.get(referencePage) ?? new Map()}
                    onCreated={() => void annotations.refetch()}
                  />
                ))}
              </details>
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
```

- [ ] **Step 4: 修改 `reader.css`**

在 `.reader-layout` 之后加入原文视图样式（覆盖旧 `.reader-document` 的滚动，滚动交给 `.reader-viewer`）：

```css
.reader-document {
  display: flex;
  min-height: 0;
  flex-direction: column;
  overflow: hidden;
}

.reader-viewer {
  min-height: 0;
  padding: 18px 0 48px;
  overflow: auto;
  background: var(--bg-reader-stage);
}

.reader-document-meta {
  width: min(calc(100% - 44px), 900px);
  margin: 14px auto 6px;
}

.reader-document-meta h1 {
  margin: 0 0 4px;
  font-size: 15px;
  font-weight: 600;
}

.pdf-page {
  position: relative;
  width: fit-content;
  margin: 0 auto 18px;
  background: #ffffff;
  box-shadow: var(--shadow-card);
}

.pdf-page canvas {
  display: block;
  max-width: none;
}

.pdf-page[data-active="true"] {
  outline: 2px solid var(--accent-border);
  outline-offset: 2px;
}

.pdf-page-placeholder {
  width: min(calc(100% - 44px), 720px);
  background: #ffffff;
  opacity: 0.35;
}

.pdf-evidence-layer {
  position: absolute;
  inset: 0;
  z-index: 1;
  pointer-events: none;
}

.pdf-evidence {
  position: absolute;
  background: rgba(37, 99, 235, 0.06);
}

.pdf-evidence.is-active {
  background: rgba(37, 99, 235, 0.22);
  outline: 1.5px solid rgba(37, 99, 235, 0.72);
}

.pdf-text-layer {
  position: absolute;
  inset: 0;
  z-index: 2;
  overflow: hidden;
  line-height: 1;
  text-align: initial;
}

.pdf-text-layer span {
  position: absolute;
  color: transparent;
  white-space: pre;
  cursor: text;
  transform-origin: 0 0;
}

.pdf-text-layer ::selection {
  background: rgba(37, 99, 235, 0.25);
}

.reader-selection-menu {
  position: fixed;
  z-index: 60;
  display: grid;
  gap: 6px;
  min-width: 160px;
  padding: 8px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-elevated);
  box-shadow: var(--shadow-card);
}

.reader-selection-note {
  display: grid;
  gap: 6px;
}

.reader-selection-note textarea {
  min-height: 70px;
  resize: vertical;
}

.reader-reflow-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: flex;
  justify-content: flex-end;
  background: rgba(15, 23, 42, 0.35);
}

.reader-reflow {
  width: min(720px, 92vw);
  height: 100%;
  padding: 24px 32px 48px;
  overflow: auto;
  background: var(--bg-reader-sheet);
}

.reader-reflow h2 {
  margin: 0;
  font-size: 16px;
}

.reader-notes {
  display: grid;
  gap: 10px;
  padding: 12px;
  overflow: auto;
}
```

删除或保留旧的 `.pdf-stage`/`.pdf-canvas-wrap`/`.selectable-block` 样式均可，但不能再被原文视图引用；`max-width: 100%` 的钳制必须只留在旧类上，不能命中 `.pdf-page canvas`。

- [ ] **Step 5: 更新旧测试**

- 删除 `apps/web/tests/reader-continuous.test.tsx` 中所有断言“没有上一页/下一页”“画布在右侧”“切到 AI 再切回 PDF 重绘 canvas”的测试（这些行为已由 `original-reader.test.tsx` 和 e2e 覆盖），保留深链接、页窗口懒加载、进度保存的测试，并把 pdf mock 改成同时提供 `getTextContent` 与 `TextLayer`。
- `apps/web/tests/reader-block-types.test.tsx:396-460` 两个整页测试改为先点击“重排（辅助）”，再在 `role="dialog"` 内断言 furniture 隐藏、参考文献折叠；`MarginNotes`/`arrangeReadingPages` 的纯函数测试不变。

- [ ] **Step 6: 运行测试与类型检查**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-reader.test.tsx tests/reader-continuous.test.tsx tests/reader-block-types.test.tsx && corepack pnpm --dir apps/web typecheck`

Expected: PASS。若 `Icon` 不存在 `chevron-left/chevron-right`，沿用现有图标名，不要新增图标库。

- [ ] **Step 7: 提交**

```bash
git add apps/web/src/features/pdf/PdfPage.tsx apps/web/src/features/pdf/reader.css apps/web/tests/original-reader.test.tsx apps/web/tests/reader-continuous.test.tsx apps/web/tests/reader-block-types.test.tsx
git commit -m "feat(fidelity37): make the original PDF the default reader"
```

### Task 18：真实浏览器验收：渲染、翻页、缩放、复制、高亮

**Files:**
- Modify: `apps/web/e2e/continuous-reader.spec.ts`
- Test: `apps/web/e2e/continuous-reader.spec.ts`

- [ ] **Step 1: 写失败 e2e**

把 `apps/web/e2e/continuous-reader.spec.ts` 的 `test(...)` 替换为：

```ts
test.use({ permissions: ["clipboard-read", "clipboard-write"] });

test("原文页、翻页、缩放、划词复制、证据高亮与重排辅助", async ({ page, request }) => {
  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
  await expect(page.locator('[data-view="original"]')).toBeVisible({ timeout: 60_000 });

  const first = page.locator('[data-page-index="0"]');
  await expect(first.locator("canvas")).toBeVisible({ timeout: 60_000 });
  await expect(first.locator(".pdf-text-layer span").first()).toBeVisible({ timeout: 60_000 });
  expect(await first.locator(".pdf-text-layer span").count()).toBeGreaterThan(20);

  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page).toHaveURL(/page=1/);
  await page.getByRole("button", { name: "上一页" }).click();
  await expect(page).toHaveURL(/page=0/);

  const widthBefore = await first.locator("canvas").evaluate((element) => parseFloat(getComputedStyle(element).width));
  await page.getByLabel("页面缩放").evaluate((element) => {
    const input = element as HTMLInputElement;
    input.value = "2";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect.poll(() => first.locator("canvas").evaluate((element) => parseFloat(getComputedStyle(element).width))).toBeGreaterThan(widthBefore);

  const spans = first.locator(".pdf-text-layer span");
  const start = await spans.nth(0).boundingBox();
  const end = await spans.nth(Math.min(8, (await spans.count()) - 1)).boundingBox();
  expect(start && end).toBeTruthy();
  await page.mouse.move(start!.x + 2, start!.y + start!.height / 2);
  await page.mouse.down();
  await page.mouse.move(end!.x + Math.max(2, end!.width - 2), end!.y + end!.height / 2);
  await page.mouse.up();
  const selected = await page.evaluate(() => window.getSelection()?.toString() ?? "");
  expect(selected.trim().length).toBeGreaterThan(10);
  await page.keyboard.press(process.platform === "darwin" ? "Meta+C" : "Control+C");
  const copied = await page.evaluate(async () => navigator.clipboard.readText());
  expect(copied.length).toBeGreaterThan(10);

  const pagePayload = await (await request.get(`http://localhost:5173/api/v1/documents/${documentId}/pages/0`)).json();
  const evidenceId = pagePayload.evidence?.[0]?.id;
  expect(evidenceId).toBeTruthy();
  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0&evidence=${evidenceId}`);
  await expect(page.getByTestId("evidence-highlight")).toBeVisible({ timeout: 60_000 });

  await page.getByRole("button", { name: /重排（辅助）/ }).click();
  const dialog = page.getByRole("dialog", { name: /重排（辅助，非原文）/ });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("原文以主区 PDF 为准");
});
```

- [ ] **Step 2: 运行 e2e 确认失败**

Run: `corepack pnpm --dir apps/web exec playwright test e2e/continuous-reader.spec.ts`

Expected: FAIL（旧 UI 无 `[data-view="original"]` 或 textLayer）。该命令会启动 mock sidecar 和 Vite，首次解析 P2 可能需要 150 秒。

- [ ] **Step 3: 修复不通过项**

按失败点修：
- 无 textLayer span：检查 `pdfTextLayer.ts` 的 `--scale-factor` 和 PDF 页是否真的渲染；不要退回透明 block 覆盖层。
- 复制为空：确认 `permissions` 生效、选区在 `.pdf-text-layer` 上、macOS 发送 `Meta+C`（其他平台 `Control+C`）；不要用 `document.execCommand`。
- 缩放宽度不变：检查 `.pdf-page canvas { max-width: none; }`，以及 `PageLayer` 是否把 `viewport.width` 写进 `canvas.style.width`。
- 高亮不显示：确认 page payload evidence 有 `block_id`，且 `OriginalPdfViewer` 的 evidence 层在 canvas 之上。

- [ ] **Step 4: 运行 e2e 确认通过**

Run: `corepack pnpm --dir apps/web exec playwright test e2e/continuous-reader.spec.ts`

Expected: 1 passed。

- [ ] **Step 5: 截图留档**

在测试通过后把截图写到 `artifacts/reader-qa/`（已 gitignore）：

```bash
mkdir -p artifacts/reader-qa
corepack pnpm --dir apps/web exec playwright test e2e/continuous-reader.spec.ts --update-snapshots
```

在 spec 里用 `await page.screenshot({ path: "artifacts/reader-qa/original.png", fullPage: false })` 保存原文页、缩放后、选区、高亮、重排五张；路径相对仓库根，`apps/web` 的 Playwright 工作目录可能不同，使用 `path.resolve` 到仓库根。

- [ ] **Step 6: 提交**

```bash
git add apps/web/e2e/continuous-reader.spec.ts
git commit -m "test(fidelity37): verify original rendering, zoom, copy and evidence highlight"
```

---

## Phase 3：真实端到端、构建与安装

### Task 19：全量回归、真实库验证与安装 `/Applications/CoScience.app`

**Files:**
- No source changes（只跑验收；构建产物和私有数据不提交）
- Artifact: `artifacts/original-fidelity-acceptance.json`（gitignored）
- Artifact: `artifacts/reader-qa/*.png`（gitignored）

- [ ] **Step 1: 后端全量测试**

```bash
cd server && .venv/bin/python -m pytest -q
```

Expected: 全绿。若只有与本次无关的旧失败，记录测试名和原因，不要修改无关测试。

- [ ] **Step 2: 静态检查**

```bash
cd /Users/xiongweini/workspace/CoScience/.tower/worktrees/wt-37
server/.venv/bin/python -m ruff check server/app server/tests
corepack pnpm --dir apps/web typecheck
```

Expected: 无错误。

- [ ] **Step 3: 前端单测与构建**

```bash
corepack pnpm --dir apps/web test
corepack pnpm --dir apps/web build
```

Expected: 全部通过；`dist/` 生成但不提交。

- [ ] **Step 4: Playwright 全量 e2e**

```bash
corepack pnpm --dir apps/web exec playwright test
```

Expected: 全部通过。至少包含 `continuous-reader.spec.ts` 的原文/翻页/缩放/复制/高亮/重排六项。

- [ ] **Step 5: 公开语料保真验收**

```bash
python3 scripts/original_fidelity.py
cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py tests/test_tiered_parsing_real.py -q
```

Expected: `P1..P6` 全部 `fidelity.status == "passed"`；P1 第 6 页有表格正文；P6 表格保留行列。

- [ ] **Step 6: 私有样本本机验收（不提交）**

```bash
mkdir -p artifacts
# 把这两个变量指向本机真实文件；路径只留在当前 shell，不写入仓库
RS_PDF="$HOME/Documents/RS-WorldModel.pdf"
CN_PDF="$HOME/Documents/chinese-journal.pdf"
python3 scripts/original_fidelity.py \
  --documents "$RS_PDF" "$CN_PDF" \
  --output artifacts/original-fidelity-public-rerun.json \
  --private-output artifacts/original-fidelity-private.json
```

Expected: `artifacts/original-fidelity-private.json` 中两篇 `fidelity.status == "passed"`；若失败，记录 `failed_pages` 和原因，不使用私有 PDF 作为 git fixture。

- [ ] **Step 7: 真实运行库备份与复解析**

```bash
DB="$HOME/Library/Application Support/com.coscience.local/coscience.sqlite3"
cp "$DB" artifacts/coscience-before-fidelity37.sqlite3
DOC_ID=$(sqlite3 "$DB" "select document_id from parse_runs where status='succeeded' and parser_version not like '%adapter-6' order by started_at limit 1;")
```

在已安装应用的“任务”页对一篇 legacy 文档执行“重新解析”，完成后验证：

```bash
sqlite3 "$DB" "select parser_version, status from parse_runs where document_id='$DOC_ID' order by started_at desc;"
sqlite3 "$DB" "select count(*) from blocks b join parse_runs r on r.id=(select id from parse_runs where document_id='$DOC_ID' and status='succeeded' order by started_at desc limit 1) where b.document_id='$DOC_ID';"
```

Expected: 新 run 为 `4.2.3-adapter-6`/`succeeded`；旧 run 仍在；批注仍可读；PDF 文件未变。

- [ ] **Step 8: 构建、校验与安装**

```bash
cd /Users/xiongweini/workspace/CoScience/.tower/worktrees/wt-37
python3 scripts/build_release.py
python3 scripts/verify_bundle.py
osascript -e 'quit app "CoScience"' || true
ditto apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app /Applications/CoScience.app
open /Applications/CoScience.app
defaults read /Applications/CoScience.app/Contents/Info.plist CFBundleShortVersionString
```

Expected: `verify_bundle` 通过；`/Applications/CoScience.app` 启动；真实库旧文档可打开，PDF 原文页可渲染、可划词复制。

- [ ] **Step 9: 写验收记录**

在 `artifacts/original-fidelity-acceptance.json` 记录：

```json
{
  "parser_version": "4.2.3-adapter-6",
  "public_documents": {"passed": 6, "failed": 0},
  "private_documents": {"passed": 2, "failed": 0},
  "reader_e2e": {"original": true, "paging": true, "zoom": true, "copy": true, "highlight": true, "reflow_aux": true},
  "cards": {"needs_review_before": 17, "needs_review_after": 2},
  "build": {"verify_bundle": true, "installed_path": "/Applications/CoScience.app"}
}
```

实际数字以本机结果为准；若未达到，写 `"status": "failed"` 和 `failed_pages`，不要伪造成通过。

- [ ] **Step 10: 提交验收相关代码（不提交 artifacts）**

```bash
git status --short
git add server apps/web scripts fixtures/expected/original_fidelity_golden.json
git commit -m "test(fidelity37): complete original fidelity and reader acceptance"
```

确认 `git status` 不含 `artifacts/`、私有 PDF、`dist/`、`.app`。

---

## 计划自检

### 1. Spec 覆盖

| 设计章节 | 对应任务 |
| --- | --- |
| 4.1.1 适配器保留图片表格正文 | Task 3 |
| 4.1.2 图注表格门控 | Task 2 |
| 4.1.3 表格增益仲裁 | Task 2 |
| 4.1.4 表格正文契约 | Task 3 |
| 4.2 运行时保真门禁与 B 回退 | Task 1、Task 4、Task 5 |
| 4.3 正文 golden | Task 6、Task 19 |
| 4.4.1 页面/块过滤 | Task 7、Task 8 |
| 4.4.2 数字 | Task 9 |
| 4.4.3 状态与核验说明 | Task 10、Task 11 |
| 4.5 原文优先阅读器 | Task 13–18 |
| 4.6 标签 UI | Task 12 |
| 6 契约/兼容/迁移 | Task 5、Task 13、Task 19 |
| 7 可判失败条件 | Task 19 验收记录；Task 4/5 门禁 |

### 2. 占位符扫描

在提交前运行：

```bash
grep -nE "TBD|TODO|implement later|fill in details|类似上述|待补充" docs/superpowers/plans/2026-12-13-original-first-fidelity.md
```

Expected: 只匹配本节命令行自身；文档正文不应出现这些占位词。若正文出现，替换为实际代码或删除该句。

### 3. 类型/签名一致性

- `evaluate_fidelity(pages, probes, raw_by_page, routes)` 在 Task 1 定义，Task 4 按同一顺序调用。
- `DocumentFidelity.as_dict()` 输出 `status/score/source_pages/failed_pages/reason_counts/pages`，Task 5 的 routing 白名单读取同名字段。
- `fidelity_rank(payload)` / `choose_fidelity_candidate(fast, standard)` 在 Task 4 定义，`parse_pdf_file` 按同一签名调用。
- 前端 `ReaderSelection` 在 Task 16 定义，`PdfPage.tsx`（Task 17）按 `text/pageIndex/evidenceIds/blockId` 使用。
- `PagePayload.evidence[].block_id` 在 Task 13 加入，`evidenceBinding`（Task 15）和 `OriginalPdfViewer`（Task 16）按该字段读取。
- `_citation_block` 的 `verification` 对象在 Task 11 定义，`Thread.tsx`（Task 12）按 `model_note/checks` 读取。

### 4. 已知后续（不在本计划内）

- HANDOFF、README、实施与验收报告等文档同步。
- 人工核验流程与 `support_level` 的后续设计。
- 图片资产持久化、公式排版、跨 block 批注 API。
- 若方案 A 在 8 篇验收语料中 ≥2 篇失败，按设计第 7.2 节切到方案 B（整篇 standard），另开变更单经用户确认。
