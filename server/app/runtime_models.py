"""Cross-platform runtime paths and China-mirror model downloader.

macOS bundles local models under ``_MEIPASS/runtime/models``. On Windows, the
NSIS installer stays slim and downloads MinerU (via ModelScope) and
``BAAI/bge-small-zh-v1.5`` (via ``hf-mirror.com``) into
``%LOCALAPPDATA%\\CoScience\\models`` during installation, with runtime
resolution and fallback if the install-time download was skipped.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
from typing import Any

from .config import REPO_ROOT

DEFAULT_HF_MIRROR = "https://hf-mirror.com"
EMBEDDING_MODEL_NAME = "BAAI/bge-small-zh-v1.5"


def default_user_data_dir() -> pathlib.Path:
    """Default per-user writable data directory matching Tauri's app_data_dir."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(pathlib.Path.home() / "AppData" / "Roaming")
        return pathlib.Path(base) / "com.coscience.local"
    if sys.platform == "darwin":
        return pathlib.Path.home() / "Library" / "Application Support" / "CoScience"
    base = os.environ.get("XDG_DATA_HOME") or str(pathlib.Path.home() / ".local" / "share")
    return pathlib.Path(base) / "CoScience"


def default_models_dir(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Default install-time / writable directory holding local AI models."""
    if sys.platform == "win32":
        local_base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
        return pathlib.Path(local_base) / "CoScience" / "models"
    base_data = data_dir or default_user_data_dir()
    return base_data / "models"


def _dir_has_files(path: pathlib.Path | None) -> bool:
    if path is None or not path.is_dir():
        return False
    return any(child.is_file() and child.name != ".DS_Store" for child in path.rglob("*"))


def _candidate_model_roots(data_dir: pathlib.Path | None = None) -> list[pathlib.Path]:
    candidates: list[pathlib.Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(pathlib.Path(meipass) / "runtime" / "models")
    if data_dir is not None:
        candidates.append(pathlib.Path(data_dir) / "models")
    candidates.append(default_models_dir(data_dir))
    if getattr(sys, "frozen", False):
        candidates.append(pathlib.Path(sys.executable).resolve().parent / "models")
    candidates.append(REPO_ROOT / "server" / "runtime" / "models")

    deduped: list[pathlib.Path] = []
    seen: set[str] = set()
    for item in candidates:
        key = str(item)
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


def resolve_models_dir(
    data_dir: pathlib.Path | None = None,
    explicit: str | pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Resolve the effective local embedding/model root without ignoring empty stubs."""
    if explicit:
        return pathlib.Path(explicit).expanduser()
    env_override = (os.environ.get("COSCIENCE_MODELS_DIR") or "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    for candidate in _candidate_model_roots(data_dir):
        if _dir_has_files(candidate):
            return candidate
    return None


def resolve_mineru_home(data_dir: pathlib.Path | None = None) -> tuple[pathlib.Path, bool]:
    """Return ``(mineru_home, has_local_models)`` honoring explicit env overrides."""
    explicit = (os.environ.get("MINERU_HOME") or "").strip()
    if explicit:
        path = pathlib.Path(explicit).expanduser()
        return path, _dir_has_files(path)

    for root in _candidate_model_roots(data_dir):
        mineru_dir = root / "mineru"
        if _dir_has_files(mineru_dir):
            return mineru_dir, True

    if sys.platform == "win32":
        return default_models_dir(data_dir) / "mineru", False
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return pathlib.Path(meipass) / "runtime" / "models" / "mineru", False
    return REPO_ROOT / "server" / "runtime" / "models" / "mineru", False


def configure_mineru_env(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Configure MinerU env vars cleanly for bundled macOS vs install-time Windows."""
    explicit_home = bool((os.environ.get("MINERU_HOME") or "").strip())
    mineru_home, has_local = resolve_mineru_home(data_dir)
    os.environ.setdefault("MINERU_HOME", str(mineru_home))
    os.environ.setdefault("MINERU_TELEMETRY_DISABLED", "1")
    if sys.platform == "win32" and not has_local and not explicit_home:
        mineru_home.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("MINERU_MODEL_SOURCE", "modelscope")
        os.environ.setdefault("HF_ENDPOINT", DEFAULT_HF_MIRROR)
    else:
        os.environ.setdefault("MINERU_MODEL_SOURCE", "local")
    return mineru_home


def download_models(
    models_dir: pathlib.Path,
    *,
    mirror: str = "cn",
    skip_embedding: bool = False,
    skip_mineru: bool = False,
) -> dict[str, Any]:
    """Download MinerU standard models and ``bge-small-zh-v1.5`` to ``models_dir``.

    Sets ``HF_ENDPOINT`` and clears offline flags BEFORE importing
    ``huggingface_hub`` or ``fastembed`` so mirror endpoints take effect.
    """
    models_dir = pathlib.Path(models_dir).expanduser()
    models_dir.mkdir(parents=True, exist_ok=True)
    mineru_home = models_dir / "mineru"
    mineru_home.mkdir(parents=True, exist_ok=True)

    os.environ.pop("HF_HUB_OFFLINE", None)
    os.environ.pop("TRANSFORMERS_OFFLINE", None)
    if mirror == "cn":
        os.environ["HF_ENDPOINT"] = DEFAULT_HF_MIRROR
    os.environ["MINERU_HOME"] = str(mineru_home)
    os.environ["MINERU_TELEMETRY_DISABLED"] = "1"

    embedding_status = "skipped"
    if not skip_embedding:
        print(f"[CoScience] 下载向量嵌入模型 {EMBEDDING_MODEL_NAME} -> {models_dir}", flush=True)
        from fastembed import TextEmbedding

        TextEmbedding(
            model_name=EMBEDDING_MODEL_NAME,
            cache_dir=str(models_dir),
            threads=1,
            local_files_only=False,
        )
        embedding_status = "ready"
        print(f"[CoScience] 向量嵌入模型就绪：{EMBEDDING_MODEL_NAME}", flush=True)

    downloaded_repos: list[str] = []
    if not skip_mineru:
        from mineru.model.download import download_model_repo
        from mineru.model.registry import model_repos_for_tier

        primary_source = "modelscope" if mirror == "cn" else "auto"
        repos = model_repos_for_tier("standard")
        for repo in repos:
            print(f"[CoScience] 下载 MinerU 模型仓库：{repo.name}（source={primary_source}）", flush=True)
            try:
                download_model_repo(repo, source=primary_source, local_as_auto=True, reuse_ready=True)
            except Exception as primary_exc:  # noqa: BLE001
                if mirror == "cn":
                    print(
                        f"[CoScience] ModelScope 下载 {repo.name} 失败（{primary_exc}），回退到 hf-mirror…",
                        flush=True,
                    )
                    download_model_repo(repo, source="huggingface", local_as_auto=True, reuse_ready=True)
                else:
                    raise
            downloaded_repos.append(repo.name)
            print(f"[CoScience] MinerU 模型就绪：{repo.name}", flush=True)

    manifest = {
        "schema_version": 1,
        "mirror": mirror,
        "hf_endpoint": os.environ.get("HF_ENDPOINT"),
        "models_dir": str(models_dir),
        "mineru_home": str(mineru_home),
        "embedding_model": EMBEDDING_MODEL_NAME if not skip_embedding else None,
        "embedding_status": embedding_status,
        "mineru_repos": downloaded_repos,
        "completed_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
    }
    (models_dir / "models-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest
