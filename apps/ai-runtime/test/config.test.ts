import { describe, expect, test } from "bun:test";
import {
  ConfigError,
  ConfigStore,
  DEFAULT_RETENTION_MS,
  redact,
  sanitizeHeaders,
} from "../src/config.ts";
import { validConfig, TEST_MODEL_ID } from "./helpers.ts";

describe("config revisions", () => {
  test("installs an immutable revision and never exposes secrets", () => {
    const store = new ConfigStore();
    const installed = store.install(validConfig());

    expect(installed.revision).toMatch(/^cfg_\d+_[a-z0-9]{4}$/);
    expect(installed.key_configured).toBe(true);
    expect(installed.model).toBe(TEST_MODEL_ID);
    expect(store.get(installed.revision)?.modelId).toBe(TEST_MODEL_ID);

    const publicJson = JSON.stringify(store.publicConfig());
    expect(publicJson).not.toContain("canary");
    expect(publicJson).not.toContain("sk-");
    expect(store.publicConfig()?.headers["X-Secret"]).toBe("[redacted]");
    expect("api_key" in (store.publicConfig() ?? {})).toBe(false);
    expect(redact("Bearer sk-coscience-canary-config")).not.toContain("canary");
    expect(redact("Authorization: Bearer sk-cosience-canary")).not.toContain("canary");
    expect(redact("api_key=sk-cosience-canary")).not.toContain("canary");
    expect(redact("x-api-key: secret-canary")).not.toContain("canary");
    expect(redact("a".repeat(800)).length).toBe(500);
  });

  test("rejects invalid URLs, protocols, models and duplicate ids atomically", () => {
    const store = new ConfigStore();
    const first = store.install(validConfig());

    expect(() => store.install(validConfig({ base_url: "ftp://provider.example" }))).toThrow(
      ConfigError,
    );
    expect(() =>
      store.install(validConfig({ base_url: "https://user:pass@provider.example" })),
    ).toThrow(ConfigError);
    expect(() =>
      store.install(validConfig({ base_url: "https://provider.example/mock/v1" })),
    ).toThrow(ConfigError);
    expect(() =>
      store.install(validConfig({ protocol: "bogus" as never })),
    ).toThrow(ConfigError);
    expect(() => store.install(validConfig({ model: "missing-model" }))).toThrow(ConfigError);
    expect(() =>
      store.install(
        validConfig({
          models: [
            validConfig().models[0]!,
            { ...validConfig().models[0]!, display_name: "duplicate" },
          ],
        }),
      ),
    ).toThrow(ConfigError);

    expect(store.activeRevision).toBe(first.revision);
  });

  test("CAS previous_revision mismatch returns CONFIG_CONFLICT", () => {
    const store = new ConfigStore();
    const first = store.install(validConfig());
    try {
      store.install(validConfig({ previous_revision: "cfg_999_nope" }));
      throw new Error("expected a conflict");
    } catch (error) {
      expect(error).toBeInstanceOf(ConfigError);
      expect((error as ConfigError).code).toBe("CONFIG_CONFLICT");
      expect((error as ConfigError).status).toBe(409);
    }
    expect(store.activeRevision).toBe(first.revision);
    expect(store.install(validConfig({ previous_revision: first.revision })).revision).not.toBe(
      first.revision,
    );
  });

  test("missing key means key_configured=false and degraded health inputs", () => {
    const store = new ConfigStore();
    const installed = store.install(validConfig({ api_key: undefined }));
    expect(installed.key_configured).toBe(false);
    expect(store.publicConfig()?.key_configured).toBe(false);
    expect(store.active?.apiKey).toBeUndefined();
  });

  test("retires a revision for ten minutes and then reports it stale", () => {
    let now = 1_000_000;
    const store = new ConfigStore({ now: () => now });
    const first = store.install(validConfig());
    now += 10;
    const second = store.install(validConfig());

    expect(store.get(first.revision)?.revision).toBe(first.revision);
    now += DEFAULT_RETENTION_MS + 1;
    expect(store.get(first.revision)).toBeUndefined();
    expect(store.get(second.revision)?.revision).toBe(second.revision);
    expect(store.acquire(first.revision)).toBeUndefined();
  });

  test("keeps a retired revision while it has in-flight requests", () => {
    let now = 1_000_000;
    const store = new ConfigStore({ now: () => now });
    const first = store.install(validConfig());
    expect(store.acquire(first.revision)).toBeDefined();
    now += 10;
    store.install(validConfig());
    now += DEFAULT_RETENTION_MS + 1;

    expect(store.get(first.revision)).toBeDefined();
    store.release(first.revision);
    expect(store.get(first.revision)).toBeUndefined();
  });

  test("enforces the revision capacity when every revision is in flight", () => {
    let now = 1_000_000;
    const store = new ConfigStore({ now: () => now, maxRevisions: 2 });
    const first = store.install(validConfig());
    expect(store.acquire(first.revision)).toBeDefined();
    now += 10;
    const second = store.install(validConfig());
    expect(store.acquire(second.revision)).toBeDefined();
    now += 10;

    try {
      store.install(validConfig());
      throw new Error("expected a capacity conflict");
    } catch (error) {
      expect(error).toBeInstanceOf(ConfigError);
      expect((error as ConfigError).code).toBe("CONFIG_CONFLICT");
      expect((error as ConfigError).detail.reason).toBe("too_many_revisions");
    }
    expect(store.activeRevision).toBe(second.revision);
  });

  test("sanitizes authentication headers before building the provider", () => {
    const headers = sanitizeHeaders({
      Authorization: "Bearer canary",
      "X-Api-Key": "canary",
      "x-coscience-ai-token": "canary",
      "X-Custom": "header-canary",
    });
    expect(headers).toEqual({ "X-Custom": "header-canary" });

    const store = new ConfigStore();
    const installed = store.install(validConfig({ headers }));
    expect(store.get(installed.revision)?.headers).toEqual({ "X-Custom": "header-canary" });
    expect(JSON.stringify(store.publicConfig())).not.toContain("header-canary");
  });
});
