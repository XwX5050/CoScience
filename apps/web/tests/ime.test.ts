import { describe, expect, it } from "vitest";
import { shouldSendOnEnter } from "../src/lib/ime";

describe("composer Enter handling", () => {
  it("sends on plain Enter", () => {
    expect(shouldSendOnEnter({ key: "Enter" })).toBe(true);
  });

  it("inserts a newline on Shift+Enter", () => {
    expect(shouldSendOnEnter({ key: "Enter", shiftKey: true })).toBe(false);
  });

  it("does not send while an IME composition is active", () => {
    expect(shouldSendOnEnter({ key: "Enter", isComposing: true })).toBe(false);
  });

  it("does not send on the legacy IME keyCode 229", () => {
    expect(shouldSendOnEnter({ key: "Enter", keyCode: 229 })).toBe(false);
  });

  it("ignores non-Enter keys", () => {
    expect(shouldSendOnEnter({ key: "a" })).toBe(false);
  });
});
