//! Tauri 2 desktop shell: owns both sidecar lifecycles and their tokens.
//!
//! Startup (design §3.2/§11.2): pick loopback ports, generate per-launch tokens,
//! spawn the Bun AI runtime first, wait for `/health` with `protocol_version=1`,
//! read the active provider from settings plus the keychain, inject the provider
//! key/headers into the runtime through the loopback admin endpoint, and only
//! then spawn Python with the AI base URL/request token/config revision and
//! non-secret model metadata. The API key never enters Python's environment,
//! command line, logs or SQLite.
//!
//! Shutdown stops Python first (finish tasks, release SQLite), then the runtime
//! (abort in-flight provider calls) and finally kills the process groups. On
//! Windows each child is placed in a kill-on-close Job Object.
//!
//! The WebView only ever talks to Python; `get_sidecar_status` additionally
//! reports the runtime's own readiness so the UI can explain a degraded AI
//! kernel.

mod settings;

use settings::{
    activate_default_profile, activate_profile, delete_profile, keychain_account,
    read_provider_settings, resolve_headers, upsert_profile, write_provider_settings, AppSettings,
    ProviderModel, ProviderProfile, RuntimeProviderConfig,
};
use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, State};

const AI_RUNTIME_START_TIMEOUT: Duration = Duration::from_secs(15);
const SIDECAR_START_TIMEOUT: Duration = Duration::from_secs(45);
const PYTHON_SHUTDOWN_GRACE: Duration = Duration::from_secs(5);
const AI_SHUTDOWN_GRACE: Duration = Duration::from_secs(3);
const KEYCHAIN_READ_TIMEOUT: Duration = Duration::from_secs(5);
const AI_PROTOCOL_VERSION: u64 = 1;
const AI_RUNTIME_DIR: &str = "coscience-ai-runtime";
const AI_REQUEST_TIMEOUT_MS: u64 = 90_000;
const AI_IDLE_TIMEOUT_MS: u64 = 30_000;
const AI_MAX_RETRIES: u64 = 1;
const AI_MAX_RETRY_DELAY_MS: u64 = 2_000;

#[derive(Clone, Serialize)]
pub struct BootstrapConfig {
    pub base_url: String,
    pub token: String,
    pub port: u16,
}

#[derive(Clone, Serialize, Default)]
pub struct AiRuntimeStatusView {
    pub ready: bool,
    pub process_alive: bool,
    pub starting: bool,
    pub error: Option<String>,
    pub warning: Option<String>,
    pub port: Option<u16>,
    pub revision: Option<String>,
    pub key_configured: bool,
    pub protocol_version: Option<u64>,
    pub version: Option<String>,
    pub status: String,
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
    pub ai_runtime: AiRuntimeStatusView,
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

/// A child process that is terminated as a whole group/tree.
struct ManagedChild {
    child: Child,
    #[cfg(windows)]
    job: Option<windows_job::JobHandle>,
}

impl ManagedChild {
    fn spawn(command: &mut Command) -> std::io::Result<Self> {
        let child = command.spawn()?;
        Self::from_child(child)
    }

    /// On Windows a child that cannot be placed in a kill-on-close Job Object
    /// is terminated immediately and the spawn fails: a silently unprotected
    /// process tree would violate §11.1/§11.5.
    #[cfg(windows)]
    fn from_child(mut child: Child) -> std::io::Result<Self> {
        match windows_job::JobHandle::assign(&child) {
            Ok(job) => Ok(Self { child, job: Some(job) }),
            Err(failure) => {
                let _ = child.kill();
                let _ = child.wait();
                Err(std::io::Error::other(failure.message()))
            }
        }
    }

    #[cfg(not(windows))]
    fn from_child(child: Child) -> std::io::Result<Self> {
        Ok(Self { child })
    }

    fn try_wait(&mut self) -> std::io::Result<Option<ExitStatus>> {
        self.child.try_wait()
    }
}

/// Structured, user-visible Job Object failure. Defined outside the Windows
/// module so the message contract is testable on every platform.
#[cfg(any(windows, test))]
#[derive(Debug)]
struct JobFailure {
    operation: &'static str,
    error: std::io::Error,
}

#[cfg(any(windows, test))]
impl JobFailure {
    fn new(operation: &'static str, error: std::io::Error) -> Self {
        Self { operation, error }
    }

    fn message(&self) -> String {
        match self.error.raw_os_error() {
            Some(code) => format!(
                "Windows Job Object {} 失败（OS error {code}）：{}",
                self.operation, self.error
            ),
            None => format!("Windows Job Object {} 失败：{}", self.operation, self.error),
        }
    }
}

#[cfg(windows)]
mod windows_job {
    //! Kill-on-close Job Object so children never outlive the desktop shell.
    use std::os::windows::io::AsRawHandle;

    use super::JobFailure;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    pub struct JobHandle(HANDLE);

    // Job Object handles are kernel handles not tied to the creating thread.
    unsafe impl Send for JobHandle {}

    impl JobHandle {
        pub fn assign(child: &std::process::Child) -> Result<Self, JobFailure> {
            unsafe {
                let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                if job.is_null() {
                    return Err(JobFailure::new("CreateJobObjectW", std::io::Error::last_os_error()));
                }
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let configured = SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const core::ffi::c_void,
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                if configured == 0 {
                    let error = std::io::Error::last_os_error();
                    CloseHandle(job);
                    return Err(JobFailure::new("SetInformationJobObject", error));
                }
                let handle = child.as_raw_handle() as HANDLE;
                if AssignProcessToJobObject(job, handle) == 0 {
                    let error = std::io::Error::last_os_error();
                    CloseHandle(job);
                    return Err(JobFailure::new("AssignProcessToJobObject", error));
                }
                Ok(Self(job))
            }
        }

        pub fn close(mut self) {
            if !self.0.is_null() {
                unsafe {
                    CloseHandle(self.0);
                }
                self.0 = std::ptr::null_mut();
            }
        }
    }

    impl Drop for JobHandle {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    CloseHandle(self.0);
                }
                self.0 = std::ptr::null_mut();
            }
        }
    }
}

#[derive(Default)]
pub struct SidecarState {
    child: Mutex<Option<ManagedChild>>,
    config: Mutex<Option<BootstrapConfig>>,
    error: Mutex<Option<String>>,
    warning: Mutex<Option<String>>,
    starting: Mutex<bool>,
    shutting_down: Mutex<bool>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct AiHealth {
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub version: Option<String>,
    #[serde(default)]
    pub protocol_version: Option<u64>,
    #[serde(default)]
    pub revision: Option<String>,
    #[serde(default)]
    pub key_configured: bool,
}

#[derive(Default)]
pub struct AiRuntimeState {
    child: Mutex<Option<ManagedChild>>,
    port: Mutex<Option<u16>>,
    token: Mutex<Option<String>>,
    admin_token: Mutex<Option<String>>,
    revision: Mutex<Option<String>>,
    health: Mutex<Option<AiHealth>>,
    error: Mutex<Option<String>>,
    warning: Mutex<Option<String>>,
    starting: Mutex<bool>,
    shutting_down: Mutex<bool>,
}

#[derive(Default)]
pub struct AppState {
    sidecar: SidecarState,
    ai: AiRuntimeState,
}

fn is_starting(state: &SidecarState) -> bool {
    state
        .starting
        .lock()
        .map(|starting| *starting)
        .unwrap_or(false)
}

fn is_shutting_down(state: &SidecarState) -> bool {
    state
        .shutting_down
        .lock()
        .map(|shutting_down| *shutting_down)
        .unwrap_or(false)
}

fn ai_is_starting(state: &AiRuntimeState) -> bool {
    state
        .starting
        .lock()
        .map(|starting| *starting)
        .unwrap_or(false)
}

fn ai_is_shutting_down(state: &AiRuntimeState) -> bool {
    state
        .shutting_down
        .lock()
        .map(|shutting_down| *shutting_down)
        .unwrap_or(false)
}

fn begin_launch(state: &AppState) -> Result<(), String> {
    if is_shutting_down(&state.sidecar) || ai_is_shutting_down(&state.ai) {
        return Err("应用正在退出，无法启动本地服务".to_string());
    }
    if ai_is_starting(&state.ai) {
        return Err("AI 内核正在启动".to_string());
    }
    {
        let mut starting = state
            .sidecar
            .starting
            .lock()
            .map_err(|_| "starting lock poisoned")?;
        if *starting {
            return Err("本地服务正在启动".to_string());
        }
        *starting = true;
    }
    if let Ok(mut starting) = state.ai.starting.lock() {
        *starting = true;
    }
    for slot in [&state.sidecar.error, &state.ai.error] {
        if let Ok(mut error) = slot.lock() {
            *error = None;
        }
    }
    Ok(())
}

fn finish_launch(state: &AppState) {
    if let Ok(mut starting) = state.sidecar.starting.lock() {
        *starting = false;
    }
    if let Ok(mut starting) = state.ai.starting.lock() {
        *starting = false;
    }
}

fn begin_shutdown(state: &AppState) {
    if let Ok(mut shutting_down) = state.sidecar.shutting_down.lock() {
        *shutting_down = true;
    }
    if let Ok(mut shutting_down) = state.ai.shutting_down.lock() {
        *shutting_down = true;
    }
    stop_children(state);
}

fn path_from_env(name: &str) -> Option<PathBuf> {
    std::env::var_os(name)
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
}

fn settings_path(app: &AppHandle) -> Result<PathBuf, String> {
    if let Some(path) = path_from_env("COSCIENCE_SETTINGS_PATH") {
        return Ok(path);
    }
    let dir = app
        .path()
        .app_data_dir()
        .map_err(|error| error.to_string())?;
    std::fs::create_dir_all(&dir).map_err(|error| error.to_string())?;
    Ok(dir.join("settings.json"))
}

fn data_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = match path_from_env("COSCIENCE_DATA_DIR") {
        Some(path) => path,
        None => app
            .path()
            .app_data_dir()
            .map_err(|error| error.to_string())?,
    };
    std::fs::create_dir_all(&dir).map_err(|error| error.to_string())?;
    Ok(dir)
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

/// Bounded keychain read: a blocked keychain call must not stop the sidecar
/// from starting. The worker thread is detached and is never joined; a late
/// result is dropped with the channel.
fn read_key_with_timeout<F>(timeout: Duration, read: F) -> ProviderKeyRead
where
    F: FnOnce() -> Option<String> + Send + 'static,
{
    let (sender, receiver) = mpsc::channel();
    let worker = std::thread::Builder::new()
        .name("keychain-read".into())
        .spawn(move || {
            let _ = sender.send(read());
        });
    if worker.is_err() {
        return ProviderKeyRead {
            key: None,
            timed_out: false,
        };
    }
    match receiver.recv_timeout(timeout) {
        Ok(key) => ProviderKeyRead {
            key,
            timed_out: false,
        },
        Err(RecvTimeoutError::Timeout) => ProviderKeyRead {
            key: None,
            timed_out: true,
        },
        Err(RecvTimeoutError::Disconnected) => ProviderKeyRead {
            key: None,
            timed_out: false,
        },
    }
}

fn provider_keychain_key_with_timeout(provider_id: &str) -> ProviderKeyRead {
    let provider_id = provider_id.to_string();
    read_key_with_timeout(KEYCHAIN_READ_TIMEOUT, move || {
        provider_keychain_key(&provider_id)
    })
}

fn random_token() -> Result<String, String> {
    #[cfg(unix)]
    {
        let mut buffer = [0u8; 32];
        std::fs::File::open("/dev/urandom")
            .and_then(|mut file| file.read_exact(&mut buffer))
            .map_err(|error| error.to_string())?;
        Ok(buffer.iter().map(|byte| format!("{byte:02x}")).collect())
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::Security::Cryptography::{
            BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        };
        let mut buffer = [0u8; 32];
        let status = unsafe {
            BCryptGenRandom(
                std::ptr::null_mut(),
                buffer.as_mut_ptr(),
                buffer.len() as u32,
                BCRYPT_USE_SYSTEM_PREFERRED_RNG,
            )
        };
        if status != 0 {
            return Err(format!("无法从系统随机源生成令牌（NTSTATUS {status}）"));
        }
        Ok(buffer.iter().map(|byte| format!("{byte:02x}")).collect())
    }
    #[cfg(not(any(unix, windows)))]
    {
        Err("当前平台没有可用的安全随机源".to_string())
    }
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .unwrap_or_else(|_| PathBuf::from("."))
}

fn ai_runtime_executable_name() -> &'static str {
    if cfg!(windows) {
        "coscience-ai-runtime.exe"
    } else {
        "coscience-ai-runtime"
    }
}

fn sidecar_executable_name() -> &'static str {
    if cfg!(windows) {
        "coscience-sidecar.exe"
    } else {
        "coscience-sidecar"
    }
}

fn bundled_sidecar(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .resource_dir()
        .ok()
        .map(|dir| dir.join("coscience-sidecar").join(sidecar_executable_name()))
        .filter(|path| path.exists())
}

fn bundled_ai_runtime(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .resource_dir()
        .ok()
        .map(|dir| dir.join(AI_RUNTIME_DIR).join(ai_runtime_executable_name()))
        .filter(|path| path.exists())
}

/// The runtime is either bundled next to the app or built into `dist-ai` for
/// development. Returns the first existing candidate.
fn select_ai_runtime(bundled: Option<PathBuf>, development: PathBuf) -> Option<PathBuf> {
    bundled
        .filter(|path| path.is_file())
        .or_else(|| development.is_file().then_some(development))
}

/// The acceptance canary runs against the source tree (venv + `dist-ai`) so it
/// exercises the current branch, while the packaged app keeps preferring its
/// bundled binaries.
fn canary_source_binaries() -> bool {
    std::env::var("COSCIENCE_CANARY_SOURCE_BINARIES").ok().as_deref() == Some("1")
}

