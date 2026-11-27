"""Tests for the deterministic build fingerprint used by bundle verification."""

from __future__ import annotations

import importlib.util
import json
import pathlib


def _module():
    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "provenance.py"
    spec = importlib.util.spec_from_file_location("provenance_module", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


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
    source = module.compute_fingerprint(tmp_path)
    record = {
        "build_complete": True,
        "source": source,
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


def test_provenance_only_and_skip_both_are_rejected_without_rewriting() -> None:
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
    result = subprocess.run(
        [sys.executable, str(script), "--skip-sidecar", "--skip-app"], cwd=root, capture_output=True, text=True
    )
    assert result.returncode == 2
    after = provenance.read_bytes() if provenance.exists() else None
    assert after == before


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
    record = {
        "build_complete": True,
        "source": module.compute_fingerprint(tmp_path),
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


def test_onedir_sidecar_layout_is_consistent_across_build_bundle_and_verifier() -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    build = (root / "scripts/build_release.py").read_text(encoding="utf-8")
    verifier = (root / "scripts/verify_bundle.py").read_text(encoding="utf-8")
    desktop = (root / "apps/desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    config = json.loads((root / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert "--onedir" in build
    assert "--onefile" not in build
    assert 'ROOT / "dist-sidecar/coscience-sidecar/coscience-sidecar"' in build
    assert 'ROOT / "dist-sidecar/coscience-sidecar/coscience-sidecar"' in verifier
    assert 'APP / "Contents/Resources/coscience-sidecar/coscience-sidecar"' in verifier
    assert 'dir.join("coscience-sidecar/coscience-sidecar")' in desktop
    assert config["bundle"]["resources"]["../../../dist-sidecar/coscience-sidecar"] == "coscience-sidecar"
