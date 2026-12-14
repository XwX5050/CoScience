"""Deterministic source fingerprint shared by the build and bundle verifier."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SIDECAR_GLOBS = [
    "server/runtime/models/**/*",
    "server/app/**/*.py",
    "server/alembic/**/*",
    "server/alembic.ini",
    "server/pyproject.toml",
    "server/uv.lock",
    "scripts/sidecar_entry.py",
]
# The Bun-compiled runtime is fingerprinted from its sources; the compiled
# directory is an artifact whose own hash is recorded separately
# (`ai_runtime.sha256`), because a source-glob that includes dist-ai would
# change while it is being built and could never be reused.
AI_RUNTIME_GLOBS = [
    "apps/ai-runtime/**/*",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "package.json",
]
AI_RUNTIME_DIR = "dist-ai/coscience-ai-runtime"
AI_RUNTIME_SUFFIXES = (".exe", "")
INCLUDE_GLOBS = [
    "server/app/**/*.py",
    "server/alembic/**/*",
    "server/alembic.ini",
    "server/pyproject.toml",
    "server/uv.lock",
    "scripts/sidecar_entry.py",
    "apps/ai-runtime/**/*",
    "apps/desktop/src-tauri/Cargo.toml",
    "apps/desktop/src-tauri/Cargo.lock",
    "apps/desktop/src-tauri/tauri.conf.json",
    "apps/desktop/src-tauri/capabilities/**/*.json",
    "apps/desktop/src-tauri/windows/**/*",
    "apps/desktop/src-tauri/src/**/*.rs",
    "apps/web/package.json",
    "apps/web/src/**/*.{ts,tsx,css}",
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
]
EXCLUDE_PARTS = {"__pycache__", ".pyc", "node_modules", "target", "dist", ".coscience"}


def sidecar_binary_name() -> str:
    return "coscience-sidecar.exe" if sys.platform == "win32" else "coscience-sidecar"


def _relative(path: pathlib.Path, root: pathlib.Path = ROOT) -> str:
    return path.relative_to(root).as_posix()


def collect_files(root: pathlib.Path = ROOT, globs: list[str] | None = None) -> list[pathlib.Path]:
    files: set[pathlib.Path] = set()
    for pattern in (globs or INCLUDE_GLOBS):
        files.update(path for path in root.glob(pattern) if path.is_file())
    return sorted(
        (path for path in files if not (set(path.relative_to(root).parts) & EXCLUDE_PARTS)),
        key=lambda path: _relative(path, root),
    )


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_artifact(path: pathlib.Path) -> str:
    if path.is_file():
        return sha256_file(path)
    if not path.is_dir():
        raise FileNotFoundError(path)
    entries = [
        {"path": child.relative_to(path).as_posix(), "sha256": sha256_file(child)}
        for child in sorted(path.rglob("*"))
        if child.is_file()
    ]
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def hash_tree(path: pathlib.Path, root: pathlib.Path = ROOT) -> dict:
    entries = [
        {"path": _relative(child, root), "sha256": sha256_file(child)}
        for child in sorted(path.rglob("*"))
        if child.is_file()
    ]
    return {
        "path": _relative(path, root),
        "sha256": hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest(),
        "file_count": len(entries),
        "files": entries,
    }


def compute_fingerprint(root: pathlib.Path = ROOT, globs: list[str] | None = None) -> dict:
    entries = [{"path": _relative(path, root), "sha256": sha256_file(path)} for path in collect_files(root, globs)]
    digest = hashlib.sha256(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {"fingerprint": digest, "files": entries, "file_count": len(entries)}


def stage_reuse_problem(previous: dict | None, stage: str, current_fingerprint: str, current_sha256: str | None) -> str | None:
    """Return why a skipped build stage cannot reuse its previous artifact."""
    if not previous:
        return f"缺少上一次 {stage} 构建记录，不能跳过"
    record = previous.get(stage)
    if not record:
        return f"缺少上一次 {stage} 构建记录，不能跳过"
    if record.get("source", {}).get("fingerprint") != current_fingerprint:
        return f"{stage} 源码已变化，不能跳过重建"
    if current_sha256 and record.get("sha256") != current_sha256:
        return f"{stage} 二进制已变化，不能复用旧指纹"
    return None


def ai_runtime_dir(root: pathlib.Path = ROOT) -> pathlib.Path:
    return root / AI_RUNTIME_DIR


def ai_runtime_binary(root: pathlib.Path = ROOT) -> pathlib.Path:
    directory = ai_runtime_dir(root)
    build = read_ai_runtime_build(root)
    if build and build.get("artifact"):
        recorded = directory / str(build["artifact"])
        if recorded.is_file():
            return recorded
    for suffix in AI_RUNTIME_SUFFIXES:
        candidate = directory / f"coscience-ai-runtime{suffix}"
        if candidate.is_file():
            return candidate
    return directory / "coscience-ai-runtime"


def read_ai_runtime_build(root: pathlib.Path = ROOT) -> dict | None:
    path = ai_runtime_dir(root) / "build.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def ai_runtime_record(root: pathlib.Path = ROOT) -> dict:
    """Snapshot the built Bun runtime: sources, directory hash and identity.

    Raises when the artifact or its build manifest is missing or inconsistent;
    callers must not record a provenance entry for an unverifiable runtime.
    """
    directory = ai_runtime_dir(root)
    binary = ai_runtime_binary(root)
    build = read_ai_runtime_build(root)
    if not directory.is_dir() or not binary.is_file():
        raise FileNotFoundError(f"AI runtime 产物缺失: {AI_RUNTIME_DIR}")
    if build is None:
        raise FileNotFoundError(f"AI runtime 缺少 build.json: {AI_RUNTIME_DIR}/build.json")
    binary_sha = sha256_file(binary)
    if build.get("sha256") != binary_sha:
        raise ValueError("AI runtime build.json 的 sha256 与二进制不一致")
    source = compute_fingerprint(root, AI_RUNTIME_GLOBS)
    if build.get("source_fingerprint") not in (None, source["fingerprint"]):
        raise ValueError("AI runtime build.json 的源码指纹与当前源码不一致")
    return {
        "source": source,
        "sha256": sha256_artifact(directory),
        "binary_sha256": binary_sha,
        "unsigned_sha256": build.get("unsigned_sha256"),
        "signing": build.get("signing"),
        "version": build.get("runtime_version"),
        "protocol_version": build.get("protocol_version"),
        "target": build.get("target"),
        "bun_version": build.get("bun_version"),
        "pi_versions": build.get("pi_versions", {}),
        "built_at": build.get("built_at"),
        "self_check": build.get("self_check"),
        "build": build,
    }


def verify_ai_runtime(root: pathlib.Path = ROOT) -> list[str]:
    """Checks the runtime artifact against its own build.json and the sources."""
    problems: list[str] = []
    directory = ai_runtime_dir(root)
    binary = ai_runtime_binary(root)
    if not directory.is_dir():
        return [f"AI runtime 产物缺失: {AI_RUNTIME_DIR}"]
    if not binary.is_file():
        return [f"AI runtime 二进制缺失: {binary.relative_to(root)}"]
    build = read_ai_runtime_build(root)
    if build is None:
        return [f"AI runtime 缺少 build.json: {AI_RUNTIME_DIR}/build.json"]
    if sha256_file(binary) != build.get("sha256"):
        problems.append("AI runtime build.json 的 sha256 与二进制不一致")
    if build.get("protocol_version") != 1:
        problems.append(f"AI runtime protocol_version 必须为 1，实际为 {build.get('protocol_version')!r}")
    current = compute_fingerprint(root, AI_RUNTIME_GLOBS)
    if build.get("source_fingerprint") not in (None, current["fingerprint"]):
        problems.append("AI runtime 源码指纹与 build.json 不一致（源码变化但 runtime 未重建）")
    return problems


def ai_runtime_skip_problem(root: pathlib.Path = ROOT) -> str | None:
    """A skip is only valid when the artifact is present and self-consistent."""
    directory = ai_runtime_dir(root)
    if not directory.is_dir():
        return f"缺少 AI runtime 产物目录: {AI_RUNTIME_DIR}"
    binary = ai_runtime_binary(root)
    if not binary.is_file():
        return f"缺少 AI runtime 二进制: {binary.relative_to(root)}"
    build = read_ai_runtime_build(root)
    if build is None:
        return f"缺少 AI runtime build.json: {AI_RUNTIME_DIR}/build.json"
    problems = verify_ai_runtime(root)
    return "；".join(problems) if problems else None


def _verify_ai_runtime(root: pathlib.Path, record: dict) -> list[str]:
    fundamentals = verify_ai_runtime(root)
    runtime = record.get("ai_runtime")
    if not runtime:
        return ["构建记录缺少 AI runtime 指纹（runtime 未构建或记录被手改）", *fundamentals]
    problems = list(fundamentals)
    if not problems:
        current = compute_fingerprint(root, AI_RUNTIME_GLOBS)
        if runtime.get("source", {}).get("fingerprint") != current["fingerprint"]:
            problems.append("AI runtime 源码指纹与构建记录不一致（源码变化但 runtime 未重建）")
        if sha256_artifact(ai_runtime_dir(root)) != runtime.get("sha256"):
            problems.append("AI runtime 产物指纹与构建记录不一致（二进制或 build.json 被替换）")
        build = read_ai_runtime_build(root) or {}
        if runtime.get("version") != build.get("runtime_version"):
            problems.append("AI runtime 版本与构建记录不一致")
    return problems


def verify_fingerprint(root: pathlib.Path = ROOT, provenance_path: pathlib.Path | None = None) -> list[str]:
    path = provenance_path or (root / "artifacts" / "build-provenance.json")
    if not path.exists():
        return [f"缺少构建指纹文件: {path}"]
    record = json.loads(path.read_text(encoding="utf-8"))
    current = compute_fingerprint(root)
    current_sidecar = compute_fingerprint(root, SIDECAR_GLOBS)
    problems: list[str] = []
    if not record.get("build_complete", True):
        problems.append("构建记录不完整（跳过过阶段），不能作为完整产物验收")
    sidecar_record = record.get("sidecar", {})
    app_record = record.get("app", {})
    if sidecar_record.get("source", {}).get("fingerprint") != current_sidecar["fingerprint"]:
        problems.append("sidecar 源码指纹与构建记录不一致（源码变化但 sidecar 未重建）")
    problems.extend(_verify_ai_runtime(root, record))
    model_record = record.get("model_assets")
    model_dir = root / "server/runtime/models"
    if model_record:
        recorded_path = root / model_record.get("path", "server/runtime/models")
        if not recorded_path.exists():
            problems.append("模型资产目录缺失")
        else:
            current_model = hash_tree(recorded_path, root)
            if current_model["sha256"] != model_record.get("sha256"):
                problems.append("模型资产指纹与构建记录不一致（模型文件被删除或替换）")
    elif record.get("models_bundled", True) and model_dir.exists():
        problems.append("构建记录缺少模型资产指纹")
    if app_record.get("source", {}).get("fingerprint") != current["fingerprint"]:
        problems.append("应用源码指纹与构建记录不一致（源码变化但 .app 未重建）")
    if record.get("source", {}).get("fingerprint") != current["fingerprint"]:
        problems.append("源码指纹与构建产物不一致（源码在构建后被修改）")
    recorded = {item["path"]: item["sha256"] for item in record.get("source", {}).get("files", [])}
    current_map = {item["path"]: item["sha256"] for item in current["files"]}
    missing = sorted(set(current_map) - set(recorded))
    changed = sorted(path for path in current_map if path in recorded and current_map[path] != recorded[path])
    if missing:
        problems.append(f"构建指纹缺少源文件: {', '.join(missing[:8])}")
    if changed:
        problems.append(f"构建后源码已变化: {', '.join(changed[:8])}")
    return problems
