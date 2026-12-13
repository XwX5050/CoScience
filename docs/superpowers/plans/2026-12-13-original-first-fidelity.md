# 原文优先保真与阅读器实现计划（FIDELITY37，修订版）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复已复现的表格/正文保真缺陷，增加默认只读的正文 golden 与运行时门禁，把阅读器改成原文优先且不丢现有入口/进度/批注/重排能力，并修复证据、数字、状态与核验展示。

**Architecture:** 解析侧只对“表格图注下的 image_body / 真实 table_body”做表格保真，普通图形正文不入门禁；公式按块排除而不是整页跳过；tiered 未过门禁时同篇 `standard` 回退，标准仍失败则拒绝写入并保留旧解析。阅读器在现有 `PdfPage` 上增量改造：PDF.js 原文主视图 + 原生 textLayer，重排进辅助抽屉，保留 reprocess、progress、深链接、批注、取消/重试/错误。证据过滤用 kind/block_type/section 与保守跨页家具规则，过滤后再 limit/quota；数字只跳过模型版本上下文。

**Tech Stack:** Python 3.11+、FastAPI、SQLAlchemy 2、MinerU 4.2.3、pypdfium2、pytest；React 18、TypeScript 5.6、pdfjs-dist 4.10.38、Vitest、Playwright、Tauri。

---

## 实施前提

```bash
cd /Users/xiongweini/workspace/CoScience/.tower/worktrees/wt-37
corepack pnpm install --frozen-lockfile
ln -s /Users/xiongweini/workspace/CoScience/server/.venv server/.venv   # 不要提交该软链
```

`pytest` 在 `server/` 下执行；前端命令在仓库根执行。私有 PDF 只在本机读取，输出到 `artifacts/`（gitignored），不提交、不上传。

---

## Phase 0：解析保真

### Task 1：表格文本与保真指标（公式排除、采样噪声、kind 校验）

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


def _page(text: str, blocks: list[dict] | None = None) -> dict:
    return {"page_index": 0, "text": text, "blocks": blocks or []}


def _raw_image(body: str, caption: str) -> dict:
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


def test_word_glue_fails_but_spacing_passes() -> None:
    source = (
        "datasets with up to 10,000 samples and 500 features were used in the experiment "
        "and the results were compared across both conditions for all participants in the study"
    )
    glued = (
        "datasetswithupto10,000samplesand500featureswereusedintheexperiment"
        "andtheresultswerecomparedacrossbothconditionsforallparticipantsinthestudy"
    )
    glued_report = evaluate_fidelity([_page(glued)], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert glued_report.status == "failed"
    assert "word_glue" in glued_report.pages[0].reasons

    spaced_report = evaluate_fidelity([_page(source)], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert spaced_report.status == "passed"


def test_partially_missing_line_with_high_block_overlap_is_not_text_loss() -> None:
    source = "alpha bravo charlie delta echo foxtrot golf hotel india juliet"
    parsed = "alpha bravo charlie delta echo foxtrot"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "body", "kind": "text", "text": parsed}])],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" not in [reason for item in report.pages for reason in item.reasons]


def test_full_sentence_loss_over_noise_budget_fails() -> None:
    source = "alpha bravo charlie delta echo foxtrot golf hotel\nindia juliet kilo lima mike november oscar papa"
    parsed = "alpha bravo charlie delta echo foxtrot golf hotel"
    report = evaluate_fidelity(
        [_page(parsed, [{"block_type": "body", "kind": "text", "text": parsed}])],
        [_probe(source)],
        {0: {"blocks": []}},
        ["native"],
    )
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_non_table_image_body_is_not_a_body_recall_gate() -> None:
    image = "label one label two label three label four label five"
    report = evaluate_fidelity(
        [_page("Figure 1 shows the maze. Participants completed the task.")],
        [_probe("Figure 1 shows the maze. Participants completed the task.")],
        {0: _raw_image(image, "Figure 1. Maze.")},
        ["native"],
    )
    assert report.status in {"passed", "not_applicable"}
    assert all("table_loss" not in page.reasons for page in report.pages)


def test_table_caption_image_body_loss_fails() -> None:
    body = "Model\nSpiking Neuron Network 1 4319.86 4666.63\nBayes 0 6449.06 7052.62"
    report = evaluate_fidelity(
        [_page("Table 1. Model Fit Summaries.\nFor the main experiment participants improved.")],
        [_probe("Model Spiking Neuron Network 4319.86 Bayes 6449.06")],
        {0: _raw_image(body, "Table 1. Model Fit Summaries.")},
        ["native"],
    )
    assert report.status == "failed"
    assert "table_loss" in report.pages[0].reasons


