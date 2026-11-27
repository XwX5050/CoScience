import { defineConfig, devices } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));

const repoRoot = path.resolve(here, "../..");
const e2eData = path.join(repoRoot, ".coscience-e2e");

export default defineConfig({
  testDir: "./e2e",
  timeout: 180_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"], ["json", { outputFile: "test-results/e2e-report.json" }]],
  use: {
    baseURL: "http://localhost:5173",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    viewport: { width: 1440, height: 900 },
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } } }],
  webServer: [
    {
      command: `bash -lc 'cd ${repoRoot} && rm -rf .coscience-e2e && COSCIENCE_DATA_DIR=.coscience-e2e COSCIENCE_MODE=mock server/.venv/bin/python scripts/serve.py --port 8765'`,
      url: "http://127.0.0.1:8765/health",
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: "corepack pnpm dev",
      url: "http://localhost:5173",
      reuseExistingServer: false,
      timeout: 120_000,
      env: { COSCIENCE_HANDSHAKE: path.join(e2eData, "runtime/handshake.json"), COSCIENCE_PORT: "8765" },
    },
  ],
});
