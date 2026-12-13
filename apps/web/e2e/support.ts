import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { request as playwrightRequest, type APIRequestContext } from "@playwright/test";

const here = path.dirname(fileURLToPath(import.meta.url));
const handshakePath =
  process.env.COSCIENCE_HANDSHAKE ?? path.resolve(here, "../../../.coscience-e2e/runtime/handshake.json");

interface Handshake {
  port: number;
  token: string;
}

export function readHandshake(): Handshake {
  const data = JSON.parse(fs.readFileSync(handshakePath, "utf-8")) as Partial<Handshake>;
  if (typeof data.port !== "number" || typeof data.token !== "string") {
    throw new Error(`invalid handshake at ${handshakePath}`);
  }
  return { port: data.port, token: data.token };
}

/**
 * Direct sidecar context carrying the loopback handshake token. Page requests
 * go through the Vite proxy; API assertions should not depend on that proxy.
 */
export async function authedRequest(): Promise<APIRequestContext> {
  const handshake = readHandshake();
  return playwrightRequest.newContext({
    baseURL: `http://127.0.0.1:${handshake.port}`,
    extraHTTPHeaders: { "X-CoScience-Token": handshake.token },
  });
}
