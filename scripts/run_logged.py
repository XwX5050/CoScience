#!/usr/bin/env python3
"""Wrapper that runs a command and records a真实 JSONL log entry.

Every acceptance command in this project goes through this wrapper so that
commands, exit codes, stdout/stderr hashes and artifact hashes are produced by
the tool layer instead of being written by hand.

Usage:
    python3 scripts/run_logged.py --phase A --name backend-tests -- \
        bash -lc "cd server && uv run pytest -q"

Optional:
    --artifact path        file/dir whose hash should be recorded (repeatable)
    --env KEY=VALUE        extra environment variable for the child
    --timeout SECONDS      kill the child after N seconds (exit code 124)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import secrets
import shlex
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "artifacts" / "logs"
SNAPSHOT_DIR = ROOT / "artifacts" / "snapshots"
LOG_DIR.mkdir(parents=True, exist_ok=True)


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_path(path: pathlib.Path) -> dict:
    if path.is_file():
        return {"path": str(path.relative_to(ROOT)), "kind": "file", "sha256": sha256_file(path), "size": path.stat().st_size}
    if path.is_dir():
        entries = []
        for child in sorted(path.rglob("*")):
            if child.is_file():
                entries.append({"path": str(child.relative_to(ROOT)), "sha256": sha256_file(child), "size": child.stat().st_size})
        digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
        return {"path": str(path.relative_to(ROOT)), "kind": "dir", "sha256": digest, "file_count": len(entries)}
    return {"path": str(path), "kind": "missing", "sha256": None}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--artifact", action="append", default=[])
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--expect-exit", type=int, default=0, help="exit code that counts as success (default 0)")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    cmd = args.cmd
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("no command given")

    run_id = f"run-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}"
    stdout_path = LOG_DIR / f"{run_id}.stdout.log"
    stderr_path = LOG_DIR / f"{run_id}.stderr.log"

    env = os.environ.copy()
    env["COSCIENCE_RUN_ID"] = run_id
    for item in args.env:
        key, _, value = item.partition("=")
        env[key] = value

    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()
    timed_out = False
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=out, stderr=err, env=env, text=False)
        try:
            exit_code = proc.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            exit_code = 124
    duration_ms = int((time.monotonic() - t0) * 1000)

    artifacts = []
    for raw in args.artifact:
        source = pathlib.Path(raw) if pathlib.Path(raw).is_absolute() else ROOT / raw
        snapshot_root = SNAPSHOT_DIR / run_id
        snapshot_root.mkdir(parents=True, exist_ok=True)
        destination = snapshot_root / source.name
        if source.is_dir():
            shutil.copytree(source, destination)
        elif source.is_file():
            shutil.copy2(source, destination)
        else:
            artifacts.append({"path": str(raw), "kind": "missing", "sha256": None})
            continue
        record = hash_path(destination)
        record["path"] = str(raw)
        record["snapshot"] = str(destination.relative_to(ROOT))
        artifacts.append(record)

    record = {
        "ts": started.isoformat().replace("+00:00", "Z"),
        "run_id": run_id,
        "event_id": f"evt-{run_id}",
        "phase": args.phase,
        "name": args.name,
        "cwd": str(ROOT),
        "cmd": cmd if len(cmd) > 1 else cmd[0],
        "cmd_display": " ".join(shlex.quote(c) for c in cmd),
        "exit_code": exit_code,
        "expected_exit_code": args.expect_exit,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "stdout_path": str(stdout_path.relative_to(ROOT)),
        "stderr_path": str(stderr_path.relative_to(ROOT)),
        "stdout_sha256": sha256_file(stdout_path),
        "stderr_sha256": sha256_file(stderr_path),
        "stdout_bytes": stdout_path.stat().st_size,
        "stderr_bytes": stderr_path.stat().st_size,
        "artifacts": artifacts,
        "status": "passed" if exit_code == args.expect_exit else "failed",
    }

    with (LOG_DIR / f"{run_id}.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    with (LOG_DIR / "index.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event_id": record["event_id"], "run_id": run_id, "phase": args.phase, "name": args.name, "status": record["status"], "exit_code": exit_code, "ts": record["ts"]}, ensure_ascii=False) + "\n")

    print(json.dumps({"run_id": run_id, "status": record["status"], "exit_code": exit_code, "duration_ms": duration_ms, "stdout": record["stdout_path"], "stderr": record["stderr_path"]}, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
