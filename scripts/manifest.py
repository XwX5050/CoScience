#!/usr/bin/env python3
"""Build artifacts/manifest.json from raw JSONL run logs (never hand-written)."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOGS = ROOT / "artifacts" / "logs"

MILESTONES = {
    "preflight": ("A", "环境预检（版本 / FTS5 / 网络 / 工具链）"),
    "backend-lint": ("A", "后端静态检查"),
    "backend-tests": ("A-D", "后端单元 + 集成测试（错误路径、故障注入、恢复）"),
    "web-unit": ("A", "前端单元测试（IME、矩阵筛选、引用校验）"),
    "web-build": ("A", "前端类型检查与生产构建"),
    "web-e2e": ("A-E", "真实 sidecar 浏览器 E2E"),
    "benchmark-mock": ("C", "六篇 Mock 基准（合成语料，非现场验收）"),
    "openapi": ("A", "OpenAPI 契约生成"),
    "ai-runtime-typecheck": ("E", "AI runtime TypeScript 类型检查"),
    "ai-runtime-tests": ("E", "AI runtime Bun 协议/契约测试"),
    "ai-runtime-build": ("E", "Bun 编译自包含 coscience-ai-runtime"),
    "ai-runtime-smoke": ("E", "AI runtime --self-check 与 loopback smoke"),
    "tauri-check": ("E", "Tauri 2 桌面壳编译检查"),
    "cargo-check": ("R2", "Tauri 2 桌面壳编译检查（第二轮）"),
    "sidecar-package": ("E", "sidecar onedir 打包（PyInstaller）"),
    "bundle-verify": ("E", "macOS .app 打包与内置 sidecar 就绪验证"),
    "security-canary": ("E", "key/header canary 全链路扫描"),
    "verify-logs": ("E", "日志、哈希与密钥 canary 校验"),
    "cargo-test": ("R2", "Tauri 壳单元测试（端口占用 / 就绪探测）"),
    "benchmark-live-guard": ("R2", "live 基准安全闸门（Mock 端点必须拒绝）"),
    "retrieval-acceptance": ("R7", "真实开放论文检索命中（Mock 查询重写）"),
    "retrieval-acceptance-vector": ("R7", "可选向量增强检索命中"),
    "desktop-qa": ("R7", "真实 .app WKWebView PDF 渲染与解析自动刷新"),
    "regression-tests-initial": ("R2", "回归测试初始失败基线（各补丁轮先失败后修复）"),
}


def security_canary_record() -> dict | None:
    """The executed canary scope, never presented as the full §4.5 path."""
    path = ROOT / "artifacts" / "security-canary.json"
    if not path.exists():
        return None
    report = json.loads(path.read_text(encoding="utf-8"))
    return {
        "status": report.get("status"),
        "scope": report.get("scope", "partial"),
        "full_path_verified": False,
        "executed_legs": report.get("executed_legs", []),
        "unverified_legs": report.get("unverified_legs", []),
        "source": "artifacts/security-canary.json",
    }


def ai_runtime_record() -> dict | None:
    """Runtime identity derived from the build record, never hand-written."""
    provenance_path = ROOT / "artifacts" / "build-provenance.json"
    if provenance_path.exists():
        try:
            runtime = json.loads(provenance_path.read_text(encoding="utf-8")).get("ai_runtime")
        except json.JSONDecodeError:
            runtime = None
        if runtime:
            return {
                "version": runtime.get("version"),
                "protocol_version": runtime.get("protocol_version"),
                "target": runtime.get("target"),
                "bun_version": runtime.get("bun_version"),
                "pi_versions": runtime.get("pi_versions"),
                "sha256": runtime.get("sha256"),
                "binary_sha256": runtime.get("binary_sha256"),
                "source_fingerprint": runtime.get("source", {}).get("fingerprint"),
                "self_check": runtime.get("self_check"),
                "unsigned_sha256": runtime.get("unsigned_sha256") or (runtime.get("build") or {}).get("unsigned_sha256"),
                "signing": runtime.get("signing") or (runtime.get("build") or {}).get("signing"),
                "source": "artifacts/build-provenance.json",
            }
    build_path = ROOT / "dist-ai" / "coscience-ai-runtime" / "build.json"
    if not build_path.exists():
        return None
    build = json.loads(build_path.read_text(encoding="utf-8"))
    return {
        "version": build.get("runtime_version"),
        "protocol_version": build.get("protocol_version"),
        "target": build.get("target"),
        "bun_version": build.get("bun_version"),
        "pi_versions": build.get("pi_versions"),
        "sha256": None,
        "binary_sha256": build.get("sha256"),
        "source_fingerprint": build.get("source_fingerprint"),
        "self_check": build.get("self_check"),
        "unsigned_sha256": build.get("unsigned_sha256"),
        "signing": build.get("signing"),
        "source": "dist-ai/coscience-ai-runtime/build.json",
    }


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_records() -> list[dict]:
    records = []
    for path in sorted(LOGS.glob("run-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="artifacts/manifest.json")
    args = parser.parse_args()
    records = load_records()

    items = []
    for record in records:
        key = record.get("name", "")
        default_phase, label = MILESTONES.get(key, (record.get("phase", "?"), key))
        phase = record.get("phase") or default_phase
        artifacts = []
        for artifact in record.get("artifacts", []):
            snapshot = artifact.get("snapshot")
            current = None
            if snapshot:
                snap_path = ROOT / snapshot
                current = sha256_file(snap_path) if snap_path.is_file() else None
            artifacts.append({**artifact, "snapshot_sha256": current, "hash_matches": current == artifact.get("sha256")})
        baseline = key == "regression-tests-initial" or (
            key.endswith("-initial") and record.get("status") != "passed" and record.get("expected_exit_code") not in (None, 0)
        )
        items.append(
            {
                "milestone": key,
                "baseline_failure": baseline,
                "label": label,
                "phase": phase,
                "name": record.get("name"),
                "command": record.get("cmd_display"),
                "exit_code": record.get("exit_code"),
                "expected_exit_code": record.get("expected_exit_code", 0),
                "status": record.get("status"),
                "duration_ms": record.get("duration_ms"),
                "event_id": record.get("event_id"),
                "run_id": record.get("run_id"),
                "ts": record.get("ts"),
                "stdout_sha256": record.get("stdout_sha256"),
                "stderr_sha256": record.get("stderr_sha256"),
                "artifacts": artifacts,
            }
        )

    latest: dict[str, dict] = {}
    for item in items:
        latest[item["milestone"]] = item

    canary = security_canary_record()
    if canary and "security-canary" in latest:
        latest["security-canary"]["scope"] = canary["scope"]
        latest["security-canary"]["full_path_verified"] = False
        latest["security-canary"]["unverified_legs"] = [entry.get("leg") for entry in canary["unverified_legs"]]

    if latest.get("benchmark-live-guard", {}).get("status") == "passed":
        # The earlier guard run (before --expect-exit existed) is superseded by
        # the same gate executed with an expected exit code of 2.
        latest.pop("benchmark-live-refusal", None)
        items = [item for item in items if item["milestone"] != "benchmark-live-refusal"]

    missing = [key for key in MILESTONES if key not in latest]
    failed = [key for key, item in latest.items() if item["status"] != "passed" and not item.get("baseline_failure")]
    baseline = [key for key, item in latest.items() if item["status"] != "passed" and item.get("baseline_failure")]
    unverified = [key for key in ("benchmark-mock",) if latest.get(key, {}).get("status") == "passed"]
    runtime = ai_runtime_record()

    manifest = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "generator": "scripts/manifest.py",
        "source": "artifacts/logs/run-*.jsonl",
        "log_count": len(records),
        "items": items,
        "ai_runtime": runtime,
        "security_canary": canary,
        "summary": {
            "milestones_expected": sorted(MILESTONES),
            "milestones_observed": sorted(latest),
            "missing": missing,
            "failed": failed,
            "baseline_failures": baseline,
            "ai_runtime_verified": bool(runtime and (runtime.get("self_check") or {}).get("ok")),
            "security_canary_scope": (canary or {}).get("scope", "unverified"),
            "security_canary_full_path_verified": False,
            "security_canary_unverified_legs": [entry.get("leg") for entry in (canary or {}).get("unverified_legs", [])],
            "real_model_verified": False,
            "performance_acceptance": "unverified",
            "note": "状态完全来自原始 JSONL 日志的 exit_code；未运行或失败的里程碑不会被写成通过。真实模型与真实论文现场验收仍为 unverified。",
        },
    }
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"manifest": str(out.relative_to(ROOT)), "items": len(items), "missing": missing, "failed": failed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
