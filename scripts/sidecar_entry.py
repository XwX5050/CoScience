#!/usr/bin/env python3
"""Entry point used by the packaged sidecar binary (PyInstaller)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from multiprocessing import freeze_support

ROOT = pathlib.Path(__file__).resolve().parents[1]
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(ROOT / "server"))

from app.runtime_models import (  # noqa: E402
    configure_mineru_env,
    default_models_dir,
    default_user_data_dir,
    download_models,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="CoScience backend sidecar & model manager")
    parser.add_argument("--port", type=int, default=int(os.environ.get("COSCIENCE_PORT", "8765")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--mode", default=os.environ.get("COSCIENCE_MODE", "mock"), choices=["mock", "replay", "live"])
    parser.add_argument("--data-dir", default=os.environ.get("COSCIENCE_DATA_DIR"))
    parser.add_argument(
        "--download-models",
        action="store_true",
        help="Download MinerU and embedding models via China mirrors (or global) and exit",
    )
    parser.add_argument("--models-dir", default=os.environ.get("COSCIENCE_MODELS_DIR"))
    parser.add_argument("--mirror", default="cn", choices=["cn", "global"])
    parser.add_argument("--skip-embedding", action="store_true")
    parser.add_argument("--skip-mineru", action="store_true")
    args = parser.parse_args()

    resolved_data_dir: pathlib.Path | None = None
    if args.data_dir:
        resolved_data_dir = pathlib.Path(args.data_dir).expanduser()
    elif getattr(sys, "frozen", False):
        resolved_data_dir = default_user_data_dir()

    if args.download_models:
        target_dir = (
            pathlib.Path(args.models_dir).expanduser()
            if args.models_dir
            else default_models_dir(resolved_data_dir)
        )
        try:
            manifest = download_models(
                target_dir,
                mirror=args.mirror,
                skip_embedding=args.skip_embedding,
                skip_mineru=args.skip_mineru,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"模型下载失败：{exc}", file=sys.stderr, flush=True)
            raise SystemExit(1) from exc
        print(json.dumps(manifest, ensure_ascii=False), flush=True)
        return

    configure_mineru_env(resolved_data_dir)

    import uvicorn

    from app.config import Settings
    from app.main import create_app

    overrides: dict[str, object] = {"port": args.port, "mode": args.mode}
    if resolved_data_dir is not None:
        overrides["data_dir"] = resolved_data_dir
    settings = Settings(**overrides)  # type: ignore[arg-type]
    uvicorn.run(create_app(settings), host=args.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    freeze_support()
    main()
