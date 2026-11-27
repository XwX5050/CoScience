import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, "../..");
const handshakePath = process.env.COSCIENCE_HANDSHAKE ?? path.join(repoRoot, ".coscience/runtime/handshake.json");

type Handshake = { port: number; token: string };

function readHandshake(): Handshake | null {
  try {
    const data = JSON.parse(fs.readFileSync(handshakePath, "utf-8")) as Handshake;
    if (typeof data.port === "number" && typeof data.token === "string") return data;
  } catch {
    /* sidecar not started yet */
  }
  const port = Number(process.env.COSCIENCE_PORT ?? 0);
  return port ? { port, token: process.env.COSCIENCE_TOKEN ?? "" } : null;
}

/**
 * Vite dev/preview middleware that injects the local handshake token.
 * The browser never receives the token: requests are proxied server-side, which
 * keeps it out of URLs, localStorage and frontend bundles.
 */
function sidecarProxy(): Plugin {
  return {
    name: "coscience-sidecar-proxy",
    configureServer(server) {
      server.middlewares.use("/app-config.json", (_req, res) => {
        const handshake = readHandshake();
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ apiBase: "", sidecarReady: Boolean(handshake), mode: "local" }));
      });
      server.middlewares.use("/api", (_req, res, next) => {
        if (!readHandshake()) {
          res.statusCode = 503;
          res.setHeader("Content-Type", "application/problem+json");
          res.end(JSON.stringify({ code: "SIDECAR_UNAVAILABLE", message: "本地服务未就绪，请稍后重试。", retryable: true }));
          return;
        }
        next();
      });
    },
    configurePreviewServer(server) {
      server.middlewares.use("/app-config.json", (_req, res) => {
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ apiBase: "", sidecarReady: Boolean(readHandshake()), mode: "local" }));
      });
    },
  };
}

const proxyOptions = () => ({
  target: `http://127.0.0.1:${readHandshake()?.port ?? 8765}`,
  changeOrigin: true,
  configure: (proxy: import("vite").ProxyOptions["configure"] extends never ? never : any) => {
    proxy.on("proxyReq", (proxyReq: { setHeader: (key: string, value: string) => void }) => {
      const handshake = readHandshake();
      if (handshake?.token) proxyReq.setHeader("X-CoScience-Token", handshake.token);
    });
  },
});

export default defineConfig({
  plugins: [react(), sidecarProxy()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": proxyOptions(),
      "/mock": proxyOptions(),
    },
  },
  preview: {
    port: 4173,
    proxy: {
      "/api": proxyOptions(),
      "/mock": proxyOptions(),
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/**/*.test.{ts,tsx}"],
  },
});
