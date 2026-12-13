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
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts"

# Kept in sync with app.parsing.fidelity by test_thresholds_match_product_gate.
MIN_WORD_BOUNDARY = 0.98
MIN_TEXT_RECALL = 0.97
MIN_TABLE_RECALL = 0.98

PUBLIC_SOURCES = ROOT / "fixtures/open-papers/sources.json"
PUBLIC_GOLDEN = ROOT / "fixtures/expected/original_fidelity_golden.json"
CONTROLLED_PUBLIC_FILE = "spaced_two_tables.pdf"
MIN_PUBLIC_PAPERS = 6
MIN_PRIVATE_DOCUMENTS = 2

DEFAULT_PUBLIC_CHECK = "artifacts/original-fidelity-check.json"
DEFAULT_PRIVATE = "artifacts/original-fidelity-private.json"
DEFAULT_E2E = "apps/web/test-results/e2e-report.json"
DEFAULT_BUNDLE = "artifacts/bundle-verification.json"
DEFAULT_OUTPUT = "artifacts/original-fidelity-acceptance.json"
DEFAULT_REQUIRED_E2E_FILE = "continuous-reader.spec.ts"
B_SAMPLE_THRESHOLD = 2
BUNDLE_OPTIONAL_CHECKS = frozenset({"signed"})
# Kept in sync with app.parsing.pdf_router.REASON_CODES by test_reason_codes_match_pdf_router.
KNOWN_REASON_CODES = frozenset(
    {
        "bbox_invalid",
        "bbox_unverified",
        "blank_page",
        "chunk_retry",
        "empty_equation",
        "empty_equation_unverified",
        "empty_table",
        "escalation_failed",
        "fidelity_failed",
        "geometry_unverified",
        "low_text_recall",
        "ocr_low_text",
        "order_unverified",
        "order_violation",
        "page_unreadable",
        "recall_warn",
        "reference_leak",
        "rotated_document",
        "scan_page",
        "sparse_text",
        "table_caption_without_table",
        "table_loss",
        "table_structure",
        "table_unverified",
        "text_layer",
        "text_loss",
        "uncaptioned_visual",
        "unknown_block_type",
        "visual_sample_table",
        "word_glue",
    }
)
# Only passed/failed are decision-grade statuses. Unknown, unverified and
# not_applicable reports are incomplete evidence and never feed the B decision.
KNOWN_FIDELITY_STATUSES = frozenset({"passed", "failed"})
BUNDLE_REQUIRED_CHECKS = frozenset(
    {
        "app_exists",
        "gui_binary",
        "bundled_sidecar",
        "bundled_ai_runtime",
        "dist_sidecar",
        "dist_ai_runtime",
        "real_paper_fixture",
        "source_fingerprint",
        "model_assets",
        "sidecar_identity",
        "ai_runtime_identity",
        "ai_runtime_self_check",
        "ai_runtime_loopback",
        "ai_runtime_nested_signing",
        "bundled_sidecar_ready",
        "workflow_executed",
        "real_paper_workflow",
        "frozen_multiprocessing",
    }
)
BUNDLE_WORKFLOW_REQUIRED = (
    "workflow_executed",
    "project_created",
    "imported",
    "unparsed_ok",
    "task_ok",
    "page_text_ok",
    "summary_ok",
    "vector_ok",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PARSER_VERSION = re.compile(r"[A-Za-z0-9._+-]{1,64}")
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


def _read_report(path: pathlib.Path, label: str, *, display_path: bool = True) -> tuple[Any, list[str]]:
    display = _display_path(path) if display_path else "private report"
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


def _expected_public_identities() -> tuple[dict[str, str], list[str]]:
    """The exact public sample set from sources.json plus the controlled PDF."""
    reasons: list[str] = []
    expected: dict[str, str] = {}
    sources, problems = _read_report(PUBLIC_SOURCES, "public sample sources")
    if sources is _MISSING:
        return {}, problems
    if not isinstance(sources, dict):
        return {}, ["public sample sources root is not a JSON object"]
    papers = sources.get("papers")
    if not isinstance(papers, list) or not papers:
        return {}, ["public sample sources papers is missing or empty"]
    if len(papers) < MIN_PUBLIC_PAPERS:
        reasons.append(f"public sample sources lists fewer than {MIN_PUBLIC_PAPERS} papers: {len(papers)}")
    for index, paper in enumerate(papers):
        if not isinstance(paper, dict):
            reasons.append(f"public sample sources papers[{index}] is not an object")
            continue
        file = paper.get("file")
        sha256 = paper.get("sha256")
        if not isinstance(file, str) or not file:
            reasons.append(f"public sample sources papers[{index}] file is invalid")
            continue
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            reasons.append(f"public sample sources {file} sha256 is invalid")
            continue
        if file in expected:
            reasons.append(f"public sample sources duplicates {file}")
            continue
        expected[file] = sha256
    golden, golden_problems = _read_report(PUBLIC_GOLDEN, "public fidelity golden")
    if golden is _MISSING:
        reasons.extend(golden_problems)
        return expected, reasons
    if not isinstance(golden, dict):
        reasons.append("public fidelity golden root is not a JSON object")
        return expected, reasons
    observed = golden.get("observed")
    documents = golden.get("documents")
    if not isinstance(observed, dict):
        reasons.append("public fidelity golden observed is missing or not an object")
        observed = {}
    if not isinstance(documents, dict):
        reasons.append("public fidelity golden documents is missing or not an object")
        documents = {}
    controlled = observed.get(CONTROLLED_PUBLIC_FILE)
    controlled_sha = controlled.get("sha256") if isinstance(controlled, dict) else None
    if not isinstance(controlled_sha, str) or not _SHA256.fullmatch(controlled_sha):
        reasons.append(f"public fidelity golden has no valid sha256 for {CONTROLLED_PUBLIC_FILE}")
    elif CONTROLLED_PUBLIC_FILE in expected:
        reasons.append(f"public sample sources unexpectedly includes {CONTROLLED_PUBLIC_FILE}")
    else:
        expected[CONTROLLED_PUBLIC_FILE] = controlled_sha
    for file, sha256 in expected.items():
        entry = observed.get(file)
        observed_sha = entry.get("sha256") if isinstance(entry, dict) else None
        if observed_sha != sha256:
            reasons.append(f"public fidelity golden sha256 does not match sources for {file}")
        if file not in documents:
            reasons.append(f"public fidelity golden has no document spec for {file}")
    return expected, reasons


def evaluate_public(payload: Any) -> dict:
    reasons: list[str] = []
    samples: list[dict] = []
    valid = True
    failed_names: set[str] = set()
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "mode": None,
            "expected_documents": None,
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
    documents_value = payload.get("documents")
    if not isinstance(documents_value, list) or not documents_value:
        reasons.append("public check documents is missing or empty")
        valid = False
        documents_value = []
    expected, manifest_reasons = _expected_public_identities()
    if manifest_reasons:
        reasons.extend(manifest_reasons)
        valid = False
    report: dict[str, dict] = {}
    for index, document in enumerate(documents_value):
        if not isinstance(document, dict):
            reasons.append(f"public check documents[{index}] is not an object")
            valid = False
            samples.append({"key": f"public:documents[{index}]", "failed": True})
            continue
        file = document.get("file")
        name = file if isinstance(file, str) and file else f"documents[{index}]"
        if name in report:
            reasons.append(f"public check duplicates document {name}")
            valid = False
        report[name] = document
        document_failed = False
        document_ok = document.get("ok")
        failures = document.get("failures")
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
        public_metrics = None
        fidelity = document.get("fidelity")
        if isinstance(fidelity, dict):
            if fidelity.get("status") is not None and fidelity.get("status") != "passed":
                reasons.append(f"{name}: fidelity status is not 'passed'")
                document_failed = True
                valid = False
            if "metrics" in fidelity:
                public_metrics = fidelity.get("metrics")
        elif "metrics" in document:
            public_metrics = document.get("metrics")
        if public_metrics is not None:
            if not isinstance(public_metrics, list):
                reasons.append(f"{name}: metrics is not a list")
                document_failed = True
                valid = False
            else:
                for metric_index, metric in enumerate(public_metrics):
                    metric_reasons, metric_valid, metric_failed = _validate_metric(
                        metric, f"{name}: metrics[{metric_index}]"
                    )
                    reasons.extend(metric_reasons)
                    if not metric_valid:
                        valid = False
                        document_failed = True
                    if metric_failed:
                        document_failed = True
        if document_failed:
            failed_names.add(name)
    for name, sha256 in expected.items():
        document = report.get(name)
        if document is None:
            reasons.append(f"public check is missing expected document: {name}")
            valid = False
            failed_names.add(name)
            continue
        reported_sha = document.get("sha256")
        if not isinstance(reported_sha, str) or reported_sha != sha256:
            reasons.append(f"public check sha256 mismatch for {name}")
            valid = False
            failed_names.add(name)
    for name in report:
        if name not in expected:
            reasons.append(f"public check has unexpected document: {name}")
            valid = False
            failed_names.add(name)
    if root_ok is False and not failed_names:
        reasons.append("public check ok is false but every document passed")
        valid = False
    for name, document in report.items():
        sha256 = document.get("sha256")
        key = sha256 if isinstance(sha256, str) and sha256 else f"public:{name}"
        samples.append({"key": key, "failed": name in failed_names})
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "mode": mode if isinstance(mode, str) else None,
        "expected_documents": len(expected) if expected else None,
        "documents": len(documents_value),
        "failed_documents": sorted(failed_names),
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


def _validate_metric(metric: Any, label: str) -> tuple[list[str], bool, bool]:
    """Validate one per-page fidelity metric against producer ranges and enums."""
    reasons: list[str] = []
    valid = True
    failed = False
    if not isinstance(metric, dict):
        return [f"{label} is not an object"], False, False
    for field, threshold in (
        ("word_boundary", MIN_WORD_BOUNDARY),
        ("text_recall", MIN_TEXT_RECALL),
        ("table_recall", MIN_TABLE_RECALL),
    ):
        if field not in metric:
            reasons.append(f"{label} {field} is missing")
            valid = False
            continue
        value = metric[field]
        if value is None:
            continue
        if not _is_number(value):
            reasons.append(f"{label} {field} is not a finite number")
            valid = False
        elif not 0 <= value <= 1:
            reasons.append(f"{label} {field} {value:g} is outside [0,1]")
            valid = False
        elif value < threshold:
            reasons.append(f"{label} {field} {value:g} < {threshold:g}")
            failed = True
    if "reasons" not in metric:
        reasons.append(f"{label} reasons is missing")
        valid = False
    else:
        metric_reasons = metric["reasons"]
        if not isinstance(metric_reasons, list):
            reasons.append(f"{label} reasons is not a list")
            valid = False
        else:
            non_string = any(not isinstance(reason, str) for reason in metric_reasons)
            unknown = any(
                isinstance(reason, str) and reason not in KNOWN_REASON_CODES for reason in metric_reasons
            )
            if non_string:
                reasons.append(f"{label} reasons contains a non-string entry")
                valid = False
            if unknown:
                reasons.append(f"{label} reasons contains an unknown reason code")
                valid = False
            if metric_reasons and not non_string and not unknown:
                reasons.append(f"{label} has gate reasons")
                failed = True
    return reasons, valid, failed


def _evaluate_private_document(label: str, document: Any) -> tuple[dict, list[str], bool, bool, bool]:
    reasons: list[str] = []
    valid = True
    failed = False
    fallback_standard = False
    summary: dict[str, Any] = {
        "sample": label,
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
        return summary, [f"{label}: document is not an object"], False, False, False
    sha256 = document.get("sha256")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        reasons.append(f"{label}: sha256 is missing or invalid")
        valid = False
    if "error" in document:
        reasons.append(f"{label}: document has an error entry")
        valid = False
    parser_version = document.get("parser_version")
    if isinstance(parser_version, str) and _PARSER_VERSION.fullmatch(parser_version):
        summary["parser_version"] = parser_version
    elif parser_version is not None:
        reasons.append(f"{label}: parser_version is invalid")
        valid = False
    page_count = document.get("page_count")
    if "page_count" not in document or not _is_count(page_count):
        reasons.append(f"{label}: page_count is missing or invalid")
        valid = False
    else:
        summary["page_count"] = page_count
    fidelity = document.get("fidelity")
    if not isinstance(fidelity, dict):
        return summary, [*reasons, f"{label}: fidelity is not an object"], False, False, False
    status = fidelity.get("status")
    if status in KNOWN_FIDELITY_STATUSES:
        summary["fidelity_status"] = status
    if status not in KNOWN_FIDELITY_STATUSES:
        reasons.append(f"{label}: fidelity status is not a recognized decision status")
        valid = False
    elif status != "passed":
        reasons.append(f"{label}: fidelity status is not 'passed'")
        failed = True
    fallback = fidelity.get("fallback")
    if fallback is not None:
        if not isinstance(fallback, str):
            reasons.append(f"{label}: fallback is not a string")
            valid = False
        elif fallback != "standard":
            reasons.append(f"{label}: unsupported fallback value")
            valid = False
        else:
            summary["fallback"] = "standard"
            fallback_standard = True
            failed = True
    score = fidelity.get("score")
    if _is_number(score):
        summary["score"] = score
    elif score is not None:
        reasons.append(f"{label}: score is not a finite number")
        valid = False
    failed_pages = fidelity.get("failed_pages")
    if not isinstance(failed_pages, list):
        reasons.append(f"{label}: failed_pages is not a list")
        valid = False
    else:
        summary["failed_page_count"] = len(failed_pages)
        if failed_pages:
            if status == "failed":
                reasons.append(f"{label}: failed_pages is not empty ({len(failed_pages)})")
                failed = True
            else:
                reasons.append(f"{label}: failed_pages is not empty for a non-failed status")
                valid = False
    reason_counts = fidelity.get("reason_counts")
    if not isinstance(reason_counts, dict):
        reasons.append(f"{label}: reason_counts is not an object")
        valid = False
    else:
        summary["reason_codes"] = sorted(code for code in reason_counts if code in KNOWN_REASON_CODES)
        unknown_codes = [code for code in reason_counts if code not in KNOWN_REASON_CODES]
        if unknown_codes:
            reasons.append(f"{label}: reason_counts contains unknown codes")
            valid = False
        if reason_counts:
            if status == "failed":
                reasons.append(f"{label}: reason_counts is not empty ({len(reason_counts)})")
                failed = True
            else:
                reasons.append(f"{label}: reason_counts is not empty for a non-failed status")
                valid = False
    metrics = fidelity.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        reasons.append(f"{label}: fidelity metrics are missing or empty")
        valid = False
        metrics = []
    else:
        summary["metrics_count"] = len(metrics)
    source_pages = fidelity.get("source_pages")
    if "source_pages" not in fidelity:
        reasons.append(f"{label}: source_pages is missing")
        valid = False
    elif not _is_count(source_pages):
        reasons.append(f"{label}: source_pages is not a non-negative integer")
        valid = False
    elif source_pages != len(metrics):
        reasons.append(f"{label}: metrics cover {len(metrics)} pages but source_pages={source_pages}")
        valid = False
    truncated = fidelity.get("metrics_truncated")
    if "metrics_truncated" not in fidelity:
        reasons.append(f"{label}: metrics_truncated is missing")
        valid = False
    elif not isinstance(truncated, bool):
        reasons.append(f"{label}: metrics_truncated is not a boolean")
        valid = False
    elif truncated is True:
        reasons.append(f"{label}: fidelity metrics were truncated")
        valid = False
    seen_pages: set[int] = set()
    for index, metric in enumerate(metrics):
        if not isinstance(metric, dict):
            reasons.append(f"{label}: metrics[{index}] is not an object")
            valid = False
            continue
        page_index = metric.get("page_index")
        if _is_count(page_index):
            label_page = f"page {page_index}"
            if page_index in seen_pages:
                reasons.append(f"{label}: duplicate metric coverage for {label_page}")
                valid = False
            seen_pages.add(page_index)
            if _is_count(page_count) and page_index >= page_count:
                reasons.append(f"{label}: {label_page} is outside page_count={page_count}")
                valid = False
        else:
            label_page = f"metrics[{index}]"
            reasons.append(f"{label}: {label_page} page_index is invalid")
            valid = False
        metric_reasons, metric_valid, metric_failed = _validate_metric(metric, f"{label}: {label_page}")
        reasons.extend(metric_reasons)
        valid = valid and metric_valid
        failed = failed or metric_failed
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
    else:
        if len(items) < MIN_PRIVATE_DOCUMENTS:
            reasons.append(
                f"private report needs at least {MIN_PRIVATE_DOCUMENTS} distinct documents; found {len(items)}"
            )
            valid = False
        raw_keys = [str(key) for key, _document in items]
        if len(set(raw_keys)) != len(raw_keys):
            reasons.append("private report has duplicate document identifiers")
            valid = False
        seen_identities: dict[str, str] = {}
        for index, (_raw_key, document) in enumerate(items):
            label = f"private_{index + 1}"
            sha256 = document.get("sha256") if isinstance(document, dict) else None
            if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
                continue
            if sha256 in seen_identities:
                reasons.append(f"{label}: duplicate document identity with {seen_identities[sha256]}")
                valid = False
            else:
                seen_identities[sha256] = label
    for index, (_raw_key, document) in enumerate(items):
        label = f"private_{index + 1}"
        summary, document_reasons, document_valid, document_failed, fallback_standard = _evaluate_private_document(
            label, document
        )
        documents.append(summary)
        reasons.extend(document_reasons)
        valid = valid and document_valid
        if document_reasons:
            failed_documents.append(label)
        if fallback_standard:
            fallback_documents += 1
        sha256 = document.get("sha256") if isinstance(document, dict) else None
        if isinstance(sha256, str) and _SHA256.fullmatch(sha256):
            samples.append({"key": sha256, "failed": document_failed})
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
            spec_label = f"{file or ''} > {title}"
            spec_ok = spec.get("ok")
            if not isinstance(spec_ok, bool):
                problems.append(f"e2e spec {spec_label} ok is not a boolean")
                spec_ok = None
            elif spec_ok is False:
                problems.append(f"e2e spec explicitly failed: {spec_label}")
            spec_tests = spec.get("tests")
            if not isinstance(spec_tests, list) or not spec_tests:
                problems.append(f"e2e spec {spec_label} has no tests")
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
                attempts: list[dict] = []
                result_status = None
                if not isinstance(results, list) or not results:
                    problems.append(f"e2e test {label} has no results")
                else:
                    for attempt_index, result in enumerate(results):
                        if not isinstance(result, dict):
                            problems.append(
                                f"e2e test {label} attempt {attempt_index} is not an object"
                            )
                            attempts.append({"status": None, "errors": []})
                            continue
                        attempt_status = result.get("status")
                        if not isinstance(attempt_status, str):
                            problems.append(
                                f"e2e test {label} attempt {attempt_index} status is invalid"
                            )
                        attempt_errors_value = result.get("errors")
                        attempt_errors: list = []
                        if not isinstance(attempt_errors_value, list):
                            problems.append(
                                f"e2e test {label} attempt {attempt_index} errors is not a list"
                            )
                            attempt_errors = ["<invalid>"]
                        elif attempt_errors_value:
                            attempt_errors = attempt_errors_value
                        attempts.append({"status": attempt_status, "errors": attempt_errors})
                    if attempts:
                        result_status = attempts[-1]["status"]
                tests.append(
                    {
                        "file": file,
                        "title": title,
                        "spec_label": spec_label,
                        "spec_ok": spec_ok,
                        "status": test_status,
                        "attempts": attempts,
                        "result_status": result_status,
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
        attempts = test["attempts"]
        if status not in category_counts:
            reasons.append(f"e2e test status is invalid: {label}")
            valid = False
            continue
        category_counts[status] += 1
        clean_pass = False
        if not attempts:
            reasons.append(f"e2e test has no usable attempts: {label}")
            valid = False
            continue
        attempt_statuses: list[str | None] = []
        attempt_bad = False
        attempt_errors = False
        for attempt in attempts:
            attempt_status = attempt["status"]
            if attempt_status not in {"passed", "failed", "timedOut", "interrupted", "skipped"}:
                reasons.append(f"e2e test attempt status is invalid: {label}")
                valid = False
                attempt_bad = True
                continue
            attempt_statuses.append(attempt_status)
            if attempt_status not in {"passed", "skipped"}:
                attempt_bad = True
            if attempt["errors"]:
                attempt_errors = True
        if attempt_bad:
            reasons.append(f"e2e test has a non-passing attempt: {label}")
            valid = False
        if attempt_errors:
            reasons.append(f"e2e test has errors in an attempt: {label}")
            valid = False
        if result_status not in {"passed", "failed", "timedOut", "interrupted", "skipped"}:
            reasons.append(f"e2e test result status is invalid: {label}")
            valid = False
        if attempt_statuses and attempt_statuses[-1] != result_status:
            reasons.append(f"e2e test final attempt disagrees with result: {label}")
            valid = False
        if status == "expected":
            if any(attempt_status != "passed" for attempt_status in attempt_statuses):
                reasons.append(f"e2e expected test has non-passing attempts: {label}")
                valid = False
            clean_pass = (
                len(attempt_statuses) == len(attempts)
                and bool(attempt_statuses)
                and all(attempt_status == "passed" for attempt_status in attempt_statuses)
                and not attempt_errors
            )
        elif status == "skipped":
            if any(attempt_status != "skipped" for attempt_status in attempt_statuses):
                reasons.append(f"e2e skipped test has non-skipped attempts: {label}")
                valid = False
        elif status == "unexpected":
            if any(attempt_status == "passed" for attempt_status in attempt_statuses):
                reasons.append(f"e2e unexpected test has a passed attempt: {label}")
                valid = False
        elif status == "flaky":
            if not (
                any(attempt_status == "passed" for attempt_status in attempt_statuses)
                and any(attempt_status != "passed" for attempt_status in attempt_statuses)
            ):
                reasons.append(f"e2e flaky test attempts are inconsistent: {label}")
                valid = False
        test["clean_pass"] = clean_pass
        if test["spec_ok"] is True and (
            status in {"unexpected", "flaky"} or (status == "expected" and not clean_pass)
        ):
            reasons.append(f"e2e spec ok disagrees with failed test: {test['spec_label']}")
            valid = False
        if status in {"unexpected", "flaky"}:
            failed_tests.append(label)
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
                1 for test in required_tests if test.get("clean_pass") is True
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
    skipped_checks: list[str] = []
    check_results: dict[str, bool] = {}
    check_objects: dict[str, dict] = {}
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "valid": False,
            "status": None,
            "checks": 0,
            "failed_checks": [],
            "skipped_checks": [],
            "workflow_keys": [],
            "reasons": ["bundle verification root is not a JSON object"],
        }
    for flag in ("skip_app", "skip_provenance"):
        if payload.get(flag) is not False:
            reasons.append(f"bundle {flag} must be false for release acceptance")
            valid = False
    status = payload.get("status")
    if not isinstance(status, str):
        reasons.append("bundle status is missing or not a string")
        valid = False
    app = payload.get("app")
    if not isinstance(app, str) or not app:
        reasons.append("bundle app is missing or empty")
        valid = False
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
        if name in check_objects:
            reasons.append(f"bundle checks duplicate {name}")
            valid = False
            continue
        check_objects[name] = check
        if "skipped" in check and check.get("skipped") is not False:
            skipped = check.get("skipped")
            if skipped is True:
                reasons.append(f"bundle check {name} was skipped")
                skipped_checks.append(name)
            else:
                reasons.append(f"bundle check {name} skipped flag is not a boolean")
            valid = False
        check_ok = check.get("ok")
        if not isinstance(check_ok, bool):
            reasons.append(f"bundle check {name} ok is not a boolean")
            valid = False
            continue
        check_results[name] = check_ok
        if not check_ok:
            failed_checks.append(name)
    missing_checks = sorted(BUNDLE_REQUIRED_CHECKS - set(check_results))
    if missing_checks:
        reasons.append("bundle is missing required checks: " + ", ".join(missing_checks))
        valid = False
    failed_required = sorted(
        name for name in BUNDLE_REQUIRED_CHECKS if name in check_results and check_results[name] is not True
    )
    if failed_required:
        reasons.append("bundle required checks failed: " + ", ".join(failed_required))
        valid = False
    failed_optional = sorted(
        name
        for name, check_ok in check_results.items()
        if not check_ok and name not in BUNDLE_REQUIRED_CHECKS and name not in BUNDLE_OPTIONAL_CHECKS
    )
    if failed_optional:
        reasons.append("bundle checks failed: " + ", ".join(failed_optional))
        valid = False
    source_check = check_objects.get("source_fingerprint")
    if source_check is not None and source_check.get("mode") != "full":
        reasons.append("bundle source_fingerprint mode is not 'full'")
        valid = False
    workflow = payload.get("workflow")
    if not isinstance(workflow, dict) or not workflow:
        reasons.append("bundle workflow is missing or empty")
        valid = False
        workflow = {}
    if workflow.get("error"):
        reasons.append("bundle workflow recorded an error")
        valid = False
    missing_workflow = [key for key in BUNDLE_WORKFLOW_REQUIRED if workflow.get(key) is not True]
    if missing_workflow:
        reasons.append("bundle workflow required values are not true: " + ", ".join(missing_workflow))
        valid = False
    limitations = payload.get("limitations")
    if limitations is not None and not isinstance(limitations, list):
        reasons.append("bundle limitations is not a list")
        valid = False
    computed_status = (
        "passed"
        if not missing_checks and not failed_required and not failed_optional and not skipped_checks
        else "failed"
    )
    if isinstance(status, str) and status != computed_status:
        reasons.append(f"bundle status {status!r} disagrees with required checks ({computed_status})")
        valid = False
    return {
        "ok": valid and not reasons,
        "valid": valid,
        "status": status if isinstance(status, str) else None,
        "checks": len(checks),
        "required_checks": len(BUNDLE_REQUIRED_CHECKS),
        "failed_checks": failed_checks,
        "skipped_checks": skipped_checks,
        "workflow_keys": sorted(workflow),
        "reasons": reasons,
    }


def _build_b_decision(public: dict, private: dict, samples: list[dict]) -> dict:
    complete = public.get("valid") is True and private.get("valid") is True
    if not complete:
        return {
            "data_complete": False,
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
        "data_complete": True,
        "standard_fallback_documents": private.get("standard_fallback_documents"),
        "failed_or_fallback_samples": len(failed),
        "sample_count": len(keys),
        "sample_threshold": B_SAMPLE_THRESHOLD,
        "recommend_standard_fallback": len(failed) >= B_SAMPLE_THRESHOLD,
        "rule": "至少 2 篇去重样本需要标准回退或标准仍失败时才建议方案 B",
    }


def _write_report(target: pathlib.Path, payload: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary = pathlib.Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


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
        payload, load_problems = _read_report(path, label, display_path=key != "private")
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
        section["path"] = _display_path(path) if key != "private" else "private report"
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
