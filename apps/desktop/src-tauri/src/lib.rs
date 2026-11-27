//! Tauri 2 desktop shell: owns the sidecar lifecycle and the handshake token.
//!
//! The token is generated per launch, passed to the sidecar as an environment
//! variable, and returned to the WebView through `get_bootstrap_config`. It is
//! never written to SQLite, logs or the frontend bundle. In production the
//! Python sidecar should be bundled as a PyInstaller binary named
//! `coscience-sidecar` in the Tauri resource directory; in development we fall
//! back to `server/.venv/bin/python scripts/serve.py`.
//!
//! Readiness is decided by `GET /ready` (database, migrations, writable data
//! dir), not merely by an open TCP port. Port conflicts are detected before
//! spawning and the shell walks to the next candidate port. Startup failures are
//! surfaced to the WebView via `get_sidecar_status` so the UI can show a
//! recoverable banner instead of a blank window.

mod settings;

use settings::{
    activate_default_profile, activate_profile, delete_profile, keychain_account, read_provider_settings, resolve_headers, upsert_profile,
    write_provider_settings, AppSettings, ProviderModel, ProviderProfile, RuntimeProviderConfig,
};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, State};

#[derive(Clone, Serialize)]
pub struct BootstrapConfig {
    pub base_url: String,
    pub token: String,
    pub port: u16,
}

#[derive(Clone, Serialize)]
pub struct SidecarStatus {
    pub ready: bool,
    pub process_alive: bool,
    pub starting: bool,
    pub error: Option<String>,
    pub warning: Option<String>,
    pub port: Option<u16>,
    pub hot_applied: bool,
}

 #[derive(Clone, Serialize)]
pub struct AppSettingsView {
    pub mode: String,
    pub base_url: String,
    pub model: String,
    pub key_configured: bool,
}

#[derive(Clone, Deserialize)]
pub struct AppSettingsPayload {
    pub mode: String,
    pub base_url: String,
    pub model: String,
    pub api_key: Option<String>,
}

#[derive(Clone, Serialize)]
pub struct ProviderView {
    pub id: String,
    pub name: String,
    pub protocol: String,
    pub base_url: String,
    pub headers: String,
    pub reasoning_effort: String,
    pub models: Vec<ProviderModel>,
    pub key_configured: bool,
    pub active: bool,
}

#[derive(Clone, Serialize)]
pub struct ProviderSettingsView {
    pub providers: Vec<ProviderView>,
    pub active_provider_id: String,
    pub active_model_id: String,
    pub mode: String,
}

#[derive(Clone, Deserialize)]
pub struct SaveProviderPayload {
    pub provider: ProviderProfile,
    pub active_model_id: String,
    pub api_key: Option<String>,
}

#[derive(Clone, Deserialize)]
pub struct DeleteProviderPayload {
    pub provider_id: String,
}

#[derive(Default)]
pub struct SidecarState {
    child: Mutex<Option<Child>>,
    config: Mutex<Option<BootstrapConfig>>,
    error: Mutex<Option<String>>,
    warning: Mutex<Option<String>>,
    starting: Mutex<bool>,
    shutting_down: Mutex<bool>,
}

fn is_starting(state: &SidecarState) -> bool {
    state.starting.lock().map(|starting| *starting).unwrap_or(false)
}

fn is_shutting_down(state: &SidecarState) -> bool {
    state.shutting_down.lock().map(|shutting_down| *shutting_down).unwrap_or(false)
}

fn begin_launch(state: &SidecarState) -> Result<(), String> {
    if is_shutting_down(state) {
        return Err("应用正在退出，无法启动本地服务".to_string());
    }
    let mut starting = state.starting.lock().map_err(|_| "starting lock poisoned")?;
    if *starting {
        return Err("本地服务正在启动".to_string());
    }
    *starting = true;
    if let Ok(mut error) = state.error.lock() {
        *error = None;
    }
    Ok(())
}

fn finish_launch(state: &SidecarState) {
    if let Ok(mut starting) = state.starting.lock() {
        *starting = false;
    }
}

fn begin_shutdown(state: &SidecarState) {
    if let Ok(mut shutting_down) = state.shutting_down.lock() {
        *shutting_down = true;
    }
    stop_child(state);
}

fn path_from_env(name: &str) -> Option<PathBuf> {
    std::env::var_os(name).filter(|value| !value.is_empty()).map(PathBuf::from)
}

fn settings_path(app: &AppHandle) -> Result<PathBuf, String> {
    if let Some(path) = path_from_env("COSCIENCE_SETTINGS_PATH") {
        return Ok(path);
    }
    let dir = app.path().app_data_dir().map_err(|error| error.to_string())?;
    std::fs::create_dir_all(&dir).map_err(|error| error.to_string())?;
    Ok(dir.join("settings.json"))
}

fn read_settings_file(path: &std::path::Path) -> AppSettings {
    read_provider_settings(path)
}

fn write_settings_file(path: &std::path::Path, settings: &AppSettings) -> Result<(), String> {
    write_provider_settings(path, settings)
}

fn keychain_key() -> Option<String> {
    keyring::Entry::new("com.coscience.local", "llm-api-key")
        .ok()
        .and_then(|entry| entry.get_password().ok())
}

fn provider_keychain_key(provider_id: &str) -> Option<String> {
    keyring::Entry::new("com.coscience.local", &keychain_account(provider_id))
        .ok()
        .and_then(|entry| entry.get_password().ok())
}

struct ProviderKeyRead {
    key: Option<String>,
    timed_out: bool,
}

const KEYCHAIN_READ_TIMEOUT: Duration = Duration::from_secs(5);

