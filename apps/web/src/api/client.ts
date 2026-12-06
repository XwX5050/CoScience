/**
 * Typed local API client.
 *
 * Paths are checked against the generated OpenAPI schema. Every request is
 * same-origin: the Vite/Tauri layer injects the handshake token server-side, so
 * the token never reaches browser storage, URLs or logs.
 */
import type { paths } from "./schema";
import { apiUrl, authHeaders } from "./runtime";
import { markServiceDegraded } from "../stores/health";

export type ApiPath = keyof paths;

export interface Problem {
  code: string;
  message: string;
  retryable: boolean;
  scope?: Record<string, unknown>;
  detail?: Record<string, unknown>;
  trace_id?: string | null;
}

export class ApiError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly status: number;
  readonly scope: Record<string, unknown>;
  readonly detail: Record<string, unknown>;
  readonly traceId: string | null;

  constructor(problem: Problem, status: number) {
    super(problem.message || "请求失败");
    this.name = "ApiError";
    this.code = problem.code;
    this.retryable = Boolean(problem.retryable);
    this.status = status;
    this.scope = problem.scope ?? {};
    this.detail = problem.detail ?? {};
    this.traceId = problem.trace_id ?? null;
  }
}

async function request<T>(method: string, path: string, body?: unknown, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json", ...authHeaders() };
  let payload: BodyInit | undefined = init?.body ?? undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  let response: Response;
  try {
    response = await fetch(apiUrl(path), { ...init, method, headers: { ...headers, ...(init?.headers ?? {}) }, body: payload });
  } catch (error) {
    markServiceDegraded(error instanceof Error ? error.message : "无法连接本地服务");
    throw error;
  }
  const contentType = response.headers.get("content-type") ?? "";
  if (!response.ok) {
    let problem: Problem = { code: "INTERNAL_ERROR", message: `请求失败（${response.status}）`, retryable: true };
    if (contentType.includes("json")) {
      try {
        problem = (await response.json()) as Problem;
      } catch {
        /* keep default */
      }
    }
    throw new ApiError(problem, response.status);
  }
  if (response.status === 204) return undefined as T;
  if (contentType.includes("json")) return (await response.json()) as T;
  return (await response.text()) as unknown as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown, init?: RequestInit) => request<T>("POST", path, body, init),
  postForm: <T>(path: string, form: FormData) => request<T>("POST", path, form),
  postRaw: <T>(path: string, body: Blob | ArrayBuffer | string, contentType = "application/json") =>
    request<T>("POST", path, undefined, { body, headers: { "Content-Type": contentType } }),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body),
  delete: <T>(path: string) => request<T>("DELETE", path),
};

/** Server-Sent Events over fetch so the handshake header can be injected. */

export interface SseEvent {
  id: number;
  type: string;
  payload: Record<string, unknown>;
}

export function parseSseFrames(buffer: string): { events: SseEvent[]; rest: string } {
  const events: SseEvent[] = [];
  let rest = buffer;
  let index = rest.indexOf("\n\n");
  while (index >= 0) {
    const chunk = rest.slice(0, index);
    rest = rest.slice(index + 2);
    const dataLines = chunk
      .split("\n")
      .filter((line) => line.startsWith("data: "))
      .map((line) => line.slice(6));
    if (dataLines.length) {
      try {
        const parsed = JSON.parse(dataLines.join("\n")) as SseEvent;
        if (typeof parsed.id === "number") events.push(parsed);
      } catch {
        /* ignore malformed frame */
      }
    }
    index = rest.indexOf("\n\n");
  }
  return { events, rest };
}

export function reconnectDelay(attempt: number): number {
  const base = Math.min(30_000, 500 * 2 ** Math.min(attempt, 6));
  return Math.round(base * (0.8 + Math.random() * 0.4));
}

export function eventsUrl(projectId: string | null | undefined, cursor: number): string {
  const search = new URLSearchParams();
  if (projectId) search.set("project_id", projectId);
  search.set("cursor", String(cursor));
  return `/api/v1/events?${search.toString()}`;
}

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export function subscribeEventsWithFetch(
  fetchImpl: FetchLike,
  params: { projectId?: string | null; cursor?: number },
  handlers: {
    onEvent: (event: SseEvent) => void;
    onReconnect?: (cursor: number, attempt: number) => void;
    onError?: (error: unknown) => void;
  },
  options: { sleep?: (ms: number) => Promise<void>; maxAttempts?: number } = {},
): () => void {
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const maxAttempts = options.maxAttempts ?? 8;
  let stopped = false;
  let lastId = params.cursor ?? 0;
  let attempt = 0;
  const controller = new AbortController();

  (async () => {
    while (!stopped) {
      try {
        const response = await fetchImpl(eventsUrl(params.projectId, lastId), {
          signal: controller.signal,
          headers: { Accept: "text/event-stream", ...authHeaders() },
        });
        if (!response.ok || !response.body) throw new Error(`SSE failed: ${response.status}`);
        if (attempt > 0) handlers.onReconnect?.(lastId, attempt);
        attempt = 0;
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (!stopped) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const parsed = parseSseFrames(buffer);
          buffer = parsed.rest;
          for (const event of parsed.events) {
            if (event.id <= lastId) continue; // replay dedupe
            lastId = event.id;
            handlers.onEvent(event);
          }
        }
        if (stopped) break;
        throw new Error("SSE stream ended");
      } catch (error) {
        if (stopped) break;
        handlers.onError?.(error);
        markServiceDegraded(error instanceof Error ? error.message : "事件流已断开");
        attempt += 1;
        if (attempt > maxAttempts) break;
        const delay = reconnectDelay(attempt);
        handlers.onReconnect?.(lastId, attempt);
        await sleep(delay);
      }
    }
  })();

  return () => {
    stopped = true;
    controller.abort();
  };
}

/** Browser entry point: same-origin fetch with the handshake injected by the host. */
export function subscribeEvents(
  params: { projectId?: string | null; cursor?: number },
  handlers: { onEvent: (event: SseEvent) => void; onReconnect?: (cursor: number, attempt: number) => void; onError?: (error: unknown) => void },
): () => void {
  return subscribeEventsWithFetch((input, init) => fetch(apiUrl(input), init), params, handlers);
}
