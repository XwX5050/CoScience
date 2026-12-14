"""Unit tests for cross-platform model paths and China-mirror downloader."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import types


def test_default_user_data_and_models_dir_windows(monkeypatch, tmp_path: pathlib.Path) -> None:
    from app import runtime_models

    monkeypatch.setattr(runtime_models.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))

    assert runtime_models.default_user_data_dir() == tmp_path / "Roaming" / "com.coscience.local"
    assert runtime_models.default_models_dir() == tmp_path / "Local" / "CoScience" / "models"


def test_resolve_models_dir_skips_empty_meipass_for_localappdata(monkeypatch, tmp_path: pathlib.Path) -> None:
    from app import runtime_models

    meipass = tmp_path / "_meipass"
    (meipass / "runtime" / "models").mkdir(parents=True)  # Empty dir in slim Windows build
    local_models = tmp_path / "Local" / "CoScience" / "models"
    local_models.mkdir(parents=True)
    (local_models / "bge.onnx").write_bytes(b"ok")

    monkeypatch.delenv("COSCIENCE_MODELS_DIR", raising=False)
    monkeypatch.setattr(runtime_models.sys, "platform", "win32")
    monkeypatch.setattr(runtime_models.sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime_models.sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(runtime_models.sys, "executable", str(tmp_path / "bin" / "coscience-sidecar.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))

    resolved = runtime_models.resolve_models_dir(data_dir=tmp_path / "data")
    assert resolved == local_models

    # Non-empty bundled _MEIPASS still wins (macOS offline bundle behavior)
    bundled = meipass / "runtime" / "models" / "weights.bin"
    bundled.write_bytes(b"bundled")
    assert runtime_models.resolve_models_dir(data_dir=tmp_path / "data") == meipass / "runtime" / "models"


def test_configure_mineru_env_windows_fallback_and_local_override(monkeypatch, tmp_path: pathlib.Path) -> None:
    from app import runtime_models

    monkeypatch.delenv("MINERU_HOME", raising=False)
    monkeypatch.delenv("MINERU_MODEL_SOURCE", raising=False)
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.setattr(runtime_models.sys, "platform", "win32")
    monkeypatch.setattr(runtime_models.sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime_models.sys, "_MEIPASS", str(tmp_path / "_meipass"), raising=False)
    monkeypatch.setattr(runtime_models, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))

    mineru_home = runtime_models.configure_mineru_env(data_dir=tmp_path / "data")
    assert mineru_home == tmp_path / "Local" / "CoScience" / "models" / "mineru"
    assert os.environ["MINERU_MODEL_SOURCE"] == "modelscope"
    assert os.environ["HF_ENDPOINT"] == runtime_models.DEFAULT_HF_MIRROR

    # When files exist locally, switches cleanly to local source
    (mineru_home / "model.onnx").write_bytes(b"weights")
    monkeypatch.delenv("MINERU_HOME", raising=False)
    monkeypatch.delenv("MINERU_MODEL_SOURCE", raising=False)
    runtime_models.configure_mineru_env(data_dir=tmp_path / "data")
    assert os.environ["MINERU_MODEL_SOURCE"] == "local"


def test_download_models_uses_cn_mirrors_and_falls_back(monkeypatch, tmp_path: pathlib.Path) -> None:
    from app import runtime_models

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.delenv("HF_ENDPOINT", raising=False)

    embed_calls: list[dict[str, object]] = []

    class FakeTextEmbedding:
        def __init__(self, **kwargs: object) -> None:
            # HF_ENDPOINT must already be configured and offline flags cleared at import/init time
            assert os.environ.get("HF_ENDPOINT") == runtime_models.DEFAULT_HF_MIRROR
            assert "HF_HUB_OFFLINE" not in os.environ
            assert "TRANSFORMERS_OFFLINE" not in os.environ
            embed_calls.append(dict(kwargs))

    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=FakeTextEmbedding))

    repo1 = types.SimpleNamespace(name="MinerU-4_models_onnx")
    repo2 = types.SimpleNamespace(name="MinerU2.5-Pro-2605-1.2B-GGUF")
    dl_calls: list[tuple[str, str]] = []

    def fake_download_model_repo(repo, *, source=None, local_as_auto=False, reuse_ready=False):  # type: ignore[no-untyped-def]
        assert local_as_auto is True
        assert reuse_ready is True
        dl_calls.append((repo.name, str(source)))
        if repo.name == "MinerU2.5-Pro-2605-1.2B-GGUF" and source == "modelscope":
            raise RuntimeError("transient modelscope error")
        return tmp_path / "models" / "mineru" / repo.name

    monkeypatch.setitem(sys.modules, "mineru.model.registry", types.SimpleNamespace(model_repos_for_tier=lambda _tier: (repo1, repo2)))
    monkeypatch.setitem(sys.modules, "mineru.model.download", types.SimpleNamespace(download_model_repo=fake_download_model_repo))

    models_dir = tmp_path / "models"
    manifest = runtime_models.download_models(models_dir, mirror="cn")

    assert len(embed_calls) == 1
    assert embed_calls[0]["local_files_only"] is False
    assert embed_calls[0]["model_name"] == runtime_models.EMBEDDING_MODEL_NAME
    assert dl_calls == [
        ("MinerU-4_models_onnx", "modelscope"),
        ("MinerU2.5-Pro-2605-1.2B-GGUF", "modelscope"),
        ("MinerU2.5-Pro-2605-1.2B-GGUF", "huggingface"),
    ]
    assert manifest["mirror"] == "cn"
    assert manifest["hf_endpoint"] == runtime_models.DEFAULT_HF_MIRROR
    written = json.loads((models_dir / "models-manifest.json").read_text(encoding="utf-8"))
    assert written["mineru_repos"] == ["MinerU-4_models_onnx", "MinerU2.5-Pro-2605-1.2B-GGUF"]
