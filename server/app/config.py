"""Typed runtime configuration for the CoScience sidecar.

Only non-sensitive values live here. API keys are read from the environment
(injected by the Tauri shell from the OS keychain, or by the developer shell in
browser mode) and never persisted to SQLite, logs or exports.
"""

from __future__ import annotations

import os
import pathlib
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="COSCIENCE_", env_file=".env", extra="ignore")

    mode: Literal["live", "mock", "replay"] = "mock"
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: pathlib.Path = Field(default=REPO_ROOT / ".coscience")
    schema_version: int = 1

    # Allowed browser origins (dev + Tauri custom scheme). Direct non-browser
    # clients (curl, tests) send no Origin header and are accepted by the
    # handshake token check instead.
    allowed_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    )

    llm_base_url: str = "http://127.0.0.1:8765/mock/v1"
    llm_api_key: str = ""
    llm_model: str = "coscience-mock-1"
    llm_protocol: Literal["openai-chat", "openai-responses", "anthropic"] = "openai-chat"
    llm_headers: dict[str, str] = Field(default_factory=dict)
    llm_reasoning_effort: str = ""
    llm_provider: str = ""
    llm_timeout_seconds: float = 90.0
    llm_max_concurrency: int = 4
    llm_temperature: float = 0.0
    llm_max_output_tokens: int = 4000
    # Live answer stages stream from the supplier. The local Mock/Replay stubs
    # stay non-streaming and deterministic; the gateway still emits one
    # coalesced provisional delta for them before completion.
    llm_stream_enabled: bool = True
    llm_stream_max_bytes: int = 8 * 1024 * 1024

    # Local AI runtime wiring. Only the loopback base URL, request token and
    # non-secret provider metadata live here; provider keys stay in the OS
    # keychain and are injected into the runtime by the desktop shell.
    ai_runtime_base_url: str = ""
    ai_runtime_token: str = ""
    ai_runtime_config_revision: str = ""
    ai_runtime_provider_profile_id: str = ""
    ai_runtime_required: bool = True

    vector_search: bool = False
    embedding_model_dir: pathlib.Path | None = None
    embedding_model: str = "BAAI/bge-small-zh-v1.5"

    task_deadline_seconds: int = 1800
    allow_mock: bool = True
    log_dir: pathlib.Path = REPO_ROOT / "artifacts" / "logs"
    mock_stub_enabled: bool = True

    @field_validator("embedding_model_dir", mode="before")
    @classmethod
    def _optional_path(cls, value: object) -> object:
        if value in (None, ""):
            return None
        return cls._expand(value) if isinstance(value, str) else value

    @field_validator("data_dir", "log_dir", mode="before")
    @classmethod
    def _expand(cls, value: object) -> object:
        if isinstance(value, str):
            expanded = os.path.expanduser(value)
            path = pathlib.Path(expanded)
            return path if path.is_absolute() else (REPO_ROOT / path)
        return value

    @property
    def projects_dir(self) -> pathlib.Path:
        return self.data_dir / "projects"

    @property
    def runtime_dir(self) -> pathlib.Path:
        return self.data_dir / "runtime"

    @property
    def db_path(self) -> pathlib.Path:
        return self.data_dir / "coscience.sqlite3"

    @property
    def handshake_path(self) -> pathlib.Path:
        return self.runtime_dir / "handshake.json"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.projects_dir, self.runtime_dir, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)

    @property
    def is_mock_endpoint(self) -> bool:
        """True when the configured endpoint is the local Mock stub."""
        url = (self.llm_base_url or "").strip().rstrip("/").lower()
        return "/mock/" in url or url.endswith("/mock") or url.endswith("/mock/v1")

    @property
    def ai_runtime_is_mock(self) -> bool:
        url = (self.ai_runtime_base_url or "").strip().rstrip("/").lower()
        return "/mock/" in url or url.endswith("/mock") or url.endswith("/mock/v1")

    @property
    def ai_runtime_configured(self) -> bool:
        """The loopback runtime can be addressed and names a model."""
        return bool(
            self.ai_runtime_base_url.strip()
            and self.ai_runtime_token.strip()
            and self.llm_model.strip()
            and not self.ai_runtime_is_mock
        )

    @property
    def live_configured(self) -> bool:
        """Whether a live model can be called with the current wiring.

        New contract calls only need the local AI runtime. While the legacy
        adapter path still serves the stages that have not migrated, a
        key-based configuration is also accepted so those stages keep working.
        """
        return bool(self.ai_runtime_configured or (self.llm_api_key and self.llm_base_url and self.llm_model and not self.is_mock_endpoint))


@lru_cache
def get_settings() -> Settings:
    return Settings()