/// Bounded keychain read: a blocked keychain call must not stop the sidecar
/// from starting. The worker thread is detached and is never joined; a late
/// result is dropped with the channel.
fn read_key_with_timeout<F>(timeout: Duration, read: F) -> ProviderKeyRead
where
    F: FnOnce() -> Option<String> + Send + 'static,
{
    let (sender, receiver) = mpsc::channel();
    let worker = std::thread::Builder::new().name("keychain-read".into()).spawn(move || {
        let _ = sender.send(read());
    });
    if worker.is_err() {
        return ProviderKeyRead { key: None, timed_out: false };
    }
    match receiver.recv_timeout(timeout) {
        Ok(key) => ProviderKeyRead { key, timed_out: false },
        Err(RecvTimeoutError::Timeout) => ProviderKeyRead { key: None, timed_out: true },
        Err(RecvTimeoutError::Disconnected) => ProviderKeyRead { key: None, timed_out: false },
    }
}

fn provider_keychain_key_with_timeout(provider_id: &str) -> ProviderKeyRead {
    let provider_id = provider_id.to_string();
    read_key_with_timeout(KEYCHAIN_READ_TIMEOUT, move || provider_keychain_key(&provider_id))
}

fn random_token() -> Result<String, String> {
    #[cfg(unix)]
    {
        let mut buffer = [0u8; 32];
        std::fs::File::open("/dev/urandom")
            .and_then(|mut file| file.read_exact(&mut buffer))
            .map_err(|error| error.to_string())?;
        return Ok(buffer.iter().map(|byte| format!("{byte:02x}")).collect());
    }
    #[cfg(not(unix))]
    {
        // Windows is a later packaging target; use a per-launch value from the
        // OS random source exposed by std when available via the shell later.
        let seed = format!("{:?}-{}", std::time::SystemTime::now(), std::process::id());
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        use std::hash::{Hash, Hasher};
        seed.hash(&mut hasher);
        Ok(format!("{:016x}{:016x}", hasher.finish(), std::process::id()))
    }
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../..").canonicalize().unwrap_or_else(|_| PathBuf::from("."))
}

fn bundled_sidecar(app: &AppHandle) -> Option<PathBuf> {
    app.path().resource_dir().ok().map(|dir| dir.join("coscience-sidecar/coscience-sidecar")).filter(|path| path.exists())
}

/// Pick the first free loopback port, starting at `preferred`.
fn pick_port(preferred: u16) -> Result<u16, String> {
    for offset in 0..20u16 {
        let port = preferred.saturating_add(offset);
        match TcpListener::bind(("127.0.0.1", port)) {
            Ok(listener) => {
                drop(listener);
                return Ok(port);
            }
            Err(_) => continue,
        }
    }
    Err(format!("本地端口 {preferred}–{} 均被占用", preferred.saturating_add(19)))
}

