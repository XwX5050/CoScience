#!/usr/bin/env python3
"""Deterministic local release build: sidecar binary + macOS app + provenance."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from provenance import (  # noqa: E402
    AI_RUNTIME_GLOBS,
    SIDECAR_GLOBS,
    ai_runtime_binary,
    ai_runtime_dir,
    ai_runtime_record,
    ai_runtime_skip_problem,
    compute_fingerprint,
    hash_tree,
    sha256_artifact,
    sha256_file,
    sidecar_binary_name,
    stage_reuse_problem,
)

IS_WINDOWS = sys.platform == "win32"
ARTIFACTS = ROOT / "artifacts"
LOGS = ARTIFACTS / "logs"
SIDECAR = ROOT / "dist-sidecar/coscience-sidecar" / sidecar_binary_name()
AI_RUNTIME_SCRIPT = ROOT / "scripts" / "build_ai_runtime.py"
AI_RUNTIME_SIGN_LOG = LOGS / "build-runtime-sign.log"
APP = ROOT / "apps/desktop/src-tauri/target/release/bundle/macos/CoScience.app"
NSIS_DIR = ROOT / "apps/desktop/src-tauri/target/release/bundle/nsis"


def run(cmd: list[str], log_path: pathlib.Path, cwd: pathlib.Path | None = None) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.setdefault("NO_PROXY", "127.0.0.1,localhost")
    resolved_cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    with log_path.open("wb") as log:
        log.write(("$ " + " ".join(resolved_cmd) + "\n").encode())
        process = subprocess.run(resolved_cmd, cwd=str(cwd or ROOT), stdout=log, stderr=subprocess.STDOUT, env=env)
    if process.returncode != 0:
        tail = ""
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if lines:
                tail = "\n" + "\n".join(lines[-80:])
        except OSError:
            pass
        raise SystemExit(f"构建失败（exit {process.returncode}）：{log_path}{tail}")


def find_windows_installer() -> pathlib.Path | None:
    if not NSIS_DIR.is_dir():
        return None
    candidates = sorted(NSIS_DIR.glob("*-setup.exe"), key=lambda item: item.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def _installed_optional_packages(python: pathlib.Path, packages: tuple[str, ...]) -> list[str]:
    probe = (
        "import importlib.util, json, sys; "
        "print(json.dumps([p for p in sys.argv[1:] if importlib.util.find_spec(p) is not None]))"
    )
    proc = subprocess.run([str(python), "-c", probe, *packages], capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    try:
        loaded = json.loads(proc.stdout.strip() or "[]")
        return [str(item) for item in loaded] if isinstance(loaded, list) else []
    except ValueError:
        return []


def signing_identity() -> str | None:
    """The macOS identity Tauri uses for the app; the nested runtime must match."""
    try:
        config = json.loads((ROOT / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    identity = config.get("bundle", {}).get("macOS", {}).get("signingIdentity")
    return identity if isinstance(identity, str) and identity.strip() else None


def codesign_authority(path: pathlib.Path) -> str | None:
    process = subprocess.run(["codesign", "-dv", "--verbose=4", str(path)], capture_output=True, text=True)
    output = f"{process.stdout}\n{process.stderr}"
    for line in output.splitlines():
        if line.startswith("Authority="):
            return line.split("=", 1)[1].strip()
    return None


def sign_ai_runtime_dist() -> dict:
    """Nested-sign the runtime with the app identity before it is bundled.

    The signed binary itself is the artifact (dist == app copy), so provenance
    hashes stay identical across dist-ai and Contents/Resources.
    """
    if sys.platform != "darwin":
        return {}
    build_path = ai_runtime_dir(ROOT) / "build.json"
    binary = ai_runtime_binary(ROOT)
    if not build_path.is_file() or not binary.is_file():
        raise SystemExit("缺少 AI runtime 产物，无法签名")
    build = json.loads(build_path.read_text(encoding="utf-8"))
    if "windows" in str(build.get("target", "")):
        return {}
    identity = signing_identity()
    if not identity:
        raise SystemExit("缺少 bundle.macOS.signingIdentity，无法嵌套签名 AI runtime")
    unsigned_sha = sha256_file(binary)
    if build.get("sha256") != unsigned_sha:
        raise SystemExit("AI runtime 二进制与 build.json 不一致，拒绝签名")
    run(
        ["codesign", "--force", "--options", "runtime", "--timestamp=none", "--sign", identity, str(binary)],
        AI_RUNTIME_SIGN_LOG,
    )
    signing = {"identity": identity, "authority": codesign_authority(binary)}
    if not signing["authority"] or signing["authority"].lower() == "adhoc":
        raise SystemExit(f"AI runtime 签名后没有有效 authority（{signing['authority']!r}）")
    build.update(
        {
            "unsigned_sha256": unsigned_sha,
            "sha256": sha256_file(binary),
            "size_bytes": binary.stat().st_size,
            "signing": signing,
        }
    )
    build_path.write_text(json.dumps(build, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return signing


def build_ai_runtime_stage() -> None:
    run([sys.executable, str(AI_RUNTIME_SCRIPT)], LOGS / "build-ai-runtime.log")


def build_sidecar(bundle_models: bool = not IS_WINDOWS) -> None:
    python = ROOT / ("server/.venv/Scripts/python.exe" if IS_WINDOWS else "server/.venv/bin/python")
    if not python.exists():
        raise SystemExit("缺少 server/.venv，请先 uv sync")
    output = SIDECAR.parent
    staging = output.parent / ".staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    collect_packages = [
        "pdfplumber",
        "fastembed",
        "onnxruntime",
        "mineru",
        "docvortex",
        "transformers",
        "mineru_llama_cpp",
        "modelscope",
        "huggingface_hub",
    ]
    for optional_pkg in _installed_optional_packages(python, ("torch", "torchvision")):
        if optional_pkg not in collect_packages:
            collect_packages.append(optional_pkg)

    cmd = [
        str(python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        "coscience-sidecar",
        "--paths",
        str(ROOT / "server"),
        "--add-data",
        f"{ROOT / 'server' / 'alembic'}{os.pathsep}alembic",
        "--add-data",
        f"{ROOT / 'server' / 'alembic.ini'}{os.pathsep}.",
        "--collect-submodules",
        "pdfminer",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "sqlalchemy.dialects.sqlite",
    ]
    for pkg in collect_packages:
        cmd.extend(["--collect-all", pkg])
    cmd.extend(
        [
            "--distpath",
            str(staging),
            "--workpath",
            str(ROOT / ".temp/pyinstaller"),
            "--specpath",
            str(ROOT / ".temp/pyinstaller"),
            str(ROOT / "scripts/sidecar_entry.py"),
        ]
    )
    model_dir = ROOT / "server/runtime/models"
    if bundle_models and model_dir.exists():
        cmd[cmd.index("--distpath") : cmd.index("--distpath")] = [
            "--add-data",
            f"{model_dir}{os.pathsep}runtime/models",
        ]
    run(cmd, LOGS / "build-sidecar.log")
    staged_sidecar = staging / "coscience-sidecar" / SIDECAR.name
    if not staged_sidecar.is_file():
        raise SystemExit(f"PyInstaller 未生成预期启动器：{staged_sidecar}")
    if output.is_dir():
        shutil.rmtree(output)
    elif output.exists():
        output.unlink()
    shutil.move(str(staged_sidecar.parent), str(output))
    shutil.rmtree(staging)


def build_app() -> None:
    exe_suffix = ".exe" if IS_WINDOWS else ""
    cargo_tauri = shutil.which("cargo-tauri") or str(pathlib.Path.home() / f".cargo/bin/cargo-tauri{exe_suffix}")
    if not pathlib.Path(cargo_tauri).exists():
        raise SystemExit("缺少 cargo-tauri（cargo install tauri-cli）")
    bundle_target = "nsis" if IS_WINDOWS else "app"
    run(
        [cargo_tauri, "build", "--bundles", bundle_target],
        LOGS / "build-app.log",
        cwd=ROOT / "apps/desktop/src-tauri",
    )


def _stage_record(fingerprint: dict, sha256: str | None) -> dict:
    return {
        "source": fingerprint,
        "sha256": sha256,
        "built_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
    }


def write_provenance(
    *,
    ai_runtime_stage: dict | None,
    runtime_signing: dict | None,
    sidecar_fingerprint: dict,
    app_fingerprint: dict,
    previous: dict | None,
    skip_ai_runtime: bool,
    skip_sidecar: bool,
    skip_app: bool,
    bundle_models: bool,
) -> dict:
    sidecar_sha = sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None
    if skip_ai_runtime:
        runtime_stage = previous["ai_runtime"]  # validated before this call
    else:
        if ai_runtime_stage is None:
            raise SystemExit("缺少 AI runtime 构建记录，不能写入 provenance")
        runtime_stage = ai_runtime_stage
    if skip_sidecar:
        sidecar_stage = previous["sidecar"]  # validated before this call
    else:
        sidecar_stage = _stage_record(sidecar_fingerprint, sidecar_sha)
    if skip_app:
        app_stage = previous["app"]  # validated before this call
    elif IS_WINDOWS:
        gui = ROOT / "apps/desktop/src-tauri/target/release/coscience-desktop.exe"
        installer = find_windows_installer()
        app_stage = {
            "source": app_fingerprint,
            "platform": "windows",
            "sidecar_sha256": sidecar_sha,
            "ai_runtime_sha256": sha256_artifact(ai_runtime_dir(ROOT)) if ai_runtime_dir(ROOT).is_dir() else None,
            "gui_sha256": sha256_file(gui) if gui.exists() else None,
            "installer_path": installer.relative_to(ROOT).as_posix() if installer else None,
            "installer_sha256": sha256_file(installer) if installer else None,
            "installer_size_bytes": installer.stat().st_size if installer else None,
            "built_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        }
    else:
        app_sidecar = APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"
        app_runtime = APP / "Contents/Resources/coscience-ai-runtime" / ai_runtime_binary(ROOT).name
        gui = APP / "Contents/MacOS/coscience-desktop"
        app_stage = {
            "source": app_fingerprint,
            "platform": "macos",
            "sidecar_sha256": sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None,
            "ai_runtime_sha256": sha256_artifact(app_runtime.parent) if app_runtime.exists() else None,
            "gui_sha256": sha256_file(gui) if gui.exists() else None,
            "built_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        }
    model_dir = ROOT / "server/runtime/models"
    model_assets = hash_tree(model_dir, ROOT) if (bundle_models and model_dir.exists()) else None
    record = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        "build_complete": True,
        "models_bundled": bundle_models,
        "model_assets": model_assets,
        "source": app_fingerprint,
        "ai_runtime": runtime_stage,
        "sidecar": sidecar_stage,
        "app": app_stage,
        "logs": [
            "artifacts/logs/build-ai-runtime.log",
            *(["artifacts/logs/build-runtime-sign.log"] if runtime_signing else []),
            "artifacts/logs/build-sidecar.log",
            "artifacts/logs/build-app.log",
        ],
    }
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / "build-provenance.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-ai-runtime", action="store_true")
    parser.add_argument("--skip-sidecar", action="store_true")
    parser.add_argument("--skip-app", action="store_true")
    parser.add_argument("--provenance-only", action="store_true")
    parser.add_argument(
        "--bundle-models",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Bundle server/runtime/models into sidecar (default: enabled on macOS, disabled on Windows)",
    )
    args = parser.parse_args()
    bundle_models = (not IS_WINDOWS) if args.bundle_models is None else bool(args.bundle_models)
    if args.provenance_only:
        print("--provenance-only 不能生成构建记录；请运行完整构建或只做 verify_bundle", file=sys.stderr)
        return 2
    if args.skip_ai_runtime and args.skip_sidecar and args.skip_app:
        print("至少需要重建一个阶段；不允许仅重写指纹", file=sys.stderr)
        return 2

    provenance_path = ARTIFACTS / "build-provenance.json"
    previous = json.loads(provenance_path.read_text(encoding="utf-8")) if provenance_path.exists() else None
    ai_runtime_fingerprint = compute_fingerprint(ROOT, AI_RUNTIME_GLOBS)
    sidecar_fingerprint = compute_fingerprint(ROOT, SIDECAR_GLOBS)
    app_fingerprint = compute_fingerprint(ROOT)
    app_sidecar = APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"
    app_runtime = APP / "Contents/Resources/coscience-ai-runtime" / ai_runtime_binary(ROOT).name

    # Validate every skip before running any build so an invalid reuse never
    # leaves a partially rebuilt workspace.
    if args.skip_ai_runtime:
        artifact_problem = ai_runtime_skip_problem(ROOT)
        if artifact_problem:
            print(f"不能跳过 AI runtime：{artifact_problem}", file=sys.stderr)
            return 2
        current_runtime_dir = ai_runtime_dir(ROOT)
        problem = stage_reuse_problem(
            previous,
            "ai_runtime",
            ai_runtime_fingerprint["fingerprint"],
            sha256_artifact(current_runtime_dir),
        )
        if problem:
            print(f"不能跳过 AI runtime：{problem}", file=sys.stderr)
            return 2
    if args.skip_sidecar:
        problem = stage_reuse_problem(previous, "sidecar", sidecar_fingerprint["fingerprint"], sha256_artifact(SIDECAR.parent) if SIDECAR.exists() else None)
        if problem:
            print(f"不能跳过 sidecar：{problem}", file=sys.stderr)
            return 2
    if args.skip_app:
        if previous is None:
            print("不能跳过打包：缺少上一次构建记录", file=sys.stderr)
            return 2
        problem = stage_reuse_problem(previous, "app", app_fingerprint["fingerprint"], None)
        if problem:
            print(f"不能跳过打包：{problem}", file=sys.stderr)
            return 2
        if not IS_WINDOWS:
            if previous["app"].get("sidecar_sha256") != (sha256_artifact(app_sidecar.parent) if app_sidecar.exists() else None):
                print("不能跳过 .app：内置 sidecar 与记录不一致", file=sys.stderr)
                return 2
            bundled_runtime_sha = sha256_artifact(app_runtime.parent) if app_runtime.exists() else None
            if not previous["app"].get("ai_runtime_sha256") or previous["app"].get("ai_runtime_sha256") != bundled_runtime_sha:
                print("不能跳过 .app：内置 AI runtime 与记录不一致（需要重新打包）", file=sys.stderr)
                return 2

    # Build order is fixed by design §11.4: runtime -> sidecar -> .app / installer.
    runtime_stage: dict | None = None
    runtime_signing: dict | None = None
    if not args.skip_ai_runtime:
        build_ai_runtime_stage()
        runtime_signing = sign_ai_runtime_dist()
        runtime_stage = ai_runtime_record(ROOT)
        if runtime_signing:
            runtime_stage["signing"] = runtime_signing
        if runtime_stage["source"]["fingerprint"] != ai_runtime_fingerprint["fingerprint"]:
            print("AI runtime 产物的源码指纹与当前源码不一致", file=sys.stderr)
            return 2
    if not args.skip_sidecar:
        build_sidecar(bundle_models=bundle_models)
    if not args.skip_app:
        build_app()

    record = write_provenance(
        ai_runtime_stage=runtime_stage,
        runtime_signing=runtime_signing,
        sidecar_fingerprint=sidecar_fingerprint,
        app_fingerprint=app_fingerprint,
        previous=previous,
        skip_ai_runtime=args.skip_ai_runtime,
        skip_sidecar=args.skip_sidecar,
        skip_app=args.skip_app,
        bundle_models=bundle_models,
    )
    print(
        json.dumps(
            {
                "fingerprint": record["source"]["fingerprint"],
                "ai_runtime_fingerprint": record["ai_runtime"]["source"]["fingerprint"],
                "ai_runtime": record["ai_runtime"].get("binary_sha256"),
                "ai_runtime_version": record["ai_runtime"].get("version"),
                "files": record["source"]["file_count"],
                "sidecar": record["sidecar"]["sha256"],
                "app_sidecar": record["app"].get("sidecar_sha256"),
                "app_ai_runtime": record["app"].get("ai_runtime_sha256"),
                "app_gui": record["app"].get("gui_sha256"),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
