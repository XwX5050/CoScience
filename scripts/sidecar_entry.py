#!/usr/bin/env python3
"""Entry point used by the packaged sidecar binary (PyInstaller)."""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
from multiprocessing import freeze_support

ROOT = pathlib.Path(__file__).resolve().parents[1]
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(ROOT / "server"))

if "MINERU_HOME" not in os.environ:
    resource_root = pathlib.Path(getattr(sys, "_MEIPASS", ROOT / "server"))
    os.environ["MINERU_HOME"] = str(resource_root / "runtime" / "models" / "mineru")
os.environ.setdefault("MINERU_MODEL_SOURCE", "local")
os.environ.setdefault("MINERU_TELEMETRY_DISABLED", "1")

import uvicorn  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("COSCIENCE_PORT", "8765")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--mode", default=os.environ.get("COSCIENCE_MODE", "mock"), choices=["mock", "replay", "live"])
    parser.add_argument("--data-dir", default=os.environ.get("COSCIENCE_DATA_DIR"))
    args = parser.parse_args()
    overrides: dict[str, object] = {"port": args.port, "mode": args.mode}
    if args.data_dir:
        overrides["data_dir"] = pathlib.Path(args.data_dir).expanduser()
    elif getattr(sys, "frozen", False):
        overrides["data_dir"] = pathlib.Path.home() / "Library/Application Support/CoScience"
    settings = Settings(**overrides)  # type: ignore[arg-type]
    uvicorn.run(create_app(settings), host=args.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    freeze_support()
    main()
