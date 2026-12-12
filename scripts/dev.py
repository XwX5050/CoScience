#!/usr/bin/env python3
"""Start the local sidecar and the Vite dev server together.

The sidecar writes its handshake file first; Vite reads it to inject the
X-CoScience-Token header on proxied /api requests. Ctrl+C stops both.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import signal
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
PYTHON = ROOT / "server" / ".venv" / "bin" / "python"


DEV_MODES = ("mock", "replay")
SECRET_ENV = ("COSCIENCE_LLM_API_KEY", "COSCIENCE_LLM_HEADERS")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("COSCIENCE_PORT", "8765")))
    parser.add_argument("--mode", default=os.environ.get("COSCIENCE_MODE", "mock"), choices=["mock", "replay", "live"])
    parser.add_argument("--data-dir", default=os.environ.get("COSCIENCE_DATA_DIR", ".coscience"))
    args = parser.parse_args()

    if args.mode == "live":
        print(
            "dev.py 不启动 live 模式：真实模型由桌面 Tauri 壳负责（钥匙串、AI runtime 与配置注入）。\n"
            "请运行桌面应用，或使用 --mode mock/replay 开发。",
            file=sys.stderr,
        )
        return 2

    python = str(PYTHON) if PYTHON.exists() else sys.executable
    env = os.environ.copy()
    # mock/replay 走 FakeAiRuntimeClient；开发脚本永不读取、传递或打印 provider key。
    for name in SECRET_ENV:
        env.pop(name, None)
    env.update({"COSCIENCE_PORT": str(args.port), "COSCIENCE_MODE": args.mode, "COSCIENCE_DATA_DIR": args.data_dir})
    handshake = str((ROOT / args.data_dir / "runtime" / "handshake.json").resolve())
    env["COSCIENCE_HANDSHAKE"] = handshake

    if not (ROOT / "apps/web/node_modules").exists():
        print("installing web dependencies…")
        subprocess.run(["corepack", "pnpm", "install"], cwd=ROOT, check=True)

    sidecar = subprocess.Popen(
        [python, str(ROOT / "scripts/serve.py"), "--port", str(args.port), "--mode", args.mode, "--data-dir", args.data_dir],
        cwd=ROOT,
        env=env,
    )
    deadline = time.time() + 60
    while time.time() < deadline and not pathlib.Path(handshake).exists():
        if sidecar.poll() is not None:
            print("sidecar exited early", file=sys.stderr)
            return 1
        time.sleep(0.2)
    if not pathlib.Path(handshake).exists():
        print("sidecar handshake not ready", file=sys.stderr)
        sidecar.terminate()
        return 1

    vite = subprocess.Popen(["corepack", "pnpm", "--dir", "apps/web", "dev"], cwd=ROOT, env=env)
    print(f"\n  CoScience dev ready → http://localhost:5173  (sidecar 127.0.0.1:{args.port}, mode={args.mode})")
    print("  AI runtime: 不启动（mock/replay 使用 Fake）；live 请使用桌面应用。\n")

    def shutdown(*_: object) -> None:
        for process in (vite, sidecar):
            if process.poll() is None:
                process.terminate()
        for process in (vite, sidecar):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        return vite.wait()
    finally:
        shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
