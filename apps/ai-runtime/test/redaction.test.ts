import { describe, expect, test } from "bun:test";
import {
  AiRuntimeError,
  redact,
  redactSecretsInJson,
  sanitizeDetailValue,
} from "../src/errors.ts";

const JSON_SECRET_CASES = [
  '{"api_key":"jsonSecretCanary123"}',
  '{"x_api_key":"headerSecretCanary456"}',
  '{"x-api-key":"customSeparatorCanary000"}',
  '{"x.api.key":"dotSeparatorCanary111"}',
  '{"authorization":"authSecretCanary789"}',
  '{"nested":{"API-KEY":"nestedCanary222"}}',
  'prefix {"api_key":"embeddedCanary333","other":"visible"} suffix',
  '{"error":{"message":"bad","authorization":"Bearer canaryToken444"}}',
];

describe("provider text redaction", () => {
  test("redacts JSON secret keys with custom separators and non-sk canaries", () => {
    for (const text of JSON_SECRET_CASES) {
      const output = redact(text);
      expect(output).not.toContain("Canary");
      expect(output).not.toContain("canaryToken");
      expect(output).toContain("[redacted]");
    }
  });

  test("redacts plain-text and JSON secrets in nested error details", () => {
    const error = new AiRuntimeError("AUTH_FAILED", undefined, {
      detail: {
        provider_message:
          '{"api_key":"jsonSecretCanary123","x_api_key":"headerSecretCanary456","authorization":"authSecretCanary789","nested":{"x.api.key":"dotSeparatorCanary111"}}',
        nested: { authorization: "authSecretCanary789", other: "keep-me" },
        list: ['{"API-KEY":"listCanary555"}'],
        plain: "Bearer sk-cosience-canary-666",
      },
    });
    const json = JSON.stringify(error.toPayload());
    expect(json).not.toContain("Canary");
    expect(json).not.toContain("canary");
    expect(json).toContain("keep-me");
  });

  test("redactSecretsInJson is recursive and preserves non-secret keys", () => {
    const input = {
      api_key: "a",
      nested: { x_api_key: "b", other: "c" },
      list: [{ authorization: "d" }],
    };
    expect(redactSecretsInJson(input)).toEqual({
      api_key: "[redacted]",
      nested: { x_api_key: "[redacted]", other: "c" },
      list: [{ authorization: "[redacted]" }],
    });
  });

  test("sanitizeDetailValue redacts strings and secret-looking keys", () => {
    const output = sanitizeDetailValue({
      message: '{"api_key":"canary123"}',
      nested: { "X-Api-Key": "canary456" },
      list: ['{"authorization":"canary789"}'],
    });
    const json = JSON.stringify(output);
    expect(json).not.toContain("canary");
    expect(json).toContain("[redacted]");
  });

  test("redact still truncates to 500 characters", () => {
    expect(redact("a".repeat(800)).length).toBe(500);
  });
});
