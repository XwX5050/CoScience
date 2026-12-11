import { describe, expect, test } from "bun:test";
import { selfCheck } from "../src/main.ts";

describe("runtime self-check", () => {
  test("loads Pi, protocol constants and a faux provider without network", () => {
    expect(() => selfCheck()).not.toThrow();
  });
});
