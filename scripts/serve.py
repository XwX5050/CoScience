#!/usr/bin/env python3
"""Run the local sidecar (development entry point)."""

from __future__ import annotations

import argparse
import pathlib
import sys

SERVER = pathlib.Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER))

import uvicorn  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--mode", default=None, choices=["live", "mock", "replay"])
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    overrides = {}
    if args.port:
        overrides["port"] = args.port
    if args.mode:
        overrides["mode"] = args.mode
    if args.data_dir:
        overrides["data_dir"] = args.data_dir
    settings = Settings(**overrides)
    app = create_app(settings)
    uvicorn.run(app, host=args.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
