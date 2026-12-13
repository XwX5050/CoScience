"""Persistence for non-sensitive runtime model settings.

Only mode/base_url/model are stored in SQLite. Provider API keys and custom
authorization headers live exclusively in the OS keychain and the local AI
runtime process; they are never written to this table, logs, exports or the
WebView.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from ..config import Settings
from ..errors import CoScienceError
from ..models import Setting

KEY = "llm_runtime"
META_KEY = "ai_runtime_meta"
ALLOWED_MODES = {"live", "mock", "replay"}
ALLOWED_PROTOCOLS = {"openai-chat", "openai-responses", "anthropic"}
ALLOWED_EFFORTS = {"", "low", "high", "max"}


def _reject(message: str) -> None:
    raise CoScienceError("VALIDATION_FAILED", message=message)


def validate_mode(mode: Any) -> str:
    if not isinstance(mode, str) or mode not in ALLOWED_MODES:
        _reject("模式不合法，必须是 live/mock/replay。")
    return mode


def normalize_base_url(value: Any) -> str:
    """A usable http(s) base URL: host present, no credentials, no whitespace."""
    if not isinstance(value, str):
        _reject("base_url 必须是 http(s) 地址。")
    text = value.strip().rstrip("/")
    if not text or any(character.isspace() or ord(character) < 32 for character in text):
        _reject("base_url 必须是 http(s) 地址。")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        _reject("base_url 必须是 http(s) 地址。")
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        _reject("base_url 必须是带主机名的 http(s) 地址。")
    if parts.username is not None or parts.password is not None:
        _reject("base_url 不能包含用户名或密码。")
    if port is not None and not 0 < port < 65536:
        _reject("base_url 端口不合法。")
    return text


def normalize_model(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        _reject("llm_model 必须是非空字符串。")
    return value.strip()


def _sanitized_stored(value: Any) -> dict[str, Any]:
    """The persisted shape: only mode/base_url/model, all valid.

    Legacy databases may hold non-dict values, extra keys (including an old
    ``api_key``) or invalid entries. Everything outside the whitelist is
    dropped so a later read, PUT or log cannot replay it.
    """
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, Any] = {}
    mode = value.get("mode")
    if isinstance(mode, str) and mode in ALLOWED_MODES:
        cleaned["mode"] = mode
    for key, normalizer in (("base_url", normalize_base_url), ("model", normalize_model)):
        if key not in value:
            continue
        try:
            cleaned[key] = normalizer(value[key])
        except CoScienceError:
            pass
    return cleaned


def _sanitized_meta(value: Any) -> dict[str, Any]:
    """The persisted provider metadata: public identifiers only."""
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, Any] = {}
    provider_id = value.get("provider_id")
    if isinstance(provider_id, str) and provider_id.strip() and len(provider_id) <= 120:
        cleaned["provider_id"] = provider_id.strip()
    protocol = value.get("protocol")
    if isinstance(protocol, str) and protocol in ALLOWED_PROTOCOLS:
        cleaned["protocol"] = protocol
    effort = value.get("reasoning_effort")
    if isinstance(effort, str) and effort in ALLOWED_EFFORTS:
        cleaned["reasoning_effort"] = effort
    revision = value.get("config_revision")
    if isinstance(revision, str) and len(revision) <= 64:
        cleaned["config_revision"] = revision
    return cleaned


def load_runtime_settings(session: Session, settings: Settings) -> dict[str, Any]:
    row = session.get(Setting, KEY)
    if row is not None:
        raw = row.value_json
        data = _sanitized_stored(raw)
        if not isinstance(raw, dict) or raw != data:
            # Repair legacy junk once at startup; api_key and unknown keys are
            # never carried into a later save or log line.
            row.value_json = data
        base_url = data.get("base_url")
        model = data.get("model")
        mode = data.get("mode")
        if isinstance(base_url, str):
            settings.llm_base_url = base_url
        if isinstance(model, str):
            settings.llm_model = model
        if isinstance(mode, str) and mode in ALLOWED_MODES:
            if not settings.allow_mock:
                settings.mode = "live"
            else:
                # A persisted live choice is never silently rewritten to mock.
                # Missing runtime/key configuration must surface as a degraded
                # runtime or SIDECAR_UNAVAILABLE, not as offline mock output.
                settings.mode = mode
    meta_row = session.get(Setting, META_KEY)
    if meta_row is not None:
        raw_meta = meta_row.value_json
        meta = _sanitized_meta(raw_meta)
        if not isinstance(raw_meta, dict) or raw_meta != meta:
            meta_row.value_json = meta
        if "provider_id" in meta:
            # One authoritative provider id: the runtime profile and the legacy
            # provider field must never disagree after a reload.
            settings.llm_provider = meta["provider_id"]
            settings.ai_runtime_provider_profile_id = meta["provider_id"]
        if "protocol" in meta:
            settings.llm_protocol = meta["protocol"]
        if "reasoning_effort" in meta:
            settings.llm_reasoning_effort = meta["reasoning_effort"]
        if "config_revision" in meta:
            settings.ai_runtime_config_revision = meta["config_revision"]
    return {"base_url": settings.llm_base_url, "model": settings.llm_model, "mode": settings.mode}


def ensure_transition_supported(
    settings: Settings,
    *,
    mode: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> None:
    """Refuse a runtime configuration the process could not honestly use.

    Reuses ``Settings.is_mock_endpoint`` after ``normalize_base_url`` so the
    settings page and the startup gate agree on what "mock endpoint" means.
    """
    effective_mode = mode if mode is not None else settings.mode
    if effective_mode == "mock" and not settings.allow_mock:
        raise CoScienceError("VALIDATION_FAILED", message="当前产品仅支持真实 API 模型，Mock 仅用于自动化测试。")
    if effective_mode == "mock" and not settings.mock_stub_enabled:
        raise CoScienceError(
            "VALIDATION_FAILED",
            message="mock 模式依赖本地 /mock/v1 端点，但 mock_stub_enabled=false 已将其关闭。",
        )
    if effective_mode == "live":
        candidate = settings.model_copy(
            update={
                "llm_base_url": base_url if base_url is not None else settings.llm_base_url,
                "llm_model": model if model is not None else settings.llm_model,
            }
        )
        candidate_base_url = candidate.llm_base_url if isinstance(candidate.llm_base_url, str) else ""
        if not candidate_base_url.strip():
            raise CoScienceError("MODEL_AUTH_FAILED", message="未配置模型地址（base_url），无法启用 live 模式。")
        try:
            normalize_base_url(candidate_base_url)
        except CoScienceError as error:
            raise CoScienceError("MODEL_AUTH_FAILED", message=f"模型地址不可用：{error.message}") from error
        candidate_model = candidate.llm_model if isinstance(candidate.llm_model, str) else ""
        if not candidate_model.strip():
            raise CoScienceError("MODEL_AUTH_FAILED", message="未配置模型名称（llm_model），无法启用 live 模式。")
        runtime_url = candidate.ai_runtime_base_url if isinstance(candidate.ai_runtime_base_url, str) else ""
        if not runtime_url.strip():
            raise CoScienceError(
                "MODEL_AUTH_FAILED",
                message="未配置本地 AI runtime（地址与请求令牌），无法启用 live 模式。",
            )
        try:
            normalize_base_url(runtime_url)
        except CoScienceError as error:
            raise CoScienceError("MODEL_AUTH_FAILED", message=f"本地 AI runtime 地址不可用：{error.message}") from error
        if candidate.ai_runtime_is_mock:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式不能指向本地 Mock runtime。")
        if not candidate.ai_runtime_configured:
            raise CoScienceError(
                "MODEL_AUTH_FAILED",
                message="未配置本地 AI runtime（地址与请求令牌），无法启用 live 模式。",
            )
        if candidate.is_mock_endpoint:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式不能指向本地 Mock 端点。")
        if not candidate.live_configured:
            raise CoScienceError("MODEL_AUTH_FAILED", message="live 模式配置不完整，无法启用。")


def save_runtime_settings(
    session: Session,
    settings: Settings,
    *,
    mode: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    # Validate every supplied field before touching the row or runtime Settings,
    # so a rejected request leaves both exactly as they were.
    validated_mode = validate_mode(mode) if mode is not None else None
    validated_base_url = normalize_base_url(base_url) if base_url is not None else None
    validated_model = normalize_model(model) if model is not None else None
    ensure_transition_supported(
        settings,
        mode=validated_mode,
        base_url=validated_base_url,
        model=validated_model,
    )
    row = session.get(Setting, KEY)
    if row is None:
        row = Setting(key=KEY, value_json={})
        session.add(row)
    value = _sanitized_stored(row.value_json)
    if validated_mode is not None:
        value["mode"] = validated_mode
        settings.mode = validated_mode
    if validated_base_url is not None:
        value["base_url"] = validated_base_url
        settings.llm_base_url = validated_base_url
    if validated_model is not None:
        value["model"] = validated_model
        settings.llm_model = validated_model
    row.value_json = value
    return value


def save_provider_runtime(
    session: Session,
    settings: Settings,
    *,
    provider_id: Any,
    mode: Any,
    protocol: Any,
    base_url: Any,
    model: Any,
    reasoning_effort: Any,
    config_revision: Any,
) -> dict[str, Any]:
    """Persist the non-secret half of a provider switch.

    Provider keys and custom authorization headers belong to the local AI
    runtime and are injected by the desktop shell; they never pass through this
    function, SQLite or the WebView.
    """
    if not isinstance(provider_id, str) or not provider_id.strip():
        _reject("provider_id 必须是非空字符串。")
    if not isinstance(protocol, str) or protocol not in ALLOWED_PROTOCOLS:
        _reject("API 协议不合法。")
    if not isinstance(reasoning_effort, str) or reasoning_effort not in ALLOWED_EFFORTS:
        _reject("思考强度不合法。")
    if config_revision is None:
        config_revision = ""
    if not isinstance(config_revision, str) or len(config_revision) > 64:
        _reject("config_revision 必须是长度不超过 64 的字符串。")

    validated_mode = validate_mode(mode)
    validated_base_url = normalize_base_url(base_url)
    validated_model = normalize_model(model)
    candidate = settings.model_copy(
        update={
            "mode": validated_mode,
            "llm_provider": provider_id.strip(),
            "ai_runtime_provider_profile_id": provider_id.strip(),
            "llm_protocol": protocol,
            "llm_base_url": validated_base_url,
            "llm_model": validated_model,
            "llm_reasoning_effort": reasoning_effort,
            "ai_runtime_config_revision": config_revision.strip(),
        }
    )
    ensure_transition_supported(candidate)

    row = session.get(Setting, KEY)
    if row is None:
        row = Setting(key=KEY, value_json={})
        session.add(row)
    value = _sanitized_stored(row.value_json)
    value.update({"mode": validated_mode, "base_url": validated_base_url, "model": validated_model})
    row.value_json = value
    meta = {
        "provider_id": provider_id.strip(),
        "protocol": protocol,
        "reasoning_effort": reasoning_effort,
        "config_revision": config_revision.strip(),
    }
    meta_row = session.get(Setting, META_KEY)
    if meta_row is None:
        session.add(Setting(key=META_KEY, value_json=meta))
    else:
        meta_row.value_json = meta

    settings.mode = validated_mode
    settings.llm_provider = provider_id.strip()
    settings.ai_runtime_provider_profile_id = provider_id.strip()
    settings.llm_protocol = protocol
    settings.llm_base_url = validated_base_url
    settings.llm_model = validated_model
    settings.llm_reasoning_effort = reasoning_effort
    settings.ai_runtime_config_revision = config_revision.strip()
    return value