fn resolve_ai_runtime(app: &AppHandle) -> Option<PathBuf> {
    let development = repo_root()
        .join("dist-ai")
        .join(AI_RUNTIME_DIR)
        .join(ai_runtime_executable_name());
    if canary_source_binaries() {
        return development.is_file().then_some(development);
    }
    select_ai_runtime(bundled_ai_runtime(app), development)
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
    Err(format!(
        "本地端口 {preferred}–{} 均被占用",
        preferred.saturating_add(19)
    ))
}

#[derive(Debug, Clone)]
struct HttpResponse {
    status: u16,
    body: String,
}

/// Minimal loopback HTTP/1.0 client. Requests never leave 127.0.0.1 and never
/// pass through a system proxy.
fn http_json_request(
    port: u16,
    method: &str,
    path: &str,
    headers: &[(&str, &str)],
    body: Option<&str>,
    timeout: Duration,
) -> Result<HttpResponse, String> {
    let address: SocketAddr = format!("127.0.0.1:{port}")
        .parse()
        .map_err(|error| format!("本地服务地址无效: {error}"))?;
    let mut stream = TcpStream::connect_timeout(&address, timeout.min(Duration::from_secs(2)))
        .map_err(|error| format!("无法连接本地服务 127.0.0.1:{port}: {error}"))?;
    stream
        .set_read_timeout(Some(timeout))
        .map_err(|error| error.to_string())?;
    stream
        .set_write_timeout(Some(timeout))
        .map_err(|error| error.to_string())?;
    let mut request = format!("{method} {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n");
    for (name, value) in headers {
        request.push_str(&format!("{name}: {value}\r\n"));
    }
    let payload = body.unwrap_or("");
    if body.is_some() {
        request.push_str("Content-Type: application/json\r\n");
        request.push_str(&format!("Content-Length: {}\r\n", payload.len()));
    }
    request.push_str("\r\n");
    request.push_str(payload);
    stream
        .write_all(request.as_bytes())
        .map_err(|error| format!("无法发送本地请求: {error}"))?;
    let mut response = String::new();
    stream
        .read_to_string(&mut response)
        .map_err(|error| format!("无法读取本地服务响应: {error}"))?;
    let status = response
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|value| value.parse::<u16>().ok())
        .ok_or_else(|| {
            format!(
                "本地服务响应缺少状态行: {}",
                response.lines().next().unwrap_or("")
            )
        })?;
    let body = response
        .split_once("\r\n\r\n")
        .map(|(_, body)| body.to_string())
        .unwrap_or_default();
    Ok(HttpResponse { status, body })
}

/// `/ready` is a structured JSON contract, not a phrase: only a body with
/// `database=ok` and a writable data directory is usable. `degraded` is
/// accepted because a runtime outage (for example a keychain read that timed
/// out, leaving `key_configured=false`) must not hide the local library and PDF
/// reader that work offline.
fn ready_payload_is_usable(body: &str) -> bool {
    let Ok(value) = serde_json::from_str::<serde_json::Value>(body) else {
        return false;
    };
    matches!(
        value.get("status").and_then(|item| item.as_str()),
        Some("ready") | Some("degraded")
    ) && value.get("database").and_then(|item| item.as_str()) == Some("ok")
        && value
            .get("data_dir_writable")
            .and_then(|item| item.as_bool())
            == Some(true)
}

/// A real readiness probe: HTTP 200 from `/ready` plus a usable payload.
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
    let request =
        format!("GET /ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = String::new();
    if stream.read_to_string(&mut response).is_err() {
        return false;
    }
    let Some((head, body)) = response.split_once("\r\n\r\n") else {
        return false;
    };
    let status_is_200 = head
        .lines()
        .next()
        .map(|line| {
            let mut fields = line.split_whitespace();
            let protocol = fields.next().unwrap_or_default();
            let code = fields.next().unwrap_or_default();
            protocol.starts_with("HTTP/1.") && code == "200"
        })
        .unwrap_or(false);
    status_is_200 && ready_payload_is_usable(body)
}

fn parse_ai_health(body: &str) -> Option<AiHealth> {
    let value: serde_json::Value = serde_json::from_str(body).ok()?;
    Some(AiHealth {
        status: value
            .get("status")
            .and_then(|item| item.as_str())
            .unwrap_or_default()
            .to_string(),
        version: value
            .get("version")
            .and_then(|item| item.as_str())
            .map(str::to_string),
        protocol_version: value.get("protocol_version").and_then(|item| item.as_u64()),
        revision: value
            .get("revision")
            .and_then(|item| item.as_str())
            .map(str::to_string),
        key_configured: value
            .get("key_configured")
            .and_then(|item| item.as_bool())
            .unwrap_or(false),
    })
}

fn fetch_ai_health(port: u16) -> Option<AiHealth> {
    let response =
        http_json_request(port, "GET", "/health", &[], None, Duration::from_secs(2)).ok()?;
    if response.status != 200 {
        return None;
    }
    parse_ai_health(&response.body)
}

fn ai_health_problem(health: &AiHealth) -> Option<String> {
    match health.protocol_version {
        Some(AI_PROTOCOL_VERSION) => None,
        Some(other) => Some(format!(
            "AI 内核协议版本不兼容（期望 {AI_PROTOCOL_VERSION}，实际 {other}）"
        )),
        None => Some("AI 内核心跳缺少 protocol_version".to_string()),
    }
}

fn wait_ai_health(port: u16, timeout: Duration) -> Result<AiHealth, String> {
    let deadline = Instant::now() + timeout;
    let mut last_problem: Option<String> = None;
    while Instant::now() < deadline {
        if let Some(health) = fetch_ai_health(port) {
            match ai_health_problem(&health) {
                None => return Ok(health),
                Some(problem) => return Err(problem),
            }
        }
        last_problem = Some("AI 内核在限定时间内未返回 /health".to_string());
        std::thread::sleep(Duration::from_millis(200));
    }
    Err(last_problem.unwrap_or_else(|| "AI 内核启动超时".to_string()))
}

#[derive(Debug)]
enum ProviderApplyError {
    Unavailable(String),
    Rejected {
        code: String,
        message: String,
    },
}

impl ProviderApplyError {
    fn is_conflict(&self) -> bool {
        matches!(self, ProviderApplyError::Rejected { code, .. } if code == "CONFIG_CONFLICT")
    }

