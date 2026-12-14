"""Tests for the deterministic build fingerprint used by bundle verification."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import sys

import pytest


def _module():
    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "provenance.py"
    spec = importlib.util.spec_from_file_location("provenance_module", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _install_fake_ai_runtime(root: pathlib.Path, module) -> dict:
    """Creates a minimal dist-ai directory + build.json and returns its record."""
    (root / "apps/ai-runtime/src").mkdir(parents=True, exist_ok=True)
    (root / "apps/ai-runtime/src/main.ts").write_text("export {};", encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (root / "pnpm-workspace.yaml").write_text('packages: ["apps/ai-runtime"]\n', encoding="utf-8")
    directory = module.ai_runtime_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "coscience-ai-runtime"
    binary.write_bytes(b"fake-runtime-binary")
    fingerprint = module.compute_fingerprint(root, module.AI_RUNTIME_GLOBS)
    build = {
        "schema_version": 1,
        "runtime_version": "0.2.0",
        "protocol_version": 1,
        "pi_versions": {"pi_ai": "1.9.1", "pi_agent_core": "1.9.1"},
        "bun_version": "1.3.14",
        "target": "bun-darwin-arm64",
        "sha256": hashlib.sha256(b"fake-runtime-binary").hexdigest(),
        "source_fingerprint": fingerprint["fingerprint"],
        "self_check": {"ran": True, "ok": True, "protocol_version": 1},
    }
    (directory / "build.json").write_text(json.dumps(build), encoding="utf-8")
    return module.ai_runtime_record(root)


def test_fingerprint_changes_when_sidecar_source_changes(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "server/app").mkdir(parents=True)
    (tmp_path / "server/alembic").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "apps/web/src").mkdir(parents=True)
    (tmp_path / "apps/desktop/src-tauri/src").mkdir(parents=True)
    (tmp_path / "server/app/documents.py").write_text("print('v1')", encoding="utf-8")
    (tmp_path / "server/alembic/env.py").write_text("# alembic", encoding="utf-8")
    (tmp_path / "scripts/sidecar_entry.py").write_text("# entry", encoding="utf-8")
    (tmp_path / "server/alembic.ini").write_text("[alembic]", encoding="utf-8")
    (tmp_path / "server/pyproject.toml").write_text("[project]", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    first = module.compute_fingerprint(tmp_path)
    assert first["file_count"] >= 3
    (tmp_path / "server/app/documents.py").write_text("print('v2')", encoding="utf-8")
    second = module.compute_fingerprint(tmp_path)
    assert first["fingerprint"] != second["fingerprint"]


def test_stale_provenance_is_rejected(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "server/app").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "server/app/main.py").write_text("v1", encoding="utf-8")
    (tmp_path / "scripts/sidecar_entry.py").write_text("entry", encoding="utf-8")
    runtime = _install_fake_ai_runtime(tmp_path, module)
    source = module.compute_fingerprint(tmp_path)
    record = {
        "build_complete": True,
        "source": source,
        "ai_runtime": runtime,
        "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
        "app": {"source": source},
    }
    provenance = tmp_path / "artifacts/build-provenance.json"
    provenance.write_text(json.dumps(record), encoding="utf-8")
    assert module.verify_fingerprint(tmp_path, provenance) == []
    (tmp_path / "server/app/main.py").write_text("v2", encoding="utf-8")
    problems = module.verify_fingerprint(tmp_path, provenance)
    assert problems and "不一致" in problems[0]


def test_repository_fingerprint_covers_parser_and_entrypoint() -> None:
    module = _module()
    record = module.compute_fingerprint()
    paths = {item["path"] for item in record["files"]}
    assert "server/app/parsing/pdf.py" in paths
    assert "server/app/services/documents.py" in paths
    assert "scripts/sidecar_entry.py" in paths
    assert "server/alembic.ini" in paths


def test_skipping_a_stage_with_changed_source_is_rejected() -> None:
    module = _module()
    old_fp = "old-fingerprint"
    record = {"sidecar": {"source": {"fingerprint": old_fp}, "sha256": "old-binary"}}
    assert module.stage_reuse_problem(record, "sidecar", old_fp, "old-binary") is None
    problem = module.stage_reuse_problem(record, "sidecar", "new-fingerprint", "old-binary")
    assert problem and "源码已变化" in problem


def test_skipping_a_stage_with_changed_binary_is_rejected() -> None:
    module = _module()
    record = {"sidecar": {"source": {"fingerprint": "same"}, "sha256": "old-binary"}}
    problem = module.stage_reuse_problem(record, "sidecar", "same", "new-binary")
    assert problem and "二进制已变化" in problem


def test_incomplete_build_record_cannot_pass_verification(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "server/app").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "server/app/main.py").write_text("v1", encoding="utf-8")
    (tmp_path / "scripts/sidecar_entry.py").write_text("entry", encoding="utf-8")
    record = {
        "build_complete": False,
        "source": module.compute_fingerprint(tmp_path),
        "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
        "app": {"source": module.compute_fingerprint(tmp_path)},
    }
    path = tmp_path / "artifacts/build-provenance.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    problems = module.verify_fingerprint(tmp_path, path)
    assert any("不完整" in problem for problem in problems)


def test_provenance_only_is_rejected_without_rewriting() -> None:
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[2]
    script = root / "scripts" / "build_release.py"
    provenance = root / "artifacts" / "build-provenance.json"
    before = provenance.read_bytes() if provenance.exists() else None
    result = subprocess.run([sys.executable, str(script), "--provenance-only"], cwd=root, capture_output=True, text=True)
    assert result.returncode == 2
    after = provenance.read_bytes() if provenance.exists() else None
    assert after == before


def test_skipping_stages_without_a_record_is_rejected(tmp_path: pathlib.Path) -> None:
    import shutil
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[2]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("build_release.py", "provenance.py", "build_ai_runtime.py"):
        shutil.copy(root / "scripts" / name, scripts / name)
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(scripts / "build_release.py"), "--skip-sidecar", "--skip-app"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "侧边" not in result.stderr or "跳过" in result.stderr
    provenance = tmp_path / "artifacts" / "build-provenance.json"
    assert not provenance.exists(), "被拒绝的跳过不得写入构建记录"


def test_deleting_a_model_file_invalidates_provenance(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "server/app").mkdir(parents=True)
    (tmp_path / "server/runtime/models").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "server/app/main.py").write_text("v1", encoding="utf-8")
    (tmp_path / "scripts/sidecar_entry.py").write_text("entry", encoding="utf-8")
    (tmp_path / "server/runtime/models/LICENSE").write_text("MIT", encoding="utf-8")
    (tmp_path / "server/runtime/models/model.onnx").write_text("weights", encoding="utf-8")
    runtime = _install_fake_ai_runtime(tmp_path, module)
    record = {
        "build_complete": True,
        "source": module.compute_fingerprint(tmp_path),
        "ai_runtime": runtime,
        "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
        "app": {"source": module.compute_fingerprint(tmp_path)},
        "model_assets": module.hash_tree(tmp_path / "server/runtime/models", tmp_path),
    }
    path = tmp_path / "artifacts/build-provenance.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert module.verify_fingerprint(tmp_path, path) == []

    (tmp_path / "server/runtime/models/model.onnx").unlink()
    problems = module.verify_fingerprint(tmp_path, path)
    assert any("模型资产" in problem for problem in problems)
    assert any("sidecar 源码指纹" in problem for problem in problems)


def test_sidecar_fingerprint_includes_model_files() -> None:
    module = _module()
    record = module.compute_fingerprint(module.ROOT, module.SIDECAR_GLOBS)
    paths = {item["path"] for item in record["files"]}
    assert any(path.startswith("server/runtime/models/") for path in paths)


def test_directory_artifact_hash_is_location_independent_and_covers_libraries(tmp_path: pathlib.Path) -> None:
    module = _module()
    for name in ("dist", "bundled"):
        root = tmp_path / name / "coscience-sidecar"
        (root / "_internal").mkdir(parents=True)
        (root / "coscience-sidecar").write_bytes(b"launcher")
        (root / "_internal/libpython.dylib").write_bytes(b"library")
    first = module.sha256_artifact(tmp_path / "dist/coscience-sidecar")
    second = module.sha256_artifact(tmp_path / "bundled/coscience-sidecar")
    assert first == second
    (tmp_path / "bundled/coscience-sidecar/_internal/libpython.dylib").write_bytes(b"changed")
    assert module.sha256_artifact(tmp_path / "bundled/coscience-sidecar") != first


def test_ai_runtime_fingerprint_covers_sources_and_excludes_the_artifact(tmp_path: pathlib.Path) -> None:
    module = _module()
    record = _install_fake_ai_runtime(tmp_path, module)
    paths = {item["path"] for item in record["source"]["files"]}
    assert "apps/ai-runtime/src/main.ts" in paths
    assert "pnpm-lock.yaml" in paths
    assert not any(path.startswith("dist-ai/") for path in paths), "构建产物不能进入源码指纹，否则跳过重建永远失效"


def test_ai_runtime_source_change_invalidates_provenance(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "artifacts").mkdir()
    runtime = _install_fake_ai_runtime(tmp_path, module)
    record = {
        "build_complete": True,
        "source": module.compute_fingerprint(tmp_path),
        "ai_runtime": runtime,
        "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
        "app": {"source": module.compute_fingerprint(tmp_path)},
    }
    path = tmp_path / "artifacts/build-provenance.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert module.verify_fingerprint(tmp_path, path) == []
    (tmp_path / "apps/ai-runtime/src/main.ts").write_text("export const changed = 1;", encoding="utf-8")
    problems = module.verify_fingerprint(tmp_path, path)
    assert any("AI runtime 源码指纹" in problem for problem in problems), problems


def test_missing_ai_runtime_record_or_artifact_is_rejected(tmp_path: pathlib.Path) -> None:
    module = _module()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "server/app").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "server/app/main.py").write_text("v1", encoding="utf-8")
    (tmp_path / "scripts/sidecar_entry.py").write_text("entry", encoding="utf-8")
    source = module.compute_fingerprint(tmp_path)
    path = tmp_path / "artifacts/build-provenance.json"
    path.write_text(
        json.dumps(
            {
                "build_complete": True,
                "source": source,
                "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
                "app": {"source": source},
            }
        ),
        encoding="utf-8",
    )
    problems = module.verify_fingerprint(tmp_path, path)
    assert any("缺少 AI runtime" in problem for problem in problems), problems

    runtime = _install_fake_ai_runtime(tmp_path, module)
    path.write_text(
        json.dumps(
            {
                "build_complete": True,
                "source": module.compute_fingerprint(tmp_path),
                "ai_runtime": runtime,
                "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
                "app": {"source": module.compute_fingerprint(tmp_path)},
            }
        ),
        encoding="utf-8",
    )
    (module.ai_runtime_dir(tmp_path) / "coscience-ai-runtime").write_bytes(b"tampered")
    problems = module.verify_fingerprint(tmp_path, path)
    assert any("AI runtime" in problem for problem in problems), problems


def _build_module():
    import importlib.util

    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "build_ai_runtime.py"
    spec = importlib.util.spec_from_file_location("build_ai_runtime_module", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_missing_runtime_artifacts_fail_skip_reuse(tmp_path: pathlib.Path) -> None:
    module = _module()
    for name in ("missing_dir", "missing_binary", "missing_build", "tampered_binary"):
        root = tmp_path / name
        runtime = _install_fake_ai_runtime(root, module)
        assert runtime["binary_sha256"]
        assert module.ai_runtime_skip_problem(root) is None
        binary = module.ai_runtime_binary(root)
        build = module.ai_runtime_dir(root) / "build.json"
        if name == "missing_dir":
            import shutil

            shutil.rmtree(module.ai_runtime_dir(root))
            assert "产物目录" in (module.ai_runtime_skip_problem(root) or "")
        elif name == "missing_binary":
            binary.unlink()
            assert "二进制" in (module.ai_runtime_skip_problem(root) or "")
        elif name == "missing_build":
            build.unlink()
            assert "build.json" in (module.ai_runtime_skip_problem(root) or "")
        else:
            binary.write_bytes(b"tampered")
            assert "sha256" in (module.ai_runtime_skip_problem(root) or "")


def test_cli_rejects_skip_reuse_when_the_runtime_artifact_is_gone(tmp_path: pathlib.Path) -> None:
    import shutil
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[2]
    module = _module()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("build_release.py", "provenance.py", "build_ai_runtime.py"):
        shutil.copy(root / "scripts" / name, scripts / name)
    runtime = _install_fake_ai_runtime(tmp_path, module)
    source = module.compute_fingerprint(tmp_path)
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts/build-provenance.json").write_text(
        json.dumps(
            {
                "build_complete": True,
                "source": source,
                "ai_runtime": runtime,
                "sidecar": {"source": module.compute_fingerprint(tmp_path, module.SIDECAR_GLOBS)},
                "app": {"source": source},
            }
        ),
        encoding="utf-8",
    )
    shutil.rmtree(module.ai_runtime_dir(tmp_path))
    result = subprocess.run(
        [sys.executable, str(scripts / "build_release.py"), "--skip-ai-runtime"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2, result.stderr
    assert "不能跳过 AI runtime" in result.stderr
    assert "产物目录" in result.stderr


def test_build_targets_and_artifact_names_follow_the_design_matrix() -> None:
    module = _build_module()
    assert module.target_for_platform("darwin", "arm64") == "bun-darwin-arm64"
    assert module.target_for_platform("darwin", "x86_64") == "bun-darwin-x64-baseline"
    assert module.target_for_platform("win32", "AMD64") == "bun-windows-x64-baseline"
    assert module.artifact_name("bun-windows-x64-baseline") == "coscience-ai-runtime.exe"
    assert module.artifact_name("bun-darwin-arm64") == "coscience-ai-runtime"
    try:
        module.target_for_platform("sunos", "sparc")
    except module.BuildError as error:
        assert "不支持" in str(error)
    else:  # pragma: no cover - must never accept an unknown platform
        raise AssertionError("unknown platform must be rejected")


def test_build_metadata_matches_the_runtime_types() -> None:
    module = _build_module()
    metadata = module.read_runtime_metadata()
    assert metadata["runtime_version"] == "0.2.0"
    assert metadata["protocol_version"] == 1
    assert metadata["pi_versions"]["pi_ai"] == "1.9.1"
    assert metadata["pi_versions"]["pi_agent_core"] == "1.9.1"


def test_build_release_nested_signs_the_runtime_before_packaging() -> None:
    import importlib.util
    import json

    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "scripts/build_release.py").read_text(encoding="utf-8")
    main_at = source.index("def main() -> int:")
    build_at = source.index("build_ai_runtime_stage()", main_at)
    sign_at = source.index("sign_ai_runtime_dist()", build_at)
    sidecar_at = source.index("build_sidecar(", sign_at)
    assert build_at < sign_at < sidecar_at
    assert "unsigned_sha256" in source
    assert '["codesign", "--force", "--options", "runtime"' in source

    spec = importlib.util.spec_from_file_location("build_release_signing", root / "scripts/build_release.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    config = json.loads((root / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert module.signing_identity() == config["bundle"]["macOS"]["signingIdentity"]

    verifier = (root / "scripts/verify_bundle.py").read_text(encoding="utf-8")
    assert "ai_runtime_nested_signing" in verifier
    assert "codesign_authority" in verifier
    logs = (root / "scripts/verify_logs.py").read_text(encoding="utf-8")
    assert "unsigned_sha256" in logs


def test_build_release_builds_the_runtime_before_sidecar_and_app() -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "scripts/build_release.py").read_text(encoding="utf-8")
    runtime_at = source.index("build_ai_runtime_stage()")
    sidecar_at = source.index("build_sidecar(", runtime_at)
    app_at = source.index("build_app()", sidecar_at)
    assert runtime_at < sidecar_at < app_at
    assert '"ai_runtime": runtime_stage' in source
    assert "skip_ai_runtime" in source


def test_runtime_resource_and_binary_paths_are_packaged() -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    config = json.loads((root / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert config["bundle"]["resources"]["../../../dist-ai/coscience-ai-runtime"] == "coscience-ai-runtime"
    desktop = (root / "apps/desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    assert 'const AI_RUNTIME_DIR: &str = "coscience-ai-runtime";' in desktop
    assert 'join(AI_RUNTIME_DIR)' in desktop
    assert "dist-ai" in desktop
    preflight = (root / "scripts/preflight.py").read_text(encoding="utf-8")
    assert "ai_runtime_check" in preflight
    manifest = (root / "scripts/manifest.py").read_text(encoding="utf-8")
    for milestone in ("ai-runtime-tests", "ai-runtime-build", "ai-runtime-smoke"):
        assert milestone in manifest


def test_onedir_sidecar_layout_is_consistent_across_build_bundle_and_verifier() -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    build = (root / "scripts/build_release.py").read_text(encoding="utf-8")
    verifier = (root / "scripts/verify_bundle.py").read_text(encoding="utf-8")
    desktop = (root / "apps/desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    config = json.loads((root / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert "--onedir" in build
    assert "--onefile" not in build
    assert 'ROOT / "dist-sidecar/coscience-sidecar" / sidecar_binary_name()' in build
    assert 'ROOT / "dist-sidecar/coscience-sidecar" / sidecar_binary_name()' in verifier
    assert 'APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"' in verifier
    assert 'dir.join("coscience-sidecar").join(sidecar_executable_name())' in desktop
    assert config["bundle"]["resources"]["../../../dist-sidecar/coscience-sidecar"] == "coscience-sidecar"


def _load_script(name: str):
    scripts = pathlib.Path(__file__).resolve().parents[2] / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location(name, scripts / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _canary_report(canary) -> dict:
    run = canary.CanaryRun()
    for key in canary.LEG_KEYS:
        run.check(key, f"{key}_ok", True, "clean")
    cleanup = {
        "tracked": [4242, 4243],
        "groups": {"4242": 4242, "4243": 4243},
        "remaining": [],
        "clean": True,
        "app_pid": 4200,
        "app_exit_code": 0,
        "killed_by_harness": False,
    }
    canary.record_cleanup(run, cleanup)
    return run.build_report(
        canary_key="sk-build-test-a",
        header_value="header-build-test-a",
        provider_b_key="sk-build-test-b",
        provider_b_header="header-build-test-b",
        runtime={"version": "0.2.0"},
        tauri={"binary": "/tmp/coscience-desktop"},
        python={"mode": "source-venv"},
        extra={"process_cleanup": cleanup},
    )


def test_manifest_consumes_the_fail_closed_canary_record(tmp_path: pathlib.Path, monkeypatch) -> None:
    canary = _load_script("security_canary")
    manifest = _load_script("manifest")
    report = _canary_report(canary)
    path = tmp_path / "artifacts" / "security-canary.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(manifest, "ROOT", tmp_path)

    record = manifest.security_canary_record()
    assert record is not None
    assert record["full_path_verified"] is True
    assert set(record["required_legs"]) == set(canary.LEG_KEYS)
    assert set(record["executed_legs"]) == set(canary.LEG_KEYS)
    assert record["failed_legs"] == []
    assert record["unverified_legs"] == []

    partial = json.loads(json.dumps(report))
    partial["status"] = "failed"
    partial["scope"] = "partial"
    partial["full_path_verified"] = False
    partial["manifest"]["status"] = "failed"
    partial["manifest"]["full_path_verified"] = False
    path.write_text(json.dumps(partial), encoding="utf-8")
    record = manifest.security_canary_record()
    assert record is not None
    assert record["full_path_verified"] is False

    path.unlink()
    assert manifest.security_canary_record() is None


def test_manifest_status_is_fail_closed() -> None:
    manifest = _load_script("manifest")
    assert (
        manifest.manifest_status(
            missing=[],
            failed=[],
            runtime_verified=True,
            canary_full=True,
        )
        == "passed"
    )
    for kwargs in (
        {"missing": ["web-build"]},
        {"failed": ["backend-tests"]},
        {"runtime_verified": False},
        {"canary_full": False},
    ):
        base = {
            "missing": [],
            "failed": [],
            "runtime_verified": True,
            "canary_full": True,
            **kwargs,
        }
        assert manifest.manifest_status(**base) == "failed"


def test_verify_logs_rejects_a_partial_canary() -> None:
    canary = _load_script("security_canary")
    verify_logs = _load_script("verify_logs")
    report = _canary_report(canary)

    summary, problems = verify_logs.security_canary_result(report)
    assert summary["full_path_verified"] is True
    assert problems == []

    partial = json.loads(json.dumps(report))
    partial["status"] = "failed"
    partial["full_path_verified"] = False
    partial["manifest"]["status"] = "failed"
    partial["manifest"]["full_path_verified"] = False
    summary, problems = verify_logs.security_canary_result(partial)
    assert summary["full_path_verified"] is False
    assert problems and "未证明全路径通过" in problems[0]

    summary, problems = verify_logs.security_canary_result(None)
    assert summary["full_path_verified"] is False
    assert problems


def test_verify_bundle_workflow_environment_has_both_ai_runtime_names(tmp_path: pathlib.Path) -> None:
    verify_bundle = _load_script("verify_bundle")
    env = verify_bundle.workflow_environment(
        data_dir=tmp_path,
        token="bundle-token",
        ai_port=12345,
        ai_token="bundle-ai-token",
        revision="cfg_bundle",
    )
    assert env["COSCIENCE_AI_BASE_URL"] == env["COSCIENCE_AI_RUNTIME_BASE_URL"] == "http://127.0.0.1:12345"
    assert env["COSCIENCE_AI_TOKEN"] == env["COSCIENCE_AI_RUNTIME_TOKEN"] == "bundle-ai-token"
    assert env["COSCIENCE_AI_CONFIG_REVISION"] == env["COSCIENCE_AI_RUNTIME_CONFIG_REVISION"] == "cfg_bundle"
    assert "COSCIENCE_LLM_API_KEY" not in env
    assert "COSCIENCE_LLM_HEADERS" not in env
    assert not any("sk-" in value for value in env.values())


def test_verify_bundle_requires_a_real_workflow_execution() -> None:
    verify_bundle = _load_script("verify_bundle")
    complete = {key: True for key in verify_bundle.WORKFLOW_REQUIRED}
    assert verify_bundle.workflow_passed(complete) is True

    skipped = {key: True for key in verify_bundle.WORKFLOW_REQUIRED if key != "workflow_executed"}
    assert verify_bundle.workflow_passed(skipped) is False

    failed = {**complete, "task_ok": False}
    assert verify_bundle.workflow_passed(failed) is False


def test_manifest_invalid_canary_report_fails_closed(tmp_path: pathlib.Path, monkeypatch) -> None:
    manifest = _load_script("manifest")
    path = tmp_path / "artifacts" / "security-canary.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(manifest, "ROOT", tmp_path)

    record = manifest.security_canary_record()
    assert record is not None
    assert record["status"] == "invalid"
    assert record["full_path_verified"] is False
    assert record["required_legs"] == []
    assert record["problems"] == 1


def test_manifest_does_not_keep_a_stale_passing_canary(tmp_path: pathlib.Path, monkeypatch) -> None:
    canary = _load_script("security_canary")
    manifest = _load_script("manifest")
    report = _canary_report(canary)
    path = tmp_path / "artifacts" / "security-canary.json"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(manifest, "ROOT", tmp_path)

    path.write_text(json.dumps(report), encoding="utf-8")
    record = manifest.security_canary_record()
    assert record is not None and record["full_path_verified"] is True

    contradictory = json.loads(json.dumps(report))
    contradictory["checks"][0]["ok"] = False
    path.write_text(json.dumps(contradictory), encoding="utf-8")
    record = manifest.security_canary_record()
    assert record is not None
    assert record["status"] == "failed"
    assert record["full_path_verified"] is False
    assert record["claimed_status"] == "passed"

    malformed = json.loads(json.dumps(report))
    malformed["required_legs"] = 3
    path.write_text(json.dumps(malformed), encoding="utf-8")
    record = manifest.security_canary_record()
    assert record is not None
    assert record["status"] == "invalid"
    assert record["full_path_verified"] is False
    assert record["malformed"] is True


def test_verify_logs_rejects_malformed_and_contradictory_canary() -> None:
    canary = _load_script("security_canary")
    verify_logs = _load_script("verify_logs")
    report = _canary_report(canary)

    malformed = json.loads(json.dumps(report))
    malformed["problems"] = 5
    summary, problems = verify_logs.security_canary_result(malformed)
    assert summary["status"] == "invalid"
    assert summary["full_path_verified"] is False
    assert problems

    contradictory = json.loads(json.dumps(report))
    contradictory["problems"].append("contradiction")
    summary, problems = verify_logs.security_canary_result(contradictory)
    assert summary["status"] == "failed"
    assert summary["full_path_verified"] is False
    assert problems


@pytest.mark.parametrize("provider", ["provider_a", "provider_b"])
@pytest.mark.parametrize("field", ["key_sha256", "header_sha256"])
@pytest.mark.parametrize("malformed", [[], {}])
def test_nested_canary_hash_type_guards_fail_closed(
    tmp_path: pathlib.Path,
    monkeypatch,
    provider: str,
    field: str,
    malformed,
) -> None:
    canary = _load_script("security_canary")
    manifest = _load_script("manifest")
    verify_logs = _load_script("verify_logs")
    report = _canary_report(canary)
    report["canaries"][provider][field] = malformed

    assert canary.report_full_path_verified(report) is False
    summary = canary.report_summary(report)
    assert summary["status"] == "invalid"
    assert summary["claimed_status"] == "invalid"
    assert summary["malformed"] is True
    assert summary["full_path_verified"] is False
    assert summary["errors"]

    path = tmp_path / "artifacts" / "security-canary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    record = manifest.security_canary_record()
    assert record is not None
    assert record["status"] == "invalid"
    assert record["malformed"] is True
    assert record["full_path_verified"] is False

    log_summary, problems = verify_logs.security_canary_result(report)
    assert log_summary["status"] == "invalid"
    assert log_summary["malformed"] is True
    assert log_summary["full_path_verified"] is False
    assert problems
