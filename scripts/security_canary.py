#!/usr/bin/env python3
"""SECURITY28 full-workflow key/header canary acceptance (design §4.5/§13.6).

The canary drives the shipped desktop path instead of only probing the runtime:

1. the real Tauri binary starts in a canary harness mode, writes the provider
   key to the OS keychain, persists the non-secret settings, injects the key and
   resolved custom header into the Bun runtime through the loopback admin API,
   starts Python with the real Tauri child environment, and hot-switches
   A -> B -> A through the shipped ``save_model_provider`` implementation;
2. Python performs real chat, paper-card, matrix, materials, report, export,
   cancellation and crash-recovery workloads against the real runtime;
3. every durable surface (SQLite/WAL, events, exports, settings, logs,
   artifacts) and the real Python/runtime child environments are scanned for
   the two unique canary values;
4. the report is fail-closed: ``status=passed`` and ``full_path_verified=true``
   are only possible when every required leg actually executed and every check
   is clean. A skipped or failed leg keeps the manifest at ``failed`` and lists
   the unverified leg with its reason.

The only allowed in-memory copies are the Tauri process environment (the key
and header source), the OS keychain, the runtime's auth resolver, the faux
provider request and this process. No durable file or child environment may
contain either canary.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import ai_runtime_binary, ai_runtime_record  # noqa: E402

ARTIFACTS = ROOT / "artifacts"
REPORT = ARTIFACTS / "security-canary.json"
RUNTIME_BINARY = ai_runtime_binary(ROOT)
VENV_PYTHON = ROOT / "server/.venv/bin/python"
SERVE_PY = ROOT / "scripts/serve.py"
TAURI_CANDIDATES = [
    ROOT / "apps/desktop/src-tauri/target/debug/coscience-desktop",
    ROOT / "apps/desktop/src-tauri/target/release/coscience-desktop",
]
HEADER_NAME = "X-Canary"
# The binary must be built from the SECURITY28 source; a stale or QA build
# starts the normal desktop app and never writes control/status.json.
CANARY_HARNESS_MARKER = b"COSCIENCE_SECURITY_CANARY"
TERMINAL_TASK_STATES = {"complete", "partial", "failed", "cancelled", "interrupted"}
TERMINAL_TURN_STATES = {"complete", "failed", "cancelled", "interrupted"}

# Every leg below is required. The report is fail-closed: an absent check marks
# the leg unverified, which forces status=failed and full_path_verified=false.
REQUIRED_LEGS: list[tuple[str, str]] = [
    ("preflight", "真实 runtime/Tauri/Python 产物与 provenance"),
    ("tauri-startup-keychain", "Tauri 启动、设置持久化与系统钥匙串读取"),
    ("provider-hot-switch", "provider A→B→A 双向热切换与 config revision"),
    ("python-chat", "Python chat 真实业务生成"),
    ("python-card", "paper_card 分组生成"),
    ("python-matrix", "matrix 单元格生成"),
    ("python-materials", "materials 生成"),
    ("python-report", "report 生成"),
    ("python-cancellation", "turn/task 取消与状态对账"),
    ("python-crash-recovery", "Python 崩溃后的任务中断、重启与 resume"),
    ("runtime-crash-recovery", "runtime 崩溃后的重启与业务恢复"),
    ("events", "event 表真实事件写入"),
    ("export", "项目导出文件生成与下载校验"),
    ("durable-scan", "SQLite/WAL/events/exports/settings/logs/artifacts 扫描"),
    ("child-environment-scan", "真实 Python/runtime 子进程环境扫描"),
]
LEG_KEYS = [key for key, _ in REQUIRED_LEGS]

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{12,}"),
    re.compile(r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._\-]{12,}"),
]


# ---------------------------------------------------------------------------
# fail-closed bookkeeping
# ---------------------------------------------------------------------------


class Leg:
    def __init__(self, key: str, label: str) -> None:
        self.key = key
        self.label = label
        self.checks: list[dict] = []
        self.executed = False
        self.reason = ""

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        self.executed = True
        self.checks.append({"leg": self.key, "check": name, "ok": bool(ok), "detail": str(detail)[:500]})

    def unverified(self, reason: str) -> None:
        self.executed = False
        self.reason = str(reason)[:300]

    @property
    def ok(self) -> bool:
        return self.executed and bool(self.checks) and all(check["ok"] for check in self.checks)

    def to_dict(self) -> dict:
        return {
            "leg": self.key,
            "label": self.label,
            "executed": self.executed,
            "ok": self.ok,
            "reason": self.reason,
            "checks": self.checks,
        }


class CanaryRun:
    def __init__(self) -> None:
        self.legs = {key: Leg(key, label) for key, label in REQUIRED_LEGS}
        self.problems: list[str] = []
        self._seen: set[tuple[str, str]] = set()

    def check(self, leg: str, name: str, ok: bool, detail: str = "") -> bool:
        if (leg, name) in self._seen:
            return bool(ok)
        self._seen.add((leg, name))
        self.legs[leg].record(name, ok, detail)
        if not ok:
            self.problems.append(f"{leg}/{name}: {detail}"[:500])
        return bool(ok)

    def unverified(self, leg: str, reason: str) -> None:
        self.legs[leg].unverified(reason)
        self.problems.append(f"{leg}: unverified ({reason})"[:500])

    def unverified_all(self, reason: str) -> None:
        for key in LEG_KEYS:
            self.unverified(key, reason)

    def problem(self, message: str) -> None:
        self.problems.append(str(message)[:500])

    def finalize(self) -> None:
        for leg in self.legs.values():
            if not leg.executed:
                leg.reason = leg.reason or "未执行"
            elif not leg.ok:
                leg.reason = leg.reason or "存在失败检查"

    @property
    def all_required_ok(self) -> bool:
        return all(leg.ok for leg in self.legs.values())

    def build_report(
        self,
        *,
        canary_key: str,
        header_value: str,
        provider_b_key: str,
        provider_b_header: str,
        runtime: dict,
        tauri: dict,
        python: dict,
        extra: dict | None = None,
    ) -> dict:
        self.finalize()
        legs = [leg.to_dict() for leg in self.legs.values()]
        executed = [leg.key for leg in self.legs.values() if leg.executed]
        unverified = [
            {"leg": leg.key, "reason": leg.reason or "未执行"}
            for leg in self.legs.values()
            if not leg.executed
        ]
        failed = [leg.key for leg in self.legs.values() if leg.executed and not leg.ok]
        full = self.all_required_ok and not self.problems
        cleanup = (extra or {}).get("process_cleanup") if isinstance(extra, dict) else None
        cleanup_checks = [
            check for check in self.legs[CLEANUP_LEG].checks if check["check"] == CLEANUP_CHECK
        ]
        cleanup_ok = _cleanup_full_ok(cleanup)
        cleanup_check_ok = bool(cleanup_checks) and all(check["ok"] for check in cleanup_checks)
        if full and not (cleanup_ok and cleanup_check_ok):
            # A report cannot claim a full pass without reaping evidence.
            if not cleanup_ok:
                self.problems.append("process_cleanup: 缺少完整且 remaining 为空的子进程回收记录")
            if not cleanup_check_ok:
                self.problems.append(f"{CLEANUP_LEG}/{CLEANUP_CHECK}: 缺少成功的子进程回收断言")
            full = False
        status = "passed" if full else "failed"
        hashes = {
            "provider_a": {
                "key_sha256": hashlib.sha256(canary_key.encode()).hexdigest()[:12],
                "header_sha256": hashlib.sha256(header_value.encode()).hexdigest()[:12],
            },
            "provider_b": {
                "key_sha256": hashlib.sha256(provider_b_key.encode()).hexdigest()[:12],
                "header_sha256": hashlib.sha256(provider_b_header.encode()).hexdigest()[:12],
            },
        }
        manifest = {
            "status": status,
            "scope": "full" if full else "partial",
            "full_path_verified": full,
            "required_legs": LEG_KEYS,
            "executed_legs": executed,
            "unverified_legs": unverified,
            "failed_legs": failed,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        report = {
            "generated_at": manifest["generated_at"],
            "status": status,
            "scope": manifest["scope"],
            "full_path_verified": full,
            # A's hashes keep the historical shape; ``canaries`` is the
            # authoritative A/B view used by the fail-closed consumers.
            "canary": dict(hashes["provider_a"]),
            "canaries": hashes,
            "provider_b_key_sha256": hashes["provider_b"]["key_sha256"],
            "provider_b_header_sha256": hashes["provider_b"]["header_sha256"],
            "runtime": runtime,
            "tauri": tauri,
            "python": python,
            "required_legs": LEG_KEYS,
            "legs": legs,
            "executed_legs": executed,
            "unverified_legs": unverified,
            "failed_legs": failed,
            "checks": [check for leg in legs for check in leg["checks"]],
            "problems": list(self.problems),
            "manifest": manifest,
            "allowed_locations": [
                "Tauri canary 进程环境（key/header 注入源）",
                "macOS 系统钥匙串（canary 独立账号）",
                "Bun runtime 内存中的 provider auth resolver",
                "faux provider 进程内请求头",
                "security_canary.py 进程内变量",
            ],
            **(extra or {}),
        }
        needles = canary_needles([canary_key, header_value, provider_b_key, provider_b_header])
        report, leaked = redact_canaries(report, needles)
        if leaked:
            # A leak means the acceptance failed even if every workload ran;
            # the recursive redaction above already removed the values from
            # every field, including caller-supplied extras.
            report["status"] = "failed"
            report["scope"] = "partial"
            report["full_path_verified"] = False
            report["manifest"]["status"] = "failed"
            report["manifest"]["scope"] = "partial"
            report["manifest"]["full_path_verified"] = False
            report["problems"] = ["扫描报告包含 canary，已递归脱敏并拒绝通过"]
        if report_contains_canaries(report, [canary_key, header_value, provider_b_key, provider_b_header]):
            report = minimal_canary_report(hashes)
        return report


CANARY_REDACTION = "[redacted-canary]"
_SHA12_RE = re.compile(r"^[0-9a-f]{12}$")


def canary_needles(values: list[str]) -> list[str]:
    """Full canary values plus a unique prefix, longest first."""
    needles: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value:
            continue
        needles.add(value)
        if len(value) > 16:
            needles.add(value[:16])
    return sorted(needles, key=len, reverse=True)


def _redact_canary_values(value: object, needles: list[str]) -> tuple[object, bool]:
    if isinstance(value, str):
        replaced = value
        for needle in needles:
            replaced = replaced.replace(needle, CANARY_REDACTION)
        return replaced, replaced != value
    if isinstance(value, list):
        changed = False
        items = []
        for item in value:
            redacted, item_changed = _redact_canary_values(item, needles)
            items.append(redacted)
            changed = changed or item_changed
        return items, changed
    if isinstance(value, dict):
        changed = False
        mapped = {}
        for key, item in value.items():
            redacted_key, key_changed = _redact_canary_values(key, needles)
            redacted_item, item_changed = _redact_canary_values(item, needles)
            mapped[redacted_key] = redacted_item
            changed = changed or key_changed or item_changed
        return mapped, changed
    return value, False


def redact_canaries(report: object, needles: list[str]) -> tuple[object, bool]:
    return _redact_canary_values(report, needles)


def report_contains_canaries(report: object, values: list[str]) -> bool:
    text = json.dumps(report, ensure_ascii=False, default=str)
    return any(needle in text for needle in canary_needles(values))


def minimal_canary_report(hashes: dict) -> dict:
    """A safe failure report with hashes/status only, never caller extras."""
    unverified = [{"leg": key, "reason": "报告脱敏失败"} for key in LEG_KEYS]
    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    manifest = {
        "status": "failed",
        "scope": "partial",
        "full_path_verified": False,
        "required_legs": LEG_KEYS,
        "executed_legs": [],
        "unverified_legs": unverified,
        "failed_legs": [],
        "generated_at": generated_at,
    }
    return {
        "generated_at": generated_at,
        "status": "failed",
        "scope": "partial",
        "full_path_verified": False,
        "canary": dict(hashes.get("provider_a") or {}),
        "canaries": hashes,
        "provider_b_key_sha256": ((hashes.get("provider_b") or {}).get("key_sha256")),
        "provider_b_header_sha256": ((hashes.get("provider_b") or {}).get("header_sha256")),
        "required_legs": LEG_KEYS,
        "legs": [],
        "executed_legs": [],
        "unverified_legs": unverified,
        "failed_legs": [],
        "checks": [],
        "problems": ["报告脱敏失败，拒绝写入详细内容"],
        "manifest": manifest,
    }


def report_leg_keys(entries: object) -> list[str]:
    """Normalize valid leg entries for display; shape validation is separate."""
    if not isinstance(entries, list):
        return []
    keys: list[str] = []
    for entry in entries:
        key = entry.get("leg") if isinstance(entry, dict) else entry
        if isinstance(key, str) and key:
            keys.append(key)
    return keys


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _pid_list(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 for pid in value
    )


def _process_cleanup_valid(value: object) -> bool:
    """Shape of the reaping evidence; ``None`` app fields fit aborted runs."""
    if not isinstance(value, dict):
        return False
    if not _pid_list(value.get("tracked")) or not _pid_list(value.get("remaining")):
        return False
    if not isinstance(value.get("clean"), bool):
        return False
    for field in ("app_pid", "app_exit_code"):
        if field not in value:
            return False
        item = value[field]
        if item is not None and (not isinstance(item, int) or isinstance(item, bool)):
            return False
    groups = value.get("groups")
    if groups is not None and (
        not isinstance(groups, dict)
        or not all(
            isinstance(key, str)
            and (group is None or (isinstance(group, int) and not isinstance(group, bool)))
            for key, group in groups.items()
        )
    ):
        return False
    discovery_error = value.get("discovery_error")
    if discovery_error is not None and not (isinstance(discovery_error, str) and discovery_error):
        return False
    return True


def _cleanup_full_ok(value: object) -> bool:
    """A complete, reaped cleanup record with a real app exit."""
    if not _process_cleanup_valid(value):
        return False
    if value.get("discovery_error") or value["remaining"] or value["clean"] is not True:
        return False
    if not value["tracked"]:
        return False
    for field in ("app_pid", "app_exit_code"):
        item = value[field]
        if not isinstance(item, int) or isinstance(item, bool):
            return False
    return True


def _leg_list(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for entry in value:
        if isinstance(entry, str) and entry:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("leg"), str) and entry["leg"]:
            continue
        return False
    return True


def _check_valid(check: object) -> bool:
    return (
        isinstance(check, dict)
        and isinstance(check.get("leg"), str)
        and bool(check["leg"])
        and isinstance(check.get("check"), str)
        and bool(check["check"])
        and isinstance(check.get("ok"), bool)
    )


def _leg_valid(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("leg"), str)
        and bool(entry["leg"])
        and isinstance(entry.get("executed"), bool)
        and isinstance(entry.get("ok"), bool)
        and isinstance(entry.get("checks"), list)
        and bool(entry["checks"])
        and all(_check_valid(check) and check.get("leg") == entry["leg"] for check in entry["checks"])
    )


def _sha12_valid(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA12_RE.fullmatch(value))


def report_shape_errors(report: object) -> list[str]:
    """Defensive shape validation; never raises on JSON-valid malformed input."""
    if not isinstance(report, dict):
        return ["report: object expected"]
    errors: list[str] = []
    if not isinstance(report.get("status"), str):
        errors.append("status: string expected")
    if not isinstance(report.get("scope"), str):
        errors.append("scope: string expected")
    if not isinstance(report.get("full_path_verified"), bool):
        errors.append("full_path_verified: boolean expected")
    if not _string_list(report.get("required_legs")):
        errors.append("required_legs: string list expected")
    if not _string_list(report.get("executed_legs")):
        errors.append("executed_legs: string list expected")
    if not _string_list(report.get("failed_legs")):
        errors.append("failed_legs: string list expected")
    if not _leg_list(report.get("unverified_legs")):
        errors.append("unverified_legs: leg list expected")
    checks = report.get("checks")
    if not isinstance(checks, list) or not all(_check_valid(check) for check in checks):
        errors.append("checks: check list expected")
    problems = report.get("problems")
    if not isinstance(problems, list) or not all(isinstance(problem, str) for problem in problems):
        errors.append("problems: string list expected")
    legs = report.get("legs")
    if not isinstance(legs, list) or not all(_leg_valid(leg) for leg in legs):
        errors.append("legs: leg list expected")
    if not _process_cleanup_valid(report.get("process_cleanup")):
        errors.append("process_cleanup: tracked/remaining/clean/app fields expected")
    manifest = report.get("manifest")
    if not isinstance(manifest, dict):
        errors.append("manifest: object expected")
    else:
        if not isinstance(manifest.get("status"), str):
            errors.append("manifest.status: string expected")
        if not isinstance(manifest.get("scope"), str):
            errors.append("manifest.scope: string expected")
        if not isinstance(manifest.get("full_path_verified"), bool):
            errors.append("manifest.full_path_verified: boolean expected")
        if not _string_list(manifest.get("required_legs")):
            errors.append("manifest.required_legs: string list expected")
        if not _string_list(manifest.get("executed_legs")):
            errors.append("manifest.executed_legs: string list expected")
        if not _string_list(manifest.get("failed_legs")):
            errors.append("manifest.failed_legs: string list expected")
        if not _leg_list(manifest.get("unverified_legs")):
            errors.append("manifest.unverified_legs: leg list expected")
    canaries = report.get("canaries")
    if not isinstance(canaries, dict) or set(canaries) != {"provider_a", "provider_b"}:
        errors.append("canaries: provider_a/provider_b expected")
        canaries = None
    else:
        hashes: list[str] = []
        hashes_valid = True
        for provider in ("provider_a", "provider_b"):
            entry = canaries.get(provider)
            if not isinstance(entry, dict) or set(entry) != {"key_sha256", "header_sha256"}:
                errors.append(f"canaries.{provider}: key/header expected")
                hashes_valid = False
                continue
            key_hash = entry.get("key_sha256")
            header_hash = entry.get("header_sha256")
            if not _sha12_valid(key_hash) or not _sha12_valid(header_hash):
                errors.append(f"canaries.{provider}: sha256 prefix expected")
                hashes_valid = False
                continue
            hashes.extend([key_hash, header_hash])
        # Only hash/compare strings. list/dict hash values must never reach
        # set(), or a malformed report would raise TypeError instead of
        # returning an invalid summary.
        if hashes_valid and len(hashes) == 4 and len(set(hashes)) != 4:
            errors.append("canaries: four distinct hashes expected")
    legacy = report.get("canary")
    if not isinstance(legacy, dict) or not _sha12_valid(legacy.get("key_sha256")) or not _sha12_valid(legacy.get("header_sha256")):
        errors.append("canary: A key/header hashes expected")
    elif isinstance(canaries, dict) and isinstance(canaries.get("provider_a"), dict):
        if (
            legacy.get("key_sha256") != canaries["provider_a"].get("key_sha256")
            or legacy.get("header_sha256") != canaries["provider_a"].get("header_sha256")
        ):
            errors.append("canary: does not match canaries.provider_a")
    for field, provider in (("provider_b_key_sha256", "provider_b"), ("provider_b_header_sha256", "provider_b")):
        value = report.get(field)
        if not _sha12_valid(value):
            errors.append(f"{field}: sha256 prefix expected")
        elif isinstance(canaries, dict) and isinstance(canaries.get(provider), dict):
            expected = canaries[provider].get("key_sha256" if field.endswith("key_sha256") else "header_sha256")
            if value != expected:
                errors.append(f"{field}: does not match canaries.{provider}")
    return errors


def report_full_path_verified(report: dict | None) -> bool:
    """Fail-closed full-path predicate shared by manifest/log consumers.

    True only when the report is structurally valid, claims ``passed/full``,
    has no top-level problems, every canonical leg executed cleanly, the
    flattened checks equal the per-leg checks, the A/B canary fields are
    complete/distinct, the embedded manifest agrees on status, scope, required
    and executed legs, and the child-reaping evidence is complete: a successful
    ``tracked_sidecars_reaped`` check plus a ``process_cleanup`` record with
    tracked PIDs, no remaining PIDs and a clean app exit.
    """
    if not isinstance(report, dict):
        return False
    if report_shape_errors(report):
        return False
    if report.get("status") != "passed" or report.get("scope") != "full":
        return False
    if report.get("full_path_verified") is not True:
        return False
    required = report["required_legs"]
    if set(required) != set(LEG_KEYS) or len(required) != len(set(required)):
        return False
    executed = report["executed_legs"]
    if set(executed) != set(required) or len(executed) != len(set(executed)):
        return False
    if report["failed_legs"] or report["unverified_legs"] or report["problems"]:
        return False
    legs = report["legs"]
    by_key = {leg["leg"]: leg for leg in legs}
    if len(by_key) != len(legs) or set(by_key) != set(required):
        return False
    per_leg_checks: list[dict] = []
    for key in required:
        leg = by_key[key]
        if leg["executed"] is not True or leg["ok"] is not True:
            return False
        per_leg_checks.extend(leg["checks"])
    if report["checks"] != per_leg_checks:
        return False
    if not _cleanup_full_ok(report["process_cleanup"]):
        return False
    cleanup_evidence = [
        check for check in by_key[CLEANUP_LEG]["checks"] if check["check"] == CLEANUP_CHECK
    ]
    if not cleanup_evidence or not all(check["ok"] is True for check in cleanup_evidence):
        return False
    manifest = report["manifest"]
    if manifest.get("status") != "passed" or manifest.get("scope") != "full":
        return False
    if manifest.get("full_path_verified") is not True:
        return False
    manifest_required = manifest["required_legs"]
    manifest_executed = manifest["executed_legs"]
    if set(manifest_required) != set(LEG_KEYS) or len(manifest_required) != len(set(manifest_required)):
        return False
    if set(manifest_executed) != set(required) or len(manifest_executed) != len(set(manifest_executed)):
        return False
    if manifest["failed_legs"] or manifest["unverified_legs"]:
        return False
    return True


def report_summary(report: dict | None) -> dict:
    """The public, fail-closed view consumed by manifest.py/verify_logs.py."""
    if not isinstance(report, dict):
        return {
            "status": "missing",
            "claimed_status": "missing",
            "scope": "unverified",
            "full_path_verified": False,
            "required_legs": [],
            "executed_legs": [],
            "failed_legs": [],
            "unverified_legs": [],
            "checks": 0,
            "problems": 0,
            "malformed": False,
            "errors": [],
            "canaries": {},
        }
    errors = report_shape_errors(report)
    if errors:
        return {
            "status": "invalid",
            "claimed_status": "invalid",
            "scope": "partial",
            "full_path_verified": False,
            "required_legs": [],
            "executed_legs": [],
            "failed_legs": [],
            "unverified_legs": [],
            "checks": 0,
            "problems": 0,
            "malformed": True,
            "errors": errors[:8],
            "canaries": {},
        }
    full = report_full_path_verified(report)
    claimed_status = report["status"]
    # A contradictory report that claims passed but fails the predicate must
    # not keep a passing summary that consumers could mistake for evidence.
    status = "failed" if claimed_status == "passed" and not full else claimed_status
    return {
        "status": status,
        "claimed_status": claimed_status,
        "scope": report["scope"],
        "full_path_verified": full,
        "required_legs": list(report["required_legs"]),
        "executed_legs": list(report["executed_legs"]),
        "failed_legs": list(report["failed_legs"]),
        "unverified_legs": report_leg_keys(report["unverified_legs"]),
        "checks": len(report["checks"]),
        "problems": len(report["problems"]),
        "malformed": False,
        "errors": [],
        "canaries": report["canaries"],
    }


# ---------------------------------------------------------------------------
# faux provider
# ---------------------------------------------------------------------------


def _props(schema: dict | None) -> dict:
    return (schema or {}).get("properties") or {}


def _enum(schema: dict | None) -> list:
    value = (schema or {}).get("enum")
    return list(value) if isinstance(value, list) else []


def _item_schema(schema: dict | None) -> dict:
    return (schema or {}).get("items") or {}


def _minimal_value(schema: dict | None) -> object:
    schema = schema or {}
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object" or isinstance(schema.get("properties"), dict):
        required = schema.get("required") or []
        properties = schema.get("properties") or {}
        return {key: _minimal_value(properties.get(key)) for key in required}
    if kind == "array":
        return []
    if kind == "boolean":
        return False
    if kind in {"integer", "number"}:
        return 0
    return "canary"


def tool_arguments(tool_name: str, schema: dict | None) -> dict:
    """Build the smallest valid tool arguments for the requested contract.

    The faux provider only has the JSON Schema the runtime sends, so the
    payloads are derived from that schema. Every payload intentionally avoids
    fabricated evidence: statements use ``not_reported``/``unverified`` with
    empty evidence_ids, which is a legal model answer and exercises the real
    persistence/validation path without pretending the paper supports a claim.
    """
    properties = _props(schema)
    if tool_name == "submit_keywords":
        return {"keywords": ["canary", "audit"]}
    if tool_name == "submit_answer":
        return {"answer_status": "insufficient_evidence", "statements": [], "uncertainties": []}
    if tool_name == "submit_understanding":
        return {"strengths": [], "omissions": [], "misconceptions": [], "follow_up": []}
    if tool_name == "submit_card_summary":
        documents = _enum(properties.get("document_id"))
        slots = _enum(_props(_item_schema(properties.get("summary_sentences"))).get("slot")) or [
            "problem",
            "method",
            "data",
            "result",
            "conclusion_limit",
        ]
        return {
            "document_id": documents[0] if documents else "",
            "summary_sentences": [
                {
                    "slot": slot,
                    "text": f"canary summary {slot}",
                    "evidence_ids": [],
                    "statement_type": "unverified",
                    "verification_note": "canary 无证据句，仅用于安全验收",
                }
                for slot in slots
            ],
        }
    if tool_name == "submit_card_group":
        documents = _enum(properties.get("document_id"))
        document_id = documents[0] if documents else ""
        if "fields" in properties:
            field_keys = list(_props(properties.get("fields")))
            return {"document_id": document_id, "fields": {key: [] for key in field_keys}}
        if "template_fields" in properties:
            keys = _enum(_props(_item_schema(properties.get("template_fields"))).get("key"))
            return {
                "document_id": document_id,
                "template_fields": [
                    {
                        "key": key,
                        "text": f"canary template {key}",
                        "evidence_ids": [],
                        "statement_type": "not_reported",
                        "verification_note": "",
                    }
                    for key in keys
                ],
            }
        return {"document_id": document_id, "fields": {}}
    if tool_name == "submit_matrix_cells":
        cells_schema = _item_schema(properties.get("cells"))
        cell_properties = _props(cells_schema)
        documents = _enum(cell_properties.get("document_id"))
        dimensions = _enum(cell_properties.get("dimension_key"))
        return {
            "cells": [
                {
                    "document_id": document_id,
                    "dimension_key": dimension,
                    "text": "",
                    "stance": "not_reported",
                    "evidence_ids": [],
                }
                for document_id in documents
                for dimension in dimensions
            ]
        }
    if tool_name == "submit_matrix_differences":
        return {"groups": []}
    if tool_name == "submit_materials_cards":
        cards_schema = _item_schema(properties.get("cards"))
        documents = _enum(_props(cards_schema).get("document_id"))
        return {
            "cards": [
                {
                    "document_id": document_id,
                    "paper_no": f"P{index + 1}",
                    "relevance": "canary relevance",
                    "relevance_level": "",
                    "usable_content": [],
                    "purpose": "",
                    "boundary": "",
                    "deep_read": "",
                }
                for index, document_id in enumerate(documents)
            ]
        }
    if tool_name == "submit_materials_summary":
        return {"summary": {"text": "canary materials summary", "evidence_ids": []}, "challenges": []}
    if tool_name == "submit_report":
        documents = _enum(properties.get("document_id"))
        sections_schema = _item_schema(properties.get("sections"))
        keys = _enum(_props(sections_schema).get("key"))
        arguments: dict = {
            "document_id": documents[0] if documents else "",
            "sections": [
                {
                    "key": key,
                    "title": key,
                    "origin": "agent_summary",
                    "paragraphs": [{"text": f"canary report {key}", "evidence_ids": []}],
                }
                for key in keys
            ],
        }
        if "key_quotes" in properties:
            arguments["key_quotes"] = []
        return arguments
    return _minimal_value(schema)


class FauxProvider:
    """OpenAI-chat SSE provider that records every upstream auth/header."""

    def __init__(self, header_name: str, cancel_marker: str, slow_marker: str) -> None:
        self.header_name = header_name
        self.cancel_marker = cancel_marker
        self.slow_marker = slow_marker
        self.calls: list[dict] = []
        self.lock = threading.Lock()
        self.slow = False
        provider = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    body = json.dumps({"object": "list", "data": [{"id": "canary-model", "object": "model"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                tool_name, schema = _requested_tool(body)
                provider.record(
                    tool=tool_name or "",
                    authorization=self.headers.get("Authorization"),
                    header=self.headers.get(provider.header_name),
                    model=str(body.get("model") or ""),
                    path=self.path,
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    if provider.slow or provider.cancel_marker in raw.decode("utf-8", "replace"):
                        self._slow_stream()
                    elif tool_name:
                        self._tool_stream(tool_name, schema)
                    else:
                        self._text_stream()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _write(self, payload: object | str) -> None:
                chunk = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
                self.wfile.write(f"data: {chunk}\n\n".encode())
                self.wfile.flush()

            def _base(self) -> dict:
                return {
                    "id": "chatcmpl_security28",
                    "object": "chat.completion.chunk",
                    "created": 1_760_000_000,
                    "model": "canary-model",
                }

            def _tool_stream(self, tool_name: str, schema: dict | None) -> None:
                arguments = json.dumps(tool_arguments(tool_name, schema), ensure_ascii=False)
                self._write(
                    {
                        **self._base(),
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_security28",
                                            "type": "function",
                                            "function": {"name": tool_name, "arguments": ""},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                self._write(
                    {
                        **self._base(),
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [{"index": 0, "function": {"arguments": arguments}}]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                self._write(
                    {
                        **self._base(),
                        "choices": [],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
                    }
                )
                self._write("[DONE]")

            def _text_stream(self) -> None:
                self._write(
                    {
                        **self._base(),
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": "canary 摘要"}, "finish_reason": None}
                        ],
                    }
                )
                self._write(
                    {
                        **self._base(),
                        "choices": [{"index": 0, "delta": {"content": " 完成"}, "finish_reason": None}],
                    }
                )
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                self._write(
                    {
                        **self._base(),
                        "choices": [],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                    }
                )
                self._write("[DONE]")

            def _slow_stream(self) -> None:
                self._write(
                    {
                        **self._base(),
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": "第一段"}, "finish_reason": None}
                        ],
                    }
                )
                for index in range(200):
                    time.sleep(0.1)
                    self._write(
                        {
                            **self._base(),
                            "choices": [
                                {"index": 0, "delta": {"content": f"持续输出{index}"}, "finish_reason": None}
                            ],
                        }
                    )
                self._write({**self._base(), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                self._write("[DONE]")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def record(self, *, tool: str, authorization: str | None, header: str | None, model: str, path: str) -> None:
        with self.lock:
            self.calls.append(
                {
                    "tool": tool,
                    "authorization": authorization,
                    "header": header,
                    "model": model,
                    "path": path,
                    "at": time.time(),
                }
            )

    def mark(self) -> int:
        with self.lock:
            return len(self.calls)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return [dict(call) for call in self.calls[mark:]]

    def count(self) -> int:
        with self.lock:
            return len(self.calls)


def _requested_tool(body: dict) -> tuple[str | None, dict | None]:
    tools = body.get("tools") or []
    if not tools or not isinstance(tools[0], dict):
        return None, None
    function = tools[0].get("function") or {}
    return function.get("name"), function.get("parameters") or {}


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def http_json(
    method: str,
    base: str,
    path: str,
    token: str | None = None,
    body: dict | None = None,
    timeout: float = 180.0,
) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    if token:
        request.add_header("X-CoScience-Token", token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw) if raw else {}
        except ValueError:
            return error.code, {"raw": raw.decode("utf-8", "replace")[:400]}


def http_bytes(method: str, url: str, token: str, timeout: float = 180.0) -> tuple[int, bytes, dict]:
    request = urllib.request.Request(url, method=method)
    request.add_header("X-CoScience-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)


def multipart_import(base: str, token: str, project_id: str, paths: list[pathlib.Path]) -> tuple[int, dict]:
    boundary = f"----coscience-canary-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for path in paths:
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="files"; filename="{path.name}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: application/pdf\r\n\r\n")
        chunks.append(path.read_bytes())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    data = b"".join(chunks)
    request = urllib.request.Request(
        f"{base.rstrip('/')}/api/v1/projects/{project_id}/imports", data=data, method="POST"
    )
    request.add_header("X-CoScience-Token", token)
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"raw": raw.decode("utf-8", "replace")[:400]}


def wait_for(predicate, timeout: float, interval: float = 0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


# ---------------------------------------------------------------------------
# child process lifecycle
# ---------------------------------------------------------------------------
#
# The desktop app places Python and the AI runtime in their own process groups
# so a normal shutdown can terminate each group. That also means they survive a
# SIGKILLed desktop process: the canary must track every child PID it sees,
# trace any not-yet-reported descendants while the desktop is still alive, and
# then prove each PID is gone. A run that cannot stop a tracked child fails the
# report instead of passing with an orphan.

CLEANUP_LEG = "child-environment-scan"
CLEANUP_CHECK = "tracked_sidecars_reaped"


def process_table() -> dict[int, tuple[int, int]]:
    """Visible pids mapped to (ppid, pgid).

    Raises ``RuntimeError`` when ``ps`` cannot be queried: an empty table would
    silently hide every descendant and let cleanup miss live children.
    """
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            f"ps process table unavailable: {type(error).__name__}: {error}"
        ) from error
    if result.returncode != 0:
        raise RuntimeError(
            f"ps process table failed (exit {result.returncode}): {result.stderr.strip()[:200]}"
        )
    if not result.stdout.strip():
        raise RuntimeError("ps process table returned no output")
    table: dict[int, tuple[int, int]] = {}
    malformed = 0
    for line in result.stdout.splitlines():
        fields = line.split()
        if not fields:
            continue
        try:
            pid, ppid, pgid = (int(field) for field in fields)
        except ValueError:
            malformed += 1
            continue
        table[pid] = (ppid, pgid)
    if malformed:
        raise RuntimeError(f"ps process table had {malformed} unparsable rows")
    if not table:
        raise RuntimeError("ps process table parsed no processes")
    return table


def descendant_pids(root: int, table: dict[int, tuple[int, int]] | None = None) -> list[int]:
    """PIDs whose parent chain reaches ``root``; never matched by process name."""
    processes = process_table() if table is None else table
    children: dict[int, list[int]] = {}
    for pid, (ppid, _) in processes.items():
        children.setdefault(ppid, []).append(pid)
    found: list[int] = []
    seen: set[int] = set()
    pending = list(children.get(root, []))
    while pending:
        pid = pending.pop()
        if pid in seen or pid <= 1:
            continue
        seen.add(pid)
        found.append(pid)
        pending.extend(children.get(pid, []))
    return sorted(found)


def _pid_missing(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def process_state(pid: int) -> str:
    """``running``, ``zombie``, ``gone`` or ``unknown`` for one PID.

    Only ``os.kill`` or a successful ``ps`` query can prove a PID is gone. A
    failed or empty ``ps`` answer is ``unknown`` so cleanup stays fail-closed
    instead of certifying a live child as reaped.
    """
    if pid <= 1:
        return "gone"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "running"
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if result.returncode != 0:
        # ps can lose a race with an exiting process; only the liveness check
        # that follows may declare it gone.
        return "gone" if _pid_missing(pid) else "unknown"
    state = result.stdout.strip()
    if not state:
        return "gone" if _pid_missing(pid) else "unknown"
    return "zombie" if state.startswith("Z") else "running"


def process_groups(pids: list[int]) -> dict[str, int | None]:
    groups: dict[str, int | None] = {}
    for pid in pids:
        try:
            groups[str(pid)] = os.getpgid(pid)
        except (ProcessLookupError, PermissionError):
            groups[str(pid)] = None
    return groups


def stop_process_groups(pids: list[int], wait: float = 10.0) -> list[int]:
    """SIGKILL each tracked group and return the PIDs still running afterwards."""
    own_pid = os.getpid()
    own_group = os.getpgrp()
    targets = sorted({int(pid) for pid in pids if int(pid) > 1 and int(pid) != own_pid})
    for pid in targets:
        try:
            group = os.getpgid(pid)
        except (ProcessLookupError, PermissionError):
            group = None
        if group is not None and group > 1 and group != own_group:
            try:
                os.killpg(group, signal.SIGKILL)
                continue
            except (ProcessLookupError, PermissionError):
                pass
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def leftovers() -> list[int]:
        # Unknown includes a failed ps query: never treat it as reaped.
        return [pid for pid in targets if process_state(pid) not in {"gone", "zombie"}]

    remaining = leftovers()
    deadline = time.time() + wait
    while remaining and time.time() < deadline:
        time.sleep(0.1)
        remaining = leftovers()
    return remaining


def cleanup_sidecars(pids: list[int], *, wait: float = 10.0) -> dict:
    """Stop every tracked sidecar and report which PIDs refused to die."""
    targets = sorted({int(pid) for pid in pids if int(pid) > 1 and int(pid) != os.getpid()})
    groups = process_groups(targets)
    remaining = stop_process_groups(targets, wait=wait)
    return {
        "tracked": targets,
        "groups": groups,
        "remaining": remaining,
        "remaining_states": {str(pid): process_state(pid) for pid in remaining},
        "clean": not remaining,
    }


def read_live_pids(path: pathlib.Path) -> dict:
    """The harness' last live.json, used as one more PID source on abort."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def track_sidecar_pids(tracked: dict[str, set[int]], payload: dict | None) -> dict[str, set[int]]:
    """Accumulate Python/runtime PIDs from a harness status or restart payload.

    ``latest_pids`` alone loses the children of an earlier launch when a
    restart replaces them; every PID ever reported must stay tracked.
    """
    pids = (payload or {}).get("pids") if isinstance(payload, dict) else None
    if isinstance(pids, dict):
        for role in ("python", "runtime"):
            value = pids.get(role)
            if isinstance(value, int) and not isinstance(value, bool) and value > 1:
                tracked.setdefault(role, set()).add(value)
    return tracked


