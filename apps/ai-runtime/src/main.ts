import { Agent } from "@earendil-works/pi-agent-core";
import { fauxProvider } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { createStderrLogger, startServer } from "./server.ts";
import { redact } from "./errors.ts";
import { GENERATE_ERROR_CODES, PROTOCOL_VERSION, RUNTIME_VERSION } from "./types.ts";

const SELF_CHECK_MODEL_ID = "self-check";

/**
 * Imports every runtime dependency, verifies protocol constants, and builds a
 * faux provider. No key is read and no network request is made.
 */
export function selfCheck(): void {
  if (PROTOCOL_VERSION !== 1) {
    throw new Error(`protocol_version must be 1, got ${String(PROTOCOL_VERSION)}`);
  }
  if (GENERATE_ERROR_CODES.length !== 20) {
    throw new Error(`expected 20 generation error codes, got ${GENERATE_ERROR_CODES.length}`);
  }
  if (typeof Agent !== "function") {
    throw new Error("pi-agent-core Agent did not load");
  }

  const faux = fauxProvider({
    models: [
      {
        id: SELF_CHECK_MODEL_ID,
        name: "Self Check",
        contextWindow: 8_000,
        maxTokens: 1_000,
      },
    ],
  });
  const models = createModels();
  models.setProvider(faux.provider);
  const model = models.getModel(faux.provider.id, SELF_CHECK_MODEL_ID);
  if (!model) {
    throw new Error("faux provider did not expose its model");
  }
}

async function main(): Promise<void> {
  if (process.argv.includes("--self-check")) {
    selfCheck();
    process.stdout.write(
      `${JSON.stringify({
        ok: true,
        version: RUNTIME_VERSION,
        protocol_version: PROTOCOL_VERSION,
      })}\n`,
    );
    return;
  }

  const port = Number(process.env.COSCIENCE_AI_PORT ?? "8876");
  const token = process.env.COSCIENCE_AI_TOKEN ?? "";
  const adminToken = process.env.COSCIENCE_AI_ADMIN_TOKEN ?? "";
  if (!Number.isInteger(port) || port < 0 || port > 65_535) {
    process.stderr.write(
      `${JSON.stringify({
        ts: new Date().toISOString(),
        level: "error",
        event: "invalid_port",
      })}\n`,
    );
    process.exit(1);
  }
  if (!token || !adminToken) {
    process.stderr.write(
      `${JSON.stringify({
        ts: new Date().toISOString(),
        level: "error",
        event: "missing_runtime_token",
      })}\n`,
    );
    process.exit(1);
  }

  const logLevel = process.env.COSCIENCE_AI_LOG === "error" ? "error" : "info";
  const running = startServer({
    port,
    token,
    adminToken,
    logger: createStderrLogger(logLevel),
  });

  process.stderr.write(
    `${JSON.stringify({
      ts: new Date().toISOString(),
      level: "info",
      event: "ai_runtime_started",
      port: running.port,
      protocol_version: PROTOCOL_VERSION,
      version: RUNTIME_VERSION,
    })}\n`,
  );

  let stopping = false;
  const shutdown = async (signal: string): Promise<void> => {
    if (stopping) return;
    stopping = true;
    process.stderr.write(
      `${JSON.stringify({
        ts: new Date().toISOString(),
        level: "info",
        event: "ai_runtime_stopping",
        signal,
      })}\n`,
    );
    await running.stop();
    process.exit(running.activeRequests() === 0 ? 0 : 1);
  };

  process.on("SIGTERM", () => {
    void shutdown("SIGTERM");
  });
  process.on("SIGINT", () => {
    void shutdown("SIGINT");
  });
}

if (import.meta.main) {
  main().catch((error: unknown) => {
    process.stderr.write(
      `${JSON.stringify({
        ts: new Date().toISOString(),
        level: "error",
        event: "ai_runtime_fatal",
        error: redact(error instanceof Error ? error.message : String(error)),
      })}\n`,
    );
    process.exit(1);
  });
}