/// A real readiness probe: HTTP 200 from `/ready`, which checks DB, migrations
/// and data-directory writability.
fn probe_ready(port: u16) -> bool {
    let address: SocketAddr = match format!("127.0.0.1:{port}").parse() {
        Ok(address) => address,
        Err(_) => return false,
    };
    let mut stream = match TcpStream::connect_timeout(&address, Duration::from_millis(400)) {
        Ok(stream) => stream,
        Err(_) => return false,
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let request = format!("GET /ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = String::new();
    if stream.read_to_string(&mut response).is_err() {
        return false;
    }
    (response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200"))
        && response.contains("\"status\":\"ready\"")
}

#[derive(Debug)]
enum RuntimeApplyError {
    Unavailable(String),
    Rejected(String),
}

fn apply_provider_runtime(
    config: &BootstrapConfig,
    runtime: &RuntimeProviderConfig,
    headers: std::collections::BTreeMap<String, String>,
    key: Option<String>,
) -> Result<(), RuntimeApplyError> {
    let body = serde_json::json!({
        "provider_id": runtime.provider_id,
        "mode": runtime.mode,
        "protocol": runtime.protocol,
        "base_url": runtime.base_url,
        "model": runtime.model,
        "headers": headers,
        "reasoning_effort": runtime.reasoning_effort,
        "api_key": key.unwrap_or_default(),
    })
    .to_string();
    let address: SocketAddr = format!("127.0.0.1:{}", config.port).parse().map_err(|error| RuntimeApplyError::Unavailable(format!("本地服务地址无效: {error}")))?;
    let mut stream = TcpStream::connect_timeout(&address, Duration::from_secs(2))
        .map_err(|error| RuntimeApplyError::Unavailable(format!("无法连接当前本地服务: {error}")))?;
    stream.set_read_timeout(Some(Duration::from_secs(5))).map_err(|error| RuntimeApplyError::Unavailable(error.to_string()))?;
    stream.set_write_timeout(Some(Duration::from_secs(5))).map_err(|error| RuntimeApplyError::Unavailable(error.to_string()))?;
    let request = format!(
        "PUT /api/v1/settings/provider HTTP/1.0\r\nHost: 127.0.0.1:{}\r\nX-CoScience-Token: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        config.port,
        config.token,
        body.len(),
        body,
    );
    stream.write_all(request.as_bytes()).map_err(|error| RuntimeApplyError::Unavailable(format!("无法发送模型配置: {error}")))?;
    let mut response = String::new();
    stream.read_to_string(&mut response).map_err(|error| RuntimeApplyError::Unavailable(format!("无法读取模型配置结果: {error}")))?;
    let status = response
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|value| value.parse::<u16>().ok())
        .unwrap_or(0);
    if status == 200 {
        return Ok(());
    }
    let response_body = response.split_once("\r\n\r\n").map(|(_, body)| body).unwrap_or("");
    let message = serde_json::from_str::<serde_json::Value>(response_body)
        .ok()
        .and_then(|value| value.get("message").and_then(|message| message.as_str()).map(str::to_string))
        .unwrap_or_else(|| format!("本地服务返回 HTTP {status}"));
    if (400..500).contains(&status) {
        Err(RuntimeApplyError::Rejected(message))
    } else {
        Err(RuntimeApplyError::Unavailable(message))
    }
}

fn spawn_sidecar(app: &AppHandle, state: &SidecarState, port: u16, token: &str) -> Result<BootstrapConfig, String> {
    let data_dir = match path_from_env("COSCIENCE_DATA_DIR") {
        Some(path) => path,
        None => app.path().app_data_dir().map_err(|error| error.to_string())?,
    };
    std::fs::create_dir_all(&data_dir).map_err(|error| error.to_string())?;
    let log_dir = data_dir.join("logs");
    std::fs::create_dir_all(&log_dir).map_err(|error| error.to_string())?;
    let log_path = log_dir.join("sidecar.log");
    let log_file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .map_err(|error| format!("无法创建 sidecar 日志 {}: {error}", log_path.display()))?;
    let log_file_err = log_file.try_clone().map_err(|error| error.to_string())?;

    let root = repo_root();
    let mut command = if let Some(binary) = bundled_sidecar(app) {
        Command::new(binary)
    } else {
        let python = root.join("server/.venv/bin/python");
        let interpreter = if python.exists() { python } else { PathBuf::from("python3") };
        let mut cmd = Command::new(interpreter);
        cmd.arg(root.join("scripts/serve.py"));
        cmd.current_dir(&root);
        cmd
    };

    let mut stored = read_settings_file(&settings_path(app)?);
    let active_provider_id = stored.active_provider_id.clone();
    let active_model_id = stored.active_model_id.clone();
    let configured_mode = stored.mode.clone();
    let mut runtime = activate_profile(&mut stored, &active_provider_id, &active_model_id)
        .or_else(|_| activate_default_profile(&mut stored))?;
    runtime.mode = effective_runtime_mode(configured_mode.as_deref(), &runtime.provider_id);
    let ProviderKeyRead { key, timed_out } = provider_keychain_key_with_timeout(&runtime.provider_id);
    if runtime.mode == "live" && key.is_none() {
        if let Ok(mut guard) = state.warning.lock() {
            *guard = Some(if timed_out {
                "钥匙串读取超时，真实模型暂不可用；解锁系统钥匙串后可重试".into()
            } else {
                "未配置模型密钥，真实模型暂不可用；请在设置中配置".into()
            });
        }
    } else if let Ok(mut guard) = state.warning.lock() {
        *guard = None;
    }
    let resolved_headers = serde_json::to_string(&resolve_headers(&runtime.headers)?).map_err(|error| error.to_string())?;

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    command
        .env("COSCIENCE_TOKEN", token)
        .env("COSCIENCE_DATA_DIR", &data_dir)
        .env("COSCIENCE_PORT", port.to_string())
        .env("COSCIENCE_MODE", &runtime.mode)
        .env("COSCIENCE_ALLOW_MOCK", "0")
        .env("COSCIENCE_LLM_BASE_URL", &runtime.base_url)
        .env("COSCIENCE_LLM_MODEL", &runtime.model)
        .env("COSCIENCE_LLM_PROTOCOL", &runtime.protocol)
        .env("COSCIENCE_LLM_PROVIDER", &runtime.provider_id)
        .env("COSCIENCE_LLM_REASONING_EFFORT", &runtime.reasoning_effort)
        .env("COSCIENCE_LLM_HEADERS", resolved_headers)
        .env("COSCIENCE_LOG_DIR", &log_dir)
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_file_err));
    if let Some(secret) = key {
        command.env("COSCIENCE_LLM_API_KEY", secret);
    }

    if is_shutting_down(state) {
        return Err("应用正在退出，已取消启动本地服务".to_string());
    }
    let child = command.spawn().map_err(|error| format!("无法启动本地服务: {error}"))?;
    *state.child.lock().map_err(|_| "sidecar lock poisoned")? = Some(child);
    if is_shutting_down(state) {
        stop_child(state);
        return Err("应用正在退出，已取消启动本地服务".to_string());
    }

    let deadline = Instant::now() + Duration::from_secs(45);
    while Instant::now() < deadline {
        if probe_ready(port) {
            return Ok(BootstrapConfig { base_url: format!("http://127.0.0.1:{port}"), token: token.to_string(), port });
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    Err(format!(
        "本地服务在 45 秒内未通过 /ready 检查（端口 {port}）；日志：{}",
        log_path.display()
    ))
}

fn stop_child(state: &SidecarState) {
    if let Ok(mut guard) = state.child.lock() {
        if let Some(mut child) = guard.take() {
            #[cfg(unix)]
            let _ = Command::new("/bin/kill").stdout(Stdio::null()).stderr(Stdio::null()).arg("-TERM").arg(format!("-{}", child.id())).status();
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

fn launch(app: &AppHandle, state: &SidecarState) -> Result<BootstrapConfig, String> {
    begin_launch(state)?;
    let result = launch_locked(app, state);
    match &result {
        Ok(_) => {
            if let Ok(mut error) = state.error.lock() {
                *error = None;
            }
        }
        Err(error) => {
            if let Ok(mut guard) = state.error.lock() {
                *guard = Some(error.clone());
            }
        }
    }
    finish_launch(state);
    result
}

fn launch_locked(app: &AppHandle, state: &SidecarState) -> Result<BootstrapConfig, String> {
    stop_child(state);
    *state.config.lock().map_err(|_| "config lock poisoned")? = None;
    let token = random_token()?;
    let port = pick_port(8765)?;
    let config = spawn_sidecar(app, state, port, &token)?;
    *state.config.lock().map_err(|_| "config lock poisoned")? = Some(config.clone());
    Ok(config)
}

/// Runs a blocking startup task (keychain access, process spawn, `/ready`
/// polling) on Tauri's async runtime so setup returns and the window is created
/// without waiting for it. Async commands await the handle; callers that do not
/// need the result drop it, which detaches the task.
fn spawn_background_task<F, T>(task: F) -> tauri::async_runtime::JoinHandle<T>
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    tauri::async_runtime::spawn_blocking(task)
}

#[tauri::command]
fn get_bootstrap_config(state: State<'_, SidecarState>) -> Result<BootstrapConfig, String> {
    let config = state.config.lock().map_err(|_| "config lock poisoned".to_string())?.clone();
    if let Some(config) = config {
        return Ok(config);
    }
    if is_starting(&state) {
        return Err("本地服务正在启动".to_string());
    }
    Err(state
        .error
        .lock()
        .ok()
        .and_then(|error| error.clone())
        .unwrap_or_else(|| "本地服务尚未就绪".to_string()))
}

#[tauri::command]

fn evaluate_child_status(
    config_present: bool,
    wait: Option<std::io::Result<Option<std::process::ExitStatus>>>,
    error: Option<String>,
) -> (bool, bool, Option<String>) {
    let mut error = error;
    let mut alive = false;
    match wait {
        Some(Ok(None)) => alive = true,
        Some(Ok(Some(status))) => {
            if error.is_none() {
                error = Some(format!("本地服务已退出（{status}）；请查看数据目录 logs/sidecar.log"));
            }
        }
        Some(Err(err)) => {
            if error.is_none() {
                error = Some(format!("无法检查本地服务状态: {err}"));
            }
        }
        None => {}
    }
    (config_present && error.is_none() && alive, alive, error)
}

fn sidecar_status(state: &SidecarState) -> SidecarStatus {
    let config = state.config.lock().ok().and_then(|guard| guard.clone());
    let error = state.error.lock().ok().and_then(|guard| guard.clone());
    let warning = state.warning.lock().ok().and_then(|guard| guard.clone());
    let starting = is_starting(state);
    let wait = state
        .child
        .lock()
        .ok()
        .and_then(|mut guard| guard.as_mut().map(|child| child.try_wait()));
    let (ready, process_alive, error) = evaluate_child_status(config.is_some(), wait, error);
    SidecarStatus {
        ready,
        process_alive,
        starting,
        error,
        warning,
        port: config.map(|config| config.port),
        hot_applied: false,
    }
}

#[tauri::command]
fn get_sidecar_status(state: State<'_, SidecarState>) -> SidecarStatus {
    sidecar_status(&state)
}

#[tauri::command]
async fn get_app_settings(app: AppHandle) -> Result<AppSettingsView, String> {
    spawn_background_task(move || -> Result<AppSettingsView, String> {
        let stored = read_settings_file(&settings_path(&app)?);
        let key_configured = provider_keychain_key_with_timeout(&stored.active_provider_id).key.is_some();
        Ok(AppSettingsView {
            mode: stored.mode.unwrap_or_else(|| "live".to_string()),
            base_url: stored.base_url.unwrap_or_else(|| "https://api.deepseek.com".to_string()),
            model: stored.model.unwrap_or_else(|| "deepseek-flash".to_string()),
            key_configured,
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

fn provider_key_configurations<F>(providers: &[ProviderProfile], read: F) -> Vec<bool>
where
    F: Fn(&str) -> ProviderKeyRead + Sync,
{
    std::thread::scope(|scope| {
        let handles = providers
            .iter()
            .map(|provider| {
                let read = &read;
                scope.spawn(move || read(&provider.id).key.is_some())
            })
            .collect::<Vec<_>>();
        handles.into_iter().map(|handle| handle.join().unwrap_or(false)).collect()
    })
}

#[tauri::command]
async fn get_model_providers(app: AppHandle) -> Result<ProviderSettingsView, String> {
    spawn_background_task(move || -> Result<ProviderSettingsView, String> {
        let stored = read_settings_file(&settings_path(&app)?);
        let key_configurations = provider_key_configurations(&stored.providers, provider_keychain_key_with_timeout);
        let providers = stored
            .providers
            .iter()
            .zip(key_configurations)
            .map(|(provider, key_configured)| ProviderView {
                id: provider.id.clone(),
                name: provider.name.clone(),
                protocol: provider.protocol.clone(),
                base_url: provider.base_url.clone(),
                headers: provider.headers.clone(),
                reasoning_effort: provider.reasoning_effort.clone(),
                models: provider.models.clone(),
                key_configured,
                active: provider.id == stored.active_provider_id,
            })
            .collect();
        Ok(ProviderSettingsView {
            providers,
            active_provider_id: stored.active_provider_id,
            active_model_id: stored.active_model_id,
            mode: stored.mode.unwrap_or_else(|| "live".into()),
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

fn effective_runtime_mode(_configured: Option<&str>, _provider_id: &str) -> String {
    "live".into()
}

fn validate_settings(mode: &str, base_url: &str, has_key: bool) -> Result<(), String> {
    if mode != "live" {
        return Err("产品端仅支持真实 API 模型（live）".to_string());
    }
    if !base_url.starts_with("http://") && !base_url.starts_with("https://") {
        return Err("base_url 必须是 http(s) 地址".to_string());
    }
    if mode == "live" && !has_key {
        return Err("live 模式需要 API Key：请先填写并保存密钥".to_string());
    }
    if mode == "live" && base_url.contains("/mock/") {
        return Err("live 模式不能指向本地 Mock 端点".to_string());
    }
    Ok(())
}

#[tauri::command]
async fn save_app_settings(app: AppHandle, payload: AppSettingsPayload) -> Result<SidecarStatus, String> {
    let has_key = payload.api_key.as_deref().map(|value| !value.trim().is_empty()).unwrap_or(false)
        || read_key_with_timeout(KEYCHAIN_READ_TIMEOUT, keychain_key).key.is_some();
    validate_settings(&payload.mode, &payload.base_url, has_key)?;
    if let Some(key) = payload.api_key {
        if !key.trim().is_empty() {
            keyring::Entry::new("com.coscience.local", "llm-api-key")
                .map_err(|error| error.to_string())?
                .set_password(key.trim())
                .map_err(|error| error.to_string())?;
        }
    }
    let mut stored = read_settings_file(&settings_path(&app)?);
    if payload.mode == "live" {
        let model_id = payload.model.trim().to_string();
        let provider = ProviderProfile {
            id: "legacy-live".into(),
            name: "自定义供应商".into(),
            protocol: "openai-chat".into(),
            base_url: payload.base_url.trim_end_matches('/').to_string(),
            headers: "{}".into(),
            reasoning_effort: String::new(),
            models: vec![ProviderModel { id: model_id.clone(), context: 200_000, display_name: model_id.clone() }],
        };
        upsert_profile(&mut stored, provider)?;
        activate_profile(&mut stored, "legacy-live", &model_id)?;
    }
    stored.mode = Some(payload.mode);
    stored.base_url = Some(payload.base_url.trim_end_matches('/').to_string());
    stored.model = Some(payload.model.trim().to_string());
    write_settings_file(&settings_path(&app)?, &stored)?;
    Ok(restart_sidecar(app).await)
}

async fn restart_sidecar(app: AppHandle) -> SidecarStatus {
    let handle = app.clone();
    let joined = spawn_background_task(move || {
        let state = handle.state::<SidecarState>();
        launch(&handle, &state)
    })
    .await;
    let state = app.state::<SidecarState>();
    if let Err(error) = joined {
        if let Ok(mut guard) = state.error.lock() {
            *guard = Some(format!("本地服务启动任务异常: {error}"));
        }
        finish_launch(&state);
    }
    sidecar_status(&state)
}

#[tauri::command]
async fn save_model_provider(app: AppHandle, payload: SaveProviderPayload) -> Result<SidecarStatus, String> {
    let provider_id = payload.provider.id.clone();
    let mut stored = read_settings_file(&settings_path(&app)?);
    upsert_profile(&mut stored, payload.provider)?;
    let runtime = activate_profile(&mut stored, &provider_id, &payload.active_model_id)?;
    let supplied_key = payload
        .api_key
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string);
    let key = supplied_key.clone().or_else(|| provider_keychain_key_with_timeout(&provider_id).key);
    validate_settings(&runtime.mode, &runtime.base_url, key.is_some())?;
    if let Some(secret) = supplied_key {
        keyring::Entry::new("com.coscience.local", &keychain_account(&provider_id))
            .map_err(|error| error.to_string())?
            .set_password(&secret)
            .map_err(|error| error.to_string())?;
    }
    let resolved_headers = resolve_headers(&runtime.headers)?;
    write_settings_file(&settings_path(&app)?, &stored)?;

    let config = {
        let state = app.state::<SidecarState>();
        let guard = state.config.lock().map_err(|_| "config lock poisoned")?;
        guard.clone()
    };
    if let Some(config) = config {
        match apply_provider_runtime(&config, &runtime, resolved_headers, key) {
            Ok(()) => {
                let state = app.state::<SidecarState>();
                if let Ok(mut warning) = state.warning.lock() {
                    *warning = None;
                }
                let mut status = sidecar_status(&state);
                status.hot_applied = true;
                return Ok(status);
            }
            Err(RuntimeApplyError::Rejected(message)) => return Err(message),
            Err(RuntimeApplyError::Unavailable(message)) => {
                let state = app.state::<SidecarState>();
                if let Ok(mut warning) = state.warning.lock() {
                    *warning = Some(format!("模型热应用连接失败，正在重启本地服务：{message}"));
                };
            }
        }
    }
    Ok(restart_sidecar(app).await)
}

#[tauri::command]
async fn delete_model_provider(app: AppHandle, payload: DeleteProviderPayload) -> Result<SidecarStatus, String> {
    let mut stored = read_settings_file(&settings_path(&app)?);
    delete_profile(&mut stored, &payload.provider_id)?;
    if let Ok(entry) = keyring::Entry::new("com.coscience.local", &keychain_account(&payload.provider_id)) {
        let _ = entry.delete_credential();
    }
    write_settings_file(&settings_path(&app)?, &stored)?;
    Ok(restart_sidecar(app).await)
}

#[tauri::command]
async fn retry_sidecar(app: AppHandle) -> SidecarStatus {
    restart_sidecar(app).await
}

#[tauri::command]
fn qa_report(app: AppHandle, payload: serde_json::Value) -> Result<(), String> {
    let dir = app.path().app_data_dir().map_err(|error| error.to_string())?;
    std::fs::create_dir_all(&dir).map_err(|error| error.to_string())?;
    let phase = payload
        .get("phase")
        .and_then(|value| value.as_str())
        .unwrap_or("initial");
    let path = dir.join(format!("qa-report-{phase}.json"));
    let text = serde_json::to_string_pretty(&payload).map_err(|error| error.to_string())?;
    std::fs::write(path, text).map_err(|error| error.to_string())
}

#[tauri::command]
fn store_api_key(key: String) -> Result<(), String> {
    keyring::Entry::new("com.coscience.local", "llm-api-key")
        .map_err(|error| error.to_string())?
        .set_password(&key)
        .map_err(|error| error.to_string())
}

pub fn run() {
    let state = SidecarState::default();

    let app = tauri::Builder::default()
        .on_page_load(|window, _payload| {
            // QA-only deep link: lets automated desktop verification open a
            // specific project/PDF route. No effect unless the env var is set.
            if let Ok(route) = std::env::var("COSCIENCE_START_ROUTE") {
                let route_json = serde_json::to_string(&route).unwrap_or_else(|_| "\"/\"".to_string());
                let script = format!(
                    "setTimeout(function(){{try{{history.pushState({{}}, '', {}); dispatchEvent(new PopStateEvent('popstate'));}}catch(e){{console.error(e);}}}}, 900);",
                    route_json
                );
                let _ = window.eval(&script);
            }
            if std::env::var("COSCIENCE_QA_PROBE").ok().as_deref() == Some("1") {
                let script = r#"setTimeout(async function(){
  async function snapshot(phase) {
    const canvas = document.querySelector('canvas');
    let nonWhite = 0, width = 0, height = 0;
    if (canvas) {
      width = canvas.width; height = canvas.height;
      const ctx = canvas.getContext('2d');
      if (ctx) {
        const data = ctx.getImageData(0, 0, Math.min(width, 400), Math.min(height, 400)).data;
        for (let i = 0; i < data.length; i += 4) {
          if (data[i] < 250 || data[i+1] < 250 || data[i+2] < 250) nonWhite++;
        }
      }
    }
    const text = document.body ? document.body.innerText : '';
    await window.__TAURI_INTERNALS__.invoke('qa_report', { payload: {
      phase: phase,
      url: location.href,
      canvas: { width: width, height: height, nonWhite: nonWhite },
      hasNotParsed: text.indexOf('尚未解析') >= 0,
      hasPdfError: text.indexOf('PDF 渲染失败') >= 0,
      hasBlocks: text.indexOf('Immediate Feedback and Learning Outcomes') >= 0 || text.indexOf('Effects of Generic versus Non-Generic Feedback') >= 0,
      textSample: text.slice(0, 400)
    }});
  }
  try {
    await snapshot('initial');
    const button = Array.from(document.querySelectorAll('button')).find(function (item) {
      return (item.textContent || '').indexOf('解析该文献') >= 0;
    });
    if (button) {
      button.click();
      setTimeout(function () { snapshot('after'); }, 12000);
    }
  } catch (error) {
    try { await window.__TAURI_INTERNALS__.invoke('qa_report', { payload: { phase: 'error', error: String(error) } }); } catch (e) {}
  }
}, 4500);"#;
                let _ = window.eval(script);
            }
        })
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.set_focus();
                let _ = window.unminimize();
            }
        }))
        .manage(state)
        .setup(|app| {
            let handle = app.handle().clone();
            spawn_background_task(move || {
                let state = handle.state::<SidecarState>();
                if let Err(error) = launch(&handle, &state) {
                    eprintln!("sidecar start failed: {error}");
                }
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { .. } = event {
                if let Some(state) = window.try_state::<SidecarState>() {
                    begin_shutdown(&state);
                }
            }
        })
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![
            get_bootstrap_config,
            get_sidecar_status,
            retry_sidecar,
            get_app_settings,
            save_app_settings,
            get_model_providers,
            save_model_provider,
            delete_model_provider,
            qa_report,
            store_api_key
        ])
        .build(tauri::generate_context!())
        .expect("error while running CoScience");
    app.run(|app, event| {
        if matches!(event, tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit) {
            begin_shutdown(&app.state::<SidecarState>());
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pick_port_skips_an_occupied_port() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let occupied = listener.local_addr().expect("addr").port();
        let chosen = pick_port(occupied).expect("pick another port");
        assert_ne!(chosen, occupied);
    }

    #[test]
    fn probe_ready_accepts_a_ready_response() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buffer = [0u8; 512];
                let _ = stream.read(&mut buffer);
                let body = "{\"status\":\"ready\"}";
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        std::thread::sleep(Duration::from_millis(50));
        assert!(probe_ready(port));
    }

    #[test]
    fn settings_file_roundtrip_does_not_touch_keys() {
        let path = std::env::temp_dir().join(format!("coscience-settings-{}.json", std::process::id()));
        let settings = AppSettings {
            mode: Some("live".to_string()),
            base_url: Some("https://example.test/v1".to_string()),
            model: Some("model-x".to_string()),
            ..AppSettings::with_defaults()
        };
        write_settings_file(&path, &settings).expect("write settings");
        let loaded = read_settings_file(&path);
        assert_eq!(loaded.mode.as_deref(), Some("live"));
        assert_eq!(loaded.base_url.as_deref(), Some("https://example.test/v1"));
        assert_eq!(loaded.model.as_deref(), Some("model-x"));
        let text = std::fs::read_to_string(&path).expect("read");
        assert!(!text.contains("api_key") && !text.contains("sk-"));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn validate_settings_requires_key_and_rejects_mock_for_live() {
        assert!(validate_settings("live", "https://example.test/v1", false).is_err());
        assert!(validate_settings("live", "http://127.0.0.1:8765/mock/v1", true).is_err());
        assert!(validate_settings("live", "https://example.test/v1", true).is_ok());
        assert!(validate_settings("mock", "http://127.0.0.1:8765/mock/v1", false).is_err());
        assert!(validate_settings("replay", "https://example.test/v1", true).is_err());
    }

    #[test]
    fn exited_child_is_reported_as_degraded() {
        let status = Command::new("true").status().expect("true command");
        let (ready, alive, error) = evaluate_child_status(true, Some(Ok(Some(status))), None);
        assert!(!ready);
        assert!(!alive);
        assert!(error.unwrap_or_default().contains("已退出"));
    }

    #[test]
    fn running_child_is_ready_when_configured() {
        let (ready, alive, error) = evaluate_child_status(true, Some(Ok(None)), None);
        assert!(ready && alive && error.is_none());
    }

    #[test]
    fn probe_ready_rejects_a_closed_port() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        drop(listener);
        assert!(!probe_ready(port));
    }

    #[test]
    fn environment_path_override_is_optional() {
        let name = "COSCIENCE_TEST_PATH_OVERRIDE";
        std::env::remove_var(name);
        assert!(path_from_env(name).is_none());
        std::env::set_var(name, "/tmp/coscience-isolated-qa");
        assert_eq!(path_from_env(name), Some(PathBuf::from("/tmp/coscience-isolated-qa")));
        std::env::remove_var(name);
    }

    #[cfg(unix)]
    #[test]
    fn stop_child_terminates_process_group() {
        use std::io::{BufRead, BufReader};
        use std::os::unix::process::CommandExt;

        let mut command = Command::new("/bin/sh");
        command.args(["-c", "sleep 30 & echo $!; wait"]).stdout(Stdio::piped()).process_group(0);
        let mut child = command.spawn().expect("spawn grouped child");
        let group_id = child.id();
        let mut line = String::new();
        BufReader::new(child.stdout.take().expect("child stdout"))
            .read_line(&mut line)
            .expect("read descendant pid");
        let descendant = line.trim().parse::<i32>().expect("descendant pid");
        let state = SidecarState::default();
        *state.child.lock().expect("child lock") = Some(child);

        stop_child(&state);

        let mut running = true;
        for _ in 0..20 {
            running = Command::new("/bin/kill").stdout(Stdio::null()).stderr(Stdio::null()).arg("-0").arg(descendant.to_string()).status().expect("probe descendant").success();
            if !running {
                break;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        let _ = Command::new("/bin/kill").stdout(Stdio::null()).stderr(Stdio::null()).arg("-TERM").arg(format!("-{group_id}")).status();
        assert!(!running, "descendant process survived sidecar shutdown");
    }

    #[test]
    fn real_providers_always_use_live_mode() {
        assert_eq!(effective_runtime_mode(Some("replay"), "mock"), "live");
        assert_eq!(effective_runtime_mode(Some("live"), "kimi-code"), "live");
        assert_eq!(effective_runtime_mode(Some("mock"), "mock"), "live");
    }

    #[test]
    fn background_dispatch_returns_before_the_slow_task_completes() {
        let (started_tx, started_rx) = std::sync::mpsc::channel();
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let (done_tx, done_rx) = std::sync::mpsc::channel();

        let dispatched_at = Instant::now();
        spawn_background_task(move || {
            let _ = started_tx.send(());
            // Simulates a slow startup step (keychain lookup, /ready probe). The
            // timeout only keeps a synchronous dispatcher from hanging the suite.
            let _ = release_rx.recv_timeout(Duration::from_secs(2));
            let _ = done_tx.send(());
        });
        let dispatch_duration = dispatched_at.elapsed();

        assert!(
            dispatch_duration < Duration::from_millis(250),
            "调度阻塞了调用方 {dispatch_duration:?}，慢启动任务应在后台执行"
        );
        started_rx.recv_timeout(Duration::from_secs(2)).expect("后台任务应已启动");
        assert!(done_rx.try_recv().is_err(), "调用方返回时后台任务不应已经完成");
        drop(release_tx);
        done_rx.recv_timeout(Duration::from_secs(2)).expect("后台任务应能独立完成");
    }

    #[test]
    fn starting_state_rejects_duplicate_launch_and_finish_allows_retry() {
        let state = SidecarState::default();

        begin_launch(&state).expect("首次启动应被接受");
        assert!(is_starting(&state));
        let error = begin_launch(&state).expect_err("启动中不得重复启动");
        assert!(error.contains("正在启动"), "unexpected error: {error}");

        finish_launch(&state);
        assert!(!is_starting(&state), "finish_launch 必须清除 starting");
        begin_launch(&state).expect("finish 之后应允许再次启动");
    }

    #[test]
    fn shutting_down_rejects_launch() {
        let state = SidecarState::default();

        begin_shutdown(&state);
        assert!(is_shutting_down(&state));
        assert!(!is_starting(&state));

        let error = begin_launch(&state).expect_err("退出中不得启动本地服务");
        assert!(error.contains("退出"), "unexpected error: {error}");
        assert!(!is_starting(&state), "被拒绝的启动不应把状态置为 starting");
    }

    #[test]
    fn sidecar_status_exposes_starting_without_reporting_ready() {
        let state = SidecarState::default();
        begin_launch(&state).expect("启动应被接受");

        let status = sidecar_status(&state);
        assert!(status.starting, "健康检查应能区分启动中");
        assert!(!status.ready);
        assert!(!status.process_alive);

        finish_launch(&state);
        assert!(!sidecar_status(&state).starting);
    }

    #[test]
    fn begin_launch_clears_a_stale_error() {
        let state = SidecarState::default();
        *state.error.lock().expect("error lock") = Some("旧的启动失败".to_string());

        begin_launch(&state).expect("新启动应被接受");

        assert!(state.error.lock().expect("error lock").is_none(), "新启动不应保留旧错误");
    }

    #[test]
    fn provider_key_status_checks_run_concurrently() {
        let providers = (0..4)
            .map(|index| ProviderProfile {
                id: format!("provider-{index}"),
                name: format!("Provider {index}"),
                protocol: "openai-chat".into(),
                base_url: "https://example.test/v1".into(),
                headers: "{}".into(),
                reasoning_effort: String::new(),
                models: vec![],
            })
            .collect::<Vec<_>>();
        let started = Instant::now();
        let configured = provider_key_configurations(&providers, |_| {
            std::thread::sleep(Duration::from_millis(200));
            ProviderKeyRead { key: Some("test-key".into()), timed_out: false }
        });
        assert_eq!(configured, vec![true, true, true, true]);
        assert!(started.elapsed() < Duration::from_millis(450), "供应商密钥状态应并行读取，避免逐个等待");
    }

    #[test]
    fn keychain_read_times_out_without_waiting_for_the_reader() {
        let started = Instant::now();
        let read = read_key_with_timeout(Duration::from_millis(100), || {
            std::thread::sleep(Duration::from_secs(2));
            Some("test-key-value".to_string())
        });

        assert!(read.timed_out, "slow keychain read must be reported as a timeout");
        assert!(read.key.is_none(), "a timed-out read must not return a key");
        assert!(started.elapsed() < Duration::from_secs(1), "timeout must not wait for the slow reader");
    }

    #[test]
    fn keychain_read_returns_an_immediately_available_key() {
        let read = read_key_with_timeout(Duration::from_secs(2), || Some("test-key-value".to_string()));

        assert!(!read.timed_out);
        assert_eq!(read.key.as_deref(), Some("test-key-value"));
    }

    #[test]
    fn keychain_read_reports_a_missing_key_as_normal() {
        let read = read_key_with_timeout(Duration::from_secs(2), || None);

        assert!(!read.timed_out, "a missing key is not a timeout");
        assert!(read.key.is_none());
    }

    #[test]
    fn configured_flags_use_the_timeout_wrapper_instead_of_direct_reads() {
        let source = include_str!("lib.rs");
        let provider_call = format!("provider_keychain_key{}", '(');
        let legacy_call = format!("keychain_key{}", '(');
        let provider_calls = source.matches(&provider_call).count();
        let legacy_calls = source.matches(&legacy_call).count();

        // Allowed occurrences: the legacy definition plus the two provider
        // occurrences (its definition and the provider timeout wrapper body).
        // A direct call at any command call site would raise these numbers.
        assert_eq!(
            (provider_calls, legacy_calls - provider_calls),
            (2, 1),
            "only the definitions and the timeout wrapper bodies may read the keychain directly \
             (provider={provider_calls}, legacy={legacy_calls})"
        );
    }

    fn runtime_config_for_test() -> RuntimeProviderConfig {
        RuntimeProviderConfig {
            provider_id: "opencode-go".into(),
            mode: "live".into(),
            protocol: "openai-chat".into(),
            base_url: "https://opencode.ai/inference/go/openai/v1".into(),
            model: "deepseek-v4.1-flash".into(),
            headers: "{}".into(),
            reasoning_effort: "max".into(),
        }
    }

    #[test]
    fn hot_apply_uses_existing_bootstrap_and_complete_runtime_json() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept");
            let mut request = Vec::new();
            let mut buffer = [0u8; 4096];
            loop {
                let count = stream.read(&mut buffer).expect("read request");
                request.extend_from_slice(&buffer[..count]);
                if String::from_utf8_lossy(&request).contains("canary-secret-key") || count == 0 {
                    break;
                }
            }
            let request = String::from_utf8_lossy(&request);
            assert!(request.starts_with("PUT /api/v1/settings/provider HTTP/1.0\r\n"));
            assert!(request.contains("X-CoScience-Token: bootstrap-token\r\n"));
            assert!(request.contains("\"provider_id\":\"opencode-go\""));
            assert!(request.contains("\"x-opencode-session\":\"resolved-session\""));
            assert!(request.contains("\"api_key\":\"canary-secret-key\""));
            let body = "{\"mode\":\"live\"}";
            let response = format!("HTTP/1.0 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body);
            stream.write_all(response.as_bytes()).expect("write response");
        });
        let config = BootstrapConfig {
            base_url: format!("http://127.0.0.1:{port}"),
            token: "bootstrap-token".into(),
            port,
        };
        let headers = std::collections::BTreeMap::from([("x-opencode-session".to_string(), "resolved-session".to_string())]);
        apply_provider_runtime(&config, &runtime_config_for_test(), headers, Some("canary-secret-key".into()))
            .expect("hot apply should succeed");
        server.join().expect("join server");
    }

    #[test]
    fn hot_apply_maps_validation_response_to_rejection() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept");
            let mut buffer = [0u8; 4096];
            let _ = stream.read(&mut buffer);
            let body = "{\"message\":\"配置不合法\"}";
            let response = format!("HTTP/1.0 422 Unprocessable Entity\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body);
            stream.write_all(response.as_bytes()).expect("write response");
        });
        let config = BootstrapConfig {
            base_url: format!("http://127.0.0.1:{port}"),
            token: "bootstrap-token".into(),
            port,
        };
        let error = apply_provider_runtime(&config, &runtime_config_for_test(), std::collections::BTreeMap::new(), None)
            .expect_err("validation must be rejected");
        assert!(matches!(error, RuntimeApplyError::Rejected(message) if message == "配置不合法"));
        server.join().expect("join server");
    }
}