def record_cleanup(run: CanaryRun, cleanup: dict) -> None:
    remaining = cleanup.get("remaining") or []
    incomplete = bool(cleanup.get("discovery_error"))
    detail = json.dumps(cleanup, ensure_ascii=False)[:400]
    if run.legs[CLEANUP_LEG].executed:
        run.check(CLEANUP_LEG, CLEANUP_CHECK, not remaining and not incomplete, detail)
    elif remaining or incomplete:
        run.problem(f"{CLEANUP_LEG}/{CLEANUP_CHECK}: 子进程回收不完整 {detail}")


# ---------------------------------------------------------------------------
# scanning helpers
# ---------------------------------------------------------------------------


def process_environment(pid: int | None) -> str:
    if pid is None:
        return ""
    if sys.platform == "linux":
        try:
            return pathlib.Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b"\n").decode(
                "utf-8", "replace"
            )
        except OSError:
            return ""
    try:
        result = subprocess.run(["ps", "eww", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return result.stdout
    except Exception:  # noqa: BLE001
        return ""


def scan_file(path: pathlib.Path, needles: list[bytes]) -> list[dict]:
    """Stream a file so large binaries are scanned without loading them whole."""
    hits: list[dict] = []
    overlap = max((len(needle) for needle in needles), default=1) - 1
    try:
        with path.open("rb") as handle:
            tail = b""
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    break
                window = tail + chunk
                for needle in needles:
                    if needle in window:
                        hits.append(
                            {
                                "path": str(path),
                                "needle_sha256": hashlib.sha256(needle).hexdigest()[:12],
                            }
                        )
                tail = window[-overlap:] if overlap else b""
    except OSError as error:
        hits.append({"path": str(path), "error": str(error)[:200]})
    return hits


def scan_tree(root: pathlib.Path, needles: list[bytes]) -> list[dict]:
    if not root.exists():
        return []
    reports: list[dict] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            reports.extend(scan_file(path, needles))
    return reports


def scan_sqlite(path: pathlib.Path, needles: list[bytes]) -> list[dict]:
    hits: list[dict] = []
    if not path.exists():
        return hits
    try:
        connection = sqlite3.connect(path)
        tables = [row[0] for row in connection.execute("select name from sqlite_master where type='table'")]
        for table in tables:
            columns = [row[1] for row in connection.execute(f'pragma table_info("{table}")')]
            for column in columns:
                try:
                    rows = connection.execute(f'select "{column}" from "{table}"').fetchall()
                except sqlite3.Error:
                    continue
                for (value,) in rows:
                    if value is None:
                        continue
                    text = value if isinstance(value, (str, bytes)) else str(value)
                    blob = text.encode("utf-8", "replace") if isinstance(text, str) else text
                    for needle in needles:
                        if needle in blob:
                            hits.append(
                                {
                                    "path": str(path),
                                    "table": table,
                                    "column": column,
                                    "needle_sha256": hashlib.sha256(needle).hexdigest()[:12],
                                }
                            )
        connection.close()
    except sqlite3.Error as error:
        hits.append({"path": str(path), "error": str(error)[:200]})
    return hits


def sqlite_events(path: pathlib.Path) -> dict:
    if not path.exists():
        return {"exists": False, "total": 0, "types": {}}
    try:
        connection = sqlite3.connect(path)
        total = int(connection.execute("select count(*) from events").fetchone()[0])
        rows = connection.execute("select type, count(*) from events group by type").fetchall()
        connection.close()
        return {"exists": True, "total": total, "types": {str(row[0]): int(row[1]) for row in rows}}
    except sqlite3.Error as error:
        return {"exists": False, "error": str(error)[:200], "total": 0, "types": {}}


def scan_environment(pid: int | None, needles: list[bytes], forbidden_names: list[str]) -> dict:
    text = process_environment(pid)
    hit_hashes = [
        hashlib.sha256(needle).hexdigest()[:12]
        for needle in needles
        if needle.decode("utf-8", "replace") in text
    ]
    forbidden = [name for name in forbidden_names if name in text]
    return {
        "pid": pid,
        "available": bool(text),
        "canary_hits": len(hit_hashes),
        "canary_hit_sha256": hit_hashes,
        "forbidden_names": forbidden,
        "sample_length": len(text),
    }


# ---------------------------------------------------------------------------
# workflow helpers
# ---------------------------------------------------------------------------


def read_handshake(data_dir: pathlib.Path) -> tuple[str, str] | None:
    path = data_dir / "runtime" / "handshake.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        port = int(payload["port"])
        token = str(payload["token"])
        return f"http://127.0.0.1:{port}", token
    except (OSError, ValueError, KeyError, TypeError):
        return None


def wait_http_ready(base: str, token: str, timeout: float = 60.0) -> bool:
    def probe() -> bool:
        try:
            status, _ = http_json("GET", base, "/api/v1/bootstrap", token, timeout=3)
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    return bool(wait_for(probe, timeout))


def wait_task(base: str, token: str, task_id: str, timeout: float = 240.0) -> dict:
    def probe() -> dict | None:
        status, payload = http_json("GET", base, f"/api/v1/tasks/{task_id}", token, timeout=10)
        if status == 200 and payload.get("state") in TERMINAL_TASK_STATES:
            return payload
        return None

    detail = wait_for(probe, timeout)
    if detail is None:
        raise TimeoutError(f"task {task_id} did not reach a terminal state")
    return detail


def wait_turn(base: str, token: str, conversation_id: str, turn_id: str, timeout: float = 120.0) -> dict:
    def probe() -> dict | None:
        status, payload = http_json(
            "GET", base, f"/api/v1/conversations/{conversation_id}/turns", token, timeout=10
        )
        if status != 200:
            return None
        for item in payload.get("items", []):
            if item.get("id") == turn_id and item.get("status") in TERMINAL_TURN_STATES:
                return item
        return None

    detail = wait_for(probe, timeout)
    if detail is None:
        raise TimeoutError(f"turn {turn_id} did not reach a terminal state")
    return detail


def create_project(base: str, token: str, name: str) -> dict:
    status, payload = http_json(
        "POST",
        base,
        "/api/v1/projects",
        token,
        {
            "name": name,
            "research_direction": "教育技术中的反馈机制",
            "research_question": "不同反馈层级如何影响学习效果？",
            "purpose": "安全验收的端到端文献综述",
        },
    )
    if status != 201:
        raise RuntimeError(f"project create failed: {status} {payload}")
    return payload


def import_documents(base: str, token: str, project_id: str, paths: list[pathlib.Path]) -> list[str]:
    status, payload = multipart_import(base, token, project_id, paths)
    if status != 200:
        raise RuntimeError(f"import failed: {status} {payload}")
    document_ids = [
        item.get("document_id")
        for item in payload.get("files", [])
        if item.get("status") in {"imported", "duplicate"} and item.get("document_id")
    ]
    if not document_ids:
        raise RuntimeError(f"import returned no documents: {payload}")
    return document_ids


def analyze_project(base: str, token: str, project_id: str) -> dict:
    status, payload = http_json("POST", base, f"/api/v1/projects/{project_id}/analyze", token, {})
    if status != 202:
        raise RuntimeError(f"analyze enqueue failed: {status} {payload}")
    return wait_task(base, token, payload["task_id"])


def run_chat(base: str, token: str, project_id: str, question: str, title: str) -> tuple[dict, str]:
    status, conversation = http_json(
        "POST", base, "/api/v1/conversations", token, {"project_id": project_id, "title": title}
    )
    if status != 201:
        raise RuntimeError(f"conversation create failed: {status} {conversation}")
    conversation_id = conversation["id"]
    status, turn = http_json(
        "POST",
        base,
        f"/api/v1/conversations/{conversation_id}/turns",
        token,
        {"question": question, "project_id": project_id, "kind": "question"},
    )
    if status != 202:
        raise RuntimeError(f"turn create failed: {status} {turn}")
    detail = wait_turn(base, token, conversation_id, turn["turn_id"])
    return detail, conversation_id


def assert_provider_slice(
    run: CanaryRun,
    leg: str,
    calls: list[dict],
    key: str,
    header: str,
    model: str,
    label: str,
) -> None:
    expected_auth = f"Bearer {key}"
    run.check(leg, f"{label}_provider_calls", bool(calls), f"{len(calls)} upstream calls")
    wrong = [
        call
        for call in calls
        if call.get("authorization") != expected_auth
        or call.get("header") != header
        or (model and call.get("model") != model)
    ]
    run.check(
        leg,
        f"{label}_provider_key_header_model",
        bool(calls) and not wrong,
        f"{len(calls)} calls, {len(wrong)} mismatches",
    )


# ---------------------------------------------------------------------------
# harness status helpers
# ---------------------------------------------------------------------------


STATUS_LEG_MAP = {
    "tauri_startup_ready": "tauri-startup-keychain",
    "tauri_startup_protocol": "tauri-startup-keychain",
    "keychain_a_matches": "tauri-startup-keychain",
    "settings_a_hides_key": "tauri-startup-keychain",
    "settings_a_uses_header_env_reference": "tauri-startup-keychain",
    "runtime_public_config_hides_a": "tauri-startup-keychain",
    "runtime_public_config_redacts_a": "tauri-startup-keychain",
    "hot_switch_b_applied": "provider-hot-switch",
    "hot_switch_b_revision_changed": "provider-hot-switch",
    "keychain_b_matches": "provider-hot-switch",
    "settings_b_hides_keys": "provider-hot-switch",
    "settings_b_hides_header_values": "provider-hot-switch",
    "runtime_public_config_hides_b": "provider-hot-switch",
    "hot_switch_a_applied": "provider-hot-switch",
    "hot_switch_a_revision_changed": "provider-hot-switch",
    "settings_a2_hides_keys": "provider-hot-switch",
    "runtime_public_config_hides_a2": "provider-hot-switch",
    "sidecar_restart_ready": "python-crash-recovery",
    "keychain_cleanup": "tauri-startup-keychain",
}


def apply_harness_checks(run: CanaryRun, status: dict) -> None:
    for check in status.get("checks") or []:
        name = str(check.get("check") or "")
        leg = STATUS_LEG_MAP.get(name)
        if leg is None:
            continue
        run.check(leg, name, bool(check.get("ok")), str(check.get("detail") or ""))


def wait_status(
    control: pathlib.Path,
    phases: set[str],
    timeout: float,
    process: subprocess.Popen | None = None,
) -> dict:
    """Wait for a harness phase; failures name the last observed phase.

    A timeout must distinguish "harness is between phases" from "the binary has
    no harness at all", otherwise a stale binary looks like a hanging hot
    switch. Only the phase name and process liveness are reported; status.json
    never carries the canary values.
    """
    last_phase: str | None = None
    status_seen = False

    def probe() -> dict | None:
        nonlocal last_phase, status_seen
        if process is not None and process.poll() is not None:
            if status_seen:
                observed = f"；status.json 最后阶段 {last_phase or '未知'}"
            else:
                observed = "；未生成 status.json，可能被单实例插件接管（已有实例在运行）"
            raise RuntimeError(f"Tauri canary 进程已退出（exit {process.returncode}{observed}）")
        path = control / "status.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        status_seen = True
        last_phase = str(payload.get("phase") or "未知")
        if last_phase == "failed":
            raise RuntimeError(f"Tauri canary harness failed: {payload.get('error')}")
        if last_phase in phases:
            return payload
        return None

    detail = wait_for(probe, timeout, interval=0.25)
    if detail is None:
        if status_seen:
            observed = f"status.json 最后阶段为 {last_phase or '未知'}"
        else:
            observed = "status.json 未生成（Tauri canary harness 未启动）"
        if process is None:
            state = "Tauri 进程状态未知"
        elif process.poll() is None:
            state = f"Tauri 进程仍在运行（pid {process.pid}）"
        else:
            state = f"Tauri 进程已退出（exit {process.returncode}）"
        raise TimeoutError(
            f"canary status did not reach {sorted(phases)} within {timeout:g}s: {observed}; {state}"
        )
    return detail


def write_control(control: pathlib.Path, name: str, payload: dict) -> None:
    path = control / name
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def request_restart(control: pathlib.Path, reason: str, timeout: float) -> dict:
    for stale in ("restart-result.json",):
        (control / stale).unlink(missing_ok=True)
    write_control(control, "restart.json", {"reason": reason, "at": time.time()})
    result = wait_for(
        lambda: json.loads((control / "restart-result.json").read_text(encoding="utf-8"))
        if (control / "restart-result.json").exists()
        else None,
        timeout,
        interval=0.25,
    )
    if result is None:
        raise TimeoutError("sidecar restart result missing")
    return result


# ---------------------------------------------------------------------------
# main workflow
# ---------------------------------------------------------------------------


def find_tauri_binary(explicit: str | None) -> pathlib.Path | None:
    if explicit:
        path = pathlib.Path(explicit).expanduser()
        return path if path.is_file() else None
    override = os.environ.get("COSCIENCE_TAURI_BINARY")
    if override:
        path = pathlib.Path(override).expanduser()
        if path.is_file():
            return path
    for candidate in TAURI_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def binary_has_canary_harness(path: pathlib.Path) -> bool:
    """True when the binary embeds the SECURITY28 harness env entry marker.

    ``find_tauri_binary`` only proves a file exists; a stale or QA build can
    pass that check and then ignore ``COSCIENCE_SECURITY_CANARY`` forever.
    Stream the file so large debug binaries are not loaded whole.
    """
    marker = CANARY_HARNESS_MARKER
    overlap = len(marker) - 1
    try:
        with path.open("rb") as handle:
            tail = b""
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    return False
                window = tail + chunk
                if marker in window:
                    return True
                tail = window[-overlap:] if overlap else b""
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="SECURITY28 full-workflow canary")
    parser.add_argument("--tauri-binary", default=None)
    parser.add_argument("--keep-data", action="store_true")
    parser.add_argument("--timeout", type=float, default=420.0)
    parser.add_argument("--report", default=str(REPORT))
    args = parser.parse_args()

    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

    run = CanaryRun()
    canary_key_a = f"sk-coscience-canary-{uuid.uuid4().hex}"
    canary_key_b = f"sk-coscience-canary-{uuid.uuid4().hex}"
    header_a = f"hdr-coscience-canary-{uuid.uuid4().hex}"
    header_b = f"hdr-coscience-canary-{uuid.uuid4().hex}"
    needles = [canary_key_a.encode(), canary_key_b.encode(), header_a.encode(), header_b.encode()]

    data_dir = pathlib.Path(tempfile.mkdtemp(prefix="coscience-security28-"))
    control = data_dir / "control"
    control.mkdir(parents=True, exist_ok=True)
    settings_path = data_dir / "settings.json"
    provider = FauxProvider(HEADER_NAME, "CANCEL_SECURITY28", "SLOW_SECURITY28")
    provider_started = False
    app_process: subprocess.Popen | None = None
    app_log = control / "tauri.log"
    tauri_binary = find_tauri_binary(args.tauri_binary)
    runtime_info: dict = {}
    tauri_info: dict = {}
    tauri_harness: bool | None = None
    python_info: dict = {}
    status_ready: dict = {}
    latest_pids: dict = {}
    tracked_pids: dict[str, set[int]] = {}
    process_cleanup: dict = {}
    python_env_scan: dict = {}
    runtime_env_scan: dict = {}
    events_info: dict = {}
    export_files: list[str] = []
    keychain_cleanup_cli: bool | None = None
    canary_accounts: list[str] = []

    try:
        provider.start()
        provider_started = True

        # --- preflight -----------------------------------------------------
        if tauri_binary is None:
            run.unverified("preflight", "缺少 Tauri 二进制（先 cargo build 或传入 --tauri-binary）")
        else:
            run.check("preflight", "tauri_binary", True, str(tauri_binary))
            tauri_harness = binary_has_canary_harness(tauri_binary)
            run.check(
                "preflight",
                "tauri_canary_harness",
                tauri_harness,
                f"{tauri_binary} 包含 COSCIENCE_SECURITY_CANARY 入口"
                if tauri_harness
                else (
                    f"{tauri_binary} 缺少 COSCIENCE_SECURITY_CANARY 入口；"
                    "旧版/QA 构建不会写 control/status.json，请用当前源码重新构建 target/debug"
                ),
            )
        if not RUNTIME_BINARY.is_file():
            run.unverified("preflight", f"缺少 AI runtime：{RUNTIME_BINARY}")
        else:
            try:
                runtime_info = ai_runtime_record(ROOT)
            except Exception as error:  # noqa: BLE001
                runtime_info = {"error": str(error)[:300]}
                run.check("preflight", "runtime_provenance", False, str(error))
            else:
                run.check(
                    "preflight",
                    "runtime_provenance",
                    bool(runtime_info.get("sha256")),
                    f"version={runtime_info.get('version')} protocol={runtime_info.get('protocol_version')} sha256={str(runtime_info.get('sha256'))[:12]}",
                )
            self_check = subprocess.run(
                [str(RUNTIME_BINARY), "--self-check"],
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": tempfile.gettempdir(),
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            payload: dict = {}
            try:
                payload = json.loads(self_check.stdout.strip().splitlines()[-1]) if self_check.stdout.strip() else {}
            except ValueError:
                payload = {}
            run.check(
                "preflight",
                "runtime_self_check",
                self_check.returncode == 0 and payload.get("protocol_version") == 1,
                self_check.stdout.strip()[:300] if self_check.returncode == 0 else self_check.stderr.strip()[:300],
            )
        if not (VENV_PYTHON.is_file() and SERVE_PY.is_file()):
            run.unverified("preflight", "缺少 server/.venv/bin/python 或 scripts/serve.py")
        else:
            python_info = {
                "interpreter": str(VENV_PYTHON),
                "entry": str(SERVE_PY),
                "mode": "source-venv",
            }
            run.check("preflight", "python_source_entry", True, f"{VENV_PYTHON} {SERVE_PY}")
        if tauri_binary is not None:
            tauri_info = {
                "binary": str(tauri_binary),
                "sha256": sha256_file(tauri_binary),
                "debug": "target/debug" in str(tauri_binary),
                "canary_harness": tauri_harness,
            }

        if any(not run.legs[key].executed for key in ("preflight",)):
            run.unverified_all("preflight 失败：真实 Tauri/runtime/Python 产物不完整")
            raise RuntimeError("preflight failed")
        if any(not check["ok"] for check in run.legs["preflight"].checks):
            # Keep the failing preflight checks as real failed-leg evidence; a
            # blanket unverified_all would hide which check rejected the run.
            for key in LEG_KEYS:
                if key != "preflight" and not run.legs[key].executed:
                    run.unverified(key, "preflight 检查失败")
            raise RuntimeError("preflight checks failed")

        # --- launch the real desktop binary in canary harness mode ---------
        config = {
            "control_dir": str(control),
            "provider_a": {
                "id": f"canary-a-{uuid.uuid4().hex[:10]}",
                "name": "Canary Provider A",
                "base_url": provider.base_url,
                "model": "canary-model-a",
            },
            "provider_b": {
                "id": f"canary-b-{uuid.uuid4().hex[:10]}",
                "name": "Canary Provider B",
                "base_url": provider.base_url,
                "model": "canary-model-b",
            },
            "header_name": HEADER_NAME,
            "key_env_a": "COSCIENCE_SECURITY_CANARY_KEY_A",
            "key_env_b": "COSCIENCE_SECURITY_CANARY_KEY_B",
            "header_env_a": "COSCIENCE_SECURITY_CANARY_HEADER_A",
            "header_env_b": "COSCIENCE_SECURITY_CANARY_HEADER_B",
        }
        canary_accounts = [
            f"llm-api-key-{config['provider_a']['id']}",
            f"llm-api-key-{config['provider_b']['id']}",
        ]
        config_path = control / "config.json"
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(data_dir)),
            "TMPDIR": tempfile.gettempdir(),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "RUST_BACKTRACE": "1",
            "COSCIENCE_SECURITY_CANARY": str(config_path),
            "COSCIENCE_SETTINGS_PATH": str(settings_path),
            "COSCIENCE_DATA_DIR": str(data_dir),
            "COSCIENCE_CANARY_SOURCE_BINARIES": "1",
            "COSCIENCE_SECURITY_CANARY_KEY_A": canary_key_a,
            "COSCIENCE_SECURITY_CANARY_KEY_B": canary_key_b,
            "COSCIENCE_SECURITY_CANARY_HEADER_A": header_a,
            "COSCIENCE_SECURITY_CANARY_HEADER_B": header_b,
        }
        app_process = subprocess.Popen(
            [str(tauri_binary)],
            cwd=str(ROOT),
            env=env,
            stdout=app_log.open("wb"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        tauri_info["pid"] = app_process.pid

        # --- B-direction: the harness pauses after the A->B hot switch -----
        status_b = wait_status(control, {"switched_b"}, args.timeout, app_process)
        apply_harness_checks(run, status_b)
        latest_pids = status_b.get("pids") or {}
        track_sidecar_pids(tracked_pids, status_b)
        handshake = wait_for(lambda: read_handshake(data_dir), 60)
        if not handshake:
            raise RuntimeError("Python handshake missing after Tauri startup")
        base, token = handshake
        if not wait_http_ready(base, token, 60):
            raise RuntimeError("Python sidecar did not become ready")

        project_b = create_project(base, token, "SECURITY28 B 方向验收")
        document_b = import_documents(
            base,
            token,
            project_b["id"],
            [
                ROOT / "fixtures/papers/P1_immediate_feedback.pdf",
                ROOT / "fixtures/papers/P2_feedback_levels.pdf",
            ],
        )
        task_b = analyze_project(base, token, project_b["id"])
        run.check(
            "python-card",
            "card_under_provider_b",
            task_b.get("state") in {"complete", "partial"},
            f"state={task_b.get('state')}",
        )
        document_detail = http_json("GET", base, f"/api/v1/documents/{document_b[0]}", token)[1]
        run.check(
            "python-card",
            "card_summary_under_provider_b",
            bool(document_detail.get("card")) and len(document_detail.get("summary") or []) == 5,
            f"card={bool(document_detail.get('card'))} summary={len(document_detail.get('summary') or [])}",
        )
        project_detail = http_json("GET", base, f"/api/v1/projects/{project_b['id']}", token)[1]
        run.check(
            "python-matrix",
            "matrix_under_provider_b",
            bool(project_detail.get("matrix"))
            and project_detail["matrix"].get("status") in {"complete", "ready"},
            json.dumps(project_detail.get("matrix"), ensure_ascii=False),
        )
        before_b = provider.mark()
        turn_b, _ = run_chat(
            base,
            token,
            project_b["id"],
            "即时反馈对学习效果的主要结论是什么？",
            "SECURITY28 B 方向问答",
        )
        run.check("python-chat", "chat_under_provider_b", turn_b.get("status") == "complete", str(turn_b.get("status")))
        assert_provider_slice(
            run,
            "provider-hot-switch",
            provider.since(before_b),
            canary_key_b,
            header_b,
            "canary-model-b",
            "switch_b",
        )
        write_control(control, "continue.json", {"phase": "continue-to-a", "at": time.time()})

        # --- A-direction: full workload after B -> A ------------------------
        status_ready = wait_status(control, {"ready"}, args.timeout, app_process)
        apply_harness_checks(run, status_ready)
        latest_pids = status_ready.get("pids") or latest_pids
        track_sidecar_pids(tracked_pids, status_ready)
        handshake = wait_for(lambda: read_handshake(data_dir), 60)
        if not handshake:
            raise RuntimeError("Python handshake missing after hot switch back to A")
        base, token = handshake
        if not wait_http_ready(base, token, 60):
            raise RuntimeError("Python sidecar did not become ready after hot switch back to A")

        project_a = create_project(base, token, "SECURITY28 A 方向验收")
        documents_a = import_documents(
            base,
            token,
            project_a["id"],
            [
                ROOT / "fixtures/papers/P1_immediate_feedback.pdf",
                ROOT / "fixtures/papers/P2_feedback_levels.pdf",
                ROOT / "fixtures/papers/P3_peer_assessment.pdf",
            ],
        )
        task_a = analyze_project(base, token, project_a["id"])
        run.check(
            "python-card",
            "analyze_task_complete",
            task_a.get("state") in {"complete", "partial"},
            f"state={task_a.get('state')}",
        )
        for document_id in documents_a:
            detail = http_json("GET", base, f"/api/v1/documents/{document_id}", token)[1]
            card_ok = bool(detail.get("card")) and len(detail.get("summary") or []) == 5
            run.check(
                "python-card",
                f"card_{detail.get('paper_no') or document_id[:6]}",
                card_ok,
                f"card={bool(detail.get('card'))} summary={len(detail.get('summary') or [])}",
            )
        project_detail = http_json("GET", base, f"/api/v1/projects/{project_a['id']}", token)[1]
        matrix = project_detail.get("matrix") or {}
        run.check(
            "python-matrix",
            "matrix_ready",
            matrix.get("status") in {"complete", "ready"},
            json.dumps(matrix, ensure_ascii=False),
        )

        before_a = provider.mark()
        turn_a, _ = run_chat(
            base,
            token,
            project_a["id"],
            "这些论文在反馈层级上的差异是什么？",
            "SECURITY28 A 方向问答",
        )
        run.check("python-chat", "chat_under_provider_a", turn_a.get("status") == "complete", str(turn_a.get("status")))
        assert_provider_slice(
            run,
            "provider-hot-switch",
            provider.since(before_a),
            canary_key_a,
            header_a,
            "canary-model-a",
            "switch_a",
        )

        status, materials = http_json(
            "POST", base, f"/api/v1/projects/{project_a['id']}/materials", token, {}, timeout=240
        )
        materials_content = (materials.get("content") or {}) if isinstance(materials, dict) else {}
        run.check(
            "python-materials",
            "materials_generated",
            status == 200 and bool(materials_content.get("cards")) and materials.get("provider_mode") == "live",
            f"status={status} cards={len(materials_content.get('cards') or [])} mode={materials.get('provider_mode')}",
        )

        status, report = http_json(
            "POST", base, f"/api/v1/documents/{documents_a[0]}/reports", token, {}, timeout=240
        )
        report_content = (report.get("content") or {}) if isinstance(report, dict) else {}
        run.check(
            "python-report",
            "report_generated",
            status == 200
            and len(report_content.get("sections") or []) == 5
            and report.get("provider_mode") == "live",
            f"status={status} sections={len(report_content.get('sections') or [])} mode={report.get('provider_mode')}",
        )

        for kind in ("markdown", "csv", "json"):
            status, export = http_json(
                "POST", base, "/api/v1/exports", token, {"project_id": project_a["id"], "kind": kind}, timeout=120
            )
            ok = status == 201 and bool(export.get("export_id"))
            if ok:
                export_files.append(str(export.get("content_path") or ""))
                status_dl, body, headers = http_bytes(
                    "GET", f"{base}/api/v1/exports/{export['export_id']}/download", token
                )
                checksum = headers.get("X-Checksum-Sha256") or headers.get("x-checksum-sha256")
                ok = (
                    status_dl == 200
                    and bool(body)
                    and checksum == hashlib.sha256(body).hexdigest()
                )
            run.check("export", f"export_{kind}", ok, f"status={status} path={export.get('content_path')}")

        events_info = sqlite_events(data_dir / "coscience.sqlite3")
        event_types = events_info.get("types") or {}
        run.check(
            "events",
            "event_rows_written",
            bool(events_info.get("exists")) and int(events_info.get("total") or 0) > 0,
            json.dumps(events_info, ensure_ascii=False)[:400],
        )
        run.check(
            "events",
            "event_types_cover_workflow",
            any(key.startswith("task.") for key in event_types)
            and any(key.startswith("message.") for key in event_types),
            json.dumps(sorted(event_types), ensure_ascii=False)[:300],
        )

        # --- cancellation ---------------------------------------------------
        provider.slow = True
        cancel_marker = "CANCEL_SECURITY28"
        status, conversation = http_json(
            "POST", base, "/api/v1/conversations", token, {"project_id": project_a["id"], "title": "取消验收"}
        )
        status, turn = http_json(
            "POST",
            base,
            f"/api/v1/conversations/{conversation['id']}/turns",
            token,
            {
                "question": f"{cancel_marker} 请分析反馈层级。",
                "project_id": project_a["id"],
                "kind": "question",
            },
        )
        wait_for(lambda: provider.count() > 0, 20)
        time.sleep(0.8)
        status, cancelled_turn = http_json(
            "POST", base, f"/api/v1/turns/{turn['turn_id']}/cancel", token, {}
        )
        turn_detail = wait_turn(base, token, conversation["id"], turn["turn_id"], timeout=60)
        run.check(
            "python-cancellation",
            "turn_cancelled",
            status == 200 and cancelled_turn.get("status") == "cancelled" and turn_detail.get("status") == "cancelled",
            f"cancel={cancelled_turn.get('status')} turn={turn_detail.get('status')}",
        )
        provider.slow = False

        cancel_project = create_project(base, token, "SECURITY28 取消验收")
        import_documents(
            base,
            token,
            cancel_project["id"],
            [
                ROOT / "fixtures/papers/P4_retrieval_practice.pdf",
                ROOT / "fixtures/papers/P5_rubric_grading.pdf",
            ],
        )
        provider.slow = True
        slow_mark = provider.mark()
        status, slow_task = http_json(
            "POST", base, f"/api/v1/projects/{cancel_project['id']}/analyze", token, {}, timeout=30
        )
        wait_for(
            lambda: http_json("GET", base, f"/api/v1/tasks/{slow_task['task_id']}", token)[1].get("state")
            == "running"
            and provider.count() > slow_mark,
            90,
        )
        status, cancelled_task = http_json(
            "POST", base, f"/api/v1/tasks/{slow_task['task_id']}/cancel", token, {}
        )
        task_detail = wait_task(base, token, slow_task["task_id"], timeout=60)
        run.check(
            "python-cancellation",
            "task_cancelled",
            task_detail.get("state") == "cancelled",
            f"state={task_detail.get('state')}",
        )
        provider.slow = False

        # --- Python crash recovery -----------------------------------------
        crash_project = create_project(base, token, "SECURITY28 崩溃恢复验收")
        import_documents(
            base,
            token,
            crash_project["id"],
            [
                ROOT / "fixtures/papers/P6_generative_feedback.pdf",
                ROOT / "fixtures/papers/P1_immediate_feedback.pdf",
            ],
        )
        provider.slow = True
        crash_mark = provider.mark()
        status, crash_task = http_json(
            "POST", base, f"/api/v1/projects/{crash_project['id']}/analyze", token, {}, timeout=30
        )
        wait_for(
            lambda: http_json("GET", base, f"/api/v1/tasks/{crash_task['task_id']}", token)[1].get("state")
            == "running"
            and provider.count() > crash_mark,
            90,
        )
        time.sleep(0.5)
        python_pid = latest_pids.get("python")
        if not python_pid:
            raise RuntimeError("Python child PID missing from harness status")
        try:
            os.killpg(os.getpgid(int(python_pid)), signal.SIGKILL)
        except ProcessLookupError:
            pass
        provider.slow = False
        restart = request_restart(control, "python-crash", 120)
        run.check(
            "python-crash-recovery",
            "restart_after_python_crash",
            bool(restart.get("ok")),
            json.dumps(restart.get("status"), ensure_ascii=False)[:400],
        )
        latest_pids = restart.get("pids") or latest_pids
        track_sidecar_pids(tracked_pids, restart)
        handshake = wait_for(lambda: read_handshake(data_dir), 60)
        if not handshake:
            raise RuntimeError("Python handshake missing after Python crash restart")
        base, token = handshake
        if not wait_http_ready(base, token, 90):
            raise RuntimeError("Python sidecar did not become ready after crash restart")
        interrupted = wait_task(base, token, crash_task["task_id"], timeout=60)
        run.check(
            "python-crash-recovery",
            "task_marked_interrupted",
            interrupted.get("state") == "interrupted",
            f"state={interrupted.get('state')}",
        )
        status, resumed = http_json(
            "POST", base, f"/api/v1/tasks/{crash_task['task_id']}/resume", token, {}
        )
        resumed_detail = wait_task(base, token, crash_task["task_id"], timeout=240)
        run.check(
            "python-crash-recovery",
            "task_resumed_to_completion",
            status == 200 and resumed_detail.get("state") in {"complete", "partial"},
            f"resume={status} state={resumed_detail.get('state')}",
        )
        project_detail = http_json("GET", base, f"/api/v1/projects/{crash_project['id']}", token)[1]
        run.check(
            "python-crash-recovery",
            "matrix_recovered",
            bool(project_detail.get("matrix"))
            and project_detail["matrix"].get("status") in {"complete", "ready"},
            json.dumps(project_detail.get("matrix"), ensure_ascii=False),
        )

        # --- runtime crash recovery ----------------------------------------
        runtime_pid = latest_pids.get("runtime")
        if not runtime_pid:
            raise RuntimeError("runtime child PID missing from harness status")
        try:
            os.killpg(os.getpgid(int(runtime_pid)), signal.SIGKILL)
        except ProcessLookupError:
            pass
        dead = wait_for(
            lambda: (json.loads((control / "live.json").read_text(encoding="utf-8")).get("sidecar") or {})
            .get("ai_runtime", {})
            .get("process_alive")
            is False,
            15,
        )
        run.check(
            "runtime-crash-recovery",
            "runtime_crash_detected",
            bool(dead),
            "live status reported the runtime child as stopped",
        )
        restart = request_restart(control, "runtime-crash", 120)
        run.check(
            "runtime-crash-recovery",
            "restart_after_runtime_crash",
            bool(restart.get("ok")),
            json.dumps(restart.get("status"), ensure_ascii=False)[:400],
        )
        latest_pids = restart.get("pids") or latest_pids
        track_sidecar_pids(tracked_pids, restart)
        handshake = wait_for(lambda: read_handshake(data_dir), 60)
        if not handshake:
            raise RuntimeError("Python handshake missing after runtime crash restart")
        base, token = handshake
        if not wait_http_ready(base, token, 90):
            raise RuntimeError("Python sidecar did not become ready after runtime crash restart")
        before_recovery = provider.mark()
        turn_recovery, _ = run_chat(
            base,
            token,
            project_a["id"],
            "崩溃恢复后即时反馈研究的主要结论是什么？",
            "SECURITY28 崩溃恢复问答",
        )
        run.check(
            "runtime-crash-recovery",
            "chat_after_runtime_restart",
            turn_recovery.get("status") == "complete",
            str(turn_recovery.get("status")),
        )
        assert_provider_slice(
            run,
            "runtime-crash-recovery",
            provider.since(before_recovery),
            canary_key_a,
            header_a,
            "canary-model-a",
            "runtime_recovery",
        )

        # --- real child environments (before shutdown) ----------------------
        python_env_scan = scan_environment(
            latest_pids.get("python"), needles, ["COSCIENCE_LLM_API_KEY", "COSCIENCE_LLM_HEADERS"]
        )
        runtime_env_scan = scan_environment(
            latest_pids.get("runtime"), needles, ["COSCIENCE_LLM_API_KEY", "COSCIENCE_LLM_HEADERS"]
        )
        run.check(
            "child-environment-scan",
            "python_child_environment_available",
            bool(python_env_scan.get("available")),
            f"pid={python_env_scan.get('pid')}",
        )
        run.check(
            "child-environment-scan",
            "python_child_environment_clean",
            bool(python_env_scan.get("available"))
            and not python_env_scan.get("canary_hits")
            and not python_env_scan.get("forbidden_names"),
            json.dumps(python_env_scan, ensure_ascii=False)[:400],
        )
        run.check(
            "child-environment-scan",
            "runtime_child_environment_available",
            bool(runtime_env_scan.get("available")),
            f"pid={runtime_env_scan.get('pid')}",
        )
        run.check(
            "child-environment-scan",
            "runtime_child_environment_clean",
            bool(runtime_env_scan.get("available"))
            and not runtime_env_scan.get("canary_hits")
            and not runtime_env_scan.get("forbidden_names"),
            json.dumps(runtime_env_scan, ensure_ascii=False)[:400],
        )

        # --- shutdown -------------------------------------------------------
        write_control(control, "shutdown.json", {"at": time.time()})
        stopped = wait_status(control, {"stopped"}, 60)
        apply_harness_checks(run, stopped)
        track_sidecar_pids(tracked_pids, stopped)
        try:
            app_process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            run.problem("Tauri canary 进程未在 30s 内退出，已强制终止")
            os.killpg(os.getpgid(app_process.pid), signal.SIGKILL)
            app_process.wait(timeout=10)

        # --- durable surface scan ------------------------------------------
        sqlite_path = data_dir / "coscience.sqlite3"
        hits: list[dict] = []
        hits.extend(scan_tree(data_dir, needles))
        hits.extend(scan_tree(ARTIFACTS, needles))
        for suffix in ("", "-wal", "-shm"):
            candidate = pathlib.Path(str(sqlite_path) + suffix)
            if candidate.exists():
                hits.extend(scan_file(candidate, needles))
        hits.extend(scan_sqlite(sqlite_path, needles))
        run.check(
            "durable-scan",
            "sqlite_wal_events_exports_settings_logs_artifacts_clean",
            not hits,
            json.dumps(hits[:8], ensure_ascii=False),
        )
        run.check(
            "durable-scan",
            "sqlite_present",
            sqlite_path.is_file(),
            str(sqlite_path),
        )
        settings_text = settings_path.read_text(encoding="utf-8") if settings_path.exists() else ""
        run.check(
            "durable-scan",
            "settings_file_clean",
            bool(settings_text)
            and not any(needle.decode() in settings_text for needle in needles),
            f"bytes={len(settings_text)}",
        )
        run.check(
            "durable-scan",
            "settings_uses_header_env_references",
            "{env:COSCIENCE_SECURITY_CANARY_HEADER_A}" in settings_text
            or "{env:COSCIENCE_SECURITY_CANARY_HEADER_B}" in settings_text,
            "settings.json 只保存 header 环境变量引用",
        )
        run.check(
            "durable-scan",
            "export_files_present",
            bool(export_files) and all(pathlib.Path(path).is_file() for path in export_files if path),
            json.dumps(export_files, ensure_ascii=False)[:400],
        )
        log_dir = data_dir / "logs"
        run.check(
            "durable-scan",
            "logs_present",
            log_dir.is_dir() and any(log_dir.iterdir()),
            str(log_dir),
        )
        run.check(
            "durable-scan",
            "tauri_stderr_clean",
            not scan_file(app_log, needles),
            str(app_log),
        )

        # --- keychain cleanup verification ---------------------------------
        accounts = [
            f"llm-api-key-{config['provider_a']['id']}",
            f"llm-api-key-{config['provider_b']['id']}",
        ]
        remaining = []
        for account in accounts:
            try:
                result = subprocess.run(
                    ["security", "find-generic-password", "-s", "com.coscience.local", "-a", account],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    remaining.append(account)
            except (OSError, subprocess.TimeoutExpired):
                remaining.append(account)
        keychain_cleanup_cli = not remaining
        run.check(
            "tauri-startup-keychain",
            "keychain_canary_accounts_removed",
            keychain_cleanup_cli,
            f"remaining={remaining}",
        )

        # The harness checks are cumulative; apply the final stopped payload.
        apply_harness_checks(run, stopped)

    except Exception as error:  # noqa: BLE001
        run.problem(f"canary workflow failed: {type(error).__name__}: {error}")
        for key in LEG_KEYS:
            if not run.legs[key].executed and not run.legs[key].reason:
                run.unverified(key, f"workflow aborted: {type(error).__name__}")
    finally:
        if provider_started:
            provider.stop()
        # An abnormal exit can bypass the desktop shutdown hook. Freeze the
        # desktop, trace its still-live descendants, and only then kill it:
        # the children run in their own process groups, so after the desktop
        # dies they are reparented to launchd and can no longer be found from
        # its PID. Stopping first closes the spawn window between trace and kill.
        tracked_cleanup: set[int] = set()
        discovery_error: str | None = None
        killed_by_harness = False
        if app_process is not None and app_process.poll() is None:
            try:
                os.killpg(os.getpgid(app_process.pid), signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                tracked_cleanup.update(descendant_pids(app_process.pid))
            except Exception as error:  # noqa: BLE001
                discovery_error = f"{type(error).__name__}: {error}"
                run.problem(f"无法枚举 Tauri 子进程: {discovery_error}")
        track_sidecar_pids(tracked_pids, read_live_pids(control / "live.json"))
        for role_pids in tracked_pids.values():
            tracked_cleanup.update(role_pids)
        if app_process is not None and app_process.poll() is None:
            killed_by_harness = True
            try:
                os.killpg(os.getpgid(app_process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                app_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                run.problem(f"Tauri canary 进程 {app_process.pid} 在清理后仍未退出")
        try:
            process_cleanup.update(cleanup_sidecars(sorted(tracked_cleanup)))
        except Exception as error:  # noqa: BLE001
            process_cleanup.update(
                {
                    "tracked": sorted(tracked_cleanup),
                    "remaining": sorted(tracked_cleanup),
                    "clean": False,
                    "error": f"{type(error).__name__}: {error}",
                }
            )
        process_cleanup["app_pid"] = app_process.pid if app_process is not None else None
        process_cleanup["app_exit_code"] = app_process.returncode if app_process is not None else None
        process_cleanup["killed_by_harness"] = killed_by_harness
        if discovery_error:
            # An unreadable process table cannot certify that no descendant was
            # missed, even when every already-tracked PID is gone.
            process_cleanup["discovery_error"] = discovery_error
            process_cleanup["clean"] = False
        record_cleanup(run, process_cleanup)
        # Never leave the canary credentials behind, even when the harness
        # could not run its ordered shutdown.
        for account in canary_accounts:
            try:
                subprocess.run(
                    ["security", "delete-generic-password", "-s", "com.coscience.local", "-a", account],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        if tauri_binary is not None and app_process is not None:
            tauri_info.setdefault("exit_code", app_process.returncode)
            if killed_by_harness:
                # exit_code=-9 is the harness cleanup, not a product crash.
                tauri_info["terminated_by_harness"] = True
        if not args.keep_data:
            shutil.rmtree(data_dir, ignore_errors=True)
        else:
            print(f"canary data kept at {data_dir}", file=sys.stderr)

    canary_values = [canary_key_a, canary_key_b, header_a, header_b]
    report = run.build_report(
        canary_key=canary_key_a,
        header_value=header_a,
        provider_b_key=canary_key_b,
        provider_b_header=header_b,
        runtime=runtime_info,
        tauri=tauri_info,
        python=python_info,
        extra={
            "events": events_info,
            "exports": export_files,
            "child_environments": {
                "python": python_env_scan,
                "runtime": runtime_env_scan,
            },
            "keychain_cleanup_cli": keychain_cleanup_cli,
            "process_cleanup": process_cleanup,
        },
    )
    report_path = pathlib.Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    # Final defense in depth: sanitize every field (including extras and any
    # future caller data) and re-validate the exact payload before writing.
    report, leaked = redact_canaries(report, canary_needles(canary_values))
    if leaked:
        report["status"] = "failed"
        report["scope"] = "partial"
        report["full_path_verified"] = False
        report["manifest"]["status"] = "failed"
        report["manifest"]["scope"] = "partial"
        report["manifest"]["full_path_verified"] = False
        report["problems"] = ["扫描报告包含 canary，已递归脱敏并拒绝通过"]
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if report_contains_canaries(report, canary_values):
        report = minimal_canary_report(report.get("canaries") or {})
        payload = json.dumps(report, ensure_ascii=False, indent=2)
    if report_contains_canaries(report, canary_values):
        # Never leave a raw canary (or a stale passing report) on disk.
        report_path.unlink(missing_ok=True)
        print("canary 报告脱敏失败，拒绝写盘并删除旧报告", file=sys.stderr)
        return 1
    report_path.write_text(payload, encoding="utf-8")

    summary = {
        "status": report["status"],
        "scope": report["scope"],
        "full_path_verified": report["full_path_verified"],
        "required_legs": len(LEG_KEYS),
        "executed_legs": len(report["executed_legs"]),
        "unverified_legs": [entry["leg"] for entry in report["unverified_legs"]],
        "failed_legs": report["failed_legs"],
        "checks": len(report["checks"]),
        "problems": len(report["problems"]),
        "report": str(report_path),
    }
    print(json.dumps(summary, ensure_ascii=False))
    if report["problems"]:
        for problem in report["problems"][:12]:
            print(" -", problem, file=sys.stderr)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
