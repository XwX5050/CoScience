#!/usr/bin/env python3
"""Verify log integrity, artifact hashes, manifest references and secret canaries."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from security_canary import report_summary  # noqa: E402

LOGS = ROOT / "artifacts" / "logs"
CANARY_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{12,}"),
    re.compile(r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)coscience_llm_api_key\s*=\s*[^\s\"']{8,}"),
]
AI_RUNTIME_PHASES = ("ai-runtime-typecheck", "ai-runtime-tests", "ai-runtime-build", "ai-runtime-smoke")
SKIP_FILES = {".DS_Store"}


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_dir(path: pathlib.Path) -> str:
    entries = []
    for child in sorted(path.rglob("*")):
        if child.is_file():
            entries.append({"path": str(child.relative_to(ROOT)), "sha256": sha256_file(child), "size": child.stat().st_size})
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def scan_text(path: pathlib.Path) -> list[str]:
    hits = []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return hits
    for pattern in CANARY_PATTERNS:
        for match in pattern.finditer(text):
            hits.append(f"{path.relative_to(ROOT)} → {match.group(0)[:6]}…（已截断）")
    return hits


def security_canary_result(canary: dict | None) -> tuple[dict, list[str]]:
    """Fail-closed canary view; a partial/missing report is a problem."""
    summary = report_summary(canary)
    problems: list[str] = []
    if not summary["full_path_verified"]:
        problems.append(
            "security canary 未证明全路径通过: "
            f"status={summary['status']} scope={summary['scope']} "
            f"failed={summary['failed_legs']} unverified={summary['unverified_legs']}"
        )
    return summary, problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="artifacts/manifest.json")
    parser.add_argument("--require-ai-runtime", action="store_true", help="要求 ai-runtime-* 四个阶段都已记录并通过")
    args = parser.parse_args()
    problems: list[str] = []
    checks = 0

    records = []
    for path in sorted(LOGS.glob("run-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                records.append(record)
                checks += 1
                for key in ("stdout", "stderr"):
                    target = ROOT / record[f"{key}_path"]
                    if not target.exists():
                        problems.append(f"缺少 {key} 日志: {target}")
                    elif sha256_file(target) != record[f"{key}_sha256"]:
                        problems.append(f"{key} 日志哈希不匹配（疑似被修改）: {target}")
                expected = record.get("expected_exit_code", 0)
                if (record["status"] == "passed") != (record["exit_code"] == expected):
                    problems.append(f"状态与退出码不一致: {record['run_id']}")

    # Only the latest run of each phase counts: an earlier failed attempt that a
    # later run superseded must not keep failing the acceptance log forever.
    latest_ai: dict[str, dict] = {}
    for record in records:
        name = record.get("name")
        if name in AI_RUNTIME_PHASES:
            latest_ai[name] = record
    observed_phases = set(latest_ai)
    missing_phases = [phase for phase in AI_RUNTIME_PHASES if phase not in latest_ai]
    failed_phases = [name for name, record in latest_ai.items() if record.get("status") != "passed"]
    if args.require_ai_runtime and missing_phases:
        problems.append(f"缺少 AI runtime 验收阶段: {', '.join(missing_phases)}")
    if failed_phases:
        problems.append(f"AI runtime 阶段未通过: {', '.join(sorted(set(failed_phases)))}")

    build_path = ROOT / "dist-ai" / "coscience-ai-runtime" / "build.json"
    if build_path.exists():
        build = json.loads(build_path.read_text(encoding="utf-8"))
        if build.get("protocol_version") != 1:
            problems.append("AI runtime build.json 的 protocol_version 不是 1")
        latest_build = latest_ai.get("ai-runtime-build")
        if latest_build:
            stdout_path = ROOT / latest_build["stdout_path"]
            if stdout_path.exists():
                text = stdout_path.read_text(encoding="utf-8", errors="ignore")
                recorded = [build.get("sha256"), build.get("unsigned_sha256")]
                if not any(sha and sha in text for sha in recorded):
                    problems.append("ai-runtime-build 日志没有记录 build.json 中的二进制 sha256")
    elif args.require_ai_runtime:
        problems.append("缺少 dist-ai/coscience-ai-runtime/build.json")

    manifest_path = ROOT / args.manifest
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
    if manifest is None:
        problems.append("manifest 不存在；请先运行 scripts/manifest.py")
    else:
        if manifest.get("status") != "passed":
            problems.append(f"manifest 状态不是 passed: {manifest.get('status')}")
        for item in manifest.get("items", []):
            checks += 1
            expected = item.get("expected_exit_code", 0)
            if item["status"] == "passed" and item["exit_code"] != expected:
                problems.append(f"manifest 把非预期退出码写成通过: {item['run_id']}")
            if item["status"] != "passed" and item["exit_code"] == expected and not item.get("baseline_failure"):
                problems.append(f"manifest 把符合预期的命令写成失败: {item['run_id']}")
            for artifact in item.get("artifacts", []):
                checks += 1
                snapshot = artifact.get("snapshot")
                if not snapshot:
                    continue
                snap_path = ROOT / snapshot
                if not snap_path.exists():
                    problems.append(f"缺少产物快照: {snapshot}")
                else:
                    actual = hash_dir(snap_path) if snap_path.is_dir() else sha256_file(snap_path)
                    if actual != artifact.get("sha256"):
                        problems.append(f"产物快照哈希不匹配（疑似被修改）: {snapshot}")

    # Canary scan: logs, exports, project artifacts, database text columns.
    scan_roots = [LOGS, ROOT / "artifacts"]
    data_dir = ROOT / ".coscience"
    for extra in (data_dir / "logs", data_dir / "runtime"):
        if extra.exists():
            scan_roots.append(extra)
    for root in scan_roots:
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in {".log", ".jsonl", ".json", ".md", ".csv"} and path.name not in SKIP_FILES:
                problems.extend(scan_text(path))
    for db_path in ROOT.glob("*/*.sqlite3"):
        try:
            con = sqlite3.connect(db_path)
            for table, column in (("model_calls", "request_hash"), ("settings", "value_json")):
                rows = con.execute(f"select {column} from {table}").fetchall()
                for (value,) in rows:
                    for pattern in CANARY_PATTERNS:
                        if value and pattern.search(str(value)):
                            problems.append(f"数据库中疑似密钥: {db_path.name}.{table}")
            con.close()
        except sqlite3.Error:
            continue

    canary_path = ROOT / "artifacts" / "security-canary.json"
    canary = None
    if canary_path.exists():
        try:
            canary = json.loads(canary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            problems.append(f"security-canary.json 无法解析: {error}")
    canary_result, canary_problems = security_canary_result(canary)
    problems.extend(canary_problems)
    total_logs = len(list(LOGS.glob("run-*.jsonl")))
    result = {
        "logs": total_logs,
        "records": len(records),
        "checks": checks,
        "canary_hits": len(problems),
        "ai_runtime_phases": {
            "expected": list(AI_RUNTIME_PHASES),
            "observed": sorted(phase for phase in observed_phases if phase in AI_RUNTIME_PHASES),
            "missing": missing_phases,
            "failed": sorted(set(failed_phases)),
        },
        "security_canary": canary_result,
        "status": "passed" if not problems else "failed",
        "problems": problems[:40],
        "real_model_verified": False,
    }
    out = ROOT / "artifacts" / "log-verification.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": result["status"], "logs": total_logs, "checks": checks, "problems": len(problems)}, ensure_ascii=False))
    if problems:
        for problem in problems[:10]:
            print(" -", problem, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
