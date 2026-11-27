/**
 * Runtime bridge.
 *
 * In a browser (dev/preview/E2E) requests stay same-origin and the Vite proxy
 * injects the handshake token server-side. In the Tauri desktop shell the
 * WebView asks for `get_bootstrap_config`; the token stays in memory only.
 *
 * Desktop startup happens in the background, so the first handshake requests
 * can legitimately land before the sidecar has a config. Those "starting" /
 * "not ready" answers are polled for a bounded time; real startup errors fail
 * immediately.
 */
interface BootstrapConfig {
  base_url: string;
  token: string;
  port?: number;
}

interface SidecarStatus {
  ready: boolean;
  process_alive?: boolean;
  starting?: boolean;
  error: string | null;
  warning: string | null;
  port: number | null;
}

export interface RuntimeStatus {
  desktop: boolean;
  ready: boolean;
  starting: boolean;
  error: string | null;
  warning: string | null;
  port: number | null;
}

const STARTUP_POLL_INTERVAL_MS = 450;
const STARTUP_TIMEOUT_MS = 60_000;
const STARTING_MESSAGE = "本地服务正在启动";
const NOT_READY_MESSAGE = "本地服务尚未就绪";
const TIMEOUT_MESSAGE = "本地服务启动超时，请检查系统钥匙串或点击重试";

let baseUrl = "";
let token: string | null = null;
let status: RuntimeStatus = { desktop: false, ready: true, starting: false, error: null, warning: null, port: null };

function hasTauriBridge(): boolean {
  return Boolean((window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__);
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function isStartupPending(message: string): boolean {
  return message.includes(STARTING_MESSAGE) || message.includes(NOT_READY_MESSAGE);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

async function readBootstrapConfig(): Promise<BootstrapConfig> {
  const { invoke } = await import("@tauri-apps/api/core");
  return await invoke<BootstrapConfig>("get_bootstrap_config");
}

async function readSidecarStatus(): Promise<SidecarStatus | null> {
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    return await invoke<SidecarStatus>("get_sidecar_status");
  } catch {
    return null;
  }
}

function applyConfig(config: BootstrapConfig, sidecar: SidecarStatus | null): void {
  baseUrl = config.base_url;
  token = config.token;
  status = {
    desktop: true,
    ready: true,
    starting: false,
    error: null,
    warning: sidecar?.warning ?? null,
    port: config.port ?? sidecar?.port ?? null,
  };
}

function failRuntime(error: string): void {
  baseUrl = "";
  token = null;
  status = { desktop: true, ready: false, starting: false, error, warning: null, port: null };
}

function markStarting(warning: string | null, port: number | null): void {
  status = { desktop: true, ready: false, starting: true, error: STARTING_MESSAGE, warning, port };
}

/**
 * Resolve the desktop handshake once, waiting (bounded) for a sidecar that is
 * still starting. Browser mode stays same-origin and skips the bridge.
 */
export async function initRuntime(): Promise<void> {
  if (!hasTauriBridge()) {
    baseUrl = "";
    token = null;
    status = { desktop: false, ready: true, starting: false, error: null, warning: null, port: null };
    return;
  }

  status = { desktop: true, ready: false, starting: true, error: STARTING_MESSAGE, warning: null, port: null };
  const startedAt = Date.now();

  for (;;) {
    let config: BootstrapConfig | null = null;
    let failure = "";
    try {
      config = await readBootstrapConfig();
    } catch (error) {
      failure = errorMessage(error);
    }

    if (config) {
      applyConfig(config, await readSidecarStatus());
      return;
    }

    if (!isStartupPending(failure)) {
      failRuntime(failure);
      console.error("无法获取本地 sidecar 启动配置", failure);
      return;
    }

    const sidecar = await readSidecarStatus();
    if (sidecar && !sidecar.ready && !sidecar.starting && sidecar.error && !isStartupPending(sidecar.error)) {
      failRuntime(sidecar.error);
      console.error("无法获取本地 sidecar 启动配置", sidecar.error);
      return;
    }

    markStarting(sidecar?.warning ?? null, sidecar?.port ?? null);

    const elapsed = Date.now() - startedAt;
    if (elapsed >= STARTUP_TIMEOUT_MS) {
      failRuntime(TIMEOUT_MESSAGE);
      console.error("本地 sidecar 启动超时");
      return;
    }

    await sleep(Math.min(STARTUP_POLL_INTERVAL_MS, STARTUP_TIMEOUT_MS - elapsed));
  }
}

export function getRuntimeStatus(): RuntimeStatus {
  return status;
}

/**
 * Ask the backend to relaunch the sidecar, then reuse the same bounded
 * readiness wait as startup instead of committing to a single status read.
 */
export async function retrySidecar(): Promise<RuntimeStatus> {
  if (!hasTauriBridge()) return status;
  status = { desktop: true, ready: false, starting: true, error: STARTING_MESSAGE, warning: status.warning, port: null };
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const result = await invoke<SidecarStatus>("retry_sidecar");
    if (!result.ready && !result.starting && result.error && !isStartupPending(result.error)) {
      failRuntime(result.error);
      return status;
    }
  } catch (error) {
    const message = errorMessage(error);
    if (!isStartupPending(message)) {
      failRuntime(message);
      return status;
    }
  }
  await initRuntime();
  return status;
}

export function apiUrl(path: string): string {
  return `${baseUrl}${path}`;
}

export function authHeaders(): Record<string, string> {
  return token ? { "X-CoScience-Token": token } : {};
}

export async function reloadRuntime(): Promise<RuntimeStatus> {
  await initRuntime();
  return status;
}

export function isDesktop(): boolean {
  return Boolean(token);
}
