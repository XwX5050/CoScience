#!/usr/bin/env python3
"""Aggregate the real FIDELITY37 acceptance reports without inventing a pass.

The public golden check, private fidelity report, Playwright reader E2E report
and bundle verification are read as JSON.  Every required input must exist, be
well formed and pass; missing or broken inputs fail closed with a reason.
Private titles, source text, hashes and error messages are never copied into
the aggregate, and the only file written is a JSON report under artifacts/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import pathlib
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts"

# Kept in sync with app.parsing.fidelity by test_thresholds_match_product_gate.
MIN_WORD_BOUNDARY = 0.98
MIN_TEXT_RECALL = 0.97
MIN_TABLE_RECALL = 0.98

DEFAULT_PUBLIC_CHECK = "artifacts/original-fidelity-check.json"
DEFAULT_PRIVATE = "artifacts/original-fidelity-private.json"
DEFAULT_E2E = "apps/web/test-results/e2e-report.json"
DEFAULT_BUNDLE = "artifacts/bundle-verification.json"
DEFAULT_OUTPUT = "artifacts/original-fidelity-acceptance.json"
DEFAULT_REQUIRED_E2E_FILE = "continuous-reader.spec.ts"
B_SAMPLE_THRESHOLD = 2
BUNDLE_OPTIONAL_CHECKS = frozenset({"signed"})
_MISSING = object()


class UsageError(RuntimeError):
    """The requested output path is not a JSON file under artifacts/."""


def _root() -> pathlib.Path:
    return ARTIFACTS.parent


def _resolve_input(value: str | pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(value).expanduser()
    return path if path.is_absolute() else _root() / path


def _display_path(path: pathlib.Path) -> str:
    try:
        return str(path.resolve().relative_to(_root().resolve()))
    except ValueError:
        return str(path)


def resolve_output(value: str | pathlib.Path | None = None) -> pathlib.Path:
    """Resolve the report target and refuse anything outside artifacts/."""
    target = pathlib.Path(value or DEFAULT_OUTPUT).expanduser()
    if not target.is_absolute():
        target = _root() / target
    target = target.resolve()
    artifacts = ARTIFACTS.resolve()
    if target == artifacts or not target.is_relative_to(artifacts):
        raise UsageError(f"输出路径必须位于 {artifacts}/ 下：{value or DEFAULT_OUTPUT}")
    if target.suffix.lower() != ".json":
        raise UsageError(f"输出文件必须是 .json：{value or DEFAULT_OUTPUT}")
    return target


def _is_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_report(path: pathlib.Path, label: str) -> tuple[Any, list[str]]:
    display = _display_path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _MISSING, [f"{label} not found: {display}"]
    except IsADirectoryError:
        return _MISSING, [f"{label} is a directory, not a JSON file: {display}"]
    except UnicodeDecodeError:
        return _MISSING, [f"{label} is not valid UTF-8: {display}"]
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        return _MISSING, [f"{label} could not be read ({reason}): {display}"]
    try:
        return json.loads(text), []
    except json.JSONDecodeError as exc:
        return _MISSING, [f"{label} is not valid JSON at line {exc.lineno} column {exc.colno}: {display}"]


def evaluate_public(payload: Any) -> dict:
    reasons: list[str] = []
    samples: list[dict] = []
    valid = True
    failed_documents: list[str] = []
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "mode": None,
            "documents": 0,
            "failed_documents": [],
            "reasons": ["public check root is not a JSON object"],
            "_samples": [],
        }
    mode = payload.get("mode")
    if mode != "check":
        reasons.append(f"public check mode is not 'check': {mode!r}")
        valid = False
    root_ok = payload.get("ok")
    if root_ok is not True:
        reasons.append(f"public check ok is not true: {root_ok!r}")
        if not isinstance(root_ok, bool):
            valid = False
    documents = payload.get("documents")
    if not isinstance(documents, list) or not documents:
        reasons.append("public check documents is missing or empty")
        valid = False
        documents = []
    for index, document in enumerate(documents):
        if not isinstance(document, dict):
            reasons.append(f"public check documents[{index}] is not an object")
            valid = False
            samples.append({"key": f"public:documents[{index}]", "failed": True})
            continue
        file = document.get("file")
        name = file if isinstance(file, str) and file else f"documents[{index}]"
        document_ok = document.get("ok")
        failures = document.get("failures")
        document_failed = False
        if document_ok is not True:
            reasons.append(f"{name}: document ok is not true")
            document_failed = True
            if not isinstance(document_ok, bool):
                valid = False
        if not isinstance(failures, list):
            reasons.append(f"{name}: failures is not a list")
            document_failed = True
            valid = False
        else:
            for failure in failures:
                reasons.append(f"{name}: {failure}")
            document_failed = document_failed or bool(failures)
        if document_failed:
            failed_documents.append(name)
        sha256 = document.get("sha256")
        key = sha256 if isinstance(sha256, str) and sha256 else f"public:{name}"
        samples.append({"key": key, "failed": document_failed})
    if root_ok is False and not failed_documents:
        reasons.append("public check ok is false but every document passed")
        valid = False
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "mode": mode if isinstance(mode, str) else None,
        "documents": len(documents),
        "failed_documents": failed_documents,
        "reasons": reasons,
        "_samples": samples,
    }


def _document_items(value: Any) -> list[tuple[str, Any]] | None:
    if isinstance(value, dict):
        return list(value.items())
    if isinstance(value, list):
        items: list[tuple[str, Any]] = []
        for index, document in enumerate(value):
            key = f"documents[{index}]"
            if isinstance(document, dict):
                for field in ("document_id", "id", "file", "name"):
                    candidate = document.get(field)
                    if isinstance(candidate, str) and candidate:
                        key = candidate
                        break
            items.append((key, document))
        return items
    return None


def _evaluate_private_document(document_id: str, document: Any) -> tuple[dict, list[str], bool, bool, bool]:
    reasons: list[str] = []
    valid = True
    failed = False
    fallback_standard = False
    summary: dict[str, Any] = {
        "document_id": document_id,
        "parser_version": None,
        "page_count": None,
        "fidelity_status": None,
        "fallback": None,
        "score": None,
        "metrics_count": None,
        "failed_page_count": None,
        "reason_codes": [],
    }
    if not isinstance(document, dict):
        return summary, [f"{document_id}: document is not an object"], False, True, False
    if "error" in document:
        reasons.append(f"{document_id}: document has an error entry")
        failed = True
    parser_version = document.get("parser_version")
    if isinstance(parser_version, str):
        summary["parser_version"] = parser_version
    elif parser_version is not None:
        reasons.append(f"{document_id}: parser_version is not a string")
        valid = False
    page_count = document.get("page_count")
    if _is_count(page_count):
        summary["page_count"] = page_count
    elif page_count is not None:
        reasons.append(f"{document_id}: page_count is not a non-negative integer")
        valid = False
    fidelity = document.get("fidelity")
    if not isinstance(fidelity, dict):
        return summary, [*reasons, f"{document_id}: fidelity is not an object"], False, True, False
    status = fidelity.get("status")
    if isinstance(status, str):
        summary["fidelity_status"] = status
    if status != "passed":
        reasons.append(f"{document_id}: fidelity status is not 'passed': {status!r}")
        failed = True
        if not isinstance(status, str):
            valid = False
    fallback = fidelity.get("fallback")
    if fallback is not None:
        if not isinstance(fallback, str):
            reasons.append(f"{document_id}: fallback is not a string")
            valid = False
        elif fallback != "standard":
            reasons.append(f"{document_id}: unsupported fallback {fallback!r}")
            valid = False
        else:
            summary["fallback"] = "standard"
            fallback_standard = True
            failed = True
    score = fidelity.get("score")
    if _is_number(score):
        summary["score"] = score
    elif score is not None:
        reasons.append(f"{document_id}: score is not a finite number")
        valid = False
    failed_pages = fidelity.get("failed_pages")
    if not isinstance(failed_pages, list):
        reasons.append(f"{document_id}: failed_pages is not a list")
        valid = False
    else:
        summary["failed_page_count"] = len(failed_pages)
        if failed_pages:
            reasons.append(f"{document_id}: failed_pages is not empty ({len(failed_pages)})")
            failed = True
    reason_counts = fidelity.get("reason_counts")
    if not isinstance(reason_counts, dict):
        reasons.append(f"{document_id}: reason_counts is not an object")
        valid = False
    else:
        summary["reason_codes"] = sorted(reason_counts)
        if reason_counts:
            reasons.append(f"{document_id}: reason_counts is not empty ({len(reason_counts)})")
            failed = True
    metrics = fidelity.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        reasons.append(f"{document_id}: fidelity metrics are missing or empty")
        valid = False
        metrics = []
    else:
        summary["metrics_count"] = len(metrics)
    source_pages = fidelity.get("source_pages")
    if source_pages is not None:
        if not _is_count(source_pages):
            reasons.append(f"{document_id}: source_pages is not a non-negative integer")
            valid = False
        elif source_pages != len(metrics):
            reasons.append(f"{document_id}: metrics cover {len(metrics)} pages but source_pages={source_pages}")
            failed = True
    truncated = fidelity.get("metrics_truncated")
    if truncated is not None and not isinstance(truncated, bool):
        reasons.append(f"{document_id}: metrics_truncated is not a boolean")
        valid = False
    elif truncated is True:
        reasons.append(f"{document_id}: fidelity metrics were truncated")
        failed = True
    for index, metric in enumerate(metrics):
        if not isinstance(metric, dict):
            reasons.append(f"{document_id}: metrics[{index}] is not an object")
            valid = False
            failed = True
            continue
        page_index = metric.get("page_index")
        if _is_count(page_index):
            label = f"page {page_index}"
        else:
            label = f"metrics[{index}]"
            reasons.append(f"{document_id}: {label} page_index is invalid")
            valid = False
            failed = True
        for field, threshold in (
            ("word_boundary", MIN_WORD_BOUNDARY),
            ("text_recall", MIN_TEXT_RECALL),
            ("table_recall", MIN_TABLE_RECALL),
        ):
            value = metric.get(field)
            if value is None:
                continue
            if not _is_number(value):
                reasons.append(f"{document_id}: {label} {field} is not a finite number")
                valid = False
                failed = True
            elif value < threshold:
                reasons.append(f"{document_id}: {label} {field} {value:g} < {threshold:g}")
                failed = True
        metric_reasons = metric.get("reasons")
        if metric_reasons is not None:
            if not isinstance(metric_reasons, list):
                reasons.append(f"{document_id}: {label} reasons is not a list")
                valid = False
                failed = True
            elif metric_reasons:
                reasons.append(f"{document_id}: {label} has gate reasons")
                failed = True
    return summary, reasons, valid, failed, fallback_standard


def evaluate_private(payload: Any) -> dict:
    reasons: list[str] = []
    documents: list[dict] = []
    failed_documents: list[str] = []
    samples: list[dict] = []
    fallback_documents = 0
    valid = True
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "documents": [],
            "failed_documents": [],
            "standard_fallback_documents": 0,
            "reasons": ["private report root is not a JSON object"],
            "_samples": [],
        }
    if payload.get("private") is not True:
        reasons.append("private report is not marked private")
        valid = False
    report_ok = payload.get("ok")
    if "ok" in payload:
        if not isinstance(report_ok, bool):
            reasons.append("private report ok is not a boolean")
            valid = False
        elif report_ok is not True:
            reasons.append(f"private report ok is not true: {report_ok!r}")
    else:
        report_ok = None
    items = _document_items(payload.get("documents"))
    if items is None:
        reasons.append("private report documents is not an object or list")
        valid = False
        items = []
    elif not items:
        reasons.append("private report documents is empty")
        valid = False
    for document_id, document in items:
        summary, document_reasons, document_valid, document_failed, fallback_standard = _evaluate_private_document(
            str(document_id), document
        )
        documents.append(summary)
        reasons.extend(document_reasons)
        valid = valid and document_valid
        if document_reasons:
            failed_documents.append(str(document_id))
        if fallback_standard:
            fallback_documents += 1
        sha256 = document.get("sha256") if isinstance(document, dict) else None
        key = sha256 if isinstance(sha256, str) and sha256 else f"private:{document_id}"
        samples.append({"key": key, "failed": document_failed})
    if report_ok is False and not any(sample["failed"] for sample in samples):
        reasons.append("private report ok is false but every document passed")
        valid = False
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "documents": documents,
        "failed_documents": failed_documents,
        "standard_fallback_documents": fallback_documents,
        "reasons": reasons,
        "_samples": samples,
    }


def _collect_e2e_tests(suites: Any, file_hint: str | None = None) -> tuple[list[dict], list[str]]:
    tests: list[dict] = []
    problems: list[str] = []
    if not isinstance(suites, list):
        return tests, ["e2e suites is not a list"]
    for suite_index, suite in enumerate(suites):
        if not isinstance(suite, dict):
            problems.append(f"e2e suites[{suite_index}] is not an object")
            continue
        file_value = suite.get("file")
        file = file_value if isinstance(file_value, str) and file_value else file_hint
        specs = suite.get("specs")
        if specs is not None and not isinstance(specs, list):
            problems.append(f"e2e suite {file or suite_index} specs is not a list")
            specs = []
        for spec_index, spec in enumerate(specs or []):
            if not isinstance(spec, dict):
                problems.append(f"e2e suite {file or suite_index} specs[{spec_index}] is not an object")
                continue
            title_value = spec.get("title")
            title = title_value if isinstance(title_value, str) and title_value else f"spec {spec_index}"
            spec_tests = spec.get("tests")
            if not isinstance(spec_tests, list):
                problems.append(f"e2e spec {file or ''} > {title} tests is not a list")
                continue
            for test_index, test in enumerate(spec_tests):
                label = f"{file or ''} > {title}[{test_index}]"
                if not isinstance(test, dict):
                    problems.append(f"e2e test {label} is not an object")
                    continue
                test_status = test.get("status")
                if not isinstance(test_status, str):
                    problems.append(f"e2e test {label} status is invalid")
                    test_status = None
                results = test.get("results")
                result_status = None
                result_errors: list = []
                if not isinstance(results, list) or not results:
                    problems.append(f"e2e test {label} has no results")
                else:
                    final = results[-1]
                    if not isinstance(final, dict):
                        problems.append(f"e2e test {label} final result is not an object")
                    else:
                        result_status = final.get("status")
                        if not isinstance(result_status, str):
                            problems.append(f"e2e test {label} result status is invalid")
                        errors_value = final.get("errors")
                        if errors_value is not None and not isinstance(errors_value, list):
                            problems.append(f"e2e test {label} result errors is not a list")
                        elif errors_value:
                            result_errors = errors_value
                tests.append(
                    {
                        "file": file,
                        "title": title,
                        "status": test_status,
                        "result_status": result_status,
                        "result_errors": result_errors,
                    }
                )
        nested = suite.get("suites")
        if nested is not None:
            if not isinstance(nested, list):
                problems.append(f"e2e suite {file or suite_index} nested suites is not a list")
            else:
                nested_tests, nested_problems = _collect_e2e_tests(nested, file)
                tests.extend(nested_tests)
                problems.extend(nested_problems)
    return tests, problems


def evaluate_e2e(payload: Any, required_file: str | None = DEFAULT_REQUIRED_E2E_FILE) -> dict:
    reasons: list[str] = []
    valid = True
    counts: dict[str, int | None] = {"expected": None, "unexpected": None, "flaky": None, "skipped": None}
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "expected": None,
            "unexpected": None,
            "skipped": None,
            "flaky": None,
            "tests": 0,
            "failed_tests": [],
            "required_file": pathlib.Path(required_file).name if required_file else None,
            "required_file_tests": 0,
            "required_file_passed": 0,
            "reasons": ["reader E2E report root is not a JSON object"],
        }
    stats = payload.get("stats")
    if not isinstance(stats, dict):
        reasons.append("e2e stats is missing or not an object")
        valid = False
        stats = {}
    for name in counts:
        value = stats.get(name)
        if not _is_count(value):
            reasons.append(f"e2e stats.{name} is not a non-negative integer")
            valid = False
        else:
            counts[name] = value
    errors_value = payload.get("errors")
    if not isinstance(errors_value, list):
        reasons.append("e2e errors is missing or not a list")
        valid = False
    elif errors_value:
        reasons.append(f"e2e report has {len(errors_value)} error entries")
    suites_value = payload.get("suites")
    tests, problems = _collect_e2e_tests(suites_value)
    if problems:
        reasons.extend(problems)
        valid = False
    if not isinstance(suites_value, list) or not suites_value:
        reasons.append("e2e suites is missing or empty")
        valid = False
    if not tests:
        reasons.append("e2e report contains no tests")
        valid = False
    category_counts = {"expected": 0, "unexpected": 0, "flaky": 0, "skipped": 0}
    failed_tests: list[str] = []
    for test in tests:
        file = test["file"] or ""
        title = test["title"]
        label = f"{file} > {title}" if file else title
        status = test["status"]
        result_status = test["result_status"]
        if status not in category_counts:
            reasons.append(f"e2e test status is invalid: {label}")
            valid = False
            continue
        category_counts[status] += 1
        if result_status not in {"passed", "failed", "timedOut", "interrupted", "skipped"}:
            reasons.append(f"e2e test result status is invalid: {label}")
            valid = False
            continue
        if status == "expected" and result_status != "passed":
            reasons.append(f"e2e expected test did not pass: {label} ({result_status})")
            valid = False
        if status in {"unexpected", "flaky"}:
            failed_tests.append(label)
        if status == "skipped" and result_status != "skipped":
            reasons.append(f"e2e skipped test has result {result_status}: {label}")
            valid = False
        if result_status == "passed" and test["result_errors"]:
            reasons.append(f"e2e passed result contains errors: {label}")
            valid = False
    if counts["unexpected"] is not None and counts["unexpected"] > 0:
        reasons.append(f"e2e stats.unexpected is {counts['unexpected']}")
    if counts["flaky"] is not None and counts["flaky"] > 0:
        reasons.append(f"e2e stats.flaky is {counts['flaky']}")
    if counts["expected"] is not None and counts["expected"] <= 0:
        reasons.append("e2e stats.expected is not positive")
    if all(value is not None for value in counts.values()):
        total = sum(value for value in counts.values() if value is not None)
        if total <= 0:
            reasons.append("e2e stats total is zero")
        if total != len(tests):
            reasons.append(f"e2e test count mismatch: stats total {total}, suites contain {len(tests)}")
            valid = False
        for name, counted in category_counts.items():
            if counts[name] != counted:
                reasons.append(f"e2e stats.{name} mismatch: stats {counts[name]}, suites {counted}")
                valid = False
    if failed_tests:
        reasons.append("e2e failed tests: " + ", ".join(failed_tests))
    required_name = pathlib.Path(required_file).name if required_file else ""
    required_passed = 0
    required_total = 0
    if required_name:
        required_tests = [
            test for test in tests if test["file"] and pathlib.Path(test["file"]).name == required_name
        ]
        required_total = len(required_tests)
        if not required_tests:
            reasons.append(f"e2e required file has no tests: {required_name}")
            valid = False
        else:
            required_passed = sum(
                1
                for test in required_tests
                if test["status"] == "expected" and test["result_status"] == "passed"
            )
            if required_passed == 0:
                reasons.append(f"e2e required file has no passing test: {required_name}")
            if required_passed != required_total:
                reasons.append(
                    f"e2e required file has non-passing tests: {required_name} "
                    f"({required_total - required_passed}/{required_total})"
                )
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "expected": counts["expected"],
        "unexpected": counts["unexpected"],
        "skipped": counts["skipped"],
        "flaky": counts["flaky"],
        "tests": len(tests),
        "failed_tests": failed_tests,
        "required_file": required_name or None,
        "required_file_tests": required_total,
        "required_file_passed": required_passed,
        "reasons": reasons,
    }


def evaluate_bundle(payload: Any) -> dict:
    reasons: list[str] = []
    valid = True
    failed_checks: list[str] = []
    check_results: list[tuple[str, bool]] = []
    passed_checks = 0
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "status": None,
            "checks": 0,
            "failed_checks": [],
            "workflow_keys": [],
            "reasons": ["bundle verification root is not a JSON object"],
        }
    status = payload.get("status")
    if not isinstance(status, str):
        reasons.append("bundle status is missing or not a string")
        valid = False
    elif status != "passed":
        reasons.append(f"bundle status is not 'passed': {status!r}")
    checks = payload.get("checks")
    if not isinstance(checks, list) or not checks:
        reasons.append("bundle checks is missing or empty")
        valid = False
        checks = []
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            reasons.append(f"bundle check[{index}] is not an object")
            valid = False
            continue
        name = check.get("check")
        if not isinstance(name, str) or not name:
            reasons.append(f"bundle check[{index}] name is missing or invalid")
            valid = False
            continue
        check_ok = check.get("ok")
        if not isinstance(check_ok, bool):
            reasons.append(f"bundle check {name} ok is not a boolean")
            valid = False
        elif check_ok:
            passed_checks += 1
            check_results.append((name, True))
        else:
            failed_checks.append(name)
            check_results.append((name, False))
    if checks and passed_checks == 0:
        reasons.append("bundle report has no passing check")
        valid = False
    if checks and len(check_results) == len(checks):
        computed_passed = all(ok for name, ok in check_results if name not in BUNDLE_OPTIONAL_CHECKS)
        if not computed_passed:
            required_failed = sorted(
                name for name, ok in check_results if name not in BUNDLE_OPTIONAL_CHECKS and not ok
            )
            if required_failed:
                reasons.append("bundle required checks failed: " + ", ".join(required_failed))
            valid = False
        if isinstance(status, str):
            computed_status = "passed" if computed_passed else "failed"
            if status != computed_status:
                reasons.append(f"bundle status {status!r} disagrees with checks ({computed_status})")
                valid = False
    workflow = payload.get("workflow")
    if not isinstance(workflow, dict) or not workflow:
        reasons.append("bundle workflow is missing or empty")
        valid = False
        workflow = {}
    limitations = payload.get("limitations")
    if limitations is not None and not isinstance(limitations, list):
        reasons.append("bundle limitations is not a list")
        valid = False
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "status": status if isinstance(status, str) else None,
        "checks": len(checks),
        "failed_checks": failed_checks,
        "workflow_keys": sorted(workflow),
        "reasons": reasons,
    }


def _build_b_decision(public: dict, private: dict, samples: list[dict]) -> dict:
    complete = public.get("valid") is True and private.get("valid") is True
    if not complete:
        return {
            "complete": False,
            "standard_fallback_documents": None,
            "failed_or_fallback_samples": None,
            "sample_count": None,
            "sample_threshold": B_SAMPLE_THRESHOLD,
            "recommend_standard_fallback": None,
            "rule": "至少 2 篇去重样本需要标准回退或标准仍失败时才建议方案 B",
        }
    keys = {item["key"] for item in samples}
    failed = {item["key"] for item in samples if item["failed"]}
    return {
        "complete": True,
        "standard_fallback_documents": private.get("standard_fallback_documents"),
        "failed_or_fallback_samples": len(failed),
        "sample_count": len(keys),
        "sample_threshold": B_SAMPLE_THRESHOLD,
        "recommend_standard_fallback": len(failed) >= B_SAMPLE_THRESHOLD,
        "rule": "至少 2 篇去重样本需要标准回退或标准仍失败时才建议方案 B",
    }


def _write_report(target: pathlib.Path, payload: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从真实 fidelity check、私有报告、reader E2E 和 bundle 验证生成验收 JSON。"
    )
    parser.add_argument("--public-check", default=DEFAULT_PUBLIC_CHECK)
    parser.add_argument("--private", default=DEFAULT_PRIVATE)
    parser.add_argument("--e2e", default=DEFAULT_E2E)
    parser.add_argument("--bundle", default=DEFAULT_BUNDLE)
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--e2e-required-file",
        default=DEFAULT_REQUIRED_E2E_FILE,
        help="reader E2E 必须包含且全部通过的 spec 文件名；传空字符串可关闭。",
    )
    args = parser.parse_args(argv)
    try:
        output = resolve_output(args.output)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    inputs: list[tuple[str, str, str, Any]] = [
        ("public_check", "public check", args.public_check, evaluate_public),
        ("private", "private fidelity report", args.private, evaluate_private),
        (
            "e2e",
            "reader E2E report",
            args.e2e,
            lambda payload: evaluate_e2e(payload, args.e2e_required_file),
        ),
        ("bundle", "bundle verification", args.bundle, evaluate_bundle),
    ]
    sections: dict[str, dict] = {}
    samples: list[dict] = []
    for key, label, value, evaluator in inputs:
        path = _resolve_input(value)
        payload, load_problems = _read_report(path, label)
        if payload is _MISSING:
            section = {"ok": False, "valid": False, "reasons": load_problems}
        else:
            try:
                section = evaluator(payload)
            except Exception as exc:  # noqa: BLE001 - one bad report must not crash aggregation
                section = {
                    "ok": False,
                    "valid": False,
                    "reasons": [f"{label} could not be evaluated ({type(exc).__name__})"],
                }
        samples.extend(section.pop("_samples", []))
        section["path"] = _display_path(path)
        sections[key] = section

    failures: list[dict] = []
    for key, label, _value, _evaluator in inputs:
        section = sections[key]
        reasons = section.get("reasons") or []
        if section.get("ok") is not True and not reasons:
            reasons = [f"{label} did not pass"]
        for reason in reasons:
            failures.append({"input": key, "reason": reason})
    status = "passed" if all(section.get("ok") is True for section in sections.values()) and not failures else "failed"
    report = {
        "generated_at_utc": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "script": "scripts/fidelity_acceptance.py",
        "status": status,
        "inputs": sections,
        "failures": failures,
        "b_decision": _build_b_decision(sections["public_check"], sections["private"], samples),
        "thresholds": {
            "word_boundary": MIN_WORD_BOUNDARY,
            "text_recall": MIN_TEXT_RECALL,
            "table_recall": MIN_TABLE_RECALL,
        },
        "privacy": {"private_text_included": False},
    }
    try:
        _write_report(output, report)
    except OSError as exc:
        print(f"error: 无法写入验收报告 ({exc.strerror or type(exc).__name__})：{output}", file=sys.stderr)
        return 2
    summary = {
        "status": status,
        "output": _display_path(output),
        "failures": len(failures),
        "standard_fallback_documents": report["b_decision"]["standard_fallback_documents"],
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
