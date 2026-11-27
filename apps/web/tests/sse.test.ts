import { describe, expect, it, vi } from "vitest";
import { parseSseFrames, subscribeEventsWithFetch } from "../src/api/client";

function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      chunks.forEach((chunk) => controller.enqueue(encoder.encode(chunk)));
      controller.close();
    },
  });
}

describe("SSE parsing", () => {
  it("parses complete frames and keeps a partial tail", () => {
    const { events, rest } = parseSseFrames(
      'id: 1\ndata: {"id":1,"type":"task.started","payload":{}}\n\nid: 2\ndata: {"id":2,"type":"task.finished"',
    );
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({ id: 1, type: "task.started" });
    expect(rest).toContain('"id":2');
  });

  it("ignores malformed data frames", () => {
    const parsed = parseSseFrames("data: not-json\n\nid: 3\ndata: {\"id\":3,\"type\":\"x\"}\n\n");
    expect(parsed.events).toHaveLength(1);
    expect(parsed.events[0].id).toBe(3);
  });
});

describe("SSE reconnect", () => {
  it("reconnects from the last delivered seq without duplicating events", async () => {
    const calls: string[] = [];
    const fetchImpl = vi.fn(async (url: string) => {
      calls.push(url);
      const cursor = Number(new URL(url, "http://local").searchParams.get("cursor"));
      const id = cursor + 1;
      const frame =
        id === 1
          ? `id: 1\ndata: {"id":1,"type":"task.started","payload":{}}\n\n`
          : `id: 1\ndata: {"id":1,"type":"task.started","payload":{}}\n\nid: 2\ndata: {"id":2,"type":"task.finished","payload":{}}\n\n`;
      return new Response(streamOf([frame]), { status: 200, headers: { "content-type": "text/event-stream" } });
    });
    const seen: number[] = [];
    let stop = () => {};
    stop = subscribeEventsWithFetch(
      fetchImpl as unknown as (input: string, init?: RequestInit) => Promise<Response>,
      { projectId: "prj_1", cursor: 0 },
      {
        onEvent: (event) => {
          seen.push(event.id);
          if (seen.length >= 2) stop();
        },
      },
      { sleep: async () => {}, maxAttempts: 3 },
    );
    await vi.waitFor(() => expect(seen).toEqual([1, 2]));
    const cursors = calls.map((url) => new URL(url, "http://local").searchParams.get("cursor"));
    expect(cursors[0]).toBe("0");
    expect(cursors[1]).toBe("1");
    stop();
  });
});
