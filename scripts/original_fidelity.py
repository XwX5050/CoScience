#!/usr/bin/env python3
"""Check or explicitly rewrite original-text fidelity golden (FIDELITY37).

Default ``--check`` parses the public fixtures and compares the manually
reviewed fragments and table-cell rows with the real parser output. It writes
only ``artifacts/original-fidelity-check.json`` and never touches the golden.

``--write-golden`` is a deliberate manual operation after reviewing the public
PDFs; it refreshes ``observed``/provenance only and keeps fragments, table
cells and gates byte-for-byte. Private PDFs are passed with ``--documents`` and
only write under ``artifacts/``; never pass them to ``--write-golden``.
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
DEFAULT_OUTPUT = ROOT / "artifacts/original-fidelity-check.json"
PRIVATE_OUTPUT = ROOT / "artifacts/original-fidelity-private.json"


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _public_paths() -> list[pathlib.Path]:
    entries = json.loads(SOURCES.read_text(encoding="utf-8"))["papers"]
    return [OPEN / entry["file"] for entry in entries] + [CONTROLLED]


def _table_blocks(page: dict[str, Any]) -> list[dict[str, Any]]:
    return [block for block in page.get("blocks", []) if block.get("kind") == "table" and str(block.get("text") or "").strip()]


def _match_tab_row(block_text: str, expected: list[str]) -> bool:
    wanted = [_norm(cell) for cell in expected]
    for line in block_text.splitlines():
        cells = [_norm(cell) for cell in line.split("\t")]
        if cells[: len(wanted)] == wanted:
            return True
    return False


def _match_plain_row(block_text: str, expected: list[str]) -> bool:
    wanted = _norm(" ".join(expected))
    return any(wanted in _norm(line) for line in block_text.splitlines())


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
        blocks = _table_blocks(page or {})
        mode = table_spec.get("match", "tab")
        for expected in table_spec.get("rows", []):
            matcher = _match_plain_row if mode == "row" else _match_tab_row
            if not any(matcher(str(block.get("text") or ""), expected) for block in blocks):
                failures.append(
                    f"{path.name} page {table_spec['page_index']} missing table row ({mode}): {expected}"
                )
    return failures


def _check(paths: list[pathlib.Path], golden: dict[str, Any]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for path in paths:
        spec = golden["documents"].get(path.name)
        if spec is None:
            results.append({"file": path.name, "ok": False, "failures": ["not in golden"]})
            continue
        observed = (golden.get("observed") or {}).get(path.name) or {}
        failures: list[str] = []
        digest = _sha256(path)
        if observed.get("sha256") and observed["sha256"] != digest:
            failures.append(f"{path.name} sha256 changed; re-review the public PDF before updating golden")
        failures.extend(_check_document(path, spec))
        results.append({"file": path.name, "sha256": digest, "ok": not failures, "failures": failures})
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
            "parser_version": parsed.get("parser_version"),
            "page_count": parsed.get("page_count"),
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


def _print_review_checklist() -> None:
    print("写入 golden 前请人工核对：")
    print("  1) 公开 PDF 授权与 sha256（fixtures/open-papers/sources.json）")
    print("  2) 每篇代表页的页码与正文片段确实出现在公开 PDF 中")
    print("  3) 表格代表页的表头行与至少两行数据按真实单元格顺序记录")
    print("  4) 指标阈值 word_boundary>=0.98 / text_recall>=0.97 / table_recall>=0.98")
    print("  5) parser_version 与当前 PARSER_VERSION 一致；--write-golden 不修改片段/单元格")


def _write_report(payload: dict[str, Any], target: pathlib.Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="compare public fixtures with the golden (default)")
    parser.add_argument("--write-golden", action="store_true", help="explicitly refresh observed/provenance")
    parser.add_argument("--documents", nargs="*", default=[], help="local private PDF paths from documents.stored_path")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    args = parser.parse_args(argv)

    if args.write_golden and args.documents:
        print("--write-golden 不能用于私有 --documents", file=sys.stderr)
        return 2
    if args.check and args.write_golden:
        print("--check 与 --write-golden 不能同时使用", file=sys.stderr)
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
        target = pathlib.Path(args.output) if args.output != str(DEFAULT_OUTPUT) else PRIVATE_OUTPUT
        _write_report(payload, target)
        print(f"private report written to {target}")
        return 0

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    paths = _public_paths()
    if args.write_golden:
        _print_review_checklist()
        _write_report(_write(paths, golden), GOLDEN)
        print(f"updated {GOLDEN}")
        return 0

    report = _check(paths, golden)
    _write_report(report, pathlib.Path(args.output))
    print(json.dumps({"ok": report["ok"], "documents": len(report["documents"])}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
