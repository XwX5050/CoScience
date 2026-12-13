#!/usr/bin/env python3
"""Check or explicitly rewrite original-text fidelity golden (FIDELITY37).

``--check`` parses the public fixtures, compares the manually reviewed
fragments/table rows and verifies every applicable page metric against the
golden gates.  It writes only under ``artifacts/`` and never rewrites the
golden.

``--write-golden`` is the only path allowed to write the golden; it refreshes
``observed``/provenance only.  ``--document-id`` reads ``documents.stored_path``
from a data directory through a read-only SQLite URI, validates it inside that
directory's ``projects/`` tree, and writes a private report under ``artifacts/``.
Private results never touch the public golden and exit non-zero unless every
document passed the fidelity gate.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import platform
import re
import sqlite3
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

from app.parsing.fidelity import MIN_TABLE_RECALL, MIN_TEXT_RECALL, MIN_WORD_BOUNDARY  # noqa: E402
from app.parsing.mineru_adapter import parse_pdf_file  # noqa: E402

OPEN = ROOT / "fixtures/open-papers"
SOURCES = OPEN / "sources.json"
CONTROLLED = ROOT / "fixtures/expected/spaced_two_tables.pdf"
GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"
ARTIFACTS = ROOT / "artifacts"
DEFAULT_OUTPUT = ARTIFACTS / "original-fidelity-check.json"
PRIVATE_OUTPUT = ARTIFACTS / "original-fidelity-private.json"


class PrivatePathError(RuntimeError):
    """A private document id could not be resolved to a safe stored path."""


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def resolve_artifacts_output(value: str | pathlib.Path) -> pathlib.Path:
    """Resolve a report target and refuse golden or anything outside artifacts."""
    target = pathlib.Path(value).resolve()
    artifacts = ARTIFACTS.resolve()
    if target == GOLDEN.resolve() or not target.is_relative_to(artifacts):
        raise SystemExit(f"输出路径必须位于 {ARTIFACTS}/ 且不能是公开 golden：{value}")
    return target


def _public_paths() -> list[pathlib.Path]:
    entries = json.loads(SOURCES.read_text(encoding="utf-8"))["papers"]
    return [OPEN / entry["file"] for entry in entries] + [CONTROLLED]


def _table_blocks(page: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    return [
        (index, block)
        for index, block in enumerate(page.get("blocks", []))
        if block.get("kind") == "table" and str(block.get("text") or "").strip()
    ]


def _match_tab_row(block_text: str, expected: list[str]) -> bool:
    wanted = [_norm(cell) for cell in expected]
    for line in block_text.splitlines():
        cells = [_norm(cell) for cell in line.split("\t")]
        if cells[: len(wanted)] == wanted:
            return True
    return False


def _match_plain_row(block_text: str, following_text: str, expected: list[str]) -> bool:
    """Plain rows never guess columns; split headers may span following blocks."""
    wanted = _norm(" ".join(expected))
    if any(wanted in _norm(line) for line in block_text.splitlines()):
        return True
    haystack = _norm(block_text + "\n" + following_text)
    position = 0
    for cell in expected:
        needle = _norm(cell)
        if not needle:
            continue
        found = haystack.find(needle, position)
        if found < 0:
            return False
        position = found + len(needle)
    return True


def _numeric_fidelity(fidelity: dict[str, Any]) -> dict[str, Any]:
    """Only persisted numeric metrics, never source fragments."""
    values = {
        key: fidelity.get(key)
        for key in (
            "status",
            "score",
            "source_pages",
            "failed_pages",
            "reason_counts",
            "metrics",
            "metrics_truncated",
        )
        if key in fidelity
    }
    if fidelity.get("fallback") == "standard":
        values["fallback"] = "standard"
    return values


def _check_gates(fidelity: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    metrics = fidelity.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        return ["no per-page fidelity metrics"]
    if fidelity.get("metrics_truncated"):
        failures.append("fidelity metrics were truncated; cannot verify every page")
    source_pages = fidelity.get("source_pages")
    if isinstance(source_pages, int) and source_pages != len(metrics):
        failures.append(f"metrics cover {len(metrics)} pages but source_pages={source_pages}")
    gates = spec.get("gates") or {}
    min_boundary = float(gates.get("word_boundary", MIN_WORD_BOUNDARY))
    min_recall = float(gates.get("text_recall", MIN_TEXT_RECALL))
    min_table = float(gates.get("table_recall", MIN_TABLE_RECALL))
    for metric in metrics:
        page_index = metric.get("page_index")
        boundary = metric.get("word_boundary")
        if boundary is not None and boundary < min_boundary:
            failures.append(f"page {page_index} word_boundary {boundary} < {min_boundary}")
        recall = metric.get("text_recall")
        if recall is not None and recall < min_recall:
            failures.append(f"page {page_index} text_recall {recall} < {min_recall}")
        table_recall = metric.get("table_recall")
        if table_recall is not None and table_recall < min_table:
            failures.append(f"page {page_index} table_recall {table_recall} < {min_table}")
    return failures


def _check_document(path: pathlib.Path, spec: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    parsed = parse_pdf_file(str(path))
    fidelity = parsed["routing"].get("fidelity") or {}
    if fidelity.get("status") != "passed":
        failures.append(f"{path.name} fidelity status: {fidelity.get('status')} {fidelity.get('reason_counts')}")
    failures.extend(_check_gates(fidelity, spec))
    pages = {int(page["page_index"]): page for page in parsed["pages"]}
    for page_spec in spec.get("pages", []):
        page = pages.get(int(page_spec["page_index"]))
        text = _norm("\n".join(str(block.get("text") or "") for block in (page or {}).get("blocks", [])))
        for fragment in page_spec.get("fragments", []):
            if _norm(fragment) not in text:
                failures.append(f"{path.name} page {page_spec['page_index']} missing fragment: {fragment}")
    for table_spec in spec.get("table_cells", []):
        page = pages.get(int(table_spec["page_index"]))
        blocks = (page or {}).get("blocks", [])
        mode = table_spec.get("match", "tab")
        for expected in table_spec.get("rows", []):
            matched = False
            for index, block in _table_blocks(page or {}):
                block_text = str(block.get("text") or "")
                if mode == "row":
                    following = "\n".join(str(item.get("text") or "") for item in blocks[index + 1 :])
                    matched = _match_plain_row(block_text, following, expected)
                else:
                    matched = _match_tab_row(block_text, expected)
                if matched:
                    break
            if not matched:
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
            "title": parsed.get("title"),
            "parser_version": parsed.get("parser_version"),
            "page_count": parsed.get("page_count"),
            "fidelity": _numeric_fidelity(parsed["routing"].get("fidelity") or {}),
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


def open_readonly_db(data_dir: pathlib.Path) -> sqlite3.Connection:
    """Open ``<data_dir>/coscience.sqlite3`` without any write capability."""
    db_path = pathlib.Path(data_dir) / "coscience.sqlite3"
    if not db_path.is_file():
        raise PrivatePathError(f"数据库不存在：{db_path}")
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def readonly_document_path(data_dir: pathlib.Path, document_id: str) -> pathlib.Path:
    """Resolve a document id to a stored file strictly inside data_dir/projects."""
    data_dir = pathlib.Path(data_dir)
    connection = open_readonly_db(data_dir)
    try:
        row = connection.execute(
            "SELECT project_id, stored_path, deleted_at, merged_into FROM documents WHERE id = ?",
            (document_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise PrivatePathError(f"无法读取 documents 表：{exc}") from exc
    finally:
        connection.close()
    if row is None:
        raise PrivatePathError(f"document_id 不存在：{document_id}")
    _project_id, stored_path, deleted_at, merged_into = row
    if deleted_at is not None or merged_into is not None:
        raise PrivatePathError(f"document_id 已删除或已合并：{document_id}")
    path = pathlib.Path(str(stored_path))
    if not path.is_absolute():
        raise PrivatePathError(f"stored_path 不是绝对路径：{document_id}")
    root = (data_dir / "projects").resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or path.is_symlink():
        raise PrivatePathError(f"stored_path 越出 projects 目录：{document_id}")
    if not resolved.is_file():
        raise PrivatePathError(f"stored_path 文件不存在：{document_id}")
    return resolved


def _private_documents(document_ids: list[str], data_dir: pathlib.Path) -> dict[str, Any]:
    documents: dict[str, Any] = {}
    ok = True
    for document_id in document_ids:
        try:
            path = readonly_document_path(data_dir, document_id)
            parsed = parse_pdf_file(str(path))
            fidelity = parsed["routing"].get("fidelity") or {}
            status = fidelity.get("status")
            ok = ok and status == "passed"
            documents[document_id] = {
                "sha256": _sha256(path),
                "title": parsed.get("title"),
                "page_count": parsed.get("page_count"),
                "parser_version": parsed.get("parser_version"),
                "fidelity": _numeric_fidelity(fidelity),
            }
        except Exception as exc:  # noqa: BLE001 - one broken sample must not hide the others
            ok = False
            documents[document_id] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"private": True, "ok": ok, "documents": documents}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="compare public fixtures with the golden (default)")
    parser.add_argument("--write-golden", action="store_true", help="explicitly refresh observed/provenance")
    parser.add_argument(
        "--document-id",
        action="append",
        default=[],
        help="private document id resolved read-only from --data-dir",
    )
    parser.add_argument("--data-dir", type=pathlib.Path, default=None, help="private data directory (with --document-id)")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    if args.write_golden:
        if args.check or args.document_id or args.data_dir is not None or args.output is not None:
            print("--write-golden 只能单独使用；它总是写固定 golden 路径", file=sys.stderr)
            return 2
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        _print_review_checklist()
        _write_report(_write(_public_paths(), golden), GOLDEN)
        print(f"updated {GOLDEN}")
        return 0

    if args.document_id:
        if args.check:
            print("--document-id 与 --check 不能同时使用", file=sys.stderr)
            return 2
        if args.data_dir is None:
            print("--document-id 需要 --data-dir", file=sys.stderr)
            return 2
        target = resolve_artifacts_output(args.output or PRIVATE_OUTPUT)
        report = _private_documents(args.document_id, args.data_dir)
        _write_report(report, target)
        print(json.dumps({"ok": report["ok"], "documents": len(report["documents"])}, ensure_ascii=False))
        return 0 if report["ok"] else 1

    if args.data_dir is not None:
        print("--data-dir 仅与 --document-id 一起使用", file=sys.stderr)
        return 2

    target = resolve_artifacts_output(args.output or DEFAULT_OUTPUT)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    report = _check(_public_paths(), golden)
    _write_report(report, target)
    print(json.dumps({"ok": report["ok"], "documents": len(report["documents"])}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
