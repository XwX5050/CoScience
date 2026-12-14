import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatProvider } from "../src/features/chat/ChatContext";
import { PdfPage } from "../src/features/pdf/PdfPage";
import { WorkspaceLayout } from "../src/features/workspace/WorkspaceLayout";

vi.mock("../src/features/pdf/usePdfDocument", () => ({
  usePdfDocument: () => ({ doc: null, error: null, retry: vi.fn() }),
}));

function LocationDisplay() {
  const loc = useLocation();
  return <span data-testid="loc">{`${loc.pathname}${loc.search}`}</span>;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("READER50 原文/重排同级视图与缩略图 Dialog", () => {
  it("支持 aria-pressed 切换原文/重排、更新 URL 并显示新 NOT_PARSED 提示", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/projects/prj_1")) {
        return new Response(
          JSON.stringify({
            id: "prj_1",
            name: "Proj",
            research_direction: "Dir",
            research_question: "",
            purpose: "",
            status: "active",
            documents: [
              { id: "doc_1", paper_no: "P1", title: "Sample Paper", authors: [], year: 2024, doi: null, status: "imported", quality: "good", page_count: 2, has_card: false, last_page_index: 0, reading_status: "unread" },
            ],
            matrix: null,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v1/conversations")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (url.endsWith("/api/v1/projects/prj_1/documents")) {
        return new Response(
          JSON.stringify({
            items: [{ id: "doc_1", paper_no: "P1", title: "Sample Paper", authors: [], year: 2024, doi: null, status: "imported", quality: "good", page_count: 2, has_card: false, last_page_index: 0, reading_status: "unread" }],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.endsWith("/api/v1/documents/doc_1")) {
        return new Response(
          JSON.stringify({ id: "doc_1", project_id: "prj_1", paper_no: "P1", title: "Sample Paper", authors: ["Author A"], year: 2024, doi: null, status: "imported", quality: "good", page_count: 2, card: null, card_meta: null, summary: [] }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.endsWith("/api/v1/documents/doc_1/progress")) {
        return new Response(JSON.stringify({ last_page_index: 0 }), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (url.includes("/api/v1/documents/doc_1/pages/")) {
        return new Response(JSON.stringify({ code: "NOT_PARSED", message: "尚未解析" }), {
          status: 409,
          headers: { "content-type": "application/problem+json" },
        });
      }
      if (url.includes("/annotations")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (url.includes("/api/v1/tasks")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200, headers: { "content-type": "application/json" } });
      }
      return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/p/prj_1/pdf/doc_1?page=0"]}>
          <ChatProvider>
            <LocationDisplay />
            <Routes>
              <Route path="/p/:projectId" element={<WorkspaceLayout />}>
                <Route path="pdf/:paperId" element={<PdfPage />} />
              </Route>
            </Routes>
          </ChatProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText(/原文可读并可添加批注/)).toBeInTheDocument();
    const originalBtn = screen.getByRole("button", { name: "原文" });
    const reflowBtn = screen.getByRole("button", { name: "重排" });
    expect(originalBtn).toHaveAttribute("aria-pressed", "true");
    expect(reflowBtn).toHaveAttribute("aria-pressed", "false");
    expect(document.querySelector(".reader-side")).toBeNull();

    // Fit mode hides the 50%-300% slider until switched to manual
    expect(screen.queryByLabelText("页面缩放")).toBeNull();
    await user.click(screen.getByRole("button", { name: "适应宽度" }));
    expect(screen.getByLabelText("页面缩放")).toBeInTheDocument();

    // Switch to reflow: sibling section mounts, no <dialog>
    await user.click(reflowBtn);
    await waitFor(() => expect(reflowBtn).toHaveAttribute("aria-pressed", "true"));
    expect(screen.getByTestId("loc")).toHaveTextContent("view=reflow");
    expect(document.querySelector('[aria-label="重排视图"]')).not.toBeNull();
    expect(document.querySelector('[aria-label="原文视图"]')).toBeNull();
    expect(document.querySelector("dialog")).toBeNull();

    // Thumbnails opens modal dialog
    await user.click(screen.getByRole("button", { name: "页面缩略图" }));
    expect(await screen.findByRole("dialog", { name: "页面缩略图" })).toBeInTheDocument();
  });
});
