import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EvidenceChip } from "../src/components/EvidenceChip";

afterEach(() => {
  vi.restoreAllMocks();
});

function renderChip() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <EvidenceChip evidenceId="EV-UNKNOWN" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("EvidenceChip", () => {
  it("renders a non-clickable marker when the evidence id is unknown", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ code: "NOT_FOUND", message: "引用不存在", retryable: false }), {
        status: 404,
        headers: { "content-type": "application/problem+json" },
      }),
    );
    renderChip();
    await waitFor(() => expect(screen.getByText("引用失效")).toBeInTheDocument());
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("links to the PDF page when the evidence resolves", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "EV-1",
          project_id: "prj_1",
          document_id: "doc_1",
          paper_no: "P2",
          page_index: 2,
          page_number: 3,
          bbox: [0, 0, 1, 1],
          quote: "样本为 96 名学生",
          state: "active",
          confidence: "high",
          section: "methods",
          quote_hash: "h",
          backlinks: [],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    renderChip();
    const link = await screen.findByRole("link");
    expect(link).toHaveAttribute("href", "/p/prj_1/pdf/doc_1?page=2&evidence=EV-1");
    expect(link).toHaveTextContent("P2 · p.3");
  });
});
