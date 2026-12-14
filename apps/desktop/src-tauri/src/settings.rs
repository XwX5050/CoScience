use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct ProviderModel {
    pub id: String,
    pub context: u64,
    pub display_name: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct ProviderProfile {
    pub id: String,
    pub name: String,
    pub protocol: String,
    pub base_url: String,
    pub headers: String,
    pub reasoning_effort: String,
    pub models: Vec<ProviderModel>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct RuntimeProviderConfig {
    pub provider_id: String,
    pub mode: String,
    pub protocol: String,
    pub base_url: String,
    pub model: String,
    pub headers: String,
    pub reasoning_effort: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, Default)]
pub struct AppSettings {
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub base_url: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub providers: Vec<ProviderProfile>,
    #[serde(default)]
    pub active_provider_id: String,
    #[serde(default)]
    pub active_model_id: String,
}

fn model(id: &str, context: u64, display_name: &str) -> ProviderModel {
    ProviderModel { id: id.into(), context, display_name: display_name.into() }
}

fn profile(id: &str, name: &str, base_url: &str, models: Vec<ProviderModel>) -> ProviderProfile {
    ProviderProfile {
        id: id.into(),
        name: name.into(),
        protocol: "openai-chat".into(),
        base_url: base_url.into(),
        headers: "{}".into(),
        reasoning_effort: String::new(),
        models,
    }
}

impl AppSettings {
    pub fn with_defaults() -> Self {
        let mut opencode = profile(
            "opencode-go",
            "OpenCode Go",
            "https://opencode.ai/inference/go/openai/v1",
            vec![model("deepseek-v4.1-flash", 1_000_000, "DeepSeek V4.1 Flash")],
        );
        opencode.headers = r#"{"x-opencode-session":"{env:OPENCODE_SESSION_ID}"}"#.into();
        Self {
            mode: Some("live".into()),
            base_url: Some("https://api.deepseek.com".into()),
            model: Some("deepseek-flash".into()),
            providers: vec![
                profile("kimi-platform", "Kimi 官方 API", "https://api.moonshot.cn/v1", vec![]),
                profile(
                    "kimi-code",
                    "Kimi Coding Plan",
                    "https://api.kimi.com/coding/v1",
                    vec![
                        model("k3.1-pro", 1_048_576, "Kimi K3.1 Pro"),
                        model("k3.1-pro-highspeed", 1_048_576, "Kimi K3.1 Pro Highspeed"),
                        model("k3", 262_144, "Kimi K3"),
                        model("k3-256k", 262_144, "Kimi K3 256K"),
                        model("kimi-for-coding", 262_144, "Kimi for Coding"),
                        model("kimi-for-coding-highspeed", 262_144, "Kimi for Coding Highspeed"),
                    ],
                ),
                profile(
                    "deepseek",
                    "DeepSeek 官方",
                    "https://api.deepseek.com",
                    vec![
                        model("deepseek-flash", 1_000_000, "DeepSeek V4.1 Flash"),
                        model("deepseek-v4-pro", 1_000_000, "DeepSeek V4 Pro"),
                    ],
                ),
                opencode,
            ],
            active_provider_id: "deepseek".into(),
            active_model_id: "deepseek-flash".into(),
        }
    }

    pub fn provider(&self, id: &str) -> Option<&ProviderProfile> {
        self.providers.iter().find(|provider| provider.id == id)
    }
}

pub fn read_provider_settings(path: &Path) -> AppSettings {
    let stored = std::fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str::<AppSettings>(&text).ok());
    let Some(mut settings) = stored else { return AppSettings::with_defaults() };
    if settings.providers.is_empty() {
        let legacy = settings.clone();
        settings = AppSettings::with_defaults();
        if legacy.mode.as_deref() == Some("live") {
            if let (Some(base_url), Some(model_id)) = (legacy.base_url, legacy.model) {
                let provider = profile("legacy-live", "自定义供应商", &base_url, vec![model(&model_id, 200_000, &model_id)]);
                settings.providers.push(provider);
                settings.active_provider_id = "legacy-live".into();
                settings.active_model_id = model_id.clone();
                settings.mode = Some("live".into());
                settings.base_url = Some(base_url);
                settings.model = Some(model_id);
            }
        }
    }
    settings.providers.retain(|provider| provider.id != "mock");
    settings.mode = Some("live".into());
    let active_is_valid = settings
        .provider(&settings.active_provider_id)
        .map(|provider| provider.models.iter().any(|model| model.id == settings.active_model_id))
        .unwrap_or(false);
    if !active_is_valid {
        let _ = activate_default_profile(&mut settings);
    }
    settings
}

