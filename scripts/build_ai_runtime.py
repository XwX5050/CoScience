#!/usr/bin/env python3
"""Build the self-contained AI runtime with Bun and record its identity.

Steps (design §11.1):

1. install the workspace dependencies from the lockfile;
2. typecheck and run the Bun contract tests;
3. ``bun build`` the TypeScript entry point;
4. ``bun build --compile`` a single executable for the target platform;
5. ``--self-check`` the produced binary (no network, no key);
6. write ``build.json`` next to the binary with version/protocol/toolchain/sha.

The artifact directory is consumed as a whole by ``tauri.conf.json`` and by
``scripts/provenance.py``; the binary is the only thing the desktop runs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import (  # noqa: E402
    AI_RUNTIME_DIR,
    AI_RUNTIME_GLOBS,
    compute_fingerprint,
    sha256_file,
)

RUNTIME_APP = ROOT / "apps" / "ai-runtime"
PINNED_BUN_VERSION = "1.3.14"

TARGETS = {
    ("darwin", "arm64"): "bun-darwin-arm64",
    ("darwin", "x86_64"): "bun-darwin-x64-baseline",
    ("win32", "amd64"): "bun-windows-x64-baseline",
    ("win32", "arm64"): "bun-windows-arm64",
    ("linux", "x86_64"): "bun-linux-x64-baseline",
    ("linux", "arm64"): "bun-linux-arm64",
}


class BuildError(RuntimeError):
    pass


def run(cmd: list[str], *, cwd: pathlib.Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    resolved_cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    print(f"$ {' '.join(resolved_cmd)}", flush=True)
    process = subprocess.run(resolved_cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if process.stdout.strip():
        print(process.stdout.rstrip(), flush=True)
    if process.returncode != 0:
        if process.stderr.strip():
            print(process.stderr.rstrip(), file=sys.stderr, flush=True)
        raise BuildError(f"命令失败（exit {process.returncode}）：{' '.join(cmd)}")
    return process


def target_for_platform(system: str = sys.platform, machine: str | None = None) -> str:
    machine = (machine or platform.machine()).lower()
    key = (system.lower(), machine)
    target = TARGETS.get(key)
    if target is None:
        supported = ", ".join(f"{os_name}/{arch}" for os_name, arch in sorted(TARGETS))
        raise BuildError(f"不支持的构建平台 {system}/{machine}；支持：{supported}")
    return target


def artifact_name(target: str) -> str:
    return "coscience-ai-runtime.exe" if "windows" in target else "coscience-ai-runtime"


def read_runtime_metadata(app_dir: pathlib.Path = RUNTIME_APP) -> dict:
    types = (app_dir / "src/types.ts").read_text(encoding="utf-8")
    version_match = re.search(r'RUNTIME_VERSION\s*=\s*"([^"]+)"', types)
    protocol_match = re.search(r"PROTOCOL_VERSION\s*=\s*(\d+)", types)
    if not version_match or not protocol_match:
        raise BuildError("apps/ai-runtime/src/types.ts 缺少 RUNTIME_VERSION / PROTOCOL_VERSION")
    package = json.loads((app_dir / "package.json").read_text(encoding="utf-8"))
    dependencies = package.get("dependencies", {})
    return {
        "runtime_version": version_match.group(1),
        "protocol_version": int(protocol_match.group(1)),
        "pi_versions": {
            "pi_ai": dependencies.get("@earendil-works/pi-ai"),
            "pi_agent_core": dependencies.get("@earendil-works/pi-agent-core"),
        },
    }


def bun_version() -> str:
    if shutil.which("bun") is None:
        raise BuildError("缺少 bun；AI runtime 必须用 Bun 1.3.14 编译")
    result = run(["bun", "--version"])
    return result.stdout.strip()


def self_check(binary: pathlib.Path) -> dict:
    if sys.platform == "win32":
        env = {
            name: os.environ[name]
            for name in (
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "PATHEXT",
            )
            if name in os.environ
        }
        env.setdefault("HOME", env.get("USERPROFILE", str(binary.parent)))
        env["NO_PROXY"] = "127.0.0.1,localhost"
    else:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "NO_PROXY": "127.0.0.1,localhost",
        }
    for name in list(env):
        if name.startswith("COSCIENCE_"):
            env.pop(name)
    try:
        process = subprocess.run([str(binary), "--self-check"], capture_output=True, text=True, env=env, timeout=60)
    except OSError as error:
        return {"ran": False, "ok": None, "reason": f"当前平台无法执行交叉编译产物: {error}"}
    if process.returncode != 0:
        return {
            "ran": True,
            "ok": False,
            "exit_code": process.returncode,
            "stdout": process.stdout.strip()[:2000],
            "stderr": process.stderr.strip()[:2000],
        }
    payload: dict = {}
    line = process.stdout.strip().splitlines()[-1] if process.stdout.strip() else ""
    try:
        payload = json.loads(line)
    except ValueError:
        payload = {}
    return {"ran": True, "ok": True, "exit_code": 0, **payload}


def build(
    *,
    target: str | None,
    output_dir: pathlib.Path,
    skip_install: bool,
    skip_typecheck: bool,
    skip_tests: bool,
    skip_self_check: bool,
) -> dict:
    if not (RUNTIME_APP / "src/main.ts").is_file():
        raise BuildError(f"缺少 AI runtime 源码: {RUNTIME_APP / 'src/main.ts'}")
    resolved_target = target or target_for_platform()
    metadata = read_runtime_metadata()
    bun = bun_version()
    if bun != PINNED_BUN_VERSION:
        print(f"警告：Bun {bun} 与固定版本 {PINNED_BUN_VERSION} 不一致（设计 §3.3）", file=sys.stderr, flush=True)

    if not skip_install:
        run(["corepack", "pnpm", "--dir", "apps/ai-runtime", "install", "--frozen-lockfile"])
    if not skip_typecheck:
        run(["corepack", "pnpm", "--dir", "apps/ai-runtime", "typecheck"])
    if not skip_tests:
        run(["corepack", "pnpm", "--dir", "apps/ai-runtime", "test"])
    run(["corepack", "pnpm", "--dir", "apps/ai-runtime", "build"])

    bundle = RUNTIME_APP / "dist" / "main.js"
    if not bundle.is_file():
        raise BuildError(f"bun build 未生成 {bundle}")

    output_dir.mkdir(parents=True, exist_ok=True)
    binary = output_dir / artifact_name(resolved_target)
    # A failed rebuild must not leave the previous manifest paired with a new
    # binary; provenance fails closed on a missing build.json.
    (output_dir / "build.json").unlink(missing_ok=True)
    if binary.exists():
        binary.unlink()
    compile_cmd = [
        "bun",
        "build",
        "--compile",
        "--no-compile-autoload-bunfig",
        "--no-compile-autoload-dotenv",
        "--compile-autoload-package-json",
    ]
    # Native Windows builds embed the installed bun.exe directly; passing
    # --target=bun-windows-x64-baseline on Bun 1.3.14 triggers an external
    # baseline download/extraction failure.
    if target is not None or sys.platform != "win32":
        compile_cmd.append(f"--target={resolved_target}")
    compile_cmd.extend([str(bundle), "--outfile", str(binary)])
    run(compile_cmd)
    if not binary.is_file():
        raise BuildError(f"bun build --compile 未生成 {binary}")

    check = {"ran": False, "ok": None, "reason": "已通过 --no-self-check 跳过"}
    if not skip_self_check:
        check = self_check(binary)
        if check.get("ok") is False:
            raise BuildError(f"AI runtime --self-check 失败: {check}")

    fingerprint = compute_fingerprint(ROOT, AI_RUNTIME_GLOBS)
    build_record = {
        "schema_version": 1,
        "runtime_version": metadata["runtime_version"],
        "protocol_version": metadata["protocol_version"],
        "pi_versions": metadata["pi_versions"],
        "bun_version": bun,
        "target": resolved_target,
        "host": f"{sys.platform}-{platform.machine().lower()}",
        "artifact": binary.name,
        "sha256": sha256_file(binary),
        "size_bytes": binary.stat().st_size,
        "source_fingerprint": fingerprint["fingerprint"],
        "source_file_count": fingerprint["file_count"],
        "built_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "self_check": check,
    }
    (output_dir / "build.json").write_text(json.dumps(build_record, ensure_ascii=False, indent=2), encoding="utf-8")
    return build_record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the self-contained Bun AI runtime")
    parser.add_argument("--target", help="Bun compile target (default: derive from the host)")
    parser.add_argument("--output-dir", default=str(ROOT / AI_RUNTIME_DIR))
    parser.add_argument("--skip-install", action="store_true")
    parser.add_argument("--skip-typecheck", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--no-self-check", action="store_true")
    args = parser.parse_args(argv)
    try:
        record = build(
            target=args.target,
            output_dir=pathlib.Path(args.output_dir),
            skip_install=args.skip_install,
            skip_typecheck=args.skip_typecheck,
            skip_tests=args.skip_tests,
            skip_self_check=args.no_self_check,
        )
    except BuildError as error:
        print(f"AI runtime 构建失败：{error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "artifact": record["artifact"],
                "target": record["target"],
                "version": record["runtime_version"],
                "protocol_version": record["protocol_version"],
                "sha256": record["sha256"],
                "size_bytes": record["size_bytes"],
                "self_check": record["self_check"].get("ok"),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