def test_table_shape_requires_kind_table_and_real_columns() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "content": [
                    {
                        "type": "table_body",
                        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
                    }
                ],
            }
        ]
    }
    flattened = _page("Model k Spiking 1", [{"block_type": "table", "kind": "table", "text": "Model k Spiking 1"}])
    report = evaluate_fidelity([flattened], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons

    tabbed = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
    passed = evaluate_fidelity([tabbed], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert passed.status == "passed"


def test_table_text_without_kind_table_does_not_count_as_structure() -> None:
    raw = {
        "blocks": [
            {
                "type": "table",
                "content": [
                    {
                        "type": "table_body",
                        "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>",
                    }
                ],
            }
        ]
    }
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "text", "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_table_caption_does_not_inflate_table_shape() -> None:
    raw = {"blocks": [{"type": "table", "content": [{"type": "table_body", "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"}]}]}
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table_caption", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert "table_structure" in report.pages[0].reasons


def test_table_parent_html_content_is_expected_table() -> None:
    raw = {"blocks": [{"type": "table", "content": "<table><tr><td>Model</td><td>k</td></tr><tr><td>Spiking</td><td>1</td></tr></table>"}]}
    page = _page("Model\tk\nSpiking\t1", [{"block_type": "table", "kind": "table", "text": "Model\tk\nSpiking\t1"}])
    report = evaluate_fidelity([page], [_probe("Model k Spiking 1")], {0: raw}, ["native"])
    assert report.status == "passed"


def test_formula_block_does_not_hide_missing_body_sentence() -> None:
    source = (
        "Equation E = mc2 describes mass energy. Participants were 96 children in the main experiment "
        "and completed all trials."
    )
    page = _page(
        "Equation E = mc2 describes mass energy.",
        [{"block_type": "equation", "kind": "text", "text": "E = mc2"}],
    )
    report = evaluate_fidelity([page], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert "text_loss" in report.pages[0].reasons
    assert report.pages[0].missing_examples


def test_equation_only_page_is_not_a_body_loss() -> None:
    source = "E = mc2"
    page = _page(source, [{"block_type": "equation", "kind": "text", "text": "E = mc2"}])
    report = evaluate_fidelity([page], [_probe(source)], {0: {"blocks": []}}, ["native"])
    assert "text_loss" not in [reason for item in report.pages for reason in item.reasons]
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

Only table captions and real table bodies are table-fidelity inputs; a normal
figure's pixels are the PDF viewer's responsibility. Formula blocks are removed
from the text comparison instead of disabling the whole page.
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
MIN_TABLE_SHAPE = 0.80
NOISE_RATIO = 0.01
MIN_NOISE_TOKENS = 3

_WORD = re.compile(r"[A-Za-z]{3,}")
_TOKEN = re.compile(r"[a-z0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_TAG = re.compile(r"<[^>]+>")
_TABLE_CAPTION = re.compile(r"^\s*(?:table|表)\s*\d+", re.I)
_SENTENCE_END = re.compile(r"[。！？!?]|\.(?:\s|$)")
_LATEX = re.compile(r"\\[A-Za-z]+|\\begin\{|\\frac|\\sum|\\int|\\sqrt")
_SPACE = re.compile(r"\s+")
_MATH_CHARS = set("=+-*/^_{}[]()<>≤≥∑∫√±×÷")


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _TAG.sub(" ", value)
    if isinstance(value, list):
        return "\n".join(part for part in (_plain(item) for item in value) if part)
    if isinstance(value, dict):
        return _plain(value.get("content"))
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


def _subtract(tokens: Sequence[str], remove: Sequence[str]) -> list[str]:
    remaining = Counter(tokens)
    remaining.subtract(Counter(remove))
    result: list[str] = []
    for token, count in remaining.items():
        if count > 0:
            result.extend([token] * count)
    return result


def _looks_like_formula(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if _SENTENCE_END.search(stripped) and len(_words(stripped)) >= 5:
        return False
    if _LATEX.search(stripped):
        return True
    symbols = sum(1 for char in stripped if char in _MATH_CHARS)
    return symbols / max(1, len(stripped)) > 0.12


def _formula_text(blocks: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(
        str(block.get("text") or "")
        for block in blocks
        if block.get("block_type") == "equation" and _looks_like_formula(str(block.get("text") or ""))
    )


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def word_boundary_ratio(source: str, parsed: str, formula: str = "") -> float | None:
    source_words = _subtract(_words(source), _words(formula))
    if len(source_words) < MIN_SOURCE_WORDS:
        return None
    parsed_words = set(_words(parsed))
    return sum(1 for word in source_words if word in parsed_words) / len(source_words)


def text_recall(source: str, parsed: str, formula: str = "") -> float | None:
    source_tokens = _subtract(_tokens(source), _tokens(formula))
    if len(source_tokens) < MIN_SOURCE_TOKENS:
        return None
    parsed_tokens = _tokens(parsed)
    if not parsed_tokens:
        return 0.0
    haystack = "".join(parsed_tokens)
    return sum(1 for token in source_tokens if token in haystack) / len(source_tokens)


def _missing_examples(source: str, body_texts: Sequence[str], formula: str) -> tuple[list[str], int]:
    parsed_lines = [set(_tokens(text)) for text in body_texts if text.strip()]
    all_parsed = set().union(*parsed_lines) if parsed_lines else set()
    formula_tokens = _tokens(formula)
    examples: list[str] = []
    total_missing = 0
    for line in (source or "").splitlines():
        line_tokens = _subtract(_tokens(line), formula_tokens)
        if len(line_tokens) < 4:
            continue
        unique = set(line_tokens)
        missing = [token for token in line_tokens if token not in all_parsed]
        if len(missing) / len(line_tokens) < 0.40:
            continue
        # A line that is mostly present in one parsed block is a reflow/OCR
        # boundary difference, not a lost sentence.
        best_overlap = max((len(unique & parsed) / len(unique) for parsed in parsed_lines), default=0.0)
        if best_overlap >= 0.60:
            continue
        total_missing += len(missing)
        examples.append(" ".join(missing[:8]))
    return examples[:5], total_missing


def _expected_table(raw_page: Mapping[str, Any]) -> tuple[str, bool]:
    parts: list[str] = []
    has_html_columns = False
    for block in raw_page.get("blocks") or []:
        if not isinstance(block, Mapping) or block.get("type") not in {"image", "chart", "table"}:
            continue
        content = block.get("content")
        if block.get("type") == "table" and isinstance(content, str):
            text = html_table_text(content)
            if text.strip():
                parts.append(text)
                has_html_columns = True
            continue
        children = [child for child in (content or []) if isinstance(child, Mapping)]
        caption_is_table = any(
            child.get("type") in {"image_caption", "chart_caption", "table_caption"}
            and _TABLE_CAPTION.match(_plain(child.get("content")))
            for child in children
        )
        for child in children:
            child_type = str(child.get("type") or "")
            raw = child.get("content")
            if child_type == "table_body":
                if isinstance(raw, str) and "<table" in raw.lower():
                    text = html_table_text(raw)
                    has_html_columns = True
                else:
                    text = _plain(raw)
                if text.strip():
                    parts.append(text)
            elif child_type in {"image_body", "chart_body"} and caption_is_table:
                if isinstance(raw, str) and "<table" in raw.lower():
                    text = html_table_text(raw)
                    has_html_columns = True
                else:
                    text = _plain(raw)
                if text.strip() or looks_like_table_body(text):
                    parts.append(text)
    return "\n".join(parts), has_html_columns


def _shape(text: str) -> tuple[int, int]:
    rows = [line for line in (text or "").splitlines() if line.strip()]
    if not rows:
        return 0, 0
    return len(rows), max(len(row.split("\t")) for row in rows)


def _page_table_shape(blocks: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    rows = 0
    columns = 0
    for block in blocks:
        if block.get("kind") != "table" or block.get("block_type") != "table":
            continue
        block_rows, block_columns = _shape(str(block.get("text") or ""))
        rows += block_rows
        columns = max(columns, block_columns)
    return rows, columns


@dataclass(frozen=True)
class PageFidelity:
    page_index: int
    word_boundary: float | None
    text_recall: float | None
    table_recall: float | None
    table_rows: tuple[int, int]
    table_columns: tuple[int, int]
    missing_examples: tuple[str, ...]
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
            "table_rows": list(self.table_rows),
            "table_columns": list(self.table_columns),
            "missing_examples": list(self.missing_examples),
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
        formula = _formula_text(blocks)
        body_blocks = [
            block
            for block in blocks
            if not (block.get("block_type") == "equation" and _looks_like_formula(str(block.get("text") or "")))
        ]
        body_text = "\n".join(str(block.get("text") or "") for block in body_blocks if str(block.get("text") or "").strip())
        raw = raw_by_page.get(probe.page_index) or {}
        table_text, table_has_html_columns = _expected_table(raw)
        expected_rows, expected_columns = _shape(table_text)
        found_rows, found_columns = _page_table_shape(blocks)
        reasons: list[str] = []

        boundary = word_boundary_ratio(probe.text, body_text, formula)
        if boundary is not None and boundary < MIN_WORD_BOUNDARY:
            reasons.append("word_glue")
        recall = text_recall(probe.text, body_text, formula)
        body_texts = [str(block.get("text") or "") for block in body_blocks if str(block.get("text") or "").strip()]
        examples, missing_total = _missing_examples(probe.text, body_texts, formula)
        noise_budget = max(MIN_NOISE_TOKENS, int(len(_tokens(probe.text)) * NOISE_RATIO))
        if examples and missing_total > noise_budget:
            reasons.append("text_loss")

        table_recall = None
        if table_text:
            table_tokens = _tokens(table_text)
            body_tokens = "".join(_tokens(body_text))
            if len(table_tokens) >= 5:
                table_recall = sum(1 for token in table_tokens if token in body_tokens) / len(table_tokens)
                if table_recall < MIN_TABLE_RECALL:
                    reasons.append("table_loss")
        if expected_rows >= 2 and found_rows < max(1, int(expected_rows * MIN_TABLE_SHAPE)):
            reasons.append("table_structure")
        elif table_has_html_columns and expected_columns >= 2 and found_columns < 2:
            reasons.append("table_structure")

        if (
            boundary is None
            and recall is None
            and table_recall is None
            and not table_text
            and not reasons
        ):
            continue
        results.append(
            PageFidelity(
                page_index=probe.page_index,
                word_boundary=boundary,
                text_recall=recall,
                table_recall=table_recall,
                table_rows=(expected_rows, found_rows),
                table_columns=(expected_columns, found_columns),
                missing_examples=tuple(examples),
                reasons=tuple(reasons),
            )
        )

    failed = tuple(page.page_index for page in results if page.reasons)
    counts = Counter(reason for page in results for reason in page.reasons)
    status = "not_applicable" if not results else ("failed" if failed else "passed")
    return DocumentFidelity(status, tuple(results), failed, len(results), dict(counts))


def fidelity_rank(payload: Mapping[str, Any]) -> tuple[int, int, float]:
    status = payload.get("status")
    status_rank = 0 if status == "passed" else 1 if status == "not_applicable" else 2
    failed = len(payload.get("failed_pages") or [])
    score = float(payload.get("score") or 0.0)
    return (status_rank, failed, -score)


def choose_fidelity_candidate(fast: Mapping[str, Any], standard: Mapping[str, Any]) -> str:
    return "standard" if fidelity_rank(standard) < fidelity_rank(fast) else "fast"
```

- [ ] **Step 5: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_metrics.py -q`

Expected: PASS（11 passed）。若 `test_formula_block_does_not_hide_missing_body_sentence` 未触发，检查 `missing_examples` 与 `noise_budget`，不要放宽行级 40% 规则。

- [ ] **Step 6: 提交**

```bash
git add server/app/parsing/table_text.py server/app/parsing/fidelity.py server/tests/test_fidelity_metrics.py
git commit -m "feat(fidelity37): add table-aware original-text fidelity metrics"
```

### Task 2：适配器、图注门控与表格增益仲裁

**Files:**
- Modify: `server/app/parsing/mineru_adapter.py:156-243`
- Modify: `server/app/parsing/pdf_router.py:515-518, 621-653`
- Modify: `server/app/parsing/pdf.py:57-59`
- Test: `server/tests/test_adapter_table_body.py`
- Test: `server/tests/test_pdf_router.py`
- Test: `server/tests/test_tiered_parsing_real.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_adapter_table_body.py`:

```python
from app.parsing.mineru_adapter import _block_records


def _image(body: str, caption: str) -> dict:
    return {
        "type": "image",
        "bbox": [0.05, 0.1, 0.95, 0.3],
        "content": [
            {"type": "image_caption", "bbox": [0.05, 0.09, 0.4, 0.1], "content": [{"type": "text", "content": caption}]},
            {"type": "image_body", "bbox": [0.05, 0.1, 0.95, 0.3], "content": body},
        ],
    }


def test_table_caption_image_body_becomes_table_body() -> None:
    records = _block_records(_image("Model\nSpiking Neuron Network 1 4319.86", "Table 1. Model Fit Summaries."))
    assert [record.native_type for record in records] == ["image_caption", "table_body"]
    assert "Spiking Neuron Network" in records[1].text
    assert "\n" in records[1].text


def test_non_table_image_body_is_not_promoted() -> None:
    records = _block_records(_image("a photograph of a maze with labels", "Figure 1. Maze."))
    assert [record.native_type for record in records] == ["image_caption"]


def test_table_html_keeps_rows_and_columns() -> None:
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
    table = next(record for record in _block_records(block) if record.native_type == "table_body")
    assert table.text == "Model\tk\nSpiking\t1"
```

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
    original = _score(recall=0.8373, content_chars=2948)
    upgraded = _score(recall=None, content_chars=3200, tables=1, nonempty_tables=1, table_chars=300)
    decision = arbitrate(original, upgraded, ["low_text_recall"])
    assert decision.accepted
    assert decision.outcome == "kept_higher"


def test_table_gain_with_content_loss_is_rejected() -> None:
    original = _score(recall=0.8373, content_chars=3000)
    upgraded = _score(recall=None, content_chars=2500, tables=1, nonempty_tables=1, table_chars=300)
    assert not arbitrate(original, upgraded, ["low_text_recall"]).accepted


def test_image_caption_with_table_label_is_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Table 1. Model Fit Summaries.", bbox=(0.1, 0.1, 0.9, 0.12))
    assert _table_gate_reason([caption]) == "table_caption_without_table"


def test_figure_caption_is_not_a_table_caption() -> None:
    caption = GateBlock(native_type="image_caption", text="Figure 2. Learning curves.", bbox=(0.1, 0.1, 0.9, 0.12))
    assert _table_gate_reason([caption]) is None
```

测试文件顶部补 import：`PageScore, _table_gate_reason`。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_adapter_table_body.py tests/test_pdf_router.py -q`

Expected: FAIL：image body 未提升；图注表格未识别；表格增益被拒。

- [ ] **Step 3: 适配器保留表格图注下的 image_body**

在 `mineru_adapter.py` 顶部加入：

```python
from .pdf_router import TABLE_CAPTION_TEXT
from .table_text import html_table_text, looks_like_table_body
```

把 `image/chart` 分支替换为：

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

`_content_text` 的 table_body 分支和 `_table_body_text`：

```python
        if value.get("type") == "table_body" and isinstance(content, str):
            return html_table_text(content) if "<table" in content.lower() else content.strip()
```

```python
def _table_body_text(child: Mapping[str, Any]) -> str:
    content = child.get("content")
    if isinstance(content, str):
        return html_table_text(content) if "<table" in content.lower() else content.strip()
    return _content_text(content)
```

- [ ] **Step 4: 门控与仲裁**

`_is_table_caption`：

```python
def _is_table_caption(block: GateBlock) -> bool:
    if block.native_type == "table_caption":
        return True
    if block.native_type in {"text", "image_caption", "chart_caption"}:
        return len(block.text.strip()) <= 300 and bool(TABLE_CAPTION_TEXT.match(block.text.strip()))
    return False
```

`arbitrate` 非结构分支在 `if original.recall is None or upgraded.recall is None:` 之前加入：

```python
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

- [ ] **Step 5: 版本与真实解析断言**

`server/app/parsing/pdf.py`：

```python
PARSER_VERSION = "4.2.3-adapter-6"
```

在 `server/tests/test_tiered_parsing_real.py` 追加：

```python
def test_p1_page_six_keeps_the_image_table_body(papers: dict[str, dict]) -> None:
    page = papers["P1"]["pages"][5]
    tables = [block for block in page["blocks"] if block["kind"] == "table" and block["text"].strip()]
    assert tables, [(block["block_type"], block["kind"], block["text"][:60]) for block in page["blocks"]]
    table_text = "\n".join(block["text"] for block in tables)
    assert "Spiking Neuron Network" in table_text
    assert "\t" in table_text
    assert papers["P1"]["routing"]["fidelity"]["status"] == "passed"
```

- [ ] **Step 6: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_adapter_table_body.py tests/test_pdf_router.py tests/test_tiered_parsing_real.py -q`

Expected: PASS。P1 第 6 页出现 `kind=="table"` 且含 tab 的表格块；不要求固定行数/列数。

- [ ] **Step 7: 提交**

```bash
git add server/app/parsing/mineru_adapter.py server/app/parsing/pdf_router.py server/app/parsing/pdf.py server/tests/test_adapter_table_body.py server/tests/test_pdf_router.py server/tests/test_tiered_parsing_real.py
git commit -m "fix(fidelity37): keep table image bodies and accept table gains"
```

### Task 3：`--check` 正文 golden（片段与 cell 序列）

**Files:**
- Create: `scripts/original_fidelity.py`
- Create: `fixtures/expected/original_fidelity_golden.json`
- Test: `server/tests/test_original_fidelity.py`

- [ ] **Step 1: 写 golden 初始文件**

Create `fixtures/expected/original_fidelity_golden.json`（片段人工选取；`observed` 由 `--write-golden` 填充）：

```json
{
  "schema_version": "1.0",
  "provenance": {
    "reviewed": false,
    "parser_version": "4.2.3-adapter-6",
    "note": "fragments and table cell rows are manually selected from the public PDFs; observed metrics are filled by --write-golden"
  },
  "documents": {
    "P1_delayed_sparse_feedback.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["Human and Machine Learning in Non-Markovian Decision Making", "RESEARCH ARTICLE"]},
        {"page_index": 5, "fragments": ["Table 1. Model Fit Summaries.", "Spiking Neuron Network", "Bayes"]}
      ],
      "table_cells": [
        {"page_index": 5, "rows": [["Model", "k", "RSS 1", "RSS 2", "AICc 1", "AICc 2"], ["Spiking Neuron Network", "1", "4319.86", "4666.63", "37.14", "37.53"]]}
      ],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "P2_generic_feedback_children.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["Effects of Generic versus Non-Generic Feedback on", "Motor Learning in Children"]},
        {"page_index": 1, "fragments": ["those participants who performed the task"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "P3_deferred_feedback_category_learning.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["PLOS ONE", "Deferred feedback effects on category learning"]},
        {"page_index": 1, "fragments": ["COVIS assumes that people have two parallel systems of category learning"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "P4_podcast_driving_retention.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["PLOS One", "OPEN ACCESS"]},
        {"page_index": 3, "fragments": ["a podcast while driving in a virtual environment that simulated either city roads"]},
        {"page_index": 8, "fragments": ["Limitations and future directions"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "P5_vr_simulator_feedback.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["RESEARCH ARTICLE", "3D stereopsis"]},
        {"page_index": 2, "fragments": ["Learning gains were measured in two ways"]},
        {"page_index": 5, "fragments": ["Stereo rendering"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "P6_feedback_feedforward_scoping.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["PLOS One", "OPEN ACCESS"]},
        {"page_index": 1, "fragments": ["Current assessment practices rely on a limited set of recurring methods"]},
        {"page_index": 8, "fragments": ["3555 records were excluded"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    },
    "spaced_two_tables.pdf": {
      "pages": [
        {"page_index": 0, "fragments": ["Intro paragraph before the tables.", "MIDDLE BODY PARAGRAPH"]}
      ],
      "table_cells": [],
      "gates": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98}
    }
  }
}
```

P6 表格页片段以实际 `--check` 结果为准；如果某片段在公开 PDF 中不存在，修正片段后重新人工核对，不要绕过 golden。

- [ ] **Step 2: 写失败测试**

Create `server/tests/test_original_fidelity.py`:

```python
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"


def test_golden_is_manual_fragments_not_full_text() -> None:
    payload = json.loads(GOLDEN.read_text(encoding="utf-8"))
    p1 = payload["documents"]["P1_delayed_sparse_feedback.pdf"]
    assert p1["pages"][1]["fragments"]
    assert p1["table_cells"][0]["rows"][0][0] == "Model"
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "RESEARCH ARTICLE" in serialized
    assert "/Users/" not in serialized


def test_check_mode_passes_without_rewriting_golden() -> None:
    before = GOLDEN.read_bytes()
    result = subprocess.run(
        [sys.executable, "scripts/original_fidelity.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert GOLDEN.read_bytes() == before
```

- [ ] **Step 3: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py -q`

Expected: FAIL，`scripts/original_fidelity.py` 不存在。

- [ ] **Step 4: 写 `scripts/original_fidelity.py`**

```python
#!/usr/bin/env python3
"""Check or explicitly rewrite original-text fidelity golden (FIDELITY37).

Default ``--check`` never writes the golden. ``--write-golden`` is a deliberate
manual operation after reviewing the public PDF fragments and table cells.
Private PDFs are passed with ``--documents`` and only write under ``artifacts/``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import platform
import re
import sys
from typing import Any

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


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _public_paths() -> list[pathlib.Path]:
    entries = json.loads(SOURCES.read_text(encoding="utf-8"))["papers"]
    return [OPEN / entry["file"] for entry in entries] + [CONTROLLED]


def _check_document(path: pathlib.Path, spec: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    parsed = parse_pdf_file(str(path))
    fidelity = parsed["routing"].get("fidelity") or {}
    if fidelity.get("status") != "passed":
        failures.append(f"{path.name} fidelity status: {fidelity.get('status')} {fidelity.get('reason_counts')}")
    pages = {int(page["page_index"]): page for page in parsed["pages"]}
    for page_spec in spec.get("pages", []):
        page = pages.get(int(page_spec["page_index"]))
        text = _norm("\n".join(str(block.get("text") or "") for block in (page or {}).get("blocks", [])))
        for fragment in page_spec.get("fragments", []):
            if _norm(fragment) not in text:
                failures.append(f"{path.name} page {page_spec['page_index']} missing fragment: {fragment}")
    for table_spec in spec.get("table_cells", []):
        page = pages.get(int(table_spec["page_index"]))
        rows = [
            [cell for cell in str(block.get("text") or "").split("\t")]
            for block in (page or {}).get("blocks", [])
            if block.get("kind") == "table"
        ]
        for expected in table_spec.get("rows", []):
            if not any(len(row) >= len(expected) and row[: len(expected)] == expected for row in rows):
                failures.append(f"{path.name} page {table_spec['page_index']} missing table row: {expected}")
    return failures


def _check(paths: list[pathlib.Path], golden: dict[str, Any]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for path in paths:
        spec = golden["documents"].get(path.name)
        if spec is None:
            results.append({"file": path.name, "ok": False, "failures": ["not in golden"]})
            continue
        failures = _check_document(path, spec)
        results.append({"file": path.name, "sha256": _sha256(path), "ok": not failures, "failures": failures})
    return {
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "mode": "check",
        "ok": all(item["ok"] for item in results),
        "documents": results,
    }


def _write(paths: list[pathlib.Path], golden: dict[str, Any]) -> dict[str, Any]:
    observed: dict[str, Any] = {}
    for path in paths:
        parsed = parse_pdf_file(str(path))
        observed[path.name] = {
            "sha256": _sha256(path),
            "fidelity": parsed["routing"].get("fidelity") or {},
        }
    golden["provenance"] = {
        "reviewed": True,
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "generator": "scripts/original_fidelity.py --write-golden",
        "parser_version": "4.2.3-adapter-6",
        "python": platform.python_version(),
        "platform": platform.platform(),
    }
    golden["observed"] = observed
    return golden


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write-golden", action="store_true")
    parser.add_argument("--documents", nargs="*", default=[])
    parser.add_argument("--output", default=str(ROOT / "artifacts/original-fidelity-check.json"))
    args = parser.parse_args()

    if args.write_golden and args.documents:
        print("--write-golden 不能用于私有 --documents", file=sys.stderr)
        return 2
    if args.documents:
        documents: dict[str, Any] = {}
        for item in args.documents:
            path = pathlib.Path(item)
            parsed = parse_pdf_file(str(path))
            documents[path.name] = {
                "sha256": _sha256(path),
                "parser_version": parsed.get("parser_version"),
                "page_count": parsed.get("page_count"),
                "fidelity": parsed["routing"].get("fidelity") or {},
            }
        payload = {"private": True, "documents": documents}
        target = pathlib.Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"private report written to {target}")
        return 0

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    paths = _public_paths()
    if args.write_golden:
        GOLDEN.write_text(json.dumps(_write(paths, golden), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"updated {GOLDEN}")
        return 0

    report = _check(paths, golden)
    target = pathlib.Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "documents": len(report["documents"])}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 5: 填 observed（手动核对后）**

先人工打开公开 PDF 核对 golden 片段/cell；然后：

```bash
python3 scripts/original_fidelity.py --write-golden
python3 scripts/original_fidelity.py --check
```

Expected: `--write-golden` 只写 `observed`/provenance，不改 `fragments`/`table_cells`；`--check` 返回 `ok: true`。Task 19 不得再次执行 `--write-golden`。

- [ ] **Step 6: 运行测试确认通过**

Run: `cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py -q`

Expected: PASS（2 passed）。

- [ ] **Step 7: 提交**

```bash
git add scripts/original_fidelity.py fixtures/expected/original_fidelity_golden.json server/tests/test_original_fidelity.py
git commit -m "test(fidelity37): add read-only fragment and table-cell golden"
```

### Task 4：保真门禁、标准回退与失败持久化语义

**Files:**
- Modify: `server/app/parsing/pdf_router.py`（原因码）
- Modify: `server/app/parsing/mineru_adapter.py:744-1216, 1303-1423`
- Modify: `server/app/services/documents_persist.py:435-825`
- Test: `server/tests/test_fidelity_fallback.py`
- Test: `server/tests/test_fidelity_rejection.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_fidelity_fallback.py`:

```python
from app.parsing.fidelity import choose_fidelity_candidate


def _report(status: str, failed: list[int], score: float) -> dict:
    return {"status": status, "failed_pages": failed, "score": score}


def test_standard_is_chosen_only_when_better() -> None:
    assert choose_fidelity_candidate(_report("failed", [5], 0.9), _report("passed", [], 1.0)) == "standard"
    assert choose_fidelity_candidate(_report("passed", [], 1.0), _report("passed", [], 1.0)) == "fast"
    assert choose_fidelity_candidate(_report("failed", [3, 5], 0.6), _report("failed", [5], 0.9)) == "standard"
```

`server/tests/test_fidelity_rejection.py`：

```python
from __future__ import annotations

import pathlib

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.errors import CoScienceError
from app.models import Annotation, Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services import documents_persist
from app.services.documents_query import page_payload


def _seed(tmp_path: pathlib.Path) -> tuple[Settings, Database]:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_fid", name="保真", research_direction="解析"))
        session.flush()
        session.add(
            Document(
                id="doc_fid",
                project_id="prj_fid",
                paper_no="P1",
                title="旧解析",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=1,
                status="ready",
                quality="good",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_old", document_id="doc_fid", status="succeeded", parser_version="4.2.3-adapter-5"))
        session.flush()
        session.add(Page(id="pg_old", document_id="doc_fid", parse_run_id="pr_old", pdf_page_index=0, text="旧正文"))
        session.flush()
        session.add(
            Block(
                id="blk_old",
                document_id="doc_fid",
                page_id="pg_old",
                page_index=0,
                block_no=0,
                reading_order=0,
                kind="text",
                section="body",
                indexed=True,
                text="旧正文",
            )
        )
        session.flush()
        session.add(
            Evidence(
                id="ev_old",
                project_id="prj_fid",
                document_id="doc_fid",
                block_id="blk_old",
                page_id="pg_old",
                page_index=0,
                quote_raw="旧正文",
                quote_norm="旧正文",
                quote_hash="old-hash",
                bbox_json=[0.1, 0.1, 0.9, 0.2],
                parser_version="4.2.3-adapter-5",
                state="active",
            )
        )
        session.add(
            Annotation(
                id="ann_old",
                project_id="prj_fid",
                document_id="doc_fid",
                evidence_id="ev_old",
                kind="support",
                comment="旧批注",
                quote="旧正文",
                locator_json={"page_index": 0},
            )
        )
        session.commit()
    return settings, db


def test_evidence_id_collision_is_rejected_before_overwriting(tmp_path: pathlib.Path, monkeypatch) -> None:
    settings, db = _seed(tmp_path)
    monkeypatch.setattr(documents_persist, "build_evidence_id", lambda *args, **kwargs: "ev_old")
    parsed = {
        "page_count": 1,
        "quality": "good",
        "parser_name": "mineru",
        "parser_version": "4.2.3-adapter-6",
        "text_layer_ratio": 1.0,
        "pages": [
            {
                "page_index": 0,
                "width": 600,
                "height": 800,
                "rotation": 0,
                "text": "新正文",
                "text_source": "mineru_native",
                "blocks": [
                    {"block_no": 0, "reading_order": 0, "kind": "text", "block_type": "body", "bbox": [0.1, 0.1, 0.9, 0.2], "text": "新正文", "section": "body", "indexed": True, "char_start": 0, "char_end": 3}
                ],
            }
        ],
    }
    with db.session() as session:
        with pytest.raises(CoScienceError) as caught:
            documents_persist.persist_parse(session, settings, "doc_fid", parsed)
        assert caught.value.code == "EVIDENCE_ID_COLLISION"
        session.rollback()
    with db.session() as session:
        evidence = session.get(Evidence, "ev_old")
        assert evidence is not None and evidence.quote_raw == "旧正文"


def test_fidelity_failure_keeps_old_parse_and_does_not_mark_document_failed(tmp_path: pathlib.Path, monkeypatch) -> None:
    settings, db = _seed(tmp_path)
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
            documents_persist.parse_document(session, settings, "doc_fid")
        assert caught.value.code == "PARSE_FIDELITY_FAILED"
        session.commit()
    with db.session() as session:
        document = session.get(Document, "doc_fid")
        assert document is not None and document.status == "ready"
        runs = session.execute(select(ParseRun).where(ParseRun.document_id == "doc_fid")).scalars().all()
        assert [row.status for row in runs] == ["succeeded"]
        page = session.execute(select(Page).where(Page.document_id == "doc_fid")).scalars().one()
        assert page.text == "旧正文"
        payload = page_payload(session, "doc_fid", 0)
        assert payload["blocks"][0]["text"] == "旧正文"
        assert payload["evidence"][0]["quote"] == "旧正文"
        assert session.get(Annotation, "ann_old") is not None
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_fallback.py tests/test_fidelity_rejection.py -q`

Expected: `tests/test_fidelity_fallback.py` PASS（`choose_fidelity_candidate` 在 Task 1 已实现）；`tests/test_fidelity_rejection.py` FAIL，因为 `parse_document` 的 fidelity 拒绝分支和旧数据保留尚未接入。不要为了制造红基线而修改已通过的 `choose` 测试。

- [ ] **Step 3: 增加原因码与 `_parse_tiered` 门禁**

`pdf_router.py` 的 `REASON_CODES` 和 `UNRESOLVED_REASONS` 加入 `"fidelity_failed"`。

`_parse_tiered` 签名改为：

```python
def _parse_tiered(
    probes: list[PageProbe],
    probe_failed: bool,
    page_count: int,
    page_sizes: Mapping[int, tuple[float, float]],
    executor: _TierExecutor,
    *,
    force_standard: bool = False,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any], dict[str, int]]:
```

函数开头：

```python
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
        plan = RoutePlan("scan", tuple("ocr" for _ in all_pages), (RouteGroup(tuple(all_pages), "basic", "auto"),), {}, ())
        warnings = {"probe_failed": 1}
    else:
        plan = initial_plan(probes)
        warnings = {}
```

在 `unresolved` 初始化之后、`readable` 之前：

```python
    from .fidelity import evaluate_fidelity

    fidelity = evaluate_fidelity(pages, probes, chosen_raw, final_route_list)
    routing["fidelity"] = fidelity.as_dict()
    if fidelity.status == "failed":
        unresolved.add("fidelity_failed")
```

- [ ] **Step 4: `parse_pdf_file` 标准回退**

在非旋转分支 `_parse_tiered` 调用之后：

```python
            fast_fidelity = routing.get("fidelity") or {}
            if fast_fidelity.get("status") == "failed":
                standard_pages, standard_routes, standard_routing, standard_info = _parse_tiered(
                    probes, probe_failed, page_count, page_sizes, executor, force_standard=True
                )
                from .fidelity import choose_fidelity_candidate

                if choose_fidelity_candidate(fast_fidelity, standard_routing.get("fidelity") or {}) == "standard":
                    standard_routing.setdefault("fidelity", {})["fallback"] = "standard"
                    pages, routes, routing, info = standard_pages, standard_routes, standard_routing, standard_info
```

- [ ] **Step 5: `parse_document` 失败分支不写库**

```python
    fidelity = (parsed.get("routing") or {}).get("fidelity") or {}
    if fidelity.get("status") == "failed":
        raise CoScienceError(
            "PARSE_FIDELITY_FAILED",
            message="新解析未通过原文保真门禁；已保留旧解析，原 PDF 仍可阅读。",
            scope={"document_id": document_id},
            detail={
                "failed_pages": list(fidelity.get("failed_pages") or [])[:10],
                "reason_counts": dict(fidelity.get("reason_counts") or {}),
            },
        )
```

不要在 fidelity 分支调用 `mark_parse_failed`。任务运行器把 step 标 failed；Document.status 不变。首次解析失败保持 `imported`。

`_sanitize_routing` 增加 fidelity 白名单（只保留指标，不保留正文）：

```python
    raw_fidelity = routing.get("fidelity")
    if isinstance(raw_fidelity, Mapping) and raw_fidelity.get("status") in {"passed", "failed", "not_applicable"}:
        clean["fidelity"] = {
            "status": raw_fidelity["status"],
            "score": _routing_float(raw_fidelity.get("score")) or 0.0,
            "source_pages": _routing_int(raw_fidelity.get("source_pages")) or 0,
            "failed_pages": [
                page_index
                for value in (raw_fidelity.get("failed_pages") or [])
                if (page_index := _routing_int(value)) is not None
            ][:50],
            "reason_counts": {
                str(key): number
                for key, value in (raw_fidelity.get("reason_counts") or {}).items()
                if isinstance(key, str) and key in REASON_CODES and (number := _routing_int(value)) is not None
            },
            "truncated": bool(raw_fidelity.get("truncated")),
        }
        if raw_fidelity.get("fallback") == "standard":
            clean["fidelity"]["fallback"] = "standard"
```

- [ ] **Step 6: 旧证据复用保护**

在 `_persist_parse_locked` 的 `if evidence_id in existing_evidence:` 内、追加 `reuse_actions` 前：

```python
                existing = existing_evidence[evidence_id]
                if existing.quote_hash != quote_hash(block_text) or normalize_quote(existing.quote_raw) != normalize_quote(block_text):
                    raise CoScienceError(
                        "EVIDENCE_ID_COLLISION",
                        message="解析结果与旧证据 ID 冲突，已拒绝覆盖旧证据。",
                        scope={"document_id": document_id, "evidence_id": evidence_id},
                    )
```

该错误在持久化前抛出，旧数据不受影响；当前解析任务标记失败。哈希碰撞极少，优先保证不沿用错误内容。

- [ ] **Step 7: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_fidelity_fallback.py tests/test_fidelity_rejection.py tests/test_parse_migration.py tests/test_parse_diagnostics.py -q`

Expected: PASS。

- [ ] **Step 8: 提交**

```bash
git add server/app/parsing/pdf_router.py server/app/parsing/mineru_adapter.py server/app/services/documents_persist.py server/tests/test_fidelity_fallback.py server/tests/test_fidelity_rejection.py
git commit -m "feat(fidelity37): gate parses without losing the previous result"
```

---

## Phase 1：证据、数字与标签

### Task 5：kind/block_type 证据过滤与过滤后配额

**Files:**
- Create: `server/app/services/page_filters.py`
- Modify: `server/app/services/retrieval.py:46-164, 167-207`
- Modify: `server/app/services/retrieval_candidates.py:40-145`
- Test: `server/tests/test_page_filters.py`
- Test: `server/tests/test_retrieval_evidence_filters.py`

- [ ] **Step 1: 写过滤谓词测试**

Create `server/tests/test_page_filters.py`:

```python
from app.services.page_filters import PagePosition, cover_page, running_furniture, title_like, usable_evidence


def test_cover_page_requires_no_abstract_and_two_markers() -> None:
    assert cover_page("引用本文：张三. DOI: 10.1234/abc. 在线阅读 您可能感兴趣的其他文章")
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
    assert not title_like("Data availability")
    assert not title_like("N = 87 participants")
    assert not title_like("Feedback improves learning.")
    assert not title_like("87")


def test_short_english_body_is_not_filtered_by_length() -> None:
    assert usable_evidence("text", None, None, "Feedback improves learning.")
    assert usable_evidence("text", "body", "abstract", "Feedback improves learning.")
    assert usable_evidence("text", None, "body", "共 96 名儿童参与。")


def test_legacy_figure_caption_and_headings_are_filtered() -> None:
    assert not usable_evidence("figure_caption", None, None, "Figure 1. Learning curves.")
    assert not usable_evidence("text", "header", None, "Human and Machine Learning")
    assert not usable_evidence("text", None, None, "Discussion")
    assert not usable_evidence("text", None, "references", "Smith J. 2020.")


def test_running_furniture_requires_repeat_and_same_edge_band() -> None:
    header = PagePosition(0, "Human and Machine Learning", (0.1, 0.02, 0.9, 0.04), 800.0, "Human and Machine Learning\nBody text.")
    repeated = PagePosition(1, "Human and Machine Learning", (0.1, 0.03, 0.9, 0.05), 800.0, "Human and Machine Learning\nOther body.")
    body = PagePosition(1, "This is the first body sentence.", (0.1, 0.2, 0.9, 0.25), 800.0, "Header\nThis is the first body sentence.")
    assert running_furniture(header.text, [header, repeated, body])
    assert not running_furniture(body.text, [header, repeated, body])


def test_running_furniture_does_not_drop_a_page_start_body_sentence() -> None:
    first = PagePosition(0, "Feedback improves learning.", (0.1, 0.1, 0.9, 0.15), 800.0, "Feedback improves learning.\nMore body.")
    second = PagePosition(1, "Feedback improves learning.", (0.1, 0.1, 0.9, 0.15), 800.0, "Feedback improves learning.\nOther body.")
    assert not running_furniture("Feedback improves learning.", [first, second])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_filters.py -q`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `page_filters.py`**

```python
"""Page- and block-level evidence filters (FIDELITY37)."""

from __future__ import annotations

import re
from dataclasses import dataclass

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
LEGACY_NON_EVIDENCE_KINDS = frozenset({"figure_caption"})
EXCLUDED_SECTIONS = frozenset({"references", "acknowledgements", "appendix", "supplementary"})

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
_EXPLICIT_HEADER = re.compile(
    r"^(?:PLOS ONE|PLOS One|RESEARCH ARTICLE|OPEN ACCESS|https?://doi|doi:\s*10\.|第\s*\d+\s*页|\d+\s*/\s*\d+$)",
    re.I,
)


@dataclass(frozen=True)
class PagePosition:
    page_index: int
    text: str
    bbox: tuple[float, float, float, float] | None
    page_height: float | None
    page_text: str


def _normalise(text: str) -> str:
    return " ".join((text or "").split())


def cover_page(text: str) -> bool:
    lowered = _normalise(text).lower()
    if not lowered:
        return False
    if "摘要" in lowered or "abstract" in lowered:
        return False
    return sum(1 for marker in COVER_MARKERS if marker in lowered) >= 2


def title_like(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    remainder = _TRAILING.sub("", stripped)
    if not remainder:
        return False
    remainder = _NUMBER_PREFIX.sub("", remainder).strip()
    if not remainder:
        return False
    return remainder.lower() in _SECTION_HEADING_WORDS or remainder in _SECTION_HEADING_ZH


def usable_evidence(
    block_kind: str | None,
    block_type: str | None,
    section: str | None,
    text: str,
) -> bool:
    if block_type in NON_EVIDENCE_BLOCK_TYPES or block_kind in LEGACY_NON_EVIDENCE_KINDS:
        return False
    if section in EXCLUDED_SECTIONS:
        return False
    if title_like(text):
        return False
    return bool(_normalise(text))


def running_furniture(text: str, positions: list[PagePosition]) -> bool:
    normalised = _normalise(text)
    if not normalised:
        return False
    hits = [position for position in positions if _normalise(position.text) == normalised]
    pages = {position.page_index for position in hits}
    if len(pages) < 2:
        return False
    edge_bands: set[str] = set()
    for position in hits:
        if position.bbox is None or not position.page_height:
            continue
        center = (position.bbox[1] + position.bbox[3]) / 2
        if center < 0.12:
            edge_bands.add("top")
        elif center > 0.88:
            edge_bands.add("bottom")
    if edge_bands:
        return True
    return bool(_EXPLICIT_HEADER.search(normalised))


def evidence_allowed(
    *,
    block_kind: str | None,
    block_type: str | None,
    section: str | None,
    text: str,
    position: PagePosition | None,
    positions: list[PagePosition],
) -> bool:
    if not usable_evidence(block_kind, block_type, section, text):
        return False
    if position is not None and position.page_index == 0 and cover_page(position.page_text):
        return False
    if position is not None and running_furniture(text, positions):
        return False
    return True
```

- [ ] **Step 4: 写候选与检索测试**

Create `server/tests/test_retrieval_evidence_filters.py`:

```python
from __future__ import annotations

import pathlib

from app.config import Settings
from app.db import Database
from app.models import Base, Block, Document, Evidence, Page, ParseRun, Project
from app.services.retrieval import candidates_for_document, search


def _seed(tmp_path: pathlib.Path) -> tuple[Settings, Database]:
    settings = Settings(mode="mock", data_dir=tmp_path / "data", log_dir=tmp_path / "logs")
    db = Database(settings)
    Base.metadata.create_all(db.engine)
    with db.session() as session:
        session.add(Project(id="prj_filter", name="过滤", research_direction="反馈"))
        session.flush()
        session.add(
            Document(
                id="doc_filter",
                project_id="prj_filter",
                paper_no="P3",
                title="过滤",
                file_sha256="hash",
                stored_path="synthetic.pdf",
                page_count=3,
                status="ready",
            )
        )
        session.flush()
        session.add(ParseRun(id="pr_filter", document_id="doc_filter", status="succeeded"))
        session.flush()
        pages = {}
        for index, text in (
            (0, "引用本文 DOI 在线阅读 您可能感兴趣的其他文章 反馈"),
            (1, "Discussion\n反馈\nTable 1. 结果\nFigure 1. 图"),
            (2, "摘要：反馈 improves learning. 本研究共有 96 名儿童参与。"),
        ):
            page = Page(id=f"pg_filter_{index}", document_id="doc_filter", parse_run_id="pr_filter", pdf_page_index=index, text=text, height=800, width=600)
            pages[index] = page
            session.add(page)
        session.flush()
        for ordinal, (index, text, kind, block_type) in enumerate((
            (0, "引用本文 DOI 在线阅读 您可能感兴趣的其他文章 反馈", "text", None),
            (1, "Discussion", "text", "heading"),
            (1, "反馈", "text", "heading"),
            (1, "Table 1. 结果", "table", "table_caption"),
            (1, "Figure 1. 图", "figure_caption", None),
            (2, "摘要：反馈 improves learning. 本研究共有 96 名儿童参与。", "text", "body"),
        )):
            block = Block(
                id=f"blk_filter_{ordinal}",
                document_id="doc_filter",
                page_id=pages[index].id,
                page_index=index,
                block_no=0,
                reading_order=0,
                kind=kind,
                block_type=block_type,
                section="body" if index == 2 else None,
                indexed=True,
                text=text,
                bbox_json=[0.1, 0.1, 0.9, 0.2],
            )
            session.add(block)
            session.flush()
            session.add(
                Evidence(
                    id=f"ev_filter_{ordinal}",
                    project_id="prj_filter",
                    document_id="doc_filter",
                    block_id=block.id,
                    page_id=page.id,
                    page_index=index,
                    quote_raw=text,
                    quote_norm=text.lower(),
                    quote_hash=f"hash-{index}-{len(text)}",
                    bbox_json=[0.1, 0.1, 0.9, 0.2],
                    char_start=0,
                    char_end=len(text),
                    parser_version="4.2.3-adapter-6",
                    state="active",
                    confidence="high",
                )
            )
        session.commit()
    return settings, db


def test_candidates_skip_cover_titles_and_legacy_captions(tmp_path: pathlib.Path) -> None:
    settings, db = _seed(tmp_path)
    with db.session() as session:
        selected = candidates_for_document(session, "prj_filter", "doc_filter", limit=12)
        assert [item.quote_raw for item in selected] == ["摘要：反馈 improves learning. 本研究共有 96 名儿童参与。"]


def test_search_still_returns_valid_body_after_filtered_titles(tmp_path: pathlib.Path) -> None:
    settings, db = _seed(tmp_path)
    with db.session() as session:
        result = search(session, project_id="prj_filter", query="反馈", document_ids=["doc_filter"], limit=10)
        assert [item["quote"] for item in result["results"]] == ["摘要：反馈 improves learning. 本研究共有 96 名儿童参与。"]
```

- [ ] **Step 5: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_filters.py tests/test_retrieval_evidence_filters.py -q`

Expected: FAIL，模块/过滤不存在；有效正文被标题/封面挤掉。

- [ ] **Step 6: 修改 `candidates_for_document`**

```python
from ..models import Block, Document, Evidence, Page
from .page_filters import PagePosition, evidence_allowed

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
    positions = {
        evidence.id: PagePosition(
            page.pdf_page_index,
            block.text or "",
            tuple(block.bbox_json or ()) if block.bbox_json else None,
            page.height,
            page.text or "",
        )
        for evidence, block, page in rows
    }
    all_positions = list(positions.values())
    kept = [
        (evidence, block)
        for evidence, block, page in rows
        if evidence_allowed(
            block_kind=block.kind,
            block_type=block.block_type,
            section=block.section,
            text=block.text or "",
            position=positions[evidence.id],
            positions=all_positions,
        )
    ]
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

- [ ] **Step 7: 检索 overfetch、过滤后 quota**

`retrieval_candidates.py` 顶部 `from ..models import Block, Document, Evidence, Page`；精确改动：

1. `collect_candidates` 签名加 `offset: int = 0`；FTS SQL 末尾改 `" ORDER BY score LIMIT :lim OFFSET :off"`，params 增加 `"lim": limit, "off": offset`；LIKE 分支改 `stmt.offset(offset).limit(limit)`。
2. `EvidenceContext` 增加字段：

```python
    blocks: dict[str, Block]
    page_texts: dict[str, str]
    positions: dict[str, PagePosition]
```

3. `load_evidence_context` 在现有 `sections` 之后加：

```python
    blocks = {
        block.id: block
        for block in session.execute(select(Block).where(Block.id.in_(block_ids))).scalars().all()
    }
    page_ids = {block.page_id for block in blocks.values()}
    pages = {
        page.id: page
        for page in session.execute(select(Page).where(Page.id.in_(page_ids))).scalars().all()
    }
    positions = {
        block_id: PagePosition(
            block.page_index,
            block.text or "",
            tuple(block.bbox_json or ()) if block.bbox_json else None,
            pages[block.page_id].height if block.page_id in pages else None,
            (pages[block.page_id].text or "") if block.page_id in pages else "",
        )
        for block_id, block in blocks.items()
    }
    page_texts = {
        evidence.page_id: pages[evidence.page_id].text or ""
        for evidence in evidence_rows.values()
        if evidence.page_id in pages
    }
```

返回对象加 `blocks=blocks, page_texts=page_texts, positions=positions`。

`retrieval.py`：

```python
from .page_filters import cover_page, evidence_allowed


def _filter_reason(context: EvidenceContext, evidence: Evidence) -> str | None:
    block = context.blocks.get(evidence.block_id)
    if block is None:
        return "missing_block"
    position = context.positions.get(evidence.block_id)
    positions = list(context.positions.values())
    if position is not None and evidence.page_index == 0 and cover_page(position.page_text):
        return "cover_page"
    if not evidence_allowed(
        block_kind=block.kind,
        block_type=block.block_type,
        section=block.section,
        text=block.text or "",
        position=position,
        positions=positions,
    ):
        return "furniture_or_heading"
    return None


def search(
    session: Session,
    *,
    project_id: str,
    query: str,
    document_ids: list[str] | None = None,
    limit: int = 12,
    per_document: int = 4,
    run_id: str | None = None,
) -> dict[str, Any]:
    query = (query or "").strip()
    if not query:
        return {"strategy": "none", "results": [], "trace_id": None}
    candidate_limit = min(400, max(limit * 4, 48))
    strategy = "none"
    scored: list[tuple[float, Evidence]] = []
    filtered: dict[str, int] = {}
    scope_ids = _active_scope_ids(session, project_id=project_id, document_ids=document_ids)
    for offset in (0, candidate_limit):
        candidates = collect_candidates(
            session,
            project_id=project_id,
            query=query,
            document_ids=scope_ids,
            limit=candidate_limit,
            offset=offset,
        )
        strategy = candidates.strategy
        rows = list(candidates.rows)
        if not rows:
            break
        context = load_evidence_context(session, project_id=project_id, evidence_ids=[item[0] for item in rows])
        for evidence_id, score in rows:
            evidence = context.evidence.get(evidence_id)
            if evidence is None or evidence.state != "active":
                continue
            if document_ids and evidence.document_id not in document_ids:
                continue
            if evidence.document_id not in context.active_document_ids:
                continue
            reason = _filter_reason(context, evidence)
            if reason is not None:
                filtered[reason] = filtered.get(reason, 0) + 1
                continue
            weight = SECTION_WEIGHT.get(context.sections.get(evidence.block_id) or "", 1.0)
            scored.append((weight - score, evidence))
        if len(scored) >= limit:
            break
    if not scored:
        trace = _write_trace(
            session,
            project_id=project_id,
            run_id=run_id,
            query=query,
            document_ids=document_ids,
            candidates=[],
            strategy=strategy,
            filtered=filtered,
        )
        return {"strategy": strategy, "results": [], "trace_id": trace.id}
    scored.sort(key=lambda item: item[0], reverse=True)
    selected = apply_per_document_quota(scored, per_document=per_document, limit=limit)
    results = [
        {
            "evidence_id": evidence.id,
            "document_id": evidence.document_id,
            "paper_no": context.documents[evidence.document_id].paper_no if evidence.document_id in context.documents else "",
            "title": context.documents[evidence.document_id].title if evidence.document_id in context.documents else "",
            "page_index": evidence.page_index,
            "page_number": evidence.page_index + 1,
            "bbox": evidence.bbox_json,
            "quote": evidence.quote_raw,
            "section": context.sections.get(evidence.block_id),
            "state": evidence.state,
        }
        for evidence in selected
    ]
    trace = _write_trace(
        session,
        project_id=project_id,
        run_id=run_id,
        query=query,
        document_ids=document_ids,
        candidates=[{"evidence_id": item["evidence_id"], "document_id": item["document_id"]} for item in results],
        strategy=strategy,
        filtered=filtered,
    )
    return {"strategy": strategy, "results": results, "trace_id": trace.id}
```

`_write_trace` 加参数并写入：

```python
def _write_trace(
    session: Session,
    *,
    project_id: str,
    run_id: str | None,
    query: str,
    document_ids: list[str] | None,
    candidates: list[Any],
    strategy: str,
    filtered: dict[str, int] | None = None,
) -> RetrievalTrace:
    trace = RetrievalTrace(
        id=new_id("rt"),
        project_id=project_id,
        run_id=run_id,
        query=query,
        filters_json={"document_ids": document_ids or [], "filtered": filtered or {}},
        candidates_json=candidates,
        strategy=strategy,
    )
    session.add(trace)
    return trace
```

- [ ] **Step 8: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_filters.py tests/test_retrieval_evidence_filters.py tests/test_quality_retrieval_chat.py tests/test_review_retrieval_chat.py -q`

Expected: PASS；负向检索 hit_count 语义未改。

- [ ] **Step 9: 提交**

```bash
git add server/app/services/page_filters.py server/app/services/retrieval.py server/app/services/retrieval_candidates.py server/tests/test_page_filters.py server/tests/test_retrieval_evidence_filters.py
git commit -m "fix(fidelity37): filter evidence by kind and quota after filtering"
```

### Task 6：数字与 clean not_reported

**Files:**
- Modify: `server/app/services/numeric.py`
- Modify: `server/app/services/paper_cards.py:364-372, 1725-1745, 1780-1800`
- Test: `server/tests/test_numeric_identifiers.py`
- Test: `server/tests/test_review_status_filters.py`

- [ ] **Step 1: 写失败测试**

`server/tests/test_numeric_identifiers.py` 追加：

```python
def test_glued_measurements_are_recovered_on_evidence_side() -> None:
    assert verify_numbers("10,000 samples and 500 features", ["datasetswithupto10,000samplesand500features"]).ok


def test_model_versions_are_not_measurements() -> None:
    assert verify_numbers("CatBoost 9 and XGBoost 7 were compared on 10,000 samples.", ["CatBoost9 and XGB7 on 10,000 samples"]).ok


def test_small_scale_facts_are_still_checked() -> None:
    assert verify_numbers("共三组，每组 7 分。", ["共三组，每组 7 分。"]).ok
    assert not verify_numbers("共三组，每组 7 分。", ["共两组，每组 6 分。"]).ok


def test_doi_and_uuid_are_not_measurements() -> None:
    assert verify_numbers("doi:10.1234/abcd", ["doi:10.1234/abcd"]).ok
    assert verify_numbers("8e02236d-053f-4302-8a1d-0e2550afc78f", []).ok


def test_real_unsupported_count_still_fails() -> None:
    assert not verify_numbers("999 samples", ["96 samples"]).ok
```

Create `server/tests/test_review_status_filters.py`:

```python
from app.services.paper_cards import _item_needs_review


def test_clean_not_reported_does_not_need_review() -> None:
    assert not _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported"}, [])


def test_not_reported_conflict_needs_review() -> None:
    assert _item_needs_review({"text": "论文未报告样本量。", "statement_type": "not_reported_conflict"}, [])


def test_unverified_needs_review() -> None:
    assert _item_needs_review({"text": "样本量较大。", "statement_type": "unverified"}, [])


def test_direct_without_evidence_needs_review() -> None:
    assert _item_needs_review({"text": "样本为 96 人。", "statement_type": "direct"}, [])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_numeric_identifiers.py tests/test_review_status_filters.py -q`

Expected: FAIL：粘连/模型版本/中文小单位/clean not_reported。

- [ ] **Step 3: numeric 修复**

在 `numeric.py` 增加：

```python
_GLUED_UNIT = (
    r"(?:samples?|features?|participants?|subjects?|children|students?|years?|points?|"
    r"images?|classes?|groups?|conditions?|trials?|sites?|items?)"
)
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
CN_NUMBER = re.compile(r"([一二两三四五六七八九十])\s*(组|名|人|项|条|种|类|分)")
_MODEL_NAME = re.compile(
    r"(catboost|xgboost|xgb|lgbm|lightgbm|resnet|bert|gpt|vit|roberta|deberta|llama|qwen|"
    r"mobilenet|efficientnet|yolo|t5|clip|sam|convnext|whisper|version|v)\s*$",
    re.I,
)


def _deglue_measurements(text: str) -> str:
    text = re.sub(rf"(?<=\d)(?={_GLUED_UNIT}\b)", " ", text)
    text = re.sub(r"(?<=[A-Za-z])(?=\d{1,3}(?:,\d{3})+(?![0-9]))", " ", text)
    text = re.sub(rf"(?<=[A-Za-z])(?=\d+(?={_GLUED_UNIT}\b))", " ", text)
    return text


def _cn_values(text: str) -> list[tuple[float, str]]:
    return [(float(_CN_DIGITS[match.group(1)]), match.group(2)) for match in CN_NUMBER.finditer(text)]


def _is_model_version(text: str, start: int) -> bool:
    return bool(_MODEL_NAME.search(text[max(0, start - 24) : start]))
```

把 `NUMBER` 的单位分支改为：

```python
    r"(%|％|名|人|岁|组|次|分钟|天|周|个月|月|年|万|千|分|项|个|条|种|类|"
    r"participants?|children|students?|years?|points?|" + _SCALE_UNIT + r")?",
```

`CRITICAL_UNITS` 增加 `分/项/个/条/种/类`。

`_values` 开头仅在 `evidence_side` 时：

```python
    if evidence_side:
        text = _deglue_measurements(text)
```

`_values` 末尾返回前加：

```python
    values.extend(_cn_values(text))
```

`verify_numbers`：

- 不调用 `_deglue_measurements`（claim 侧保持原文）。
- `evidence_values` 已含 evidence 侧去粘连和 CN。
- 在 NUMBER 循环中，`_critical` 前加：

```python
        if _is_model_version(text, start):
            continue
```

- 在 NUMBER 循环后加：

```python
    for match in CN_NUMBER.finditer(text):
        value = float(_CN_DIGITS[match.group(1)])
        unit = match.group(2)
        if _supported(value, unit, evidence_values):
            continue
        issues.append(NumericIssue(token=match.group(0), reason=f"引用原文中未找到可对应的数值 {match.group(0)}"))
```

`_critical` 保持：

```python
def _critical(value: float, unit: str, context: str) -> bool:
    if unit in CRITICAL_UNITS:
        return True
    if float(value).is_integer() and value >= 10:
        return True
    return bool(MEASURE_CONTEXT.search(context))
```

不要恢复“整数 <10 一律非关键”。

- [ ] **Step 4: `_item_needs_review`**

```python
def _item_needs_review(item: dict[str, Any], evidence_ids: list[str]) -> bool:
    statement_type = item.get("statement_type", "direct")
    if item.get("verification_note") or statement_type in ("unverified", "not_reported_conflict"):
        return True
    if statement_type == "not_reported":
        return False
    text = item.get("text")
    blank_text = isinstance(text, str) and not text.strip()
    return not evidence_ids or (blank_text and bool(evidence_ids))
```

字段/模板 claim 的 status 使用：

```python
                status=(
                    "needs_review"
                    if needs_review
                    else ("not_reported" if statement_type == "not_reported" else "ok")
                ),
```

- [ ] **Step 5: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_numeric_identifiers.py tests/test_review_status_filters.py tests/test_quality_cards.py tests/test_quality_retrieval_chat.py -q`

Expected: PASS。

- [ ] **Step 6: 提交**

```bash
git add server/app/services/numeric.py server/app/services/paper_cards.py server/tests/test_numeric_identifiers.py server/tests/test_review_status_filters.py
git commit -m "fix(fidelity37): keep small facts and clean not_reported"
```

### Task 7：聊天核验聚合与标签 UI

**Files:**
- Modify: `server/app/services/chat.py:1075-1155`
- Modify: `apps/web/src/api/types.ts:223-258`
- Modify: `apps/web/src/features/chat/Thread.tsx:120-205`
- Modify: `apps/web/src/features/papers/OverviewPage.tsx:365-380`
- Create: `apps/web/src/features/status/StatusBadge.tsx`
- Test: `server/tests/test_chat_verification_split.py`
- Test: `apps/web/tests/status-badges.test.tsx`
- Test: `apps/web/tests/verification-summary.test.tsx`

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


def test_clean_citation_has_no_note_or_checks() -> None:
    evidence = SimpleNamespace(quote_raw="Participants were 96 children.")
    block = _citation_block("样本为 96 名儿童。", ["ev_1"], {"ev_1": evidence})
    assert block["verification"] == {"model_note": None, "checks": [], "needs_review": False}
    assert block["citation_state"] == "verified"
```

Create `apps/web/tests/status-badges.test.tsx`:

```tsx
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatusBadge } from "../src/features/status/StatusBadge";

describe("状态标签", () => {
  it("只显示需要复核的标签", () => {
    render(<StatusBadge kind="needs_review" detail="引用原文中未找到可对应的数值 999" />);
    expect(screen.getByText("待核验")).toBeInTheDocument();
    expect(screen.getByTitle(/999/)).toBeInTheDocument();
  });

  it("干净 not_reported 显示未报告", () => {
    render(<StatusBadge kind="not_reported" />);
    expect(screen.getByText("未报告（已做否定检索）")).toBeInTheDocument();
  });

  it("没有默认通过徽标", () => {
    const { container } = render(<StatusBadge kind="none" />);
    expect(container.textContent).toBe("");
  });
});
```

Create `apps/web/tests/verification-summary.test.tsx`:

```tsx
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "../src/api/types";
import { MessageBlocks } from "../src/features/chat/Thread";

vi.mock("../src/components/EvidenceChip", () => ({
  EvidenceChip: ({ evidenceId }: { evidenceId: string }) => <span>{evidenceId}</span>,
}));

function message(content: ChatMessage["content"]): ChatMessage {
  return {
    id: "msg_1",
    seq: 1,
    role: "assistant",
    status: "complete",
    run_id: null,
    content,
    used_document_ids: [],
  };
}

const base = {
  blocks: [
    {
      type: "citation" as const,
      text: "样本为 999 名儿童。",
      evidence_ids: ["ev_1"],
      citation_state: "unverified",
      verification_note: "模型不确定样本量",
      verification: { model_note: "模型不确定样本量", checks: [{ kind: "numeric" as const, detail: "未找到 999" }], needs_review: true },
    },
  ],
};

describe("消息级核验摘要", () => {
  it("重复说明只出现一次，且不显示通用待核验徽标", () => {
    render(<MessageBlocks message={message({ ...base, verification_summary: { needs_review_count: 1, model_notes: ["模型不确定样本量"], deterministic_checks: [{ kind: "numeric", detail: "未找到 999" }] } })} />);
    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
    expect(screen.queryByText("待核验")).toBeNull();
    expect(screen.getAllByText("数字未对上").length).toBeGreaterThan(0);
  });

  it("流式增量更新摘要而不是重复", () => {
    const { rerender } = render(<MessageBlocks message={message({ blocks: [], verification_summary: { needs_review_count: 0, model_notes: [], deterministic_checks: [] } })} />);
    rerender(<MessageBlocks message={message({ ...base, verification_summary: { needs_review_count: 1, model_notes: ["模型不确定样本量"], deterministic_checks: [{ kind: "numeric", detail: "未找到 999" }] } })} />);
    expect(screen.getByText("1 条引用需复核")).toBeInTheDocument();
    expect(screen.getAllByText(/模型不确定样本量/)).toHaveLength(1);
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_verification_split.py -q`；`corepack pnpm --dir apps/web exec vitest run tests/status-badges.test.tsx tests/verification-summary.test.tsx`

Expected: FAIL。

- [ ] **Step 3: 后端 `_citation_block` 与 summary**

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
        "verification": {"model_note": model_note, "checks": checks, "needs_review": bool(note)},
        "verification_note": note,
    }
```

`_build_answer_content` 无证据分支：

```python
        if not evidence_ids:
            blocks.append({"type": "text", "text": text, "uncited": True})
            continue
```

删除 `block["text"] = f"（待核验：{note}）{text}"`。返回前：

```python
        "verification_notes": list(dict.fromkeys(verification_notes)),
        "verification_summary": _verification_summary(blocks),
```

新增：

```python
def _verification_summary(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    citations = [block for block in blocks if block.get("type") == "citation"]
    uncited = [block for block in blocks if block.get("uncited")]
    notes: list[str] = []
    checks: list[dict[str, str]] = []
    for block in citations:
        verification = block.get("verification") or {}
        if verification.get("model_note"):
            notes.append(verification["model_note"])
        for check in verification.get("checks") or []:
            checks.append(check)
    needs_review = sum(1 for block in citations if block.get("citation_state") == "unverified") + len(uncited)
    return {
        "needs_review_count": needs_review,
        "model_notes": list(dict.fromkeys(notes)),
        "deterministic_checks": list({(check["kind"], check["detail"]): check for check in checks}.values()),
    }
```

- [ ] **Step 4: 前端类型与 StatusBadge**

`apps/web/src/api/types.ts` `MessageBlock`：

```ts
  verification_note?: string;
  verification?: {
    model_note?: string | null;
    checks?: Array<{ kind: "numeric" | "direction"; detail: string }>;
    needs_review?: boolean;
  };
  uncited?: boolean;
```

`ChatMessage.content`：

```ts
    verification_notes?: string[];
    verification_summary?: {
      needs_review_count: number;
      model_notes: string[];
      deterministic_checks: Array<{ kind: "numeric" | "direction"; detail: string }>;
    };
```

`StatusBadge.tsx`：

```tsx
const LABELS = {
  needs_review: { text: "待核验", tone: "danger", title: "确定性检查失败或证据冲突" },
  not_reported: { text: "未报告（已做否定检索）", tone: "warn", title: "论文明确未报告该维度" },
  not_reported_conflict: { text: "待核验（否定检索命中）", tone: "danger", title: "模型称未报告，但正文检索到证据" },
  none: { text: "", tone: "ok", title: "" },
} as const;

export type StatusKind = keyof typeof LABELS;

export function StatusBadge({ kind, detail }: { kind: StatusKind; detail?: string | null }) {
  const spec = LABELS[kind];
  if (!spec.text) return null;
  return (
    <span className={`badge badge-${spec.tone}`} title={detail ? `${spec.title}：${detail}` : spec.title} data-status={kind}>
      {spec.text}
    </span>
  );
}
```

- [ ] **Step 5: Thread 消息级聚合**

在 `Thread.tsx` 中增加：

```tsx
function VerificationSummary({ content }: { content: NonNullable<ChatMessage["content"]> }) {
  const summary = content.verification_summary;
  const fallbackNotes = content.verification_notes ?? [];
  const notes = summary?.model_notes?.length ? summary.model_notes : fallbackNotes;
  const checks = summary?.deterministic_checks ?? [];
  const count = summary?.needs_review_count ?? notes.length + checks.length;
  if (!count && !notes.length && !checks.length) return null;
  return (
    <details className="verification-summary">
      <summary>{count} 条引用需复核</summary>
      <ul>
        {notes.map((note) => <li key={`note-${note}`}>模型自述：{note}</li>)}
        {checks.map((check) => <li key={`${check.kind}-${check.detail}`}>{check.kind === "numeric" ? "数字未对上" : "方向冲突"}：{check.detail}</li>)}
      </ul>
    </details>
  );
}
```

citation 块改为：

```tsx
          if (block.type === "citation") {
            return (
              <div key={index} className="citation-block">
                <span>{block.text}</span>
                {(block.verification?.checks ?? []).map((check) => (
                  <span key={`${check.kind}-${check.detail}`} className="badge badge-warn" title={check.detail}>
                    {check.kind === "numeric" ? "数字未对上" : "方向冲突"}
                  </span>
                ))}
                <div className="citation-row">
                  {(block.evidence_ids ?? []).map((evidenceId) => <EvidenceChip key={evidenceId} evidenceId={evidenceId} />)}
                </div>
              </div>
            );
          }
```

无证据 text block：

```tsx
          if (block.type === "text" && block.uncited) {
            return (
              <span key={index} className="citation-block">
                {block.text}
                <span className="badge">无引用证据</span>
              </span>
            );
          }
```

在 `blocks.map` 之后、`AssistantTrace` 之前加 `<VerificationSummary content={content} />`。

- [ ] **Step 6: Overview 去重**

在两个文件顶部加入：

```tsx
import { StatusBadge } from "../status/StatusBadge";
```

在 `OverviewPage.tsx` 顶部 `useMemo`：

```tsx
  const verificationNotes = useMemo(
    () => [...new Set((detail.data?.card?.summary_sentences ?? []).map((item) => item.verification_note).filter(Boolean))],
    [detail.data?.card?.summary_sentences],
  );
```

摘要行只保留：

```tsx
                      {sentence.status === "needs_review" ? <StatusBadge kind="needs_review" /> : null}
                      {sentence.statement_type === "not_reported" ? <StatusBadge kind="not_reported" /> : null}
                      {sentence.statement_type === "not_reported_conflict" ? <StatusBadge kind="not_reported_conflict" /> : null}
```

删除行内 `verification_note` 文本；在摘要卡底部加：

```tsx
              {verificationNotes.length ? (
                <details className="verification-summary">
                  <summary>核验说明（{verificationNotes.length}）</summary>
                  <ul>{verificationNotes.map((note) => <li key={note}>{note}</li>)}</ul>
                </details>
              ) : null}
```

- [ ] **Step 7: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_chat_verification_split.py tests/test_model01_chat_output.py -q`；`corepack pnpm --dir apps/web exec vitest run tests/status-badges.test.tsx tests/verification-summary.test.tsx tests/stream08-thread.test.tsx`

Expected: PASS。

- [ ] **Step 8: 提交**

```bash
git add server/app/services/chat.py apps/web/src/api/types.ts apps/web/src/features/chat/Thread.tsx apps/web/src/features/papers/OverviewPage.tsx apps/web/src/features/status/StatusBadge.tsx server/tests/test_chat_verification_split.py apps/web/tests/status-badges.test.tsx apps/web/tests/verification-summary.test.tsx
git commit -m "fix(fidelity37): aggregate citation review notes"
```

### Task 8：页面 evidence 暴露 block_id

**Files:**
- Modify: `server/app/services/documents_query.py:304-306`
- Modify: `apps/web/src/api/types.ts:337-355`
- Test: `server/tests/test_page_payload_block_id.py`

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_page_payload_block_id.py`（使用 Task 4 的 `_seed` 模式，创建 Project/Document/ParseRun/Page/Block/Evidence，调用 `page_payload`）：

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
        session.add(Document(id="doc_payload", project_id="prj_payload", paper_no="P1", title="页面", file_sha256="hash", stored_path="synthetic.pdf", page_count=1, status="ready"))
        session.flush()
        session.add(ParseRun(id="pr_payload", document_id="doc_payload", status="succeeded"))
        session.flush()
        session.add(Page(id="pg_payload", document_id="doc_payload", parse_run_id="pr_payload", pdf_page_index=0, width=600, height=800, text="Participants were 96 children."))
        session.flush()
        session.add(Block(id="blk_payload", document_id="doc_payload", page_id="pg_payload", page_index=0, block_no=0, reading_order=0, kind="text", section="methods", indexed=True, text="Participants were 96 children."))
        session.flush()
        session.add(Evidence(id="ev_payload", project_id="prj_payload", document_id="doc_payload", block_id="blk_payload", page_id="pg_payload", page_index=0, quote_raw="Participants were 96 children.", quote_norm="participants were 96 children.", quote_hash="hash-ev", bbox_json=[0.1, 0.1, 0.9, 0.2], char_start=0, char_end=32, parser_version="4.2.3-adapter-6", state="active", confidence="high"))
        session.commit()
        payload = page_payload(session, "doc_payload", 0)
        assert payload["evidence"][0]["block_id"] == "blk_payload"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_payload_block_id.py -q`

Expected: FAIL，KeyError。

- [ ] **Step 3: 增加字段与类型**

`documents_query.py` evidence 列表：

```python
        "evidence": [
            {"id": e.id, "block_id": e.block_id, "bbox": e.bbox_json, "quote": e.quote_raw, "state": e.state}
            for e in evidence
        ],
```

`types.ts`：

```ts
  evidence: Array<{ id: string; block_id?: string | null; bbox: number[]; quote: string; state: string }>;
```

- [ ] **Step 4: 运行测试**

Run: `cd server && .venv/bin/python -m pytest tests/test_page_payload_block_id.py tests/test_parse_migration.py -q`

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add server/app/services/documents_query.py apps/web/src/api/types.ts server/tests/test_page_payload_block_id.py
git commit -m "feat(fidelity37): expose evidence block ids"
```

---

## Phase 2：原文阅读器

### Task 9：PDF 文档加载与可取消文本层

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
  it("sets --scale-factor and cancels the native layer", async () => {
    const container = document.createElement("div");
    const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
    const viewport = { scale: 2, width: 1224, height: 1584 };

    const handle = renderTextLayer({ TextLayer } as never, page as never, container, viewport as never);
    await handle.completion;

    expect(container.style.getPropertyValue("--scale-factor")).toBe("2");
    expect(TextLayer).toHaveBeenCalledWith({ textContentSource: { items: [] }, container, viewport });
    handle.cancel();
    expect(layer.cancel).toHaveBeenCalledTimes(1);
  });

  it("can be cancelled before render starts", async () => {
    let resolveContent: (value: { items: never[] }) => void = () => undefined;
    const textContent = new Promise<{ items: never[] }>((resolve) => { resolveContent = resolve; });
    const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockReturnValue(textContent) };
    const handle = renderTextLayer({ TextLayer } as never, page as never, document.createElement("div"), { scale: 1, width: 600, height: 800 } as never);
    handle.cancel();
    resolveContent({ items: [] });
    await handle.completion;
    expect(TextLayer).not.toHaveBeenCalled();
  });

  it("propagates a layer render failure instead of swallowing it", async () => {
    const layer = { render: vi.fn().mockRejectedValue(new Error("cmap missing")), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
    await expect(
      renderTextLayer({ TextLayer } as never, page as never, document.createElement("div"), { scale: 1, width: 600, height: 800 } as never).completion,
    ).rejects.toThrow("cmap missing");
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/pdf-text-layer.test.ts`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `pdfTextLayer.ts`**

```ts
import type { PDFPageProxy, PageViewport, TextLayer as PdfTextLayer } from "pdfjs-dist";

export interface TextLayerHandle {
  completion: Promise<void>;
  cancel: () => void;
}

export function renderTextLayer(
  pdfjs: typeof import("pdfjs-dist"),
  page: PDFPageProxy,
  container: HTMLElement,
  viewport: PageViewport,
): TextLayerHandle {
  let cancelled = false;
  let layer: PdfTextLayer | null = null;
  const completion = (async () => {
    container.replaceChildren();
    container.style.setProperty("--scale-factor", String(viewport.scale));
    container.style.width = `${viewport.width}px`;
    container.style.height = `${viewport.height}px`;
    const textContent = await page.getTextContent();
    if (cancelled) return;
    layer = new pdfjs.TextLayer({ textContentSource: textContent, container, viewport });
    await layer.render();
  })();
  return {
    completion,
    cancel: () => {
      cancelled = true;
      layer?.cancel();
    },
  };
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
        const options = buildPdfDocumentOptions(apiUrl(`/api/v1/documents/${paperId}/file`), authHeaders());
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

Expected: PASS；无新依赖。

- [ ] **Step 6: 提交**

```bash
git add apps/web/src/features/pdf/usePdfDocument.ts apps/web/src/features/pdf/pdfTextLayer.ts apps/web/tests/pdf-text-layer.test.ts
git commit -m "feat(fidelity37): load pdf documents and native text layers with cancellation"
```

### Task 10：证据绑定（block_id 优先，quote/bbox 兜底）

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
  it("prefers block_id over a duplicate quote", () => {
    expect(evidenceBlockId({ id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "Shared running header" }, blocks)).toBe("blk_b");
  });

  it("falls back to a unique normalized quote and then bbox", () => {
    expect(evidenceBlockId({ id: "ev_q", bbox: [0.1, 0.2, 0.9, 0.23], quote: "shared   running header" }, [blocks[1]])).toBe("blk_b");
    expect(evidenceBlockId({ id: "ev_x", bbox: [0.1, 0.201, 0.89, 0.229], quote: "different" }, blocks)).toBe("blk_b");
  });

  it("returns every intersecting evidence for a selection", () => {
    const page = {
      evidence: [
        { id: "ev_top", block_id: "blk_a", bbox: [0.1, 0.05, 0.9, 0.08], quote: "top" },
        { id: "ev_bottom", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "bottom" },
      ],
    } as PagePayload;
    const hits = evidenceHitsForRects({ left: 0, top: 0, width: 600, height: 800 }, [{ left: 50, top: 30, right: 550, bottom: 200 }], page.evidence);
    expect(hits.map((hit) => hit.evidenceId)).toEqual(["ev_top", "ev_bottom"]);
  });

  it("builds a single map for the reflow view", () => {
    const page = { evidence: [{ id: "ev_b", block_id: "blk_b", bbox: [0.1, 0.2, 0.9, 0.23], quote: "x" }] } as PagePayload;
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
  return {
    left: rect.left,
    top: rect.top,
    right: rect.right ?? rect.left + (rect.width ?? 0),
    bottom: rect.bottom ?? rect.top + (rect.height ?? 0),
  };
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
      centerX >= block.bbox[0] && centerX <= block.bbox[2] && centerY >= block.bbox[1] && centerY <= block.bbox[3],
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
      const box = rectOf({ left: page.left + x0 * width, top: page.top + y0 * height, right: page.left + x1 * width, bottom: page.top + y1 * height });
      return {
        evidenceId: item.id,
        blockId: item.block_id ?? null,
        bbox: item.bbox,
        overlap: rects.reduce((sum, rect) => sum + overlapArea(rectOf(rect), box), 0),
      };
    })
    .filter((hit) => hit.overlap > 0)
    .sort((left, right) => right.overlap - left.overlap);
}

export function evidenceMapForBlocks(page: PagePayload, blocks: Array<{ id: string; text: string; bbox: number[] }>): Map<string, string> {
  const map = new Map<string, string>();
  for (const evidence of page.evidence) {
    const blockId = evidenceBlockId(evidence, blocks);
    if (blockId && !map.has(blockId)) map.set(blockId, evidence.id);
  }
  return map;
}
```

- [ ] **Step 4: 运行测试**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-evidence.test.ts`

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add apps/web/src/features/pdf/evidenceBinding.ts apps/web/tests/original-evidence.test.ts
git commit -m "feat(fidelity37): bind evidence by id, quote and bbox"
```

### Task 11：原文视图：fit-width、旋转占位、取消与重试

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

Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, value: 900 });

const renderTask = { promise: Promise.resolve(), cancel: vi.fn() };
const textLayer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
const page = {
  getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 90 }),
  render: vi.fn(() => renderTask),
  getTextContent: vi.fn().mockResolvedValue({ items: [] }),
};
const doc = { getPage: vi.fn().mockResolvedValue(page) };

vi.mock("pdfjs-dist", () => ({ TextLayer: vi.fn(() => textLayer) }));
vi.mock("../src/features/pdf/pdfTextLayer", () => ({ renderTextLayer: vi.fn().mockResolvedValue({ cancel: vi.fn() }) }));

const PAGES = new Map<number, PagePayload>([
  [0, { page_index: 0, width: 600, height: 800, rotation: 90, text: "Participants", text_source: "mineru_native", blocks: [], evidence: [{ id: "ev_0", block_id: "blk_0", bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants", state: "active" }] }],
]);

describe("OriginalPdfViewer", () => {
  it("computes fit-width and reports it once", async () => {
    const onFitWidth = vi.fn();
    render(<OriginalPdfViewer doc={doc as never} pageCount={1} pageIndex={0} zoom={1} pages={PAGES} focusEvidence={null} scrollTo={{ index: 0, token: 0 }} onFitWidth={onFitWidth} onPageChange={vi.fn()} onSelection={vi.fn()} />);
    await waitFor(() => expect(onFitWidth).toHaveBeenCalled());
    expect(onFitWidth.mock.calls[0][0]).toBeGreaterThan(1);
  });

  it("shows a visible metric error and keeps a retry action", async () => {
    const failingDoc = { getPage: vi.fn().mockRejectedValue(new Error("size failed")) };
    render(<OriginalPdfViewer doc={failingDoc as never} pageCount={1} pageIndex={0} zoom={1} pages={PAGES} focusEvidence={null} scrollTo={{ index: 0, token: 0 }} onFitWidth={vi.fn()} onPageChange={vi.fn()} onSelection={vi.fn()} />);
    expect(await screen.findByText(/无法读取第 1 页尺寸/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试页面尺寸" })).toBeInTheDocument();
  });

  it("uses rotated page metrics for placeholders and shows evidence", async () => {
    render(<OriginalPdfViewer doc={doc as never} pageCount={2} pageIndex={0} zoom={1} pages={PAGES} focusEvidence="ev_0" scrollTo={{ index: 0, token: 0 }} onFitWidth={vi.fn()} onPageChange={vi.fn()} onSelection={vi.fn()} />);
    await waitFor(() => expect(document.querySelector('[data-page-index="0"] canvas')).not.toBeNull());
    expect(await screen.findByTestId("evidence-highlight")).toBeInTheDocument();
    const placeholder = document.querySelector('[data-page-index="1"]') as HTMLElement;
    expect(placeholder.style.height).not.toBe("800px");
  });

  it("shows a render error and retries instead of swallowing it", async () => {
    page.render.mockReturnValueOnce({ promise: Promise.reject(new Error("render failed")), cancel: vi.fn() });
    render(<OriginalPdfViewer doc={doc as never} pageCount={1} pageIndex={0} zoom={1} pages={PAGES} focusEvidence={null} scrollTo={{ index: 0, token: 0 }} onFitWidth={vi.fn()} onPageChange={vi.fn()} onSelection={vi.fn()} />);
    expect(await screen.findByText(/PDF 页面渲染失败/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试本页" })).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-viewer.test.tsx`

Expected: FAIL，模块不存在。

- [ ] **Step 3: 写 `OriginalPdfViewer.tsx`**

```tsx
import { useEffect, useRef, useState } from "react";
import type { PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import type { PagePayload } from "../../api/types";
import { evidenceHitsForRects } from "./evidenceBinding";
import { renderTextLayer, type TextLayerHandle } from "./pdfTextLayer";

const RENDER_RADIUS = 2;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 3;
const HORIZONTAL_PADDING = 32;

export interface ReaderSelection {
  text: string;
  pageIndex: number;
  evidenceIds: string[];
  blockId: string | null;
  pointer: { x: number; y: number };
}

interface PageMetrics {
  width: number;
  height: number;
  rotation: number;
}

interface PageLayerProps {
  doc: PDFDocumentProxy;
  pageNumber: number;
  zoom: number;
  payload: PagePayload | undefined;
  focusEvidence: string | null;
  metrics: PageMetrics | undefined;
  retryToken: number;
  active: boolean;
}

function PageLayer({ doc, pageNumber, zoom, payload, focusEvidence, metrics, retryToken, active }: PageLayerProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const textRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [localRetry, setLocalRetry] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let renderTask: RenderTask | null = null;
    let textLayer: TextLayerHandle | null = null;
    setError(null);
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
      renderTask = page.render({ canvasContext: context, viewport, transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0] });
      await renderTask.promise;
      if (cancelled || !textRef.current) return;
      const pdfjs = await import("pdfjs-dist");
      textLayer = renderTextLayer(pdfjs, page, textRef.current, viewport);
      await textLayer.completion;
    })().catch((cause) => {
      if (!cancelled) setError(cause instanceof Error ? `PDF 页面渲染失败：${cause.message}` : "PDF 页面渲染失败");
    });
    return () => {
      cancelled = true;
      renderTask?.cancel();
      textLayer?.cancel();
    };
  }, [doc, pageNumber, zoom, retryToken, localRetry]);

  useEffect(() => {
    if (!focusEvidence || !payload) return;
    const target = document.querySelector(`[data-evidence-id="${focusEvidence}"]`);
    target?.scrollIntoView({ block: "center" });
  }, [focusEvidence, payload]);

  const evidence = payload?.evidence ?? [];
  const dimensions = metrics ? { width: metrics.width * zoom, height: metrics.height * zoom } : undefined;
  return (
    <div
      className="pdf-page"
      data-page-index={pageNumber - 1}
      data-active={active ? "true" : undefined}
      style={dimensions ? { width: dimensions.width, minHeight: dimensions.height } : { aspectRatio: "3 / 4" }}
    >
      <canvas ref={canvasRef} aria-label={`PDF 第 ${pageNumber} 页`} />
      <div className="pdf-evidence-layer" aria-hidden="true">
        {evidence.map((item) => (
          <div
            key={item.id}
            data-evidence-id={item.id}
            className={`pdf-evidence${item.id === focusEvidence ? " is-active" : ""}`}
            data-testid={item.id === focusEvidence ? "evidence-highlight" : undefined}
            style={{ left: `${item.bbox[0] * 100}%`, top: `${item.bbox[1] * 100}%`, width: `${(item.bbox[2] - item.bbox[0]) * 100}%`, height: `${(item.bbox[3] - item.bbox[1]) * 100}%` }}
          />
        ))}
      </div>
      <div ref={textRef} className="pdf-text-layer" />
      {error ? (
        <div className="error-block" role="alert">
          <span>{error}</span>
          <button className="btn btn-sm" type="button" onClick={() => setLocalRetry((value) => value + 1)}>重试本页</button>
        </div>
      ) : null}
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
  onFitWidth: (zoom: number) => void;
  onPageChange: (index: number) => void;
  onSelection: (selection: ReaderSelection) => void;
}

export function OriginalPdfViewer({ doc, pageCount, pageIndex, zoom, pages, focusEvidence, scrollTo, onFitWidth, onPageChange, onSelection }: OriginalPdfViewerProps) {
  const viewerRef = useRef<HTMLDivElement>(null);
  const [metrics, setMetrics] = useState<Map<number, PageMetrics>>(new Map());
  const [metricsError, setMetricsError] = useState<string | null>(null);
  const [metricsRetry, setMetricsRetry] = useState(0);
  const [viewportWidth, setViewportWidth] = useState(0);
  const fitted = useRef(false);
  const lastScrollToken = useRef(0);
  const previousZoom = useRef(zoom);
  const onPageChangeRef = useRef(onPageChange);
  onPageChangeRef.current = onPageChange;

  useEffect(() => {
    fitted.current = false;
    setMetricsError(null);
    let cancelled = false;
    (async () => {
      const next = new Map<number, PageMetrics>();
      for (let index = 0; index < pageCount; index += 1) {
        try {
          const page = await doc.getPage(index + 1);
          const viewport = page.getViewport({ scale: 1 });
          next.set(index, { width: viewport.width, height: viewport.height, rotation: viewport.rotation });
        } catch (cause) {
          if (!cancelled) {
            setMetricsError(cause instanceof Error ? `无法读取第 ${index + 1} 页尺寸：${cause.message}` : `无法读取第 ${index + 1} 页尺寸`);
          }
        }
      }
      if (!cancelled) setMetrics(next);
    })();
    return () => { cancelled = true; };
  }, [doc, pageCount, metricsRetry]);

  useEffect(() => {
    const root = viewerRef.current;
    if (!root) return;
    const update = () => setViewportWidth(root.clientWidth);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (fitted.current || !metrics.size || !viewportWidth) return;
    const first = metrics.get(0);
    if (!first) return;
    fitted.current = true;
    onFitWidth(Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, (viewportWidth - HORIZONTAL_PADDING) / first.width)));
  }, [metrics, viewportWidth, onFitWidth]);

  useEffect(() => {
    const root = viewerRef.current;
    if (!root || pageCount === 0) return;
    const observer = new IntersectionObserver((entries) => {
      const visible = entries.filter((entry) => entry.isIntersecting).sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top)[0];
      if (!visible) return;
      const next = Number((visible.target as HTMLElement).dataset.pageIndex);
      if (Number.isInteger(next)) onPageChangeRef.current(next);
    }, { root, rootMargin: "-20% 0px -60% 0px", threshold: 0 });
    root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [pageCount]);

  useEffect(() => {
    if (scrollTo.token === lastScrollToken.current) return;
    lastScrollToken.current = scrollTo.token;
    const target = viewerRef.current?.querySelector<HTMLElement>(`[data-page-index="${scrollTo.index}"]`);
    target?.scrollIntoView({ block: "start" });
  }, [scrollTo]);

  useEffect(() => {
    if (previousZoom.current === zoom) return;
    previousZoom.current = zoom;
    const root = viewerRef.current;
    const target = root?.querySelector<HTMLElement>(`[data-page-index="${pageIndex}"]`);
    if (!root || !target) return;
    const rootRect = root.getBoundingClientRect();
    const targetRect = target.getBoundingClientRect();
    if (targetRect.top < rootRect.top || targetRect.bottom > rootRect.bottom) {
      target.scrollIntoView({ block: "start" });
    }
  }, [zoom, pageIndex]);

  const onMouseUp = (event: React.MouseEvent) => {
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
    const hits = payload ? evidenceHitsForRects(pageElement.getBoundingClientRect(), Array.from(range.getClientRects()), payload.evidence) : [];
    onSelection({ text, pageIndex: index, evidenceIds: hits.map((hit) => hit.evidenceId), blockId: hits[0]?.blockId ?? null, pointer: { x: event.clientX, y: event.clientY } });
  };

  return (
    <div className="reader-viewer" ref={viewerRef} data-view="original" onMouseUp={onMouseUp}>
      {metricsError ? (
        <div className="error-block" role="alert">
          <span>{metricsError}</span>
          <button className="btn btn-sm" type="button" onClick={() => setMetricsRetry((value) => value + 1)}>重试页面尺寸</button>
        </div>
      ) : null}
      {Array.from({ length: pageCount }, (_, index) => {
        const near = Math.abs(index - pageIndex) <= RENDER_RADIUS;
        return near ? (
          <div key={index} className="pdf-page-slot">
            <PageLayer doc={doc} pageNumber={index + 1} zoom={zoom} payload={pages.get(index)} focusEvidence={focusEvidence} metrics={metrics.get(index)} retryToken={0} active={index === pageIndex} />
          </div>
        ) : (
          <div key={index} className="pdf-page pdf-page-placeholder" data-page-index={index} aria-busy="true" style={{ width: metrics.get(index) ? metrics.get(index)!.width * zoom : undefined, minHeight: metrics.get(index) ? metrics.get(index)!.height * zoom : 600 }} />
        );
      })}
    </div>
  );
}
```

注意 `PageLayer` 的 `data-page-index` 在页容器上；外层 `pdf-page-slot` 没有 `data-page-index`，观察器仍能看到内部页。占位页有 `data-page-index`。测试查找 `[data-page-index="0"] canvas` 仍成立。

- [ ] **Step 4: 运行测试**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-viewer.test.tsx`

Expected: PASS；若 jsdom 缺 `ResizeObserver`，在 `apps/web/tests/setup.ts` 加：

```ts
class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = MockResizeObserver as never;
```

- [ ] **Step 5: 提交**

```bash
git add apps/web/src/features/pdf/OriginalPdfViewer.tsx apps/web/tests/original-viewer.test.tsx apps/web/tests/setup.ts
git commit -m "feat(fidelity37): render original pages with fit-width and cancellation"
```

### Task 12：PdfPage 增量改造，保留 reprocess/进度/批注/深链接/重排

**Files:**
- Modify: `apps/web/src/features/pdf/PdfPage.tsx`（保留现有查询、mutation、深链接；替换主区与侧栏）
- Modify: `apps/web/src/features/pdf/reader.css`
- Modify: `apps/web/src/api/types.ts`（`Annotation.locator`）
- Modify: `apps/web/tests/reader-continuous.test.tsx`（更新旧行为断言，不删除未涉及场景）
- Modify: `apps/web/tests/reader-block-types.test.tsx:396-460`（重排改为打开抽屉后断言）
- Test: `apps/web/tests/original-reader.test.tsx`

- [ ] **Step 1: 写新行为测试**

Create `apps/web/tests/original-reader.test.tsx`:

```tsx
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { DocumentDetail, PagePayload } from "../src/api/types";
import { PdfPage } from "../src/features/pdf/PdfPage";

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn(), destroy: vi.fn(), workerOptions: { workerSrc: "" }, TextLayer: vi.fn() }));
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
vi.mock("pdfjs-dist", () => ({ GlobalWorkerOptions: pdfMock.workerOptions, getDocument: pdfMock.getDocument, TextLayer: pdfMock.TextLayer }));
vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "worker" }));
vi.mock("../src/features/workspace/WorkspaceLayout", () => ({ useWorkspace: () => ({ project: { id: "prj", name: "项目", authors: [], documents: [{ id: "doc_1", paper_no: "P1", title: "原文论文", authors: [], year: 2025, doi: null, status: "ready", quality: "high", page_count: 2, has_card: false, last_page_index: 0, reading_status: "unread" }] } }) }));
vi.mock("../src/features/chat/ChatContext", () => ({ useChat: () => ({ ask: vi.fn() }) }));
vi.mock("../src/stores/ui", () => ({ useUiStore: (selector: (state: { setDrawerOpen: () => void; pushToast: () => void }) => unknown) => selector(uiMock) }));

const DOCUMENT: DocumentDetail = { id: "doc_1", project_id: "prj", paper_no: "P1", title: "原文论文", authors: ["作者"], year: 2025, doi: null, status: "ready", quality: "high", page_count: 2, card: null, card_meta: null, summary: [] };
const PAGES: PagePayload[] = [0, 1].map((index) => ({ page_index: index, width: 600, height: 800, rotation: 0, text: "Participants were 96 children.", text_source: "mineru_native", blocks: [{ id: `blk_${index}`, block_no: 0, kind: "text", block_type: "body", bbox: [0.1, 0.1, 0.9, 0.2], text: "Participants were 96 children.", section: "methods", indexed: true }], evidence: [{ id: `ev_${index}`, block_id: `blk_${index}`, bbox: [0.1, 0.1, 0.9, 0.2], quote: "Participants were 96 children.", state: "active" }] }));

function renderReader() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/prj/pdf/doc_1?page=0"]}>
        <Routes><Route path="/p/:projectId/pdf/:paperId" element={<PdfPage />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  apiMock.get.mockReset(); apiMock.post.mockReset(); apiMock.put.mockReset();
  apiMock.get.mockImplementation((path: string) => {
    if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
    if (path.endsWith("/pages/0")) return Promise.resolve(PAGES[0]);
    if (path.endsWith("/pages/1")) return Promise.resolve(PAGES[1]);
    if (path.endsWith("/progress")) return Promise.resolve({ last_page_index: 0 });
    if (path.includes("/annotations")) return Promise.resolve({ items: [] });
    return Promise.reject(new Error(path));
  });
  const page = { getViewport: ({ scale }: { scale: number }) => ({ scale, width: 600 * scale, height: 800 * scale, rotation: 0 }), render: vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() })), getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
  pdfMock.TextLayer.mockImplementation(() => ({ render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() }));
  pdfMock.getDocument.mockReturnValue({ promise: Promise.resolve({ numPages: 2, getPage: vi.fn().mockResolvedValue(page), destroy: pdfMock.destroy }) });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({}) as never);
});

describe("原文优先阅读器", () => {
  it("默认原文页，保留解析入口，重排在辅助抽屉", async () => {
    renderReader();
    await waitFor(() => expect(document.querySelector('[data-view="original"]')).not.toBeNull());
    expect(screen.queryByText("RESEARCH ARTICLE")).toBeNull();
    await screen.findByLabelText("PDF 第 1 页");
    fireEvent.click(screen.getByRole("button", { name: /重排（辅助）/ }));
    expect(await screen.findByRole("dialog", { name: /重排（辅助，非原文）/ })).toBeInTheDocument();
  });

  it("上一页/下一页与 fit-width 缩放可用", async () => {
    renderReader();
    await screen.findByLabelText("PDF 第 1 页");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByText("第 2 / 2 页");
    const slider = screen.getByLabelText("页面缩放") as HTMLInputElement;
    await waitFor(() => expect(Number(slider.value)).toBeGreaterThan(1));
  });

  it("未解析时仍显示 PDF 和解析入口", async () => {
    apiMock.get.mockImplementation((path: string) => {
      if (path === "/api/v1/documents/doc_1") return Promise.resolve(DOCUMENT);
      if (path.endsWith("/progress")) return Promise.resolve({ last_page_index: 0 });
      if (path.includes("/annotations")) return Promise.resolve({ items: [] });
      return Promise.reject(Object.assign(new Error("尚未解析"), { code: "NOT_PARSED" }));
    });
    renderReader();
    expect(await screen.findByText("尚未解析")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析该文献" })).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-reader.test.tsx`

Expected: FAIL，默认仍是重排、无原文视图。

- [ ] **Step 3: 增量修改 `PdfPage.tsx`**

现有 `PdfPage.tsx` 未导入 `useQueryClient`，也没有 GET progress 查询；本任务显式新增这两个定义（若实现时已有同名变量则复用，不重复声明），现有 `saveProgress` PUT mutation、`documentInfo`、`pageQueries`、annotation 查询、深链接参数和返回链接保留。新增/替换：

```tsx
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { OriginalPdfViewer, type ReaderSelection } from "./OriginalPdfViewer";
import { usePdfDocument } from "./usePdfDocument";
import { evidenceMapForBlocks } from "./evidenceBinding";

const PAGE_WINDOW_RADIUS = 2;
const [zoom, setZoom] = useState(1);
const [scrollTo, setScrollTo] = useState({ index: 0, token: 0 });
const [selection, setSelection] = useState<(ReaderSelection & { text: string }) | null>(null);
const [readerMode, setReaderMode] = useState<"ai" | "notes">("ai");
const [reflowOpen, setReflowOpen] = useState(false);
const [noteOpen, setNoteOpen] = useState(false);
const [draft, setDraft] = useState("");
const pdf = usePdfDocument(paperId);
const queryClient = useQueryClient();
```

页数与进度：

```tsx
  const pageCount = documentInfo.data?.page_count ?? pdf.doc?.numPages ?? 0;
  const progress = useQuery({
    queryKey: ["progress", paperId],
    queryFn: () => api.get<{ last_page_index: number }>(`/api/v1/documents/${paperId}/progress`),
    retry: false,
  });
  const requestedPageRaw = params.get("page");
  const requestedPage = requestedPageRaw !== null ? Number(requestedPageRaw) : progress.data?.last_page_index ?? 0;
  const pageIndex = pageCount > 0 ? Math.min(Math.max(0, Number.isInteger(requestedPage) ? requestedPage : 0), pageCount - 1) : 0;
```

新增 `pages`、批注 mutation、当前页批注和证据集合：

```tsx
  const pages = useMemo(() => {
    const map = new Map<number, PagePayload>();
    pageQueries.forEach((query, index) => { if (query.data) map.set(index, query.data); });
    return map;
  }, [pageQueries]);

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

  const pageNotes = (annotations.data?.items ?? []).filter(
    (note) => (note.locator?.page_index ?? 0) === pageIndex,
  );
  const currentEvidenceIds = new Set(
    [...pages.values()].flatMap((payload) => payload.evidence.map((evidence) => evidence.id)),
  );
  const currentPage = pages.get(pageIndex);
  const focusMissing = Boolean(focusEvidence && currentPage && !currentPage.evidence.some((item) => item.id === focusEvidence));
  const evidenceMaps = useMemo(() => {
    const map = new Map<number, Map<string, string>>();
    pages.forEach((payload, index) => map.set(index, evidenceMapForBlocks(payload, payload.blocks)));
    return map;
  }, [pages]);
```

`reading` 改为基于 `pages` 的 entries：

```tsx
  const reading = useMemo(
    () => arrangeReadingPages(
      [...pages.entries()]
        .sort(([left], [right]) => left - right)
        .map(([index, payload]) => ({
          pageIndex: index,
          blocks: payload.blocks.map((block) => ({ id: block.id, text: block.text, section: block.section, blockType: block.block_type ?? null })),
          textSource: payload.text_source,
        })),
    ),
    [pages],
  );
```

派生值放在 `pages` 的 `useMemo` 之后，避免在声明前使用。`startParse` 保留并在 onSuccess 失效查询：

```tsx
  const startParse = useMutation({
    mutationFn: () => api.post(`/api/v1/documents/${paperId}/reprocess`, { stage: "parse" }),
    onSuccess: () => {
      pushToast("已启动解析，完成后本页文本与证据会可用", "info");
      void queryClient.invalidateQueries({ queryKey: ["document", paperId] });
      void queryClient.invalidateQueries({ queryKey: ["page", paperId] });
      void queryClient.invalidateQueries({ queryKey: ["annotations", projectId, paperId] });
    },
    onError: (error) => pushToast(error instanceof Error ? error.message : "启动解析失败", "error"),
  });
```

分页与 fit-width：

```tsx
  const goToPage = (index: number, explicit = true) => {
    const next = Math.max(0, Math.min(pageCount - 1, index));
    setParams((current) => { const updated = new URLSearchParams(current); updated.set("page", String(next)); return updated; }, { replace: true });
    if (explicit) setScrollTo((current) => ({ index: next, token: current.token + 1 }));
  };

  useEffect(() => {
    if (requestedPageRaw === null && progress.data) {
      setScrollTo((current) => ({ index: progress.data.last_page_index, token: current.token + 1 }));
    }
  }, [progress.data, requestedPageRaw]);
  useEffect(() => {
    if (pdf.doc && scrollTo.token === 0) {
      setScrollTo({ index: pageIndex, token: 1 });
    }
  }, [pdf.doc, pageIndex, scrollTo.token]);
```

主区：

```tsx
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
            onFitWidth={(fit) => setZoom(fit)}
            onPageChange={(index) => goToPage(index, false)}
            onSelection={(next) => { setSelection({ ...next, text: next.text }); setNoteOpen(false); }}
          />
        ) : <p className="small muted">正在加载 PDF 原文…</p>}
        {focusMissing ? <div className="notice">该引用在本页没有可定位坐标，可能已失效。</div> : null}
```

工具栏加：

```tsx
            <button type="button" aria-label="上一页" disabled={pageIndex <= 0} onClick={() => goToPage(pageIndex - 1)}>上一页</button>
            <span className="paper-no">第 {pageIndex + 1} / {pageCount || "…"} 页</span>
            <button type="button" aria-label="下一页" disabled={pageCount === 0 || pageIndex >= pageCount - 1} onClick={() => goToPage(pageIndex + 1)}>下一页</button>
            <input aria-label="页面缩放" type="range" min={0.5} max={3} step={0.1} value={zoom} onChange={(event) => setZoom(Number(event.target.value))} />
            <button type="button" onClick={() => setReflowOpen(true)}>重排（辅助）</button>
```

侧栏：

```tsx
        {readerMode === "notes" ? (
          <section className="reader-notes" aria-label="当前文档批注">
            {pageNotes.map((note) => (
              <article className="margin-note" key={note.id}>
                <p>{note.comment}</p>
                {note.evidence_id && !currentEvidenceIds.has(note.evidence_id) ? <span className="tiny muted">基于旧解析</span> : null}
                <button className="btn btn-ghost btn-sm" type="button" onClick={() => goToPage(note.locator?.page_index ?? 0)}>第 {(note.locator?.page_index ?? 0) + 1} 页</button>
              </article>
            ))}
          </section>
        ) : (
          <section className="reader-chat-view" aria-label="选中文字问答">
            <div className="reader-quote">
              <strong>当前引用的正文</strong>
              <blockquote>{selection?.text ?? "尚未选择正文。请先在主区 PDF 上选中一句话。"}</blockquote>
            </div>
            <div className="reader-chat-actions">
              <button className="btn btn-primary btn-sm" type="button" disabled={!selection} onClick={() => void ask("explain")}>解释</button>
              <button className="btn btn-sm" type="button" disabled={!selection} onClick={() => void ask("followup")}>追问</button>
              <button className="btn btn-sm" type="button" disabled={!selection} onClick={() => void ask("compare")}>比较</button>
            </div>
          </section>
        )}
```

选区菜单使用真实坐标：

```tsx
      {selection ? (
        <div className="reader-selection-menu" role="menu" style={{ left: Math.min(Math.max(selection.pointer.x, 12), window.innerWidth - 220), top: Math.min(Math.max(selection.pointer.y, 12), window.innerHeight - 220) }}>
          <button role="menuitem" type="button" onClick={() => void ask("explain")}>问 AI</button>
          <button role="menuitem" type="button" disabled={!selection.blockId && selection.evidenceIds.length === 0} onClick={() => setNoteOpen(true)}>加批注</button>
          {noteOpen ? <textarea aria-label="批注内容" value={draft} onChange={(event) => setDraft(event.target.value)} /> : null}
          {noteOpen ? <button type="button" disabled={!draft.trim() || createNote.isPending} onClick={() => createNote.mutate({ evidence_id: selection.evidenceIds[0] ?? null, kind: "support", comment: draft.trim(), quote: selection.text, locator: { page_index: selection.pageIndex, block_id: selection.blockId, evidence_ids: selection.evidenceIds } })}>保存</button> : null}
          <button type="button" onClick={() => { setSelection(null); setNoteOpen(false); }}>取消</button>
        </div>
      ) : null}
```

`Annotation` 类型补：

```ts
  locator?: { page_index?: number; block_id?: string; evidence_ids?: string[] };
```

重排抽屉使用现有 `arrangeReadingPages`/`MarginNotes`，标题“重排（辅助，非原文）”，不默认渲染。

- [ ] **Step 4: 更新旧测试（不删除）**

在 `reader-continuous.test.tsx`：

- “三页正文连续显示，无上一页/下一页按钮”改名为“三页原文页连续显示，有上一页/下一页”；断言 `[data-view="original"]`、3 个 `[data-page-index]`、按钮存在；正文文本改在重排抽屉打开后断言。
- `pdfMock` 增加 `TextLayer`，`getDocument` mock 的 page 增加 `getViewport`/`getTextContent`；原 `pdfRenders` 记录每个 `PageLayer` 的 render。
- 深链接 evidence、观察器同步、进度、lazy window、NOT_PARSED、元数据失败、进度失败串行、切换文章、重试、证据 map 缓存测试保留；选择器从单个 `canvas` 改为 `[data-page-index="N"] canvas`。
- 重排行政信息/参考文献测试先点击“重排（辅助）”，在 `role="dialog"` 内断言。
- `reader-block-types.test.tsx:396-460` 整页测试同样先打开抽屉；`MarginNotes`/`arrangeReadingPages` 纯函数测试不动。

新增断言：fit-width `zoom > 1`；旋转页 placeholder 高度不等于固定 800；`onMouseUp` 菜单 left/top 等于事件坐标（用 fireEvent.mouseUp(clientX,clientY)）。

- [ ] **Step 5: 运行测试**

Run: `corepack pnpm --dir apps/web exec vitest run tests/original-reader.test.tsx tests/reader-continuous.test.tsx tests/reader-block-types.test.tsx && corepack pnpm --dir apps/web typecheck`

Expected: PASS。若旧测试断言“无按钮/单个 canvas”，更新断言而不是删除整个测试。

- [ ] **Step 6: 提交**

```bash
git add apps/web/src/features/pdf/PdfPage.tsx apps/web/src/features/pdf/reader.css apps/web/src/api/types.ts apps/web/tests/original-reader.test.tsx apps/web/tests/reader-continuous.test.tsx apps/web/tests/reader-block-types.test.tsx
git commit -m "feat(fidelity37): make original PDF the default without losing reader actions"
```

### Task 13：真实浏览器验收（auth、复制、截图）

**Files:**
- Create: `apps/web/e2e/support.ts`
- Modify: `apps/web/e2e/continuous-reader.spec.ts`
- Modify: `apps/web/e2e/pdf-parse-refresh.spec.ts`
- Modify: `apps/web/e2e/pdf-unparsed.spec.ts`（如选择器受多 canvas 影响）
- Modify: `apps/web/e2e/flow.spec.ts:153-175`（选区改原生 textLayer）

- [ ] **Step 1: 写 auth helper**

当前 `apps/web/e2e` 没有 auth support fixture；新增唯一 `support.ts`。若实现时已有同名 helper，则复用它并补充 handshake 读取，不再创建第二份平行 helper。`authedRequest` 只包装 handshake token，不重复现有 fixture。

```ts
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { request as playwrightRequest, type APIRequestContext } from "@playwright/test";

const here = path.dirname(fileURLToPath(import.meta.url));
const handshakePath = process.env.COSCIENCE_HANDSHAKE ?? path.resolve(here, "../../../.coscience-e2e/runtime/handshake.json");

export async function authedRequest(): Promise<APIRequestContext> {
  const handshake = JSON.parse(fs.readFileSync(handshakePath, "utf-8")) as { port: number; token: string };
  return playwrightRequest.newContext({
    baseURL: `http://127.0.0.1:${handshake.port}`,
    extraHTTPHeaders: { "X-CoScience-Token": handshake.token },
  });
}
```

- [ ] **Step 2: 改连续阅读 e2e**

`tests/use` 增加剪贴板权限；beforeAll 用 `authedRequest()` 替代无认证 request（项目/导入/任务查询）。测试主体：

```ts
import { authedRequest } from "./support";

test.use({ permissions: ["clipboard-read", "clipboard-write"] });

test("原文页、fit-width、翻页、缩放、复制、证据高亮与重排辅助", async ({ page }) => {
  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0`);
  await expect(page.locator('[data-view="original"]')).toBeVisible({ timeout: 60_000 });
  const first = page.locator('[data-page-index="0"]');
  await expect(first.locator("canvas")).toBeVisible({ timeout: 60_000 });
  await expect(first.locator(".pdf-text-layer span").first()).toBeVisible({ timeout: 60_000 });
  expect(await first.locator(".pdf-text-layer span").count()).toBeGreaterThan(20);

  const widthBefore = await first.locator("canvas").evaluate((element) => parseFloat(getComputedStyle(element).width));
  await page.getByLabel("页面缩放").evaluate((element) => {
    const input = element as HTMLInputElement;
    input.value = "2";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect.poll(() => first.locator("canvas").evaluate((element) => parseFloat(getComputedStyle(element).width))).toBeGreaterThan(widthBefore);

  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page).toHaveURL(/page=1/);
  await page.getByRole("button", { name: "上一页" }).click();
  await expect(page).toHaveURL(/page=0/);

  const spans = first.locator(".pdf-text-layer span");
  const start = await spans.nth(0).boundingBox();
  const end = await spans.nth(Math.min(8, (await spans.count()) - 1)).boundingBox();
  expect(start && end).toBeTruthy();
  await page.mouse.move(start!.x + 2, start!.y + start!.height / 2);
  await page.mouse.down();
  await page.mouse.move(end!.x + Math.max(2, end!.width - 2), end!.y + end!.height / 2);
  await page.mouse.up();
  expect((await page.evaluate(() => window.getSelection()?.toString() ?? "")).trim().length).toBeGreaterThan(10);
  await page.keyboard.press(process.platform === "darwin" ? "Meta+C" : "Control+C");
  expect((await page.evaluate(async () => navigator.clipboard.readText())).length).toBeGreaterThan(10);

  const api = await authedRequest();
  const payload = await (await api.get(`/api/v1/documents/${documentId}/pages/0`)).json();
  await api.dispose();
  const evidenceId = payload.evidence?.[0]?.id;
  expect(evidenceId).toBeTruthy();
  await page.goto(`/p/${projectId}/pdf/${documentId}?page=0&evidence=${evidenceId}`);
  await expect(page.getByTestId("evidence-highlight")).toBeVisible({ timeout: 60_000 });

  await page.getByRole("button", { name: /重排（辅助）/ }).click();
  await expect(page.getByRole("dialog", { name: /重排（辅助，非原文）/ })).toBeVisible();
});
```

截图：

```ts
const shots = path.resolve(here, "../../../artifacts/reader-qa");
fs.mkdirSync(shots, { recursive: true });
await page.screenshot({ path: path.join(shots, "original.png") });
```

在主区、缩放后、选区、高亮、重排五处各保存一张；主控用 ReadMediaFile 检查图片非空白。

- [ ] **Step 3: 更新其它 e2e 选择器**

- `pdf-parse-refresh.spec.ts`：`.reader-article h1` → `.reader-document-meta h1`；解析按钮流程保留。
- `pdf-unparsed.spec.ts`：`document.querySelector("canvas")` 改为 `document.querySelector('[data-page-index="0"] canvas')`。
- `flow.spec.ts` 选区：删除 `.selectable-block`/`.pdf-stage` 操作，改为取 `.pdf-text-layer span` 的 boundingBox，用鼠标划选，`mouseup` 后菜单“加批注”；后续 `getByLabel("添加批注")` 改为新菜单的 `getByLabel("批注内容")`，保存后断言证据页仍可见。保留 flow 的其余步骤。

- [ ] **Step 4: 运行 e2e**

Run: `corepack pnpm --dir apps/web exec playwright test e2e/continuous-reader.spec.ts e2e/pdf-parse-refresh.spec.ts e2e/pdf-unparsed.spec.ts e2e/flow.spec.ts`

Expected: PASS。首次运行会启动 mock sidecar 并解析 P2，可能 150 秒。

- [ ] **Step 5: 提交**

```bash
git add apps/web/e2e/support.ts apps/web/e2e/continuous-reader.spec.ts apps/web/e2e/pdf-parse-refresh.spec.ts apps/web/e2e/pdf-unparsed.spec.ts apps/web/e2e/flow.spec.ts
git commit -m "test(fidelity37): verify original reader with authenticated e2e"
```

---

## Phase 3：真实验收、构建与安装

### Task 14：从真实结果生成验收、备份、全量回归与安装

**Files:**
- Create: `scripts/fidelity_acceptance.py`
- No source changes beyond the script; build/test artifacts stay untracked
- Artifact: `artifacts/original-fidelity-acceptance.json`（gitignored）

- [ ] **Step 1: 写验收聚合脚本**

Create `scripts/fidelity_acceptance.py`:

```python
#!/usr/bin/env python3
"""Aggregate real FIDELITY37 results; never hard-code a pass.

Inputs are produced by real commands:
- original_fidelity.py --check
- original_fidelity.py --documents <private paths from the live DB>
- Playwright JSON report
- verify_bundle.py report
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

from app.config import Settings  # noqa: E402
from app.parsing.mineru_adapter import parse_pdf_file  # noqa: E402


def _private_paths(db_path: pathlib.Path, document_ids: list[str], projects_root: pathlib.Path) -> list[pathlib.Path]:
    connection = sqlite3.connect(db_path)
    try:
        paths = []
        for document_id in document_ids:
            row = connection.execute(
                "select stored_path, project_id from documents where id=? and deleted_at is null",
                (document_id,),
            ).fetchone()
            if row is None:
                raise SystemExit(f"document not found: {document_id}")
            stored, project_id = row
            path = pathlib.Path(stored)
            if not path.is_file():
                raise SystemExit(f"stored PDF missing: {path}")
            if not path.resolve().is_relative_to((projects_root / project_id).resolve()):
                raise SystemExit(f"stored PDF outside projects dir: {path}")
            paths.append(path)
        return paths
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--public-check", default="artifacts/original-fidelity-check.json")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--private-document-id", action="append", default=[])
    parser.add_argument("--private-output", default="artifacts/original-fidelity-private.json")
    parser.add_argument("--e2e", default="apps/web/test-results/e2e-report.json")
    parser.add_argument("--bundle", default="artifacts/bundle-verification.json")
    parser.add_argument("--output", default="artifacts/original-fidelity-acceptance.json")
    args = parser.parse_args()

    public = json.loads(pathlib.Path(args.public_check).read_text(encoding="utf-8"))
    settings = Settings(data_dir=args.data_dir) if args.data_dir else Settings()
    private_paths = _private_paths(settings.db_path, args.private_document_id, settings.projects_dir)
    private_documents = {}
    for path in private_paths:
        parsed = parse_pdf_file(str(path))
        private_documents[path.name] = {
            "parser_version": parsed.get("parser_version"),
            "fidelity": parsed["routing"].get("fidelity") or {},
        }
    private = {"private": True, "documents": private_documents}
    pathlib.Path(args.private_output).write_text(json.dumps(private, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    e2e = json.loads(pathlib.Path(args.e2e).read_text(encoding="utf-8"))
    unexpected = (e2e.get("stats") or {}).get("unexpected", 0)
    expected = (e2e.get("stats") or {}).get("expected", 0)
    bundle = json.loads(pathlib.Path(args.bundle).read_text(encoding="utf-8"))

    public_ok = bool(public.get("ok"))
    private_ok = len(private_documents) >= 2 and all(
        (item.get("fidelity") or {}).get("status") == "passed"
        for item in private_documents.values()
    )
    e2e_ok = expected > 0 and unexpected == 0
    bundle_ok = bundle.get("status") == "passed"
    report = {
        "status": "passed" if public_ok and private_ok and e2e_ok and bundle_ok else "failed",
        "public": {"ok": public_ok, "documents": len(public.get("documents") or [])},
        "private": {"ok": private_ok, "documents": private_documents},
        "e2e": {"expected": expected, "unexpected": unexpected},
        "bundle": {"status": bundle.get("status")},
        "thresholds": {"word_boundary": 0.98, "text_recall": 0.97, "table_recall": 0.98},
    }
    pathlib.Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "public": public_ok, "private": private_ok, "e2e": e2e_ok, "bundle": bundle_ok}, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 2: 跑公开 golden 检查（只读）**

```bash
python3 scripts/original_fidelity.py --check
cd server && .venv/bin/python -m pytest tests/test_original_fidelity.py tests/test_tiered_parsing_real.py -q
```

Expected: `--check` 输出 `ok: true`，且不修改 `fixtures/expected/original_fidelity_golden.json`；Task 19 不执行 `--write-golden`。

- [ ] **Step 3: 私有样本从真实库解析**

```bash
export COSCIENCE_DATA_DIR="$HOME/Library/Application Support/com.coscience.local"
DB="$COSCIENCE_DATA_DIR/coscience.sqlite3"
sqlite3 "$DB" "select id,paper_no,substr(title,1,40),stored_path from documents where deleted_at is null order by created_at desc limit 10;"
# 从上表人工选出两篇真实样本的 id，填入下面两个变量
export RS_ID="<从数据库查到的 RS-WorldModel document id>"
export CN_ID="<从数据库查到的中文期刊 document id>"
python3 - <<'PY'
import os, pathlib, sqlite3, subprocess
ids = [os.environ["RS_ID"], os.environ["CN_ID"]]
db = pathlib.Path(os.environ["COSCIENCE_DATA_DIR"]) / "coscience.sqlite3"
with sqlite3.connect(db) as connection:
    paths = [connection.execute("select stored_path from documents where id=?", (item,)).fetchone()[0] for item in ids]
subprocess.run(["python3", "scripts/original_fidelity.py", "--documents", *paths, "--output", "artifacts/original-fidelity-private.json"], check=True)
PY
```

Expected: 私有 PDF 路径来自 `documents.stored_path`；脚本只读解析，输出实际 fidelity 到 `artifacts/`，不覆盖公开 golden。若路径缺失，停止并记录，不要猜路径；无测试数据的文档不要冒充样本。

- [ ] **Step 4: 一致备份（先停 app）**

```bash
osascript -e 'quit app "CoScience"' || true
sleep 2
mkdir -p artifacts
python3 - <<'PY'
import os, pathlib, sqlite3
data = pathlib.Path(os.environ["COSCIENCE_DATA_DIR"])
source = data / "coscience.sqlite3"
target = pathlib.Path("artifacts/coscience-before-fidelity37.sqlite3")
with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
print(target, target.stat().st_size)
PY
```

Expected: 备份包含 WAL 中已提交数据；不使用 `cp` 复制运行中的 sqlite。验收只在副本上读取，用户库不改。

- [ ] **Step 5: 全量回归（含 AI runtime/Rust/E2E）**

```bash
cd server && .venv/bin/python -m pytest -q
cd .. && server/.venv/bin/python -m ruff check server/app server/tests
corepack pnpm --dir apps/web test
corepack pnpm --dir apps/web typecheck
corepack pnpm --dir apps/web build
corepack pnpm --dir apps/ai-runtime typecheck
corepack pnpm --dir apps/ai-runtime test
cd apps/desktop/src-tauri && cargo test --lib
cd ../../.. && corepack pnpm --dir apps/web exec playwright test
```

Expected: 全部通过；E2E JSON 写入 `apps/web/test-results/e2e-report.json`。若只有与本次无关的既有失败，记录测试名和基线，不修改无关测试。

- [ ] **Step 6: 构建、校验、安装**

```bash
python3 scripts/build_release.py
python3 scripts/verify_bundle.py
osascript -e 'quit app "CoScience"' || true
ditto apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app /Applications/CoScience.app
open /Applications/CoScience.app
defaults read /Applications/CoScience.app/Contents/Info.plist CFBundleShortVersionString
```

Expected: `verify_bundle` 的 provenance/双 sidecar/包内 P2 工作流通过；安装后旧库可读，PDF 原文可复制，reprocess 可用。

- [ ] **Step 7: 生成验收 JSON**

```bash
python3 scripts/fidelity_acceptance.py \
  --data-dir "$COSCIENCE_DATA_DIR" \
  --private-document-id "$RS_ID" \
  --private-document-id "$CN_ID"
cat artifacts/original-fidelity-acceptance.json
```

Expected: `status` 由真实 public/private/E2E/bundle 结果计算；不手写 `passed`、不写死 `needs_review_after`。若 private 或 e2e 失败，记录实际失败页/原因，保留旧解析。

- [ ] **Step 8: 检查未提交产物并提交验收脚本**

```bash
git status --short
git add scripts/fidelity_acceptance.py
git commit -m "test(fidelity37): aggregate real acceptance results"
```

确认 `git status` 不含 `artifacts/`、私有 PDF、`dist/`、`.app`、`test-results/`。

---

## 计划自检

- 评审 1：非表格图形不设 body 召回；表格只测 caption/table_body；shape 只认 `kind=="table"` 和 HTML 列；公式按块排除；同页公式+正文丢失测试见 Task 1。
- 评审 2：golden 默认 `--check`，只有 `--write-golden` 更新；Task 14 只 check；公开 7 个 fixture 全查；私有只写 artifacts；片段/cell 人工维护。
- 评审 3：删除短文本启发式；`kind/block_type/section` 优先；legacy figure_caption 排除；跨页同边缘家具；短英文/页首正文/封面测试；过滤后 quota；commit 含 `retrieval_candidates.py`；负向语义不变（Task 5）。
- 评审 4：小整数不整体降级；只跳过模型版本；evidence 侧去粘连；DOI/UUID/哈希保护；999 vs96、7分量表（Task 6）。
- 评审 5：消息级“N 条引用需复核”；确定性检查就地；无证据提示；不显示通过徽标；types/流式测试；Overview 去重；不写死 <=2（Task 7、设计 6.2）。
- 评审 6：保留 reprocess/进度/return URL/批注/深链接/重排/取消/重试/错误；fit-width；旋转占位；真实 pointer；E2E auth；截图主控检查；更新旧测试而非删除（Task 9-13）。
- 评审 7：fidelity 失败不改 `document.status`、不写 succeeded run、旧解析/证据/批注/reprocess 可用；证据 ID 冲突拒绝覆盖（Task 4）。
- 评审 8：私有 PDF 从 `documents.stored_path`；SQLite backup API；验收 JSON 脚本生成；verify_bundle/包内工作流；安装前关闭旧实例；AI runtime/Rust/全量 E2E（Task 14）。
- 评审 9：单篇 A 内部回退 vs 8 篇全局 B 建议；标准仍失败保留旧解析、原文可读；不把 failed 说成通过（设计 6）。
- 评审 10：删除伪精确样本；片段/cell 来自公开原文；只用现有 Icon/Annotation 字段（Task 3、Task 12）。

占位符扫描：

```bash
grep -nE "TBD|TODO|implement later|fill in details|类似上述|待补充" docs/superpowers/specs/2026-12-13-original-first-fidelity-design.md docs/superpowers/plans/2026-12-13-original-first-fidelity.md
```

Expected: 只匹配本节命令行自身。

类型一致性：`evaluate_fidelity` 参数顺序 Task 1→Task 4 一致；`PageFidelity` 无 `image_body_recall`；`PagePosition` Task 5 定义并在 candidates/search 共用；`ReaderSelection.pointer` Task 11 定义、Task 12 使用；`PagePayload.evidence.block_id` Task 8 定义、Task 10-12 使用；`verification_summary` Task 7 前后端同名。

后续：人工核验/`support_level`、图片资产、公式排版、跨 block 批注另行设计；若实测触发方案 B，经用户确认后切全局 standard。