pub fn write_provider_settings(path: &Path, settings: &AppSettings) -> Result<(), String> {
    let text = serde_json::to_string_pretty(settings).map_err(|error| error.to_string())?;
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path).map_err(|error| error.to_string())?;
    std::io::Write::write_all(&mut file, text.as_bytes()).map_err(|error| error.to_string())
}

pub fn validate_profile(provider: &ProviderProfile) -> Result<(), String> {
    if provider.id.trim().is_empty() || provider.name.trim().is_empty() {
        return Err("供应商 ID 与名称不能为空".into());
    }
    if !["openai-chat", "openai-responses", "anthropic"].contains(&provider.protocol.as_str()) {
        return Err("不支持的 API 协议".into());
    }
    if !provider.base_url.starts_with("http://") && !provider.base_url.starts_with("https://") {
        return Err("base_url 必须是 http(s) 地址".into());
    }
    if !["", "low", "high", "max"].contains(&provider.reasoning_effort.as_str()) {
        return Err("不支持的思考强度".into());
    }
    if provider.models.iter().any(|model| model.id.trim().is_empty() || model.context == 0) {
        return Err("模型 ID 不能为空，上下文必须大于 0".into());
    }
    serde_json::from_str::<BTreeMap<String, String>>(&provider.headers).map_err(|_| "请求头必须是字符串值 JSON 对象".to_string())?;
    Ok(())
}

pub fn upsert_profile(settings: &mut AppSettings, provider: ProviderProfile) -> Result<(), String> {
    validate_profile(&provider)?;
    if let Some(index) = settings.providers.iter().position(|item| item.id == provider.id) {
        settings.providers[index] = provider;
    } else {
        settings.providers.push(provider);
    }
    Ok(())
}

pub fn activate_profile(settings: &mut AppSettings, provider_id: &str, model_id: &str) -> Result<RuntimeProviderConfig, String> {
    if provider_id == "mock" {
        return Err("Mock 仅用于自动化测试，产品端已停用".into());
    }
    let provider = settings.provider(provider_id).cloned().ok_or_else(|| "供应商不存在".to_string())?;
    if !provider.models.iter().any(|model| model.id == model_id) {
        return Err("模型不属于当前供应商".into());
    }
    settings.active_provider_id = provider_id.into();
    settings.active_model_id = model_id.into();
    settings.mode = Some("live".into());
    settings.base_url = Some(provider.base_url.clone());
    settings.model = Some(model_id.into());
    Ok(RuntimeProviderConfig {
        provider_id: provider.id.clone(),
        mode: "live".into(),
        protocol: provider.protocol.clone(),
        base_url: provider.base_url.clone(),
        model: model_id.into(),
        headers: provider.headers.clone(),
        reasoning_effort: provider.reasoning_effort.clone(),
    })
}

pub fn activate_default_profile(settings: &mut AppSettings) -> Result<RuntimeProviderConfig, String> {
    if settings.provider("deepseek").is_some() {
        if let Ok(runtime) = activate_profile(settings, "deepseek", "deepseek-flash") {
            return Ok(runtime);
        }
    }
    let (provider_id, model_id) = settings
        .providers
        .iter()
        .filter(|provider| provider.id != "mock")
        .find_map(|provider| provider.models.first().map(|model| (provider.id.clone(), model.id.clone())))
        .ok_or_else(|| "请至少配置一个真实 API 模型".to_string())?;
    activate_profile(settings, &provider_id, &model_id)
}

