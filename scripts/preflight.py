#!/usr/bin/env python3
"""Environment pre-check: versions, capabilities and missing tooling."""

from __future__ import annotations

import json
import os
import pathlib
import platform
import shutil
import sqlite3
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import ai_runtime_binary, ai_runtime_dir, read_ai_runtime_build, sha256_file  # noqa: E402


def run(cmd: list[str]) -> dict:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return {"cmd": " ".join(cmd), "exit_code": result.returncode, "stdout": result.stdout.strip()[:2000], "stderr": result.stderr.strip()[:400]}
    except Exception as exc:  # noqa: BLE001
        return {"cmd": " ".join(cmd), "exit_code": None, "error": str(exc)[:200]}


def ai_runtime_check() -> dict:
    """Verify the compiled runtime: presence, identity and a keyless self-check."""
    directory = ai_runtime_dir(ROOT)
    binary = ai_runtime_binary(ROOT)
    build = read_ai_runtime_build(ROOT)
    problems: list[str] = []
    check = {"path": str(directory.relative_to(ROOT)), "binary": str(binary.relative_to(ROOT)) if binary.exists() else None}
    check["exists"] = binary.is_file()
    check["executable"] = bool(binary.is_file() and os.access(binary, os.X_OK))
    check["sha256"] = sha256_file(binary) if binary.is_file() else None
    check["build"] = build
    if not check["exists"]:
        problems.append(f"缺少 AI runtime 产物: {binary.relative_to(ROOT)}")
    if check["exists"] and not check["executable"]:
        problems.append("AI runtime 不可执行")
    if build is None:
        problems.append("缺少 dist-ai/coscience-ai-runtime/build.json")
    elif check["sha256"] != build.get("sha256"):
        problems.append("build.json 的 sha256 与二进制不一致")
    elif build.get("protocol_version") != 1:
        problems.append(f"protocol_version 必须为 1，实际为 {build.get('protocol_version')!r}")
    self_check: dict = {}
    if check["executable"]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "NO_PROXY": "127.0.0.1,localhost",
        }
        try:
            process = subprocess.run([str(binary), "--self-check"], capture_output=True, text=True, env=env, timeout=60)
            self_check = {
                "exit_code": process.returncode,
                "stdout": process.stdout.strip()[:500],
                "stderr": process.stderr.strip()[:500],
            }
            if process.returncode != 0:
                problems.append(f"AI runtime --self-check 退出码 {process.returncode}")
            else:
                payload = json.loads(process.stdout.strip().splitlines()[-1]) if process.stdout.strip() else {}
                self_check["payload"] = payload
                if payload.get("protocol_version") != 1:
                    problems.append("--self-check 未返回 protocol_version=1")
                if not payload.get("ok"):
                    problems.append("--self-check 未返回 ok=true")
        except Exception as exc:  # noqa: BLE001
            self_check = {"error": str(exc)[:300]}
            problems.append(f"无法执行 --self-check: {exc}")
    check["self_check"] = self_check
    check["problems"] = problems
    check["ok"] = not problems
    return check


def sqlite_fts() -> dict:
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        con.execute("INSERT INTO t VALUES ('中文检索测试')")
        long_hit = con.execute("SELECT count(*) FROM t WHERE t MATCH '中文检'").fetchone()[0]
        short_hit = con.execute("SELECT count(*) FROM t WHERE t MATCH '检索'").fetchone()[0]
        return {"fts5": True, "trigram_long_query_hits": long_hit, "trigram_short_query_hits": short_hit, "python_sqlite": sqlite3.sqlite_version}
    except sqlite3.OperationalError as exc:
        return {"fts5": False, "error": str(exc)}
    finally:
        con.close()


def main() -> int:
    ai_runtime = ai_runtime_check()
    report = {
        "os": {"platform": platform.platform(), "machine": platform.machine(), "kernel": platform.release()},
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "tools": {
            "python3": run(["python3", "--version"]),
            "uv": run(["uv", "--version"]),
            "node": run(["node", "--version"]),
            "bun": run(["bun", "--version"]),
            "corepack_pnpm": run(["corepack", "pnpm", "--version"]),
            "cargo": run(["cargo", "--version"]),
            "rustc": run(["rustc", "--version"]),
            "sqlite3": run(["sqlite3", "--version"]),
            "tauri_cli": run(["cargo", "tauri", "--version"]),
        },
        "ai_runtime": ai_runtime,
        "sqlite": sqlite_fts(),
        "disk": {"free_bytes": shutil.disk_usage(ROOT).free, "writable": os.access(ROOT, os.W_OK)},
        "node_modules_installed": (ROOT / "apps/web/node_modules").exists(),
        "python_venv": (ROOT / "server/.venv").exists(),
        "network": run(["curl", "-sS", "-m", "8", "-o", "/dev/null", "-w", "%{http_code}", "https://registry.npmjs.org/"]),
        "playwright_browsers": sorted(p.name for p in (pathlib.Path.home() / "Library/Caches/ms-playwright").glob("*")) if (pathlib.Path.home() / "Library/Caches/ms-playwright").exists() else [],
    }
    out = ROOT / "artifacts" / "preflight.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "written": str(out.relative_to(ROOT)),
                "fts5": report["sqlite"].get("fts5"),
                "tauri": report["tools"]["tauri_cli"].get("exit_code"),
                "ai_runtime": ai_runtime["ok"],
                "ai_runtime_sha256": ai_runtime.get("sha256"),
                "ai_runtime_problems": ai_runtime["problems"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if ai_runtime["ok"] else (1 if "--require-ai-runtime" in sys.argv[1:] else 0)


if __name__ == "__main__":
    raise SystemExit(main())
