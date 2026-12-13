import { describe, expect, it, vi } from "vitest";
import { renderTextLayer } from "../src/features/pdf/pdfTextLayer";

describe("pdfTextLayer", () => {
  it("sets --scale-factor and cancels the native layer", async () => {
    const container = document.createElement("div");
    const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
    const viewport = { scale: 2, width: 1224, height: 1584 };

    const handle = renderTextLayer({ TextLayer } as never, page as never, container, viewport as never);
    await handle.completion;

    expect(container.style.getPropertyValue("--scale-factor")).toBe("2");
    expect(TextLayer).toHaveBeenCalledWith({ textContentSource: { items: [] }, container, viewport });
    handle.cancel();
    expect(layer.cancel).toHaveBeenCalledTimes(1);
  });

  it("can be cancelled before render starts", async () => {
    let resolveContent: (value: { items: never[] }) => void = () => undefined;
    const textContent = new Promise<{ items: never[] }>((resolve) => { resolveContent = resolve; });
    const layer = { render: vi.fn().mockResolvedValue(undefined), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockReturnValue(textContent) };
    const handle = renderTextLayer({ TextLayer } as never, page as never, document.createElement("div"), { scale: 1, width: 600, height: 800 } as never);
    handle.cancel();
    resolveContent({ items: [] });
    await handle.completion;
    expect(TextLayer).not.toHaveBeenCalled();
  });

  it("propagates a layer render failure instead of swallowing it", async () => {
    const layer = { render: vi.fn().mockRejectedValue(new Error("cmap missing")), cancel: vi.fn() };
    const TextLayer = vi.fn(() => layer);
    const page = { getTextContent: vi.fn().mockResolvedValue({ items: [] }) };
    await expect(
      renderTextLayer({ TextLayer } as never, page as never, document.createElement("div"), { scale: 1, width: 600, height: 800 } as never).completion,
    ).rejects.toThrow("cmap missing");
  });
});