    fn into_message(self) -> String {
        match self {
            ProviderApplyError::Unavailable(message) => message,
            ProviderApplyError::Rejected { message, .. } => message,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct InstalledAiConfig {
    revision: String,
    #[serde(default)]
    key_configured: bool,
}

fn response_error(response: &HttpResponse) -> (String, String) {
    let value: serde_json::Value =
        serde_json::from_str(&response.body).unwrap_or(serde_json::Value::Null);
    let error = value.get("error");
    let code = error
        .and_then(|item| item.get("code"))
        .and_then(|item| item.as_str())
        .unwrap_or("")
        .to_string();
    let message = error
        .and_then(|item| item.get("message"))
        .and_then(|item| item.as_str())
        .map(str::to_string)
        .or_else(|| {
            value
                .get("message")
                .and_then(|item| item.as_str())
                .map(str::to_string)
        })
        .unwrap_or_else(|| format!("AI 内核返回 HTTP {}", response.status));
    (code, message)
}

fn apply_ai_config(
    port: u16,
    admin_token: &str,
    body: &serde_json::Value,
) -> Result<InstalledAiConfig, ProviderApplyError> {
    let payload = body.to_string();
    let response = http_json_request(
        port,
        "PUT",
        "/v1/config",
        &[("X-CoScience-AI-Admin-Token", admin_token)],
        Some(&payload),
        Duration::from_secs(5),
    )
    .map_err(ProviderApplyError::Unavailable)?;
    if response.status == 200 {
        return serde_json::from_str::<InstalledAiConfig>(&response.body).map_err(|error| {
            ProviderApplyError::Unavailable(format!("AI 内核配置响应无法解析: {error}"))
        });
    }
    let (code, message) = response_error(&response);
    if (400..500).contains(&response.status) {
        Err(ProviderApplyError::Rejected { code, message })
    } else {
        Err(ProviderApplyError::Unavailable(message))
    }
}

fn fetch_ai_revision(port: u16, admin_token: &str) -> Option<String> {
    let response = http_json_request(
        port,
        "GET",
        "/v1/config",
        &[("X-CoScience-AI-Admin-Token", admin_token)],
        None,
        Duration::from_secs(3),
    )
    .ok()?;
    if response.status != 200 {
        return None;
    }
    let value: serde_json::Value = serde_json::from_str(&response.body).ok()?;
    value
        .get("revision")
        .and_then(|item| item.as_str())
        .map(str::to_string)
}

/// Applies a config with an optional CAS revision. A stale CAS (409) is retried
/// once against the runtime's current revision (design §4.3).
fn apply_ai_config_with_cas<F>(
    port: u16,
    admin_token: &str,
    build: F,
    previous: Option<&str>,
) -> Result<InstalledAiConfig, ProviderApplyError>
where
    F: Fn(Option<&str>) -> serde_json::Value,
{
    match apply_ai_config(port, admin_token, &build(previous)) {
        Err(error) if error.is_conflict() => {
            let current = fetch_ai_revision(port, admin_token);
            apply_ai_config(port, admin_token, &build(current.as_deref()))
        }
        other => other,
    }
}

fn model_definition(model: &ProviderModel, reasoning_effort: &str) -> serde_json::Value {
    let context = model.context.max(1);
    serde_json::json!({
        "id": model.id,
        "display_name": if model.display_name.is_empty() { model.id.clone() } else { model.display_name.clone() },
        "context_window": context,
        "max_output_tokens": 8192u64.min(context),
        "reasoning": !reasoning_effort.is_empty(),
        "supports_tools": true,
        "supports_strict_schema": false,
        "input": ["text"],
    })
}

/// Builds the exact `PUT /v1/config` body (design §5.4). The key and resolved
/// header values are the only secrets and are sent only to the runtime.
fn build_ai_config_body(
    runtime: &RuntimeProviderConfig,
    profile: Option<&ProviderProfile>,
    key: Option<&str>,
    headers: &BTreeMap<String, String>,
    previous_revision: Option<&str>,
) -> serde_json::Value {
    let mut models: Vec<serde_json::Value> = profile
        .map(|profile| {
            profile
                .models
                .iter()
                .map(|model| model_definition(model, &runtime.reasoning_effort))
                .collect()
        })
        .unwrap_or_default();
    if !models
        .iter()
        .any(|model| model.get("id").and_then(|id| id.as_str()) == Some(runtime.model.as_str()))
    {
        models.push(model_definition(
            &ProviderModel {
                id: runtime.model.clone(),
                context: 200_000,
                display_name: runtime.model.clone(),
            },
            &runtime.reasoning_effort,
        ));
    }
    serde_json::json!({
        "protocol_version": AI_PROTOCOL_VERSION,
        "provider_profile_id": runtime.provider_id,
        "protocol": runtime.protocol,
        "base_url": runtime.base_url,
        "model": runtime.model,
        "models": models,
        "api_key": key.unwrap_or(""),
        "headers": headers,
        "reasoning_effort": runtime.reasoning_effort,
        "timeouts": {
            "request_ms": AI_REQUEST_TIMEOUT_MS,
            "idle_timeout_ms": AI_IDLE_TIMEOUT_MS,
            "max_retries": AI_MAX_RETRIES,
            "max_retry_delay_ms": AI_MAX_RETRY_DELAY_MS,
        },
        "previous_revision": previous_revision,
    })
}

/// Non-secret provider metadata for Python (design §3.2 step 5/§11.3 step 4).
/// The Python endpoint rejects `api_key`/`headers` keys outright, so the body
/// carries only public metadata; the key stays in the runtime/keychain.
fn python_provider_body(runtime: &RuntimeProviderConfig, revision: &str) -> serde_json::Value {
    serde_json::json!({
        "provider_id": runtime.provider_id,
        "mode": runtime.mode,
        "protocol": runtime.protocol,
        "base_url": runtime.base_url,
        "model": runtime.model,
        "reasoning_effort": runtime.reasoning_effort,
        "config_revision": revision,
    })
}

fn apply_python_provider(
    port: u16,
    token: &str,
    runtime: &RuntimeProviderConfig,
    revision: &str,
) -> Result<(), ProviderApplyError> {
    let body = python_provider_body(runtime, revision).to_string();
    let response = http_json_request(
        port,
        "PUT",
        "/api/v1/settings/provider",
        &[("X-CoScience-Token", token)],
        Some(&body),
        Duration::from_secs(5),
    )
    .map_err(ProviderApplyError::Unavailable)?;
    if response.status == 200 {
        return Ok(());
    }
    let (code, message) = response_error(&response);
    if (400..500).contains(&response.status) {
        Err(ProviderApplyError::Rejected { code, message })
    } else {
        Err(ProviderApplyError::Unavailable(message))
    }
}

/// Variables the sidecars may inherit from the desktop process. Everything
/// else (provider keys, OPENCODE_SESSION_ID, arbitrary developer secrets) is
/// dropped: the runtime gets its key only through the admin loopback and
/// Python never sees a provider secret at all.
const HOST_ENVIRONMENT_WHITELIST: &[&str] = &[
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TZ",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "PATHEXT",
    "COMSPEC",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA",
];

fn host_environment() -> Vec<(String, String)> {
    HOST_ENVIRONMENT_WHITELIST
        .iter()
        .filter_map(|name| {
            std::env::var(name)
                .ok()
                .map(|value| ((*name).to_string(), value))
        })
        .collect()
}

/// Replaces the inherited environment with an explicit allowlist. Used for
/// both sidecars so no ambient variable can leak into a child process.
fn configure_isolated_command(command: &mut Command, environment: &[(String, String)]) {
    command.env_clear();
    for (name, value) in environment {
        command.env(name, value);
    }
}

fn loopback_no_proxy() -> [(String, String); 2] {
    [
        ("NO_PROXY".to_string(), "127.0.0.1,localhost".to_string()),
        ("no_proxy".to_string(), "127.0.0.1,localhost".to_string()),
    ]
}

fn spawn_ai_runtime(
    app: &AppHandle,
    state: &AiRuntimeState,
    port: u16,
    token: &str,
    admin_token: &str,
) -> Result<PathBuf, String> {
    let binary = resolve_ai_runtime(app).ok_or_else(|| {
        format!(
            "未找到 AI 内核可执行文件（{}）。请先运行 python3 scripts/build_ai_runtime.py，或安装完整应用包。",
            ai_runtime_executable_name()
        )
    })?;
    let dir = data_dir(app)?;
    let log_dir = dir.join("logs");
    std::fs::create_dir_all(&log_dir).map_err(|error| error.to_string())?;
    let log_path = log_dir.join("ai-runtime.log");
    let log_file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .map_err(|error| format!("无法创建 AI 内核日志 {}: {error}", log_path.display()))?;
    let log_file_err = log_file.try_clone().map_err(|error| error.to_string())?;

    let mut command = Command::new(&binary);
    let mut environment = host_environment();
    environment.extend([
        ("COSCIENCE_AI_PORT".to_string(), port.to_string()),
        ("COSCIENCE_AI_TOKEN".to_string(), token.to_string()),
        (
            "COSCIENCE_AI_ADMIN_TOKEN".to_string(),
            admin_token.to_string(),
        ),
        ("COSCIENCE_AI_LOG".to_string(), "info".to_string()),
    ]);
    environment.extend(loopback_no_proxy());
    configure_isolated_command(&mut command, &environment);
    command
        .stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_file_err));
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let child = ManagedChild::spawn(&mut command)
        .map_err(|error| format!("无法启动 AI 内核 {}: {error}", binary.display()))?;
    *state.child.lock().map_err(|_| "ai child lock poisoned")? = Some(child);
    *state.port.lock().map_err(|_| "ai port lock poisoned")? = Some(port);
    *state.token.lock().map_err(|_| "ai token lock poisoned")? = Some(token.to_string());
    *state
        .admin_token
        .lock()
        .map_err(|_| "ai admin lock poisoned")? = Some(admin_token.to_string());
    if let Ok(mut health) = state.health.lock() {
        *health = None;
    }
    Ok(binary)
}

/// Environment handed to Python. Must contain the AI request token and
/// revision but never a provider key or provider header value.
fn sidecar_environment(
    data_dir: &Path,
    log_dir: &Path,
    spawn: &SidecarSpawn,
    runtime: &RuntimeProviderConfig,
) -> Vec<(String, String)> {
    vec![
        ("COSCIENCE_TOKEN".to_string(), spawn.token.clone()),
        (
            "COSCIENCE_DATA_DIR".to_string(),
            data_dir.to_string_lossy().to_string(),
        ),
        ("COSCIENCE_PORT".to_string(), spawn.port.to_string()),
        ("COSCIENCE_MODE".to_string(), runtime.mode.clone()),
        ("COSCIENCE_ALLOW_MOCK".to_string(), "0".to_string()),
        (
            "COSCIENCE_LOG_DIR".to_string(),
            log_dir.to_string_lossy().to_string(),
        ),
        (
            "COSCIENCE_AI_BASE_URL".to_string(),
            format!("http://127.0.0.1:{}", spawn.ai_port),
        ),
        // The Python Settings fields are named ``ai_runtime_*``; pydantic
        // resolves them from the ``COSCIENCE_AI_RUNTIME_*`` names. Keep the
        // design-documented short names too so external verifiers keep working.
        (
            "COSCIENCE_AI_RUNTIME_BASE_URL".to_string(),
            format!("http://127.0.0.1:{}", spawn.ai_port),
        ),
        ("COSCIENCE_AI_TOKEN".to_string(), spawn.ai_token.clone()),
        (
            "COSCIENCE_AI_RUNTIME_TOKEN".to_string(),
            spawn.ai_token.clone(),
        ),
        (
            "COSCIENCE_AI_CONFIG_REVISION".to_string(),
            spawn.revision.clone(),
        ),
        (
            "COSCIENCE_AI_RUNTIME_CONFIG_REVISION".to_string(),
            spawn.revision.clone(),
        ),
        (
            "COSCIENCE_LLM_PROVIDER".to_string(),
            runtime.provider_id.clone(),
        ),
        (
            "COSCIENCE_LLM_PROTOCOL".to_string(),
            runtime.protocol.clone(),
        ),
        ("COSCIENCE_LLM_MODEL".to_string(), runtime.model.clone()),
        (
            "COSCIENCE_LLM_BASE_URL".to_string(),
            runtime.base_url.clone(),
        ),
        (
            "COSCIENCE_LLM_REASONING_EFFORT".to_string(),
            runtime.reasoning_effort.clone(),
        ),
    ]
}

struct SidecarSpawn {
    port: u16,
    token: String,
    ai_port: u16,
    ai_token: String,
    revision: String,
}

fn spawn_sidecar(
    app: &AppHandle,
    state: &SidecarState,
    spawn: &SidecarSpawn,
    runtime: &RuntimeProviderConfig,
) -> Result<BootstrapConfig, String> {
    let dir = data_dir(app)?;
    let log_dir = dir.join("logs");
    std::fs::create_dir_all(&log_dir).map_err(|error| error.to_string())?;
    let log_path = log_dir.join("sidecar.log");
    let log_file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .map_err(|error| format!("无法创建 sidecar 日志 {}: {error}", log_path.display()))?;
    let log_file_err = log_file.try_clone().map_err(|error| error.to_string())?;

    let root = repo_root();
    let mut command = if let Some(binary) = bundled_sidecar(app).filter(|_| !canary_source_binaries()) {
        Command::new(binary)
    } else {
        #[cfg(windows)]
        let python = root.join("server/.venv/Scripts/python.exe");
        #[cfg(not(windows))]
        let python = root.join("server/.venv/bin/python");
        let interpreter = if python.exists() {
            python
        } else {
            #[cfg(windows)]
            {
                PathBuf::from("python")
            }
            #[cfg(not(windows))]
            {
                PathBuf::from("python3")
            }
        };
        let mut cmd = Command::new(interpreter);
        cmd.arg(root.join("scripts/serve.py"));
        cmd.current_dir(&root);
        cmd
    };
    let mut environment = host_environment();
    environment.extend(sidecar_environment(&dir, &log_dir, spawn, runtime));
    environment.extend(loopback_no_proxy());
    configure_isolated_command(&mut command, &environment);
    command
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_file_err));
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }

    if is_shutting_down(state) {
        return Err("应用正在退出，已取消启动本地服务".to_string());
    }
    let child =
        ManagedChild::spawn(&mut command).map_err(|error| format!("无法启动本地服务: {error}"))?;
    *state.child.lock().map_err(|_| "sidecar lock poisoned")? = Some(child);
    if is_shutting_down(state) {
        stop_child(state);
        return Err("应用正在退出，已取消启动本地服务".to_string());
    }

    let deadline = Instant::now() + SIDECAR_START_TIMEOUT;
    while Instant::now() < deadline {
        if probe_ready(spawn.port) {
            return Ok(BootstrapConfig {
                base_url: format!("http://127.0.0.1:{}", spawn.port),
                token: spawn.token.clone(),
                port: spawn.port,
            });
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    Err(format!(
        "本地服务在 {} 秒内未通过 /ready 检查（端口 {}）；日志：{}",
        SIDECAR_START_TIMEOUT.as_secs(),
        spawn.port,
        log_path.display()
    ))
}

#[cfg(unix)]
fn signal_terminate(managed: &mut ManagedChild) -> bool {
    let group = managed.child.id();
    Command::new("/bin/kill")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .args(["-TERM".to_string(), format!("-{group}")])
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(windows)]
fn signal_terminate(managed: &mut ManagedChild) -> bool {
    // Windows has no SIGTERM for these children; closing the job object
    // terminates the whole tree (kill-on-close). Assignment failure already
    // failed the spawn, so a missing job here is an explicit degraded event.
    match managed.job.take() {
        Some(job) => job.close(),
        None => {
            eprintln!(
                "sidecar child {} has no Job Object; falling back to a single-process kill",
                managed.child.id()
            );
            let _ = managed.child.kill();
        }
    }
    false
}

#[cfg(not(any(unix, windows)))]
fn signal_terminate(managed: &mut ManagedChild) -> bool {
    let _ = managed.child.kill();
    false
}

#[cfg(unix)]
fn force_kill(managed: &mut ManagedChild) {
    let group = managed.child.id();
    let _ = Command::new("/bin/kill")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .args(["-KILL".to_string(), format!("-{group}")])
        .status();
}

#[cfg(not(unix))]
fn force_kill(managed: &mut ManagedChild) {
    let _ = managed.child.kill();
}

/// Stops one child gracefully (SIGTERM + bounded wait) and falls back to a
/// hard kill of the whole group.
fn terminate_child(managed: &mut ManagedChild, grace: Duration) -> bool {
    let signalled = signal_terminate(managed);
    let deadline = Instant::now() + grace;
    while Instant::now() < deadline {
        match managed.try_wait() {
            Ok(Some(_)) => return signalled,
            Ok(None) => std::thread::sleep(Duration::from_millis(25)),
            Err(_) => break,
        }
    }
    force_kill(managed);
    let _ = managed.child.wait();
    false
}

fn take_child(slot: &Mutex<Option<ManagedChild>>) -> Option<ManagedChild> {
    slot.lock().ok().and_then(|mut guard| guard.take())
}

fn stop_children_parts_in_order(python: Option<ManagedChild>, runtime: Option<ManagedChild>) {
    if let Some(mut child) = python {
        terminate_child(&mut child, PYTHON_SHUTDOWN_GRACE);
    }
    if let Some(mut child) = runtime {
        terminate_child(&mut child, AI_SHUTDOWN_GRACE);
    }
}

/// Ordered shutdown: Python first (design §3.2), then the AI runtime.
fn stop_children(state: &AppState) {
    let python = take_child(&state.sidecar.child);
    let runtime = take_child(&state.ai.child);
    stop_children_parts_in_order(python, runtime);
}

fn stop_child(state: &SidecarState) {
    let python = take_child(&state.child);
    stop_children_parts_in_order(python, None);
}

fn launch(app: &AppHandle, state: &AppState) -> Result<BootstrapConfig, String> {
    begin_launch(state)?;
    let result = launch_locked(app, state);
    match &result {
        Ok(_) => {
            if let Ok(mut error) = state.sidecar.error.lock() {
                *error = None;
            }
        }
        Err(error) => {
            if let Ok(mut guard) = state.sidecar.error.lock() {
                *guard = Some(error.clone());
            }
            if let Ok(mut guard) = state.ai.error.lock() {
                *guard = Some(error.clone());
            }
        }
    }
    finish_launch(state);
    result
}

struct ActiveRuntime {
    settings: AppSettings,
    provider: RuntimeProviderConfig,
    key: Option<String>,
    headers: BTreeMap<String, String>,
}

fn active_runtime(app: &AppHandle, state: &AppState) -> Result<ActiveRuntime, String> {
    let mut stored = read_settings_file(&settings_path(app)?);
    let active_provider_id = stored.active_provider_id.clone();
    let active_model_id = stored.active_model_id.clone();
    let configured_mode = stored.mode.clone();
    let mut runtime = activate_profile(&mut stored, &active_provider_id, &active_model_id)
        .or_else(|_| activate_default_profile(&mut stored))?;
    runtime.mode = effective_runtime_mode(configured_mode.as_deref(), &runtime.provider_id);
    let ProviderKeyRead { key, timed_out } =
        provider_keychain_key_with_timeout(&runtime.provider_id);
    if runtime.mode == "live" && key.is_none() {
        let message = if timed_out {
            "钥匙串读取超时，真实模型暂不可用；解锁系统钥匙串后可重试".to_string()
        } else {
            "未配置模型密钥，真实模型暂不可用；请在设置中配置".to_string()
        };
        if let Ok(mut guard) = state.sidecar.warning.lock() {
            *guard = Some(message.clone());
        }
        if let Ok(mut guard) = state.ai.warning.lock() {
            *guard = Some(message);
        }
    } else {
        if let Ok(mut guard) = state.sidecar.warning.lock() {
            *guard = None;
        }
        if let Ok(mut guard) = state.ai.warning.lock() {
            *guard = None;
        }
    }
    let headers = resolve_headers(&runtime.headers)?;
    Ok(ActiveRuntime {
        settings: stored,
        provider: runtime,
        key,
        headers,
    })
}

fn clear_ai_runtime_state(state: &AppState) {
    if let Ok(mut revision) = state.ai.revision.lock() {
        *revision = None;
    }
    if let Ok(mut health) = state.ai.health.lock() {
        *health = None;
    }
    if let Ok(mut port) = state.ai.port.lock() {
        *port = None;
    }
    if let Ok(mut token) = state.ai.token.lock() {
        *token = None;
    }
    if let Ok(mut token) = state.ai.admin_token.lock() {
        *token = None;
    }
}

fn launch_locked(app: &AppHandle, state: &AppState) -> Result<BootstrapConfig, String> {
    stop_children(state);
    *state
        .sidecar
        .config
        .lock()
        .map_err(|_| "config lock poisoned")? = None;
    clear_ai_runtime_state(state);

    let py_token = random_token()?;
    let ai_token = random_token()?;
    let ai_admin_token = random_token()?;
    let py_port = pick_port(8765)?;
    let ai_port = pick_port(8876)?;
    let ActiveRuntime {
        settings: stored,
        provider: runtime,
        key,
        headers,
    } = active_runtime(app, state)?;
    let profile = stored.provider(&runtime.provider_id).cloned();

    let outcome = (|| -> Result<BootstrapConfig, String> {
        spawn_ai_runtime(app, &state.ai, ai_port, &ai_token, &ai_admin_token)?;
        if let Ok(mut error) = state.ai.error.lock() {
            *error = None;
        }
        let health = wait_ai_health(ai_port, AI_RUNTIME_START_TIMEOUT)?;
        if let Ok(mut slot) = state.ai.health.lock() {
            *slot = Some(health);
        }
        let installed = apply_ai_config_with_cas(
            ai_port,
            &ai_admin_token,
            |previous| {
                build_ai_config_body(
                    &runtime,
                    profile.as_ref(),
                    key.as_deref(),
                    &headers,
                    previous,
                )
            },
            None,
        )
        .map_err(ProviderApplyError::into_message)?;
        *state
            .ai
            .revision
            .lock()
            .map_err(|_| "ai revision lock poisoned")? = Some(installed.revision.clone());
        if let Ok(mut health) = state.ai.health.lock() {
            if let Some(health) = health.as_mut() {
                health.key_configured = installed.key_configured;
                health.revision = Some(installed.revision.clone());
            }
        }
        if installed.key_configured {
            if let Ok(mut warning) = state.ai.warning.lock() {
                *warning = None;
            }
        }
        let spawn = SidecarSpawn {
            port: py_port,
            token: py_token,
            ai_port,
            ai_token,
            revision: installed.revision,
        };
        let config = spawn_sidecar(app, &state.sidecar, &spawn, &runtime)?;
        // A restarted Python process reloads the last non-secret provider
        // metadata from SQLite, which can still hold the pre-restart revision.
        // Push the revision this launch actually installed so the first model
        // request after a crash is not rejected as stale.
        apply_python_provider(spawn.port, &spawn.token, &runtime, &spawn.revision)
            .map_err(ProviderApplyError::into_message)?;
        *state
            .sidecar
            .config
            .lock()
            .map_err(|_| "config lock poisoned")? = Some(config.clone());
        Ok(config)
    })();

    if outcome.is_err() {
        stop_children(state);
        clear_ai_runtime_state(state);
    }
    outcome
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
fn get_bootstrap_config(state: State<'_, AppState>) -> Result<BootstrapConfig, String> {
    let config = state
        .sidecar
        .config
        .lock()
        .map_err(|_| "config lock poisoned".to_string())?
        .clone();
    if let Some(config) = config {
        return Ok(config);
    }
    if is_starting(&state.sidecar) {
        return Err("本地服务正在启动".to_string());
    }
    Err(state
        .sidecar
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
        Some(Ok(Some(status))) if error.is_none() => {
            error = Some(format!(
                "本地服务已退出（{status}）；请查看数据目录 logs/sidecar.log"
            ));
        }
        Some(Err(err)) if error.is_none() => {
            error = Some(format!("无法检查本地服务状态: {err}"));
        }
        _ => {}
    }
    (config_present && error.is_none() && alive, alive, error)
}

fn ai_runtime_status(state: &AiRuntimeState) -> AiRuntimeStatusView {
    let health = state.health.lock().ok().and_then(|guard| guard.clone());
    let revision = state.revision.lock().ok().and_then(|guard| guard.clone());
    let port = state.port.lock().ok().and_then(|guard| *guard);
    let mut error = state.error.lock().ok().and_then(|guard| guard.clone());
    let warning = state.warning.lock().ok().and_then(|guard| guard.clone());
    let starting = ai_is_starting(state);
    let wait = state
        .child
        .lock()
        .ok()
        .and_then(|mut guard| guard.as_mut().map(|child| child.try_wait()));
    let alive = matches!(wait, Some(Ok(None)));
    if let Some(Ok(Some(exit))) = wait {
        if error.is_none() {
            error = Some(format!(
                "AI 内核已退出（{exit}）；请查看数据目录 logs/ai-runtime.log"
            ));
        }
    }
    let protocol_ok =
        health.as_ref().and_then(|health| health.protocol_version) == Some(AI_PROTOCOL_VERSION);
    let ready = alive && protocol_ok && error.is_none();
    let status = if ready {
        "ready"
    } else if starting {
        "starting"
    } else if alive {
        "degraded"
    } else {
        "stopped"
    };
    AiRuntimeStatusView {
        ready,
        process_alive: alive,
        starting,
        error,
        warning,
        port,
        revision: revision.or_else(|| health.as_ref().and_then(|health| health.revision.clone())),
        key_configured: health
            .as_ref()
            .map(|health| health.key_configured)
            .unwrap_or(false),
        protocol_version: health.as_ref().and_then(|health| health.protocol_version),
        version: health.as_ref().and_then(|health| health.version.clone()),
        status: status.to_string(),
    }
}

fn sidecar_status(state: &AppState) -> SidecarStatus {
    let config = state
        .sidecar
        .config
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    let error = state
        .sidecar
        .error
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    let warning = state
        .sidecar
        .warning
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    let starting = is_starting(&state.sidecar);
    let wait = state
        .sidecar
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
        ai_runtime: ai_runtime_status(&state.ai),
    }
}

#[tauri::command]
fn get_sidecar_status(state: State<'_, AppState>) -> SidecarStatus {
    sidecar_status(&state)
}

#[tauri::command]
async fn get_app_settings(app: AppHandle) -> Result<AppSettingsView, String> {
    spawn_background_task(move || -> Result<AppSettingsView, String> {
        let stored = read_settings_file(&settings_path(&app)?);
        let key_configured = provider_keychain_key_with_timeout(&stored.active_provider_id)
            .key
            .is_some();
        Ok(AppSettingsView {
            mode: stored.mode.unwrap_or_else(|| "live".to_string()),
            base_url: stored
                .base_url
                .unwrap_or_else(|| "https://api.deepseek.com".to_string()),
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
        handles
            .into_iter()
            .map(|handle| handle.join().unwrap_or(false))
            .collect()
    })
}

#[tauri::command]
async fn get_model_providers(app: AppHandle) -> Result<ProviderSettingsView, String> {
    spawn_background_task(move || -> Result<ProviderSettingsView, String> {
        let stored = read_settings_file(&settings_path(&app)?);
        let key_configurations =
            provider_key_configurations(&stored.providers, provider_keychain_key_with_timeout);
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

struct HotApplyTargets {
    ai_port: u16,
    admin_token: String,
    py_port: u16,
    py_token: String,
    revision: Option<String>,
}

fn runtime_port_for_hot_apply(state: &AppState) -> Option<HotApplyTargets> {
    let ai_port = state.ai.port.lock().ok().and_then(|guard| *guard)?;
    let admin_token = state
        .ai
        .admin_token
        .lock()
        .ok()
        .and_then(|guard| guard.clone())?;
    let revision = state
        .ai
        .revision
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    let config = state
        .sidecar
        .config
        .lock()
        .ok()
        .and_then(|guard| guard.clone())?;
    Some(HotApplyTargets {
        ai_port,
        admin_token,
        py_port: config.port,
        py_token: config.token,
        revision,
    })
}

#[tauri::command]
async fn save_app_settings(
    app: AppHandle,
    payload: AppSettingsPayload,
) -> Result<SidecarStatus, String> {
    let has_key = payload
        .api_key
        .as_deref()
        .map(|value| !value.trim().is_empty())
        .unwrap_or(false)
        || read_key_with_timeout(KEYCHAIN_READ_TIMEOUT, keychain_key)
            .key
            .is_some();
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
            models: vec![ProviderModel {
                id: model_id.clone(),
                context: 200_000,
                display_name: model_id.clone(),
            }],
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
        let state = handle.state::<AppState>();
        launch(&handle, &state)
    })
    .await;
    let state = app.state::<AppState>();
    if let Err(error) = joined {
        if let Ok(mut guard) = state.sidecar.error.lock() {
            *guard = Some(format!("本地服务启动任务异常: {error}"));
        }
        finish_launch(&state);
    }
    sidecar_status(&state)
}

fn rollback_ai_config(
    port: u16,
    admin_token: &str,
    previous: &RuntimeProviderConfig,
    previous_profile: Option<&ProviderProfile>,
    previous_key: Option<&str>,
    previous_headers: &BTreeMap<String, String>,
) -> Option<String> {
    apply_ai_config(
        port,
        admin_token,
        &build_ai_config_body(
            previous,
            previous_profile,
            previous_key,
            previous_headers,
            None,
        ),
    )
    .ok()
    .map(|installed| installed.revision)
}

#[tauri::command]
async fn save_model_provider(
    app: AppHandle,
    payload: SaveProviderPayload,
) -> Result<SidecarStatus, String> {
    save_model_provider_impl(app, payload).await
}

/// The real settings/keychain/hot-switch path behind the `save_model_provider`
/// command. The security canary drives this exact function so the acceptance
/// exercises the shipped code instead of a parallel test-only copy.
async fn save_model_provider_impl(
    app: AppHandle,
    payload: SaveProviderPayload,
) -> Result<SidecarStatus, String> {
    let provider_id = payload.provider.id.clone();
    let mut stored = read_settings_file(&settings_path(&app)?);
    let previous = stored.clone();
    let mut previous_activation = previous.clone();
    let previous_runtime = activate_profile(
        &mut previous_activation,
        &previous.active_provider_id,
        &previous.active_model_id,
    )
    .or_else(|_| activate_default_profile(&mut previous_activation))
    .ok();
    let previous_profile = previous_runtime
        .as_ref()
        .and_then(|runtime| previous.provider(&runtime.provider_id).cloned());
    let previous_key = previous_runtime
        .as_ref()
        .and_then(|runtime| provider_keychain_key_with_timeout(&runtime.provider_id).key);
    let previous_headers = previous_runtime
        .as_ref()
        .and_then(|runtime| resolve_headers(&runtime.headers).ok());

    upsert_profile(&mut stored, payload.provider)?;
    let runtime = activate_profile(&mut stored, &provider_id, &payload.active_model_id)?;
    let supplied_key = payload
        .api_key
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string);
    let key = supplied_key
        .clone()
        .or_else(|| provider_keychain_key_with_timeout(&provider_id).key);
    validate_settings(&runtime.mode, &runtime.base_url, key.is_some())?;
    let headers = resolve_headers(&runtime.headers)?;
    let profile = stored.provider(&provider_id).cloned();

    let Some(HotApplyTargets {
        ai_port,
        admin_token,
        py_port,
        py_token,
        revision,
    }) = runtime_port_for_hot_apply(&app.state::<AppState>())
    else {
        // Runtime is not running: persist and restart both children, which
        // injects the new config before Python starts.
        if let Some(secret) = supplied_key {
            keyring::Entry::new("com.coscience.local", &keychain_account(&provider_id))
                .map_err(|error| error.to_string())?
                .set_password(&secret)
                .map_err(|error| error.to_string())?;
        }
        write_settings_file(&settings_path(&app)?, &stored)?;
        return Ok(restart_sidecar(app).await);
    };

    // 1. Apply to the runtime first; a rejected config leaves keychain and
    //    settings untouched (design §11.3).
    let installed = match apply_ai_config_with_cas(
        ai_port,
        &admin_token,
        |previous_revision| {
            build_ai_config_body(
                &runtime,
                profile.as_ref(),
                key.as_deref(),
                &headers,
                previous_revision,
            )
        },
        revision.as_deref(),
    ) {
        Ok(installed) => installed,
        Err(ProviderApplyError::Rejected { message, .. }) => return Err(message),
        Err(ProviderApplyError::Unavailable(message)) => {
            if let Ok(mut warning) = app.state::<AppState>().ai.warning.lock() {
                *warning = Some(format!("模型热应用连接失败，正在重启本地服务：{message}"));
            }
            if let Some(secret) = supplied_key {
                keyring::Entry::new("com.coscience.local", &keychain_account(&provider_id))
                    .map_err(|error| error.to_string())?
                    .set_password(&secret)
                    .map_err(|error| error.to_string())?;
            }
            write_settings_file(&settings_path(&app)?, &stored)?;
            return Ok(restart_sidecar(app).await);
        }
    };

    // 2. Persist the key and non-secret settings. A persistence failure rolls
    //    the runtime back to the previous revision.
    let persist = (|| -> Result<(), String> {
        if let Some(secret) = supplied_key {
            keyring::Entry::new("com.coscience.local", &keychain_account(&provider_id))
                .map_err(|error| error.to_string())?
                .set_password(&secret)
                .map_err(|error| error.to_string())?;
        }
        write_settings_file(&settings_path(&app)?, &stored)
    })();
    if let Err(error) = persist {
        if let (Some(previous), Some(previous_headers)) =
            (previous_runtime.as_ref(), previous_headers.as_ref())
        {
            let _ = rollback_ai_config(
                ai_port,
                &admin_token,
                previous,
                previous_profile.as_ref(),
                previous_key.as_deref(),
                previous_headers,
            );
        }
        return Err(format!("无法保存模型配置：{error}"));
    }

    // 3. Tell Python the non-secret metadata and the new revision. If Python
    //    cannot accept it, restart it so it does not stay on a stale revision.
    if let Ok(mut revision) = app.state::<AppState>().ai.revision.lock() {
        *revision = Some(installed.revision.clone());
    }
    if let Err(error) = apply_python_provider(py_port, &py_token, &runtime, &installed.revision) {
        if let Ok(mut warning) = app.state::<AppState>().ai.warning.lock() {
            *warning = Some(format!(
                "模型元数据未能热更新，正在重启本地服务：{}",
                error.into_message()
            ));
        }
        return Ok(restart_sidecar(app).await);
    }
    let state = app.state::<AppState>();
    if let Ok(mut health) = state.ai.health.lock() {
        if let Some(health) = health.as_mut() {
            health.key_configured = installed.key_configured;
            health.revision = Some(installed.revision.clone());
        }
    }
    if let Ok(mut warning) = state.ai.warning.lock() {
        *warning = None;
    }
    if let Ok(mut warning) = state.sidecar.warning.lock() {
        *warning = None;
    }
    let mut status = sidecar_status(&state);
    status.hot_applied = true;
    Ok(status)
}

#[tauri::command]
async fn delete_model_provider(
    app: AppHandle,
    payload: DeleteProviderPayload,
) -> Result<SidecarStatus, String> {
    let mut stored = read_settings_file(&settings_path(&app)?);
    delete_profile(&mut stored, &payload.provider_id)?;
    let provider_id = stored.active_provider_id.clone();
    let model_id = stored.active_model_id.clone();
    let runtime = activate_profile(&mut stored, &provider_id, &model_id)?;
    let key = provider_keychain_key_with_timeout(&runtime.provider_id).key;
    validate_settings(&runtime.mode, &runtime.base_url, key.is_some())?;
    let headers = resolve_headers(&runtime.headers)?;
    let profile = stored.provider(&runtime.provider_id).cloned();

    if let Some(HotApplyTargets {
        ai_port,
        admin_token,
        revision,
        ..
    }) = runtime_port_for_hot_apply(&app.state::<AppState>())
    {
        apply_ai_config_with_cas(
            ai_port,
            &admin_token,
            |previous_revision| {
                build_ai_config_body(
                    &runtime,
                    profile.as_ref(),
                    key.as_deref(),
                    &headers,
                    previous_revision,
                )
            },
            revision.as_deref(),
        )
        .map_err(ProviderApplyError::into_message)?;
    }

    if let Ok(entry) = keyring::Entry::new(
        "com.coscience.local",
        &keychain_account(&payload.provider_id),
    ) {
        let _ = entry.delete_credential();
    }
    write_settings_file(&settings_path(&app)?, &stored)?;
    Ok(restart_sidecar(app).await)
}

#[tauri::command]
async fn retry_sidecar(app: AppHandle) -> SidecarStatus {
    restart_sidecar(app).await
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CloseAction {
    ShutdownMain,
    CloseSideOnly,
    Ignore,
}

fn close_action(label: &str) -> CloseAction {
    if label == "main" {
        CloseAction::ShutdownMain
    } else if label.starts_with("side-chat-") {
        CloseAction::CloseSideOnly
    } else {
        CloseAction::Ignore
    }
}

fn handle_close(label: &str, state: &AppState) -> CloseAction {
    let action = close_action(label);
    if action == CloseAction::ShutdownMain {
        begin_shutdown(state);
    }
    action
}

fn validate_side_chat_document_id(document_id: &str) -> Result<(), String> {
    let valid = !document_id.is_empty()
        && document_id.len() <= 64
        && document_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-');
    if valid {
        Ok(())
    } else {
        Err("文献标识不合法，无法打开侧聊窗口".to_string())
    }
}

fn side_chat_window_label(document_id: &str) -> String {
    format!("side-chat-{document_id}")
}

fn side_chat_init_script(document_id: &str) -> Result<String, String> {
    let payload = serde_json::json!({ "documentId": document_id });
    let encoded = serde_json::to_string(&payload).map_err(|error| error.to_string())?;
    Ok(format!("window.__COSCIENCE_SIDE_CHAT__ = {encoded};"))
}

#[tauri::command]
async fn open_side_chat_window(app: AppHandle, document_id: String) -> Result<(), String> {
    validate_side_chat_document_id(&document_id)?;
    let label = side_chat_window_label(&document_id);
    if let Some(existing) = app.get_webview_window(&label) {
        let _ = existing.show();
        let _ = existing.unminimize();
        let _ = existing.set_focus();
        return Ok(());
    }
    let script = side_chat_init_script(&document_id)?;
    match tauri::WebviewWindowBuilder::new(&app, &label, tauri::WebviewUrl::App("index.html".into()))
        .title("CoScience 侧聊")
        .inner_size(420.0, 760.0)
        .min_inner_size(360.0, 480.0)
        .initialization_script(&script)
        .build()
    {
        Ok(window) => {
            let _ = window.set_focus();
            Ok(())
        }
        Err(error) => {
            if let Some(existing) = app.get_webview_window(&label) {
                let _ = existing.show();
                let _ = existing.unminimize();
                let _ = existing.set_focus();
                return Ok(());
            }
            Err(format!("无法打开侧聊窗口: {error}"))
        }
    }
}

#[tauri::command]
fn qa_report(app: AppHandle, payload: serde_json::Value) -> Result<(), String> {
    let dir = match path_from_env("COSCIENCE_QA_OUT_DIR") {
        Some(custom) => custom,
        None => app
            .path()
            .app_data_dir()
            .map_err(|error| error.to_string())?,
    };
    std::fs::create_dir_all(&dir).map_err(|error| error.to_string())?;
    let phase = payload
        .get("phase")
        .and_then(|value| value.as_str())
        .unwrap_or("initial");
    let filename = if path_from_env("COSCIENCE_QA_OUT_DIR").is_some() {
        format!("{phase}.json")
    } else {
        format!("qa-report-{phase}.json")
    };
    let path = dir.join(filename);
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

// ---------------------------------------------------------------------------
// SECURITY28 full-workflow canary harness
// ---------------------------------------------------------------------------
//
// `scripts/security_canary.py` starts the real desktop binary with
// `COSCIENCE_SECURITY_CANARY=<config.json>`. The harness below drives the same
// implementations the settings page uses: keychain write/read, settings
// persistence, runtime config hot apply and Python provider metadata. It then
// keeps both sidecars alive for the Python business workloads and answers
// restart/shutdown requests from the canary control directory. Only booleans,
// revisions and PIDs are written back; key/header canaries stay in memory.

#[derive(Clone, Deserialize)]
struct CanaryProviderConfig {
    id: String,
    name: String,
    base_url: String,
    model: String,
}

#[derive(Clone, Deserialize)]
struct CanaryConfig {
    control_dir: PathBuf,
    provider_a: CanaryProviderConfig,
    provider_b: CanaryProviderConfig,
    header_name: String,
    key_env_a: String,
    key_env_b: String,
    header_env_a: String,
    header_env_b: String,
}

fn canary_config_path() -> Option<PathBuf> {
    std::env::var_os("COSCIENCE_SECURITY_CANARY")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
}

/// The canary runs the same binary as the desktop app (same identifier) next
/// to an already running instance. Registering the single-instance plugin
/// would hand its launch to that instance and exit before the harness starts.
fn single_instance_plugin_enabled(canary_config: Option<&Path>) -> bool {
    canary_config.is_none()
}

fn canary_env(name: &str) -> Result<String, String> {
    std::env::var(name).map_err(|_| format!("canary 环境变量缺失: {name}"))
}

fn canary_write_json(path: &Path, value: &serde_json::Value) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|error| error.to_string())?;
    }
    let name = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("canary");
    let temporary = path.with_file_name(format!(".{name}.{}.tmp", std::process::id()));
    let text = serde_json::to_string_pretty(value).map_err(|error| error.to_string())?;
    std::fs::write(&temporary, text).map_err(|error| error.to_string())?;
    std::fs::rename(&temporary, path).map_err(|error| error.to_string())
}

fn canary_profile(
    config: &CanaryConfig,
    provider: &CanaryProviderConfig,
    header_env: &str,
) -> ProviderProfile {
    let mut headers = serde_json::Map::new();
    headers.insert(
        config.header_name.clone(),
        serde_json::Value::String(format!("{{env:{header_env}}}")),
    );
    ProviderProfile {
        id: provider.id.clone(),
        name: provider.name.clone(),
        protocol: "openai-chat".into(),
        base_url: provider.base_url.clone(),
        headers: serde_json::Value::Object(headers).to_string(),
        reasoning_effort: String::new(),
        models: vec![ProviderModel {
            id: provider.model.clone(),
            context: 200_000,
            display_name: provider.model.clone(),
        }],
    }
}

fn canary_payload(
    config: &CanaryConfig,
    provider: &CanaryProviderConfig,
    key_env: &str,
    header_env: &str,
) -> Result<SaveProviderPayload, String> {
    Ok(SaveProviderPayload {
        provider: canary_profile(config, provider, header_env),
        active_model_id: provider.model.clone(),
        api_key: Some(canary_env(key_env)?),
    })
}

fn canary_child_pid(slot: &Mutex<Option<ManagedChild>>) -> Option<u32> {
    slot.lock()
        .ok()
        .and_then(|guard| guard.as_ref().map(|child| child.child.id()))
}

fn canary_pids(state: &AppState) -> serde_json::Value {
    serde_json::json!({
        "python": canary_child_pid(&state.sidecar.child),
        "runtime": canary_child_pid(&state.ai.child),
    })
}

fn canary_settings_text(app: &AppHandle) -> Result<String, String> {
    std::fs::read_to_string(settings_path(app)?).map_err(|error| error.to_string())
}

/// Reads the runtime's public config with the admin token and proves the key
/// and header values are neither echoed nor left unredacted.
fn canary_public_config(app: &AppHandle, key: &str, header: &str) -> (bool, bool) {
    let state = app.state::<AppState>();
    let port = state.ai.port.lock().ok().and_then(|guard| *guard);
    let admin = state
        .ai
        .admin_token
        .lock()
        .ok()
        .and_then(|guard| guard.clone());
    let Some((port, admin)) = port.zip(admin) else {
        return (false, false);
    };
    let Ok(response) = http_json_request(
        port,
        "GET",
        "/v1/config",
        &[("X-CoScience-AI-Admin-Token", admin.as_str())],
        None,
        Duration::from_secs(3),
    ) else {
        return (false, false);
    };
    let hidden = response.status == 200 && !response.body.contains(key) && !response.body.contains(header);
    let redacted = serde_json::from_str::<serde_json::Value>(&response.body)
        .ok()
        .and_then(|value| {
            value
                .get("headers")
                .and_then(|headers| headers.as_object())
                .map(|headers| {
                    !headers.is_empty()
                        && headers
                            .values()
                            .all(|value| value.as_str() == Some("[redacted]"))
                })
        })
        .unwrap_or(false);
    (hidden, redacted)
}

fn canary_delete_key(provider_id: &str) -> bool {
    let Ok(entry) = keyring::Entry::new("com.coscience.local", &keychain_account(provider_id))
    else {
        return false;
    };
    let _ = entry.delete_credential();
    provider_keychain_key_with_timeout(provider_id).key.is_none()
}

fn canary_timestamp() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

fn run_security_canary_blocking(app: AppHandle, config_path: PathBuf) -> Result<(), String> {
    let fallback_dir = config_path
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let result = (|| -> Result<(), String> {
        let text = std::fs::read_to_string(&config_path).map_err(|error| {
            format!("无法读取 canary 配置 {}: {error}", config_path.display())
        })?;
        let config: CanaryConfig =
            serde_json::from_str(&text).map_err(|error| format!("canary 配置无法解析: {error}"))?;
        let status_path = config.control_dir.join("status.json");
        let write = |phase: &str, extra: serde_json::Value| -> Result<(), String> {
            let mut payload = serde_json::json!({
                "phase": phase,
                "updated_at": canary_timestamp(),
            });
            if let (Some(target), Some(extra)) = (payload.as_object_mut(), extra.as_object()) {
                for (key, value) in extra {
                    target.insert(key.clone(), value.clone());
                }
            }
            canary_write_json(&status_path, &payload)
        };
        let mut checks: Vec<serde_json::Value> = Vec::new();
        macro_rules! check {
            ($name:expr, $ok:expr, $detail:expr) => {
                checks.push(serde_json::json!({
                    "check": $name,
                    "ok": $ok,
                    "detail": $detail,
                }));
            };
        }

        write("starting", serde_json::json!({}))?;
        let key_a = canary_env(&config.key_env_a)?;
        let key_b = canary_env(&config.key_env_b)?;
        let header_a = canary_env(&config.header_env_a)?;
        let header_b = canary_env(&config.header_env_b)?;

        // 1. First save: the runtime is not running, so this persists the key
        //    to the OS keychain, writes settings and starts both sidecars.
        let status_a = tauri::async_runtime::block_on(save_model_provider_impl(
            app.clone(),
            canary_payload(
                &config,
                &config.provider_a,
                &config.key_env_a,
                &config.header_env_a,
            )?,
        ))?;
        check!(
            "tauri_startup_ready",
            status_a.ready && status_a.ai_runtime.ready,
            serde_json::to_string(&status_a).unwrap_or_default()
        );
        check!(
            "tauri_startup_protocol",
            status_a.ai_runtime.protocol_version == Some(AI_PROTOCOL_VERSION),
            format!(
                "protocol={:?} revision={:?}",
                status_a.ai_runtime.protocol_version, status_a.ai_runtime.revision
            )
        );
        check!(
            "keychain_a_matches",
            provider_keychain_key_with_timeout(&config.provider_a.id)
                .key
                .as_deref()
                == Some(key_a.as_str()),
            "系统钥匙串中的 A 密钥与注入值一致"
        );
        let settings_a = canary_settings_text(&app)?;
        check!(
            "settings_a_hides_key",
            !settings_a.contains(&key_a),
            "settings.json 不含 A 密钥明文"
        );
        check!(
            "settings_a_uses_header_env_reference",
            settings_a.contains(&format!("{{env:{}}}", config.header_env_a)),
            "settings.json 只保存 header 的环境变量引用"
        );
        let (hidden_a, redacted_a) = canary_public_config(&app, &key_a, &header_a);
        check!(
            "runtime_public_config_hides_a",
            hidden_a,
            "runtime /v1/config 不返回 A 密钥或 header 值"
        );
        check!(
            "runtime_public_config_redacts_a",
            redacted_a,
            "runtime /v1/config 将 header 值标为 [redacted]"
        );
        if !(status_a.ready && status_a.ai_runtime.ready) {
            return Err(format!(
                "Tauri startup not ready: {}",
                serde_json::to_string(&status_a).unwrap_or_default()
            ));
        }
        let revision_a = status_a.ai_runtime.revision.clone().unwrap_or_default();
        write(
            "started",
            serde_json::json!({
                "status": status_a,
                "checks": checks.clone(),
                "pids": canary_pids(&app.state::<AppState>()),
                "revision": revision_a,
            }),
        )?;

        // 2. Hot switch A -> B through the shipped settings command path.
        let status_b = tauri::async_runtime::block_on(save_model_provider_impl(
            app.clone(),
            canary_payload(
                &config,
                &config.provider_b,
                &config.key_env_b,
                &config.header_env_b,
            )?,
        ))?;
        let revision_b = status_b.ai_runtime.revision.clone().unwrap_or_default();
        check!(
            "hot_switch_b_applied",
            status_b.hot_applied && status_b.ready && status_b.ai_runtime.ready,
            serde_json::to_string(&status_b).unwrap_or_default()
        );
        check!(
            "hot_switch_b_revision_changed",
            !revision_b.is_empty() && revision_b != revision_a,
            format!("{revision_a} -> {revision_b}")
        );
        check!(
            "keychain_b_matches",
            provider_keychain_key_with_timeout(&config.provider_b.id)
                .key
                .as_deref()
                == Some(key_b.as_str()),
            "系统钥匙串中的 B 密钥与注入值一致"
        );
        let settings_b = canary_settings_text(&app)?;
        check!(
            "settings_b_hides_keys",
            !settings_b.contains(&key_a) && !settings_b.contains(&key_b),
            "settings.json 不含 A/B 密钥明文"
        );
        check!(
            "settings_b_hides_header_values",
            !settings_b.contains(&header_a) && !settings_b.contains(&header_b),
            "settings.json 不含 A/B header 值"
        );
        let (hidden_b, redacted_b) = canary_public_config(&app, &key_b, &header_b);
        check!(
            "runtime_public_config_hides_b",
            hidden_b && redacted_b,
            "runtime /v1/config 不返回 B 密钥或 header 值"
        );
        if !(status_b.hot_applied && status_b.ready && status_b.ai_runtime.ready) {
            return Err(format!(
                "provider hot switch A->B not ready: {}",
                serde_json::to_string(&status_b).unwrap_or_default()
            ));
        }
        write(
            "switched_b",
            serde_json::json!({
                "status": status_b,
                "checks": checks.clone(),
                "pids": canary_pids(&app.state::<AppState>()),
                "revision": revision_b,
            }),
        )?;

        // Give the Python canary a real workload window while B is active
        // before switching back. A shutdown request during the pause wins.
        loop {
            if config.control_dir.join("shutdown.json").exists() {
                let _ = std::fs::remove_file(config.control_dir.join("shutdown.json"));
                let pids = canary_pids(&app.state::<AppState>());
                stop_children(&app.state::<AppState>());
                let cleaned_a = canary_delete_key(&config.provider_a.id);
                let cleaned_b = canary_delete_key(&config.provider_b.id);
                check!(
                    "keychain_cleanup",
                    cleaned_a && cleaned_b,
                    "canary 钥匙串条目已删除"
                );
                write(
                    "stopped",
                    serde_json::json!({"checks": checks.clone(), "pids": pids}),
                )?;
                return Ok(());
            }
            if config.control_dir.join("continue.json").exists() {
                let _ = std::fs::remove_file(config.control_dir.join("continue.json"));
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }

        // 3. Hot switch B -> A: both directions must be real hot applies.
        let status_a2 = tauri::async_runtime::block_on(save_model_provider_impl(
            app.clone(),
            canary_payload(
                &config,
                &config.provider_a,
                &config.key_env_a,
                &config.header_env_a,
            )?,
        ))?;
        let revision_a2 = status_a2.ai_runtime.revision.clone().unwrap_or_default();
        check!(
            "hot_switch_a_applied",
            status_a2.hot_applied && status_a2.ready && status_a2.ai_runtime.ready,
            serde_json::to_string(&status_a2).unwrap_or_default()
        );
        check!(
            "hot_switch_a_revision_changed",
            !revision_a2.is_empty() && revision_a2 != revision_b,
            format!("{revision_b} -> {revision_a2}")
        );
        let settings_a2 = canary_settings_text(&app)?;
        check!(
            "settings_a2_hides_keys",
            !settings_a2.contains(&key_a) && !settings_a2.contains(&key_b),
            "settings.json 不含 A/B 密钥明文"
        );
        let (hidden_a2, redacted_a2) = canary_public_config(&app, &key_a, &header_a);
        check!(
            "runtime_public_config_hides_a2",
            hidden_a2 && redacted_a2,
            "runtime /v1/config 不返回 A 密钥或 header 值"
        );
        if !(status_a2.hot_applied && status_a2.ready && status_a2.ai_runtime.ready) {
            return Err(format!(
                "provider hot switch B->A not ready: {}",
                serde_json::to_string(&status_a2).unwrap_or_default()
            ));
        }
        write(
            "ready",
            serde_json::json!({
                "status": status_a2,
                "checks": checks.clone(),
                "pids": canary_pids(&app.state::<AppState>()),
                "revision": revision_a2,
            }),
        )?;

        // 4. Serve the Python business workload and restart/shutdown requests.
        let state = app.state::<AppState>();
        let mut last_live = Instant::now() - Duration::from_secs(10);
        loop {
            let shutdown = config.control_dir.join("shutdown.json");
            if shutdown.exists() {
                let _ = std::fs::remove_file(&shutdown);
                let pids = canary_pids(&state);
                stop_children(&state);
                let cleaned_a = canary_delete_key(&config.provider_a.id);
                let cleaned_b = canary_delete_key(&config.provider_b.id);
                check!(
                    "keychain_cleanup",
                    cleaned_a && cleaned_b,
                    "canary 钥匙串条目已删除"
                );
                write(
                    "stopped",
                    serde_json::json!({"checks": checks.clone(), "pids": pids}),
                )?;
                return Ok(());
            }
            let restart = config.control_dir.join("restart.json");
            if restart.exists() {
                let request = std::fs::read_to_string(&restart)
                    .ok()
                    .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
                    .unwrap_or_else(|| serde_json::json!({}));
                let _ = std::fs::remove_file(&restart);
                write(
                    "restarting",
                    serde_json::json!({"request": request, "checks": checks.clone()}),
                )?;
                let status = tauri::async_runtime::block_on(restart_sidecar(app.clone()));
                let pids = canary_pids(&state);
                check!(
                    "sidecar_restart_ready",
                    status.ready && status.ai_runtime.ready,
                    serde_json::to_string(&status).unwrap_or_default()
                );
                canary_write_json(
                    &config.control_dir.join("restart-result.json"),
                    &serde_json::json!({
                        "ok": status.ready && status.ai_runtime.ready,
                        "status": status,
                        "pids": pids,
                        "checks": checks.clone(),
                    }),
                )?;
                write(
                    "ready",
                    serde_json::json!({"status": status, "pids": pids, "checks": checks.clone()}),
                )?;
            }
            if last_live.elapsed() >= Duration::from_secs(1) {
                let _ = canary_write_json(
                    &config.control_dir.join("live.json"),
                    &serde_json::json!({
                        "sidecar": sidecar_status(&state),
                        "pids": canary_pids(&state),
                        "updated_at": canary_timestamp(),
                    }),
                );
                last_live = Instant::now();
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    })();
    if let Err(error) = &result {
        let _ = canary_write_json(
            &fallback_dir.join("status.json"),
            &serde_json::json!({"phase": "failed", "error": error, "updated_at": canary_timestamp()}),
        );
    }
    result
}

pub fn run() {
    let state = AppState::default();
    let canary_config = canary_config_path();
    let builder = tauri::Builder::default();
    let builder = if single_instance_plugin_enabled(canary_config.as_deref()) {
        builder.plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.set_focus();
                let _ = window.unminimize();
            }
        }))
    } else {
        builder
    };

    let app = builder
        .on_page_load(|window, _payload| {
            // QA-only deep link: lets automated desktop verification open a
            // specific project/PDF route on the main window.
            if window.label() == "main" {
                if let Ok(route) = std::env::var("COSCIENCE_START_ROUTE") {
                    let route_json = serde_json::to_string(&route).unwrap_or_else(|_| "\"/\"".to_string());
                    let script = format!(
                        "setTimeout(function(){{try{{history.pushState({{}}, '', {}); dispatchEvent(new PopStateEvent('popstate'));}}catch(e){{console.error(e);}}}}, 900);",
                        route_json
                    );
                    let _ = window.eval(&script);
                }
            }
            if std::env::var("COSCIENCE_QA_PROBE").ok().as_deref() == Some("1") {
                if std::env::var("COSCIENCE_QA_MODE").ok().as_deref() == Some("side-chat") {
                    if window.label().starts_with("side-chat-") {
                        let label_json = serde_json::to_string(window.label()).unwrap_or_else(|_| "\"\"".to_string());
                        let side_script = format!(
                            r#"setTimeout(async function(){{
  const label = {label_json};
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let i = 0; i < 30; i++) {{
    const heading = document.querySelector('[data-testid="side-chat-window"]');
    const msgs = document.querySelector('[data-testid="side-chat-ready"]');
    if (heading && msgs) break;
    await wait(300);
  }}
  const root = document.querySelector('[data-testid="side-chat-window"]');
  const convId = root ? (root.getAttribute('data-conversation-id') || '') : '';
  const docId = window.__COSCIENCE_SIDE_CHAT__ ? window.__COSCIENCE_SIDE_CHAT__.documentId : '';
  await window.__TAURI_INTERNALS__.invoke('qa_report', {{ payload: {{
    phase: 'side-chat-window',
    label: label,
    documentId: docId,
    conversationId: convId,
    hasSideChatShell: Boolean(root),
    hasMainShell: Boolean(document.querySelector('.app-shell'))
  }}}});
  setTimeout(function() {{
    const closeBtn = document.querySelector('[data-testid="side-chat-close"]');
    if (closeBtn) closeBtn.click();
    else window.close();
  }}, 400);
}}, 1200);"#
                        );
                        let _ = window.eval(&side_script);
                    } else if window.label() == "main" {
                        let main_script = r#"setTimeout(async function(){
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  let btn = null;
  for (let i = 0; i < 30; i++) {
    btn = document.querySelector('button[aria-label="打开侧聊窗口"]');
    if (btn) break;
    await wait(300);
  }
  const beforeConv = localStorage.getItem('coscience.conversationId') || '';
  if (btn) {
    btn.click();
    await wait(800);
    // Re-click to verify focus reuse without creating a second window
    btn.click();
  }
  await window.__TAURI_INTERNALS__.invoke('qa_report', { payload: {
    phase: 'side-chat-open',
    foundButton: Boolean(btn),
    mainConversationBefore: beforeConv,
    url: location.href
  }});
  setTimeout(async function() {
    let status = null;
    let healthStatus = 0;
    try {
      status = await window.__TAURI_INTERNALS__.invoke('get_sidecar_status');
      if (status && status.port) {
        const res = await fetch('http://127.0.0.1:' + status.port + '/health');
        healthStatus = res.status;
      }
    } catch (e) {}
    const afterConv = localStorage.getItem('coscience.conversationId') || '';
    await window.__TAURI_INTERNALS__.invoke('qa_report', { payload: {
      phase: 'main-alive',
      ready: Boolean(status && status.ready),
      processAlive: Boolean(status && status.process_alive),
      healthStatus: healthStatus,
      mainConversationAfter: afterConv,
      conversationUnchanged: beforeConv === afterConv
    }});
  }, 4500);
}, 3500);"#;
                        let _ = window.eval(main_script);
                    }
                } else {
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
            }
        })
        .manage(state)
        .setup(|app| {
            if let Some(config_path) = canary_config_path() {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.hide();
                }
                let handle = app.handle().clone();
                tauri::async_runtime::spawn_blocking(move || {
                    match run_security_canary_blocking(handle.clone(), config_path) {
                        Ok(()) => handle.exit(0),
                        Err(error) => {
                            eprintln!("security canary failed: {error}");
                            handle.exit(1);
                        }
                    }
                });
                return Ok(());
            }
            let handle = app.handle().clone();
            spawn_background_task(move || {
                let state = handle.state::<AppState>();
                if let Err(error) = launch(&handle, &state) {
                    eprintln!("sidecar start failed: {error}");
                }
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { .. } = event {
                let label = window.label().to_string();
                if close_action(&label) == CloseAction::ShutdownMain {
                    let app_handle = window.app_handle();
                    for (other_label, other_window) in app_handle.webview_windows() {
                        if close_action(&other_label) == CloseAction::CloseSideOnly {
                            let _ = other_window.close();
                        }
                    }
                    if let Some(state) = window.try_state::<AppState>() {
                        handle_close(&label, &state);
                    }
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
            open_side_chat_window,
            qa_report,
            store_api_key
        ])
        .build(tauri::generate_context!())
        .expect("error while running CoScience");
    app.run(|app, event| {
        if matches!(
            event,
            tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit
        ) {
            begin_shutdown(&app.state::<AppState>());
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn serve_once(response: String) -> (u16, std::thread::JoinHandle<()>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        let handle = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buffer = [0u8; 8192];
                let _ = stream.read(&mut buffer);
                let _ = stream.write_all(response.as_bytes());
            }
        });
        (port, handle)
    }

    #[test]
    fn canary_mode_skips_the_single_instance_plugin() {
        // The canary coexists with the running desktop app; taking the
        // instance lock would exit before run_security_canary_blocking starts.
        assert!(!single_instance_plugin_enabled(Some(Path::new(
            "/tmp/canary.json"
        ))));
        assert!(single_instance_plugin_enabled(None));
    }

    #[test]
    fn pick_port_skips_an_occupied_port() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let occupied = listener.local_addr().expect("addr").port();
        let chosen = pick_port(occupied).expect("pick another port");
        assert_ne!(chosen, occupied);
    }

    fn probe_once(status_line: &str, body: &str) -> bool {
        let response = format!(
            "{status_line}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        );
        let (port, handle) = serve_once(response);
        std::thread::sleep(Duration::from_millis(50));
        let ready = probe_ready(port);
        let _ = handle.join();
        ready
    }

    #[test]
    fn probe_ready_accepts_a_ready_response() {
        let body = concat!(
            "{\"status\":\"ready\",\"mode\":\"live\",\"live_configured\":true,",
            "\"database\":\"ok\",\"data_dir_writable\":true,\"schema_version\":13,",
            "\"ai_runtime\":{\"status\":\"ready\",\"key_configured\":true}}"
        );
        assert!(probe_once("HTTP/1.1 200 OK", body));
    }

    #[test]
    fn probe_ready_accepts_the_installed_degraded_response() {
        // Observed on /Applications/CoScience.app: the model key read timed
        // out, so the runtime is degraded while local data stayed usable.
        let body = concat!(
            "{\"status\":\"degraded\",\"mode\":\"live\",\"live_configured\":true,",
            "\"database\":\"ok\",\"data_dir_writable\":true,\"schema_version\":13,",
            "\"ai_runtime\":{\"status\":\"degraded\",\"revision\":\"cfg_1_13a5\",",
            "\"key_configured\":false,\"tools\":true}}"
        );
        assert!(probe_once("HTTP/1.1 200 OK", body));
    }

    #[test]
    fn probe_ready_rejects_a_degraded_response_with_a_broken_database() {
        for database in ["\"error\"", "\"missing\"", "null"] {
            let body = format!(
                "{{\"status\":\"degraded\",\"database\":{database},\"data_dir_writable\":true}}"
            );
            assert!(
                !probe_once("HTTP/1.1 200 OK", &body),
                "database={database} must be rejected"
            );
        }
        let body = "{\"status\":\"ready\",\"data_dir_writable\":true}";
        assert!(!probe_once("HTTP/1.1 200 OK", body));
    }

    #[test]
    fn probe_ready_rejects_an_unwritable_data_dir() {
        let body = "{\"status\":\"degraded\",\"database\":\"ok\",\"data_dir_writable\":false}";
        assert!(!probe_once("HTTP/1.1 200 OK", body));
        let body = "{\"status\":\"ready\",\"database\":\"ok\",\"data_dir_writable\":\"true\"}";
        assert!(!probe_once("HTTP/1.1 200 OK", body));
        let body = "{\"status\":\"ready\",\"database\":\"ok\"}";
        assert!(!probe_once("HTTP/1.1 200 OK", body));
    }

    #[test]
    fn probe_ready_rejects_a_non_200_response_with_a_valid_body() {
        let body = "{\"status\":\"ready\",\"database\":\"ok\",\"data_dir_writable\":true}";
        assert!(!probe_once("HTTP/1.1 503 Service Unavailable", body));
        assert!(!probe_once("HTTP/1.1 401 Unauthorized", body));
    }

    #[test]
    fn probe_ready_rejects_a_forged_or_unrelated_body() {
        // A substring match on `"status":"ready"` used to pass these.
        let body = "{\"error\":\"down\",\"echo\":\"\\\"status\\\":\\\"ready\\\"\"}";
        assert!(!probe_once("HTTP/1.1 200 OK", body));
        assert!(!probe_once("HTTP/1.1 200 OK", "{\"status\":\"ready\"}"));
        assert!(!probe_once(
            "HTTP/1.1 200 OK",
            "{\"status\":\"starting\",\"database\":\"ok\",\"data_dir_writable\":true}"
        ));
        assert!(!probe_once(
            "HTTP/1.1 200 OK",
            "<html>\"status\":\"ready\"</html>"
        ));
        assert!(!probe_once(
            "HTTP/1.1 200 OK",
            "{\"status\":\"ready\",\"database\":\"ok\",\"data_dir_writable\":true"
        ));
        assert!(!probe_once("HTTP/1.1 200 OK", ""));
    }

    #[test]
    fn settings_file_roundtrip_does_not_touch_keys() {
        let path =
            std::env::temp_dir().join(format!("coscience-settings-{}.json", std::process::id()));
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
        assert_eq!(
            path_from_env(name),
            Some(PathBuf::from("/tmp/coscience-isolated-qa"))
        );
        std::env::remove_var(name);
    }

    #[cfg(unix)]
    #[test]
    fn stop_children_terminates_process_group() {
        use std::io::{BufRead, BufReader};
        use std::os::unix::process::CommandExt;

        let mut command = Command::new("/bin/sh");
        command
            .args(["-c", "sleep 30 & echo $!; wait"])
            .stdout(Stdio::piped())
            .process_group(0);
        let mut child = ManagedChild::spawn(&mut command).expect("spawn grouped child");
        let group_id = child.child.id();
        let mut line = String::new();
        BufReader::new(child.child.stdout.take().expect("child stdout"))
            .read_line(&mut line)
            .expect("read descendant pid");
        let descendant = line.trim().parse::<i32>().expect("descendant pid");
        let state = SidecarState::default();
        *state.child.lock().expect("child lock") = Some(child);

        stop_child(&state);

        let mut running = true;
        for _ in 0..20 {
            running = Command::new("/bin/kill")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .arg("-0")
                .arg(descendant.to_string())
                .status()
                .expect("probe descendant")
                .success();
            if !running {
                break;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        let _ = Command::new("/bin/kill")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .arg("-TERM")
            .arg(format!("-{group_id}"))
            .status();
        assert!(!running, "descendant process survived sidecar shutdown");
    }

    #[cfg(unix)]
    #[test]
    fn shutdown_stops_python_before_the_ai_runtime() {
        use std::os::unix::process::CommandExt;

        fn spawn_sleeper() -> ManagedChild {
            let mut command = Command::new("/bin/sh");
            command.args(["-c", "sleep 30"]).process_group(0);
            ManagedChild::spawn(&mut command).expect("spawn sleeper")
        }

        let python = spawn_sleeper();
        let runtime = spawn_sleeper();
        let python_id = python.child.id();
        let runtime_id = runtime.child.id();
        let started = Instant::now();
        stop_children_parts_in_order(Some(python), Some(runtime));
        assert!(
            started.elapsed() < PYTHON_SHUTDOWN_GRACE + AI_SHUTDOWN_GRACE + Duration::from_secs(2)
        );
        for pid in [python_id, runtime_id] {
            let alive = Command::new("/bin/kill")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .arg("-0")
                .arg(pid.to_string())
                .status()
                .expect("probe")
                .success();
            assert!(!alive, "child {pid} survived ordered shutdown");
        }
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
        started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("后台任务应已启动");
        assert!(
            done_rx.try_recv().is_err(),
            "调用方返回时后台任务不应已经完成"
        );
        drop(release_tx);
        done_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("后台任务应能独立完成");
    }

    #[test]
    fn starting_state_rejects_duplicate_launch_and_finish_allows_retry() {
        let state = AppState::default();

        begin_launch(&state).expect("首次启动应被接受");
        assert!(is_starting(&state.sidecar));
        assert!(ai_is_starting(&state.ai));
        let error = begin_launch(&state).expect_err("启动中不得重复启动");
        assert!(error.contains("正在启动"), "unexpected error: {error}");

        finish_launch(&state);
        assert!(
            !is_starting(&state.sidecar),
            "finish_launch 必须清除 starting"
        );
        assert!(
            !ai_is_starting(&state.ai),
            "finish_launch 必须清除 AI runtime starting"
        );
        begin_launch(&state).expect("finish 之后应允许再次启动");
    }

    #[test]
    fn shutting_down_rejects_launch() {
        let state = AppState::default();

        begin_shutdown(&state);
        assert!(is_shutting_down(&state.sidecar));
        assert!(ai_is_shutting_down(&state.ai));
        assert!(!is_starting(&state.sidecar));

        let error = begin_launch(&state).expect_err("退出中不得启动本地服务");
        assert!(error.contains("退出"), "unexpected error: {error}");
        assert!(
            !is_starting(&state.sidecar),
            "被拒绝的启动不应把状态置为 starting"
        );
    }

    #[test]
    fn sidecar_status_exposes_starting_without_reporting_ready() {
        let state = AppState::default();
        begin_launch(&state).expect("启动应被接受");

        let status = sidecar_status(&state);
        assert!(status.starting, "健康检查应能区分启动中");
        assert!(!status.ready);
        assert!(!status.process_alive);
        assert_eq!(status.ai_runtime.status, "starting");
        assert!(!status.ai_runtime.ready);

        finish_launch(&state);
        assert!(!sidecar_status(&state).starting);
    }

    #[test]
    fn begin_launch_clears_a_stale_error() {
        let state = AppState::default();
        *state.sidecar.error.lock().expect("error lock") = Some("旧的启动失败".to_string());
        *state.ai.error.lock().expect("error lock") = Some("AI 内核旧错误".to_string());

        begin_launch(&state).expect("新启动应被接受");

        assert!(
            state.sidecar.error.lock().expect("error lock").is_none(),
            "新启动不应保留旧错误"
        );
        assert!(
            state.ai.error.lock().expect("error lock").is_none(),
            "新启动不应保留 AI 内核旧错误"
        );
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
            ProviderKeyRead {
                key: Some("test-key".into()),
                timed_out: false,
            }
        });
        assert_eq!(configured, vec![true, true, true, true]);
        assert!(
            started.elapsed() < Duration::from_millis(450),
            "供应商密钥状态应并行读取，避免逐个等待"
        );
    }

    #[test]
    fn keychain_read_times_out_without_waiting_for_the_reader() {
        let started = Instant::now();
        let read = read_key_with_timeout(Duration::from_millis(100), || {
            std::thread::sleep(Duration::from_secs(2));
            Some("test-key-value".to_string())
        });

        assert!(
            read.timed_out,
            "slow keychain read must be reported as a timeout"
        );
        assert!(read.key.is_none(), "a timed-out read must not return a key");
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "timeout must not wait for the slow reader"
        );
    }

    #[test]
    fn keychain_read_returns_an_immediately_available_key() {
        let read = read_key_with_timeout(Duration::from_secs(2), || {
            Some("test-key-value".to_string())
        });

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

    fn profile_for_test() -> ProviderProfile {
        ProviderProfile {
            id: "opencode-go".into(),
            name: "OpenCode Go".into(),
            protocol: "openai-chat".into(),
            base_url: "https://opencode.ai/inference/go/openai/v1".into(),
            headers: r#"{"x-opencode-session":"{env:OPENCODE_SESSION_ID}"}"#.into(),
            reasoning_effort: "max".into(),
            models: vec![
                ProviderModel {
                    id: "deepseek-v4.1-flash".into(),
                    context: 1_000_000,
                    display_name: "DeepSeek V4.1 Flash".into(),
                },
                ProviderModel {
                    id: "deepseek-v4-pro".into(),
                    context: 1_000_000,
                    display_name: "DeepSeek V4 Pro".into(),
                },
            ],
        }
    }

    #[test]
    fn ai_health_requires_protocol_version_one() {
        let health =
            parse_ai_health(r#"{"status":"ready","protocol_version":1,"version":"0.2.0"}"#)
                .expect("parse");
        assert!(ai_health_problem(&health).is_none());
        let wrong = parse_ai_health(r#"{"status":"ready","protocol_version":2}"#).expect("parse");
        assert!(ai_health_problem(&wrong)
            .unwrap_or_default()
            .contains("协议版本"));
        let missing = parse_ai_health(r#"{"status":"ready"}"#).expect("parse");
        assert!(ai_health_problem(&missing).is_some());
    }

    #[test]
    fn apply_ai_config_uses_the_admin_token_and_installs_a_revision() {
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
            assert!(
                request.starts_with("PUT /v1/config HTTP/1.0\r\n"),
                "unexpected request: {request}"
            );
            assert!(request.contains("X-CoScience-AI-Admin-Token: admin-canary-token\r\n"));
            assert!(request.contains("\"protocol_version\":1"));
            assert!(request.contains("\"provider_profile_id\":\"opencode-go\""));
            assert!(request.contains("\"api_key\":\"canary-secret-key\""));
            assert!(request.contains("\"x-opencode-session\":\"resolved-session\""));
            assert!(request.contains("\"max_output_tokens\":8192"));
            let body = "{\"ok\":true,\"revision\":\"cfg_1_abcd\",\"key_configured\":true}";
            let response = format!(
                "HTTP/1.0 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            stream
                .write_all(response.as_bytes())
                .expect("write response");
        });
        let headers = BTreeMap::from([(
            "x-opencode-session".to_string(),
            "resolved-session".to_string(),
        )]);
        let body = build_ai_config_body(
            &runtime_config_for_test(),
            Some(&profile_for_test()),
            Some("canary-secret-key"),
            &headers,
            None,
        );
        let installed =
            apply_ai_config(port, "admin-canary-token", &body).expect("config installs");
        assert_eq!(installed.revision, "cfg_1_abcd");
        assert!(installed.key_configured);
        server.join().expect("join server");
    }

    #[test]
    fn apply_ai_config_maps_a_conflict_to_a_retryable_cas_error() {
        let (port, server) = serve_once(
            "HTTP/1.0 409 Conflict\r\nContent-Length: 90\r\nConnection: close\r\n\r\n{\"ok\":false,\"error\":{\"code\":\"CONFIG_CONFLICT\",\"message\":\"revision moved\"}}"
                .to_string(),
        );
        let body = build_ai_config_body(
            &runtime_config_for_test(),
            None,
            None,
            &BTreeMap::new(),
            Some("cfg_0_old"),
        );
        let error = apply_ai_config(port, "admin", &body).expect_err("conflict must be rejected");
        assert!(
            error.is_conflict(),
            "conflict must be retryable with a fresh revision"
        );
        if let ProviderApplyError::Rejected { message, .. } = error {
            assert_eq!(message, "revision moved");
        }
        server.join().expect("join server");
    }

    #[test]
    fn hot_apply_retries_a_stale_cas_with_the_current_revision() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind ephemeral");
        let port = listener.local_addr().expect("addr").port();
        let server = std::thread::spawn(move || {
            let responses = [
                "HTTP/1.0 409 Conflict\r\nContent-Length: 88\r\nConnection: close\r\n\r\n{\"ok\":false,\"error\":{\"code\":\"CONFIG_CONFLICT\",\"message\":\"revision moved\"}}",
                "HTTP/1.0 200 OK\r\nContent-Length: 45\r\nConnection: close\r\n\r\n{\"ok\":true,\"revision\":\"cfg_9_new\",\"key_configured\":true}",
                "HTTP/1.0 200 OK\r\nContent-Length: 46\r\nConnection: close\r\n\r\n{\"ok\":true,\"revision\":\"cfg_10_new\",\"key_configured\":true}",
            ];
            let mut bodies = Vec::new();
            for response in responses {
                let (mut stream, _) = listener.accept().expect("accept");
                let mut request = Vec::new();
                let mut buffer = [0u8; 4096];
                loop {
                    let count = stream.read(&mut buffer).expect("read");
                    if count == 0 {
                        break;
                    }
                    request.extend_from_slice(&buffer[..count]);
                    let text = String::from_utf8_lossy(&request);
                    if let Some((head, body)) = text.split_once("\r\n\r\n") {
                        let length = head
                            .lines()
                            .find_map(|line| line.strip_prefix("Content-Length: "))
                            .and_then(|value| value.trim().parse::<usize>().ok())
                            .unwrap_or(0);
                        if body.len() >= length {
                            break;
                        }
                    }
                }
                bodies.push(String::from_utf8_lossy(&request).to_string());
                stream.write_all(response.as_bytes()).expect("write");
            }
            bodies
        });

        let installed = apply_ai_config_with_cas(
            port,
            "admin",
            |revision| build_ai_config_body(&runtime_config_for_test(), None, None, &BTreeMap::new(), revision),
            Some("cfg_0_old"),
        )
        .expect("CAS retry should succeed");
        assert_eq!(installed.revision, "cfg_10_new");
        let bodies = server.join().expect("join");
        assert!(bodies[0].contains("\"previous_revision\":\"cfg_0_old\""), "first attempt must use the known revision");
        assert!(bodies[2].contains("\"previous_revision\":\"cfg_9_new\""), "retry must use the runtime's current revision");
    }

    #[test]
    fn python_provider_body_contains_no_secrets() {
        let body = python_provider_body(&runtime_config_for_test(), "cfg_7_zzzz");
        assert!(
            body.get("api_key").is_none(),
            "Python provider payload must not carry an api_key field"
        );
        assert!(
            body.get("headers").is_none(),
            "Python provider payload must not carry a headers field"
        );
        assert_eq!(
            body.get("config_revision").and_then(|value| value.as_str()),
            Some("cfg_7_zzzz")
        );
        let text = body.to_string();
        assert!(!text.contains("sk-"));
    }

    #[test]
    fn host_environment_whitelist_never_inherits_provider_secrets() {
        std::env::set_var("OPENCODE_SESSION_ID", "opencode-session-canary");
        std::env::set_var("COSCIENCE_PARENT_SECRET_CANARY", "parent-secret-canary");
        let names: Vec<String> = host_environment().into_iter().map(|(name, _)| name).collect();
        assert!(!names.iter().any(|name| name.contains("OPENCODE")));
        assert!(!names.iter().any(|name| name.contains("CANARY")));
        assert!(!names.iter().any(|name| name.contains("KEY")));
        assert!(names.iter().any(|name| name == "PATH"));
        std::env::remove_var("OPENCODE_SESSION_ID");
        std::env::remove_var("COSCIENCE_PARENT_SECRET_CANARY");
    }

    #[cfg(unix)]
    #[test]
    fn real_child_environment_is_whitelisted_end_to_end() {
        std::env::set_var("OPENCODE_SESSION_ID", "parent-session-canary");
        std::env::set_var("COSCIENCE_PARENT_SECRET_CANARY", "parent-secret-canary");
        let spawn = SidecarSpawn {
            port: 8765,
            token: "py-token".into(),
            ai_port: 8876,
            ai_token: "ai-request-token".into(),
            revision: "cfg_3_abcd".into(),
        };
        let mut environment = host_environment();
        environment.extend(sidecar_environment(
            Path::new("/tmp/coscience-data"),
            Path::new("/tmp/coscience-logs"),
            &spawn,
            &runtime_config_for_test(),
        ));
        environment.extend(loopback_no_proxy());
        let mut command = Command::new("/bin/sh");
        command.args(["-c", "env"]);
        configure_isolated_command(&mut command, &environment);
        let output = command.output().expect("spawn env child");
        let text = String::from_utf8_lossy(&output.stdout);
        assert!(!text.contains("OPENCODE_SESSION_ID"), "inherited OPENCODE_SESSION_ID: {text}");
        assert!(!text.contains("parent-session-canary"), "inherited session secret: {text}");
        assert!(!text.contains("COSCIENCE_PARENT_SECRET_CANARY"), "inherited arbitrary secret: {text}");
        assert!(text.contains("COSCIENCE_AI_TOKEN=ai-request-token"));
        assert!(text.contains("COSCIENCE_LLM_MODEL=deepseek-v4.1-flash"));
        assert!(text.contains("NO_PROXY=127.0.0.1,localhost"));
        assert!(text.lines().any(|line| line.starts_with("PATH=")), "PATH must be whitelisted");
        std::env::remove_var("OPENCODE_SESSION_ID");
        std::env::remove_var("COSCIENCE_PARENT_SECRET_CANARY");
    }

    #[test]
    fn job_object_failure_is_explicit_and_actionable() {
        let failure = JobFailure::new("AssignProcessToJobObject", std::io::Error::from_raw_os_error(5));
        let message = failure.message();
        assert!(message.contains("AssignProcessToJobObject"), "{message}");
        assert!(message.contains("OS error 5"), "{message}");
        assert!(message.contains("失败"), "{message}");
    }

    #[cfg(windows)]
    #[test]
    fn windows_child_always_gets_a_job_object_or_spawn_fails() {
        let mut command = Command::new("cmd");
        command.args(["/C", "exit", "0"]);
        let mut child = ManagedChild::spawn(&mut command).expect("Job Object assignment must succeed");
        assert!(child.job.is_some(), "a spawned child must be attached to a Job Object");
        let _ = child.child.wait();
    }

    #[test]
    fn sidecar_environment_has_ai_runtime_coordinates_and_no_provider_secrets() {
        let runtime = runtime_config_for_test();
        let spawn = SidecarSpawn {
            port: 8765,
            token: "py-token".into(),
            ai_port: 8876,
            ai_token: "ai-request-token".into(),
            revision: "cfg_3_abcd".into(),
        };
        let env = sidecar_environment(
            Path::new("/tmp/coscience-data"),
            Path::new("/tmp/coscience-logs"),
            &spawn,
            &runtime,
        );
        let map: BTreeMap<String, String> = env.into_iter().collect();
        assert_eq!(
            map.get("COSCIENCE_AI_BASE_URL").map(String::as_str),
            Some("http://127.0.0.1:8876")
        );
        assert_eq!(
            map.get("COSCIENCE_AI_RUNTIME_BASE_URL").map(String::as_str),
            Some("http://127.0.0.1:8876")
        );
        assert_eq!(
            map.get("COSCIENCE_AI_TOKEN").map(String::as_str),
            Some("ai-request-token")
        );
        assert_eq!(
            map.get("COSCIENCE_AI_RUNTIME_TOKEN").map(String::as_str),
            Some("ai-request-token")
        );
        assert_eq!(
            map.get("COSCIENCE_AI_CONFIG_REVISION").map(String::as_str),
            Some("cfg_3_abcd")
        );
        assert_eq!(
            map.get("COSCIENCE_AI_RUNTIME_CONFIG_REVISION").map(String::as_str),
            Some("cfg_3_abcd")
        );
        assert_eq!(
            map.get("COSCIENCE_LLM_PROVIDER").map(String::as_str),
            Some("opencode-go")
        );
        assert_eq!(
            map.get("COSCIENCE_LLM_MODEL").map(String::as_str),
            Some("deepseek-v4.1-flash")
        );
        assert!(!map.contains_key("COSCIENCE_LLM_API_KEY"));
        assert!(!map.contains_key("COSCIENCE_LLM_HEADERS"));
        assert!(!map.values().any(|value| value.contains("sk-")));
    }

    #[test]
    fn ai_runtime_status_reports_a_crashed_child() {
        let state = AiRuntimeState::default();
        let mut command = Command::new("true");
        *state.child.lock().expect("child lock") =
            Some(ManagedChild::spawn(&mut command).expect("spawn"));
        std::thread::sleep(Duration::from_millis(100));
        let status = ai_runtime_status(&state);
        assert!(!status.ready);
        assert!(!status.process_alive);
        assert!(status.error.unwrap_or_default().contains("AI 内核已退出"));
        assert_eq!(status.status, "stopped");
    }

    #[test]
    fn ai_runtime_status_reports_health_and_revision() {
        let state = AiRuntimeState::default();
        *state.health.lock().expect("health lock") = Some(AiHealth {
            status: "ready".into(),
            version: Some("0.2.0".into()),
            protocol_version: Some(1),
            revision: Some("cfg_2_abcd".into()),
            key_configured: true,
        });
        let status = ai_runtime_status(&state);
        assert_eq!(status.protocol_version, Some(1));
        assert_eq!(status.version.as_deref(), Some("0.2.0"));
        assert_eq!(status.revision.as_deref(), Some("cfg_2_abcd"));
        assert!(status.key_configured);
    }

    #[test]
    fn launch_starts_the_ai_runtime_before_python() {
        let source = include_str!("lib.rs");
        let runtime_at = source
            .find("spawn_ai_runtime(app, &state.ai")
            .expect("launch must spawn the AI runtime");
        let ready_at = source
            .find("wait_ai_health(ai_port, AI_RUNTIME_START_TIMEOUT)")
            .expect("launch must wait for AI health");
        let python_at = source
            .find("spawn_sidecar(app, &state.sidecar")
            .expect("launch must spawn Python");
        assert!(runtime_at < ready_at && ready_at < python_at);
    }

    #[test]
    fn select_ai_runtime_prefers_the_bundled_binary() {
        let dir = std::env::temp_dir().join(format!("coscience-runtime-{}", std::process::id()));
        let bundled = dir.join("bundled/coscience-ai-runtime");
        let development = dir.join("dist-ai/coscience-ai-runtime");
        std::fs::create_dir_all(bundled.parent().expect("parent")).expect("mkdir");
        std::fs::create_dir_all(development.parent().expect("parent")).expect("mkdir");
        assert!(select_ai_runtime(Some(bundled.clone()), development.clone()).is_none());
        std::fs::write(&development, b"binary").expect("write");
        assert_eq!(
            select_ai_runtime(Some(bundled.clone()), development.clone()),
            Some(development.clone())
        );
        std::fs::write(&bundled, b"binary").expect("write");
        assert_eq!(
            select_ai_runtime(Some(bundled.clone()), development),
            Some(bundled)
        );
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn hot_apply_maps_validation_response_to_rejection() {
        let (port, server) = serve_once(
            "HTTP/1.0 422 Unprocessable Entity\r\nContent-Length: 33\r\nConnection: close\r\n\r\n{\"message\":\"配置不合法\"}"
                .to_string(),
        );
        let body = build_ai_config_body(
            &runtime_config_for_test(),
            None,
            None,
            &BTreeMap::new(),
            None,
        );
        let error = apply_ai_config(port, "admin", &body).expect_err("validation must be rejected");
        assert!(
            matches!(error, ProviderApplyError::Rejected { message, .. } if message == "配置不合法")
        );
        server.join().expect("join server");
    }

    #[test]
    fn close_action_separates_main_side_and_other_windows() {
        assert_eq!(close_action("main"), CloseAction::ShutdownMain);
        assert_eq!(close_action("side-chat-doc_123"), CloseAction::CloseSideOnly);
        assert_eq!(close_action("other"), CloseAction::Ignore);
    }

    #[test]
    fn handle_close_only_shuts_down_for_main_window() {
        let state = AppState::default();
        assert_eq!(handle_close("side-chat-doc_abc", &state), CloseAction::CloseSideOnly);
        assert!(!is_shutting_down(&state.sidecar));
        assert!(!*state.ai.shutting_down.lock().expect("ai shutdown lock"));

        assert_eq!(handle_close("main", &state), CloseAction::ShutdownMain);
        assert!(is_shutting_down(&state.sidecar));
        assert!(*state.ai.shutting_down.lock().expect("ai shutdown lock"));
    }

    #[test]
    fn side_chat_document_id_and_init_script_are_validated_and_json_encoded() {
        assert!(validate_side_chat_document_id("doc_123-ABC").is_ok());
        assert!(validate_side_chat_document_id("").is_err());
        assert!(validate_side_chat_document_id(&"a".repeat(65)).is_err());
        assert!(validate_side_chat_document_id("doc;alert(1)").is_err());
        assert!(validate_side_chat_document_id("doc/../../x").is_err());

        assert_eq!(side_chat_window_label("doc_1"), "side-chat-doc_1");
        let script = side_chat_init_script("doc_1-a").expect("script");
        assert_eq!(script, r#"window.__COSCIENCE_SIDE_CHAT__ = {"documentId":"doc_1-a"};"#);
    }

    #[test]
    fn windows_sidecar_name_and_environment_whitelist_are_configured() {
        if cfg!(windows) {
            assert_eq!(sidecar_executable_name(), "coscience-sidecar.exe");
        } else {
            assert_eq!(sidecar_executable_name(), "coscience-sidecar");
        }
        assert!(HOST_ENVIRONMENT_WHITELIST.contains(&"APPDATA"));
        assert!(HOST_ENVIRONMENT_WHITELIST.contains(&"LOCALAPPDATA"));
        assert!(HOST_ENVIRONMENT_WHITELIST.contains(&"NUMBER_OF_PROCESSORS"));
        assert!(HOST_ENVIRONMENT_WHITELIST.contains(&"PROCESSOR_ARCHITECTURE"));
    }
}