pub fn delete_profile(settings: &mut AppSettings, provider_id: &str) -> Result<(), String> {
    let mut candidate = settings.clone();
    let index = candidate.providers.iter().position(|provider| provider.id == provider_id).ok_or_else(|| "供应商不存在".to_string())?;
    candidate.providers.remove(index);
    if candidate.active_provider_id == provider_id {
        activate_default_profile(&mut candidate)?;
    }
    *settings = candidate;
    Ok(())
}

fn substitute(input: &str, prefix: &str, mut resolve: impl FnMut(&str) -> String) -> String {
    let marker = format!("{{{prefix}:");
    let mut remaining = input;
    let mut output = String::new();
    while let Some(start) = remaining.find(&marker) {
        output.push_str(&remaining[..start]);
        let value = &remaining[start + marker.len()..];
        let Some(end) = value.find('}') else {
            output.push_str(&remaining[start..]);
            return output;
        };
        output.push_str(&resolve(&value[..end]));
        remaining = &value[end + 1..];
    }
    output.push_str(remaining);
    output
}

pub fn keychain_account(provider_id: &str) -> String {
    if provider_id == "legacy-live" {
        "llm-api-key".into()
    } else {
        format!("llm-api-key-{provider_id}")
    }
}

pub fn resolve_headers(source: &str) -> Result<BTreeMap<String, String>, String> {
    let raw = serde_json::from_str::<BTreeMap<String, String>>(source).map_err(|_| "请求头必须是字符串值 JSON 对象".to_string())?;
    Ok(raw
        .into_iter()
        .map(|(key, value)| {
            let value = substitute(&value, "env", |name| std::env::var(name).unwrap_or_default());
            let value = substitute(&value, "file", |path| {
                let expanded = if let Some(rest) = path.strip_prefix("~/") {
                    std::env::var_os("HOME")
                        .or_else(|| std::env::var_os("USERPROFILE"))
                        .map(PathBuf::from)
                        .unwrap_or_default()
                        .join(rest)
                } else {
                    PathBuf::from(path)
                };
                std::fs::read_to_string(expanded).unwrap_or_default().trim_end_matches(['\r', '\n']).to_string()
            });
            (key, value)
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_file(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!("coscience-{name}-{}.json", std::process::id()))
    }

    #[test]
    fn default_profiles_separate_kimi_platform_and_coding_plan() {
        let settings = AppSettings::with_defaults();
        assert_eq!(settings.providers.len(), 4);
        let platform = settings.provider("kimi-platform").unwrap();
        let coding = settings.provider("kimi-code").unwrap();
        assert_eq!(platform.base_url, "https://api.moonshot.cn/v1");
        assert_eq!(coding.base_url, "https://api.kimi.com/coding/v1");
        assert!(platform.models.is_empty());
        assert_eq!(coding.models.len(), 6);
        assert_eq!(settings.active_provider_id, "deepseek");
        assert!(settings.provider("mock").is_none());
    }

    #[test]
    fn provider_settings_roundtrip_keeps_models_and_never_contains_keys() {
        let path = temp_file("profiles");
        let mut settings = AppSettings::with_defaults();
        activate_profile(&mut settings, "deepseek", "deepseek-flash").unwrap();
        write_provider_settings(&path, &settings).unwrap();
        let loaded = read_provider_settings(&path);
        assert_eq!(loaded.active_provider_id, "deepseek");
        assert_eq!(loaded.active_model_id, "deepseek-flash");
        assert_eq!(loaded.provider("deepseek").unwrap().models.len(), 2);
        let text = std::fs::read_to_string(&path).unwrap();
        assert!(!text.contains("api_key") && !text.contains("sk-"));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn activation_uses_the_selected_protocol_model_and_effort() {
        let mut settings = AppSettings::with_defaults();
        let mut provider = settings.provider("deepseek").unwrap().clone();
        provider.protocol = "anthropic".into();
        provider.base_url = "https://api.deepseek.com/anthropic".into();
        provider.reasoning_effort = "high".into();
        upsert_profile(&mut settings, provider).unwrap();
        let runtime = activate_profile(&mut settings, "deepseek", "deepseek-v4-pro").unwrap();
        assert_eq!(runtime.mode, "live");
        assert_eq!(runtime.protocol, "anthropic");
        assert_eq!(runtime.base_url, "https://api.deepseek.com/anthropic");
        assert_eq!(runtime.model, "deepseek-v4-pro");
        assert_eq!(runtime.reasoning_effort, "high");
    }

    #[test]
    fn activation_rejects_a_missing_model_and_invalid_protocol() {
        let mut settings = AppSettings::with_defaults();
        assert!(activate_profile(&mut settings, "kimi-platform", "missing").is_err());
        let mut provider = settings.provider("deepseek").unwrap().clone();
        provider.protocol = "unsupported".into();
        assert!(upsert_profile(&mut settings, provider).is_err());
    }

    #[test]
    fn deleting_the_active_profile_switches_to_another_real_model() {
        let mut settings = AppSettings::with_defaults();
        activate_profile(&mut settings, "deepseek", "deepseek-flash").unwrap();
        delete_profile(&mut settings, "deepseek").unwrap();
        assert_eq!(settings.active_provider_id, "kimi-code");
        assert_eq!(settings.active_model_id, "k3.1-pro");
        assert!(settings.provider("deepseek").is_none());
        assert!(settings.provider("mock").is_none());

        let mut only = AppSettings::with_defaults();
        only.providers = vec![only.provider("deepseek").unwrap().clone()];
        activate_profile(&mut only, "deepseek", "deepseek-flash").unwrap();
        assert!(delete_profile(&mut only, "deepseek").is_err());
        assert!(only.provider("deepseek").is_some());
    }

    #[test]
    fn stored_mock_profile_migrates_to_a_real_model() {
        let path = temp_file("mock-migration");
        let mut stored = AppSettings::with_defaults();
        stored.providers.push(profile("mock", "CoScience Mock", "http://127.0.0.1:8765/mock/v1", vec![model("coscience-mock-1", 200_000, "CoScience Mock")]));
        stored.active_provider_id = "mock".into();
        stored.active_model_id = "coscience-mock-1".into();
        stored.mode = Some("mock".into());
        write_provider_settings(&path, &stored).unwrap();

        let loaded = read_provider_settings(&path);
        assert!(loaded.provider("mock").is_none());
        assert_eq!(loaded.active_provider_id, "deepseek");
        assert_eq!(loaded.active_model_id, "deepseek-flash");
        assert_eq!(loaded.mode.as_deref(), Some("live"));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn dynamic_headers_support_environment_and_file_references() {
        let secret = temp_file("header-secret");
        std::fs::write(&secret, "file-token\n").unwrap();
        std::env::set_var("COSCIENCE_TEST_TEAM", "research");
        let source = serde_json::json!({
            "X-Team": "{env:COSCIENCE_TEST_TEAM}",
            "X-Token": format!("{{file:{}}}", secret.display()),
        })
        .to_string();
        let headers = resolve_headers(&source).unwrap();
        assert_eq!(headers.get("X-Team").map(String::as_str), Some("research"));
        assert_eq!(headers.get("X-Token").map(String::as_str), Some("file-token"));
        assert!(resolve_headers(r#"{"X-Numeric":1}"#).is_err());
        let _ = std::fs::remove_file(secret);
    }

    #[test]
    fn keychain_accounts_are_independent_and_legacy_compatible() {
        assert_eq!(keychain_account("kimi-code"), "llm-api-key-kimi-code");
        assert_eq!(keychain_account("kimi-platform"), "llm-api-key-kimi-platform");
        assert_eq!(keychain_account("legacy-live"), "llm-api-key");
    }
}
