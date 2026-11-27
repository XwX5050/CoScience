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


def run(cmd: list[str]) -> dict:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return {"cmd": " ".join(cmd), "exit_code": result.returncode, "stdout": result.stdout.strip()[:2000], "stderr": result.stderr.strip()[:400]}
    except Exception as exc:  # noqa: BLE001
        return {"cmd": " ".join(cmd), "exit_code": None, "error": str(exc)[:200]}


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
    report = {
        "os": {"platform": platform.platform(), "machine": platform.machine(), "kernel": platform.release()},
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "tools": {
            "python3": run(["python3", "--version"]),
            "uv": run(["uv", "--version"]),
            "node": run(["node", "--version"]),
            "corepack_pnpm": run(["corepack", "pnpm", "--version"]),
            "cargo": run(["cargo", "--version"]),
            "rustc": run(["rustc", "--version"]),
            "sqlite3": run(["sqlite3", "--version"]),
            "tauri_cli": run(["cargo", "tauri", "--version"]),
        },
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
    print(json.dumps({"written": str(out.relative_to(ROOT)), "fts5": report["sqlite"].get("fts5"), "tauri": report["tools"]["tauri_cli"].get("exit_code")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
