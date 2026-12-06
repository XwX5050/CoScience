import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectListPage } from "../src/features/projects/ProjectListPage";

vi.mock("../src/features/projects/ImportDialog", () => ({ ImportDialog: () => null }));

const RAW_ARCHIVE = `{
  "schema_version": 2,
  "provider_mode": "mock",
  "project": {"id": "prj_raw_ui", "name": "原始字节项目", "research_direction": ""},
  "documents": [],
  "matrix": null,
  "materials": [],
  "reports": [],
  "notes": [],
  "questions": [],
  "question_links": [],
  "conversations": [
    {
      "id": "cnv_raw_ui",
      "title": "原始字节对话",
      "parent_id": null,
      "fork_from_message_id": null,
      "created_at": "2026-01-02T03:00:00Z",
      "updated_at": "2026-01-02T03:00:00Z"
    }
  ],
  "messages": [
    {
      "id": "msg_raw_ui",
      "conversation_id": "cnv_raw_ui",
      "seq": 1,
      "role": "assistant",
      "status": "complete",
      "content": {"kind": "answer", "text": "x", "overflow": 1e400, "large": 9007199254740993},
      "used_document_ids": [],
      "omitted_evidence": [],
      "unresolved_evidence": [],
      "omitted_document_ids": [],
      "run_id": null,
      "created_at": "2026-01-02T03:00:01Z"
    }
  ],
  "message_evidence_links": [],
  "annotations": [],
  "evidence": [],
  "checks": {"ok": true, "issues": []}
}`;

const RESTORED = {
  status: "restored",
  archive_sha256: "b".repeat(64),
  project_id: "prj_raw_ui",
  project: { id: "prj_raw_ui", name: "原始字节项目", research_direction: "" },
  counts: {
    documents: 0,
    evidence: 0,
    questions: 0,
    question_links: 0,
    conversations: 1,
    messages: 1,
    message_evidence_links: 0,
    annotations: 0,
    notes: 0,
  },
  assets: { pdf_included: false, pdf_missing_document_ids: [], note: "无 PDF。" },
  unrestored: [],
  warnings: [],
};

function blobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("读取文件失败"));
    reader.readAsText(blob);
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ProjectListPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("RESTORE07 原始归档字节上传", () => {
  it("把用户选择的 File 原样作为 fetch body，不经过 JSON.parse 后再 stringify", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/projects/restore")) return jsonResponse(RESTORED, 201);
      if (url.endsWith("/api/v1/projects")) return jsonResponse({ items: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage();

    const file = new File([RAW_ARCHIVE], "raw-archive.json", { type: "application/json" });
    await userEvent.upload(screen.getByLabelText("项目归档 JSON 文件"), file);
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    await screen.findByText(/恢复完成/);
    const restoreCall = await waitFor(() => {
      const call = fetchMock.mock.calls.find(([input]) => String(input).endsWith("/api/v1/projects/restore"));
      if (!call) throw new Error("restore request not observed");
      return call;
    });
    const init = restoreCall[1] as RequestInit;
    expect(init.body).toBeInstanceOf(Blob);
    const sent = await blobText(init.body as Blob);
    expect(sent).toBe(RAW_ARCHIVE);
    expect(sent).toContain('"overflow": 1e400');
    expect(sent).toContain('"large": 9007199254740993');
    expect(sent).not.toContain("9007199254740992");
    expect(new Headers(init.headers).get("content-type")).toBe("application/json");
  });

  it("服务端按 1e400 原始字节返回 422 时展示错误且不显示成功结果", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/projects/restore")) {
        const body = await blobText(init?.body as Blob);
        expect(body).toContain("1e400");
        return jsonResponse(
          {
            code: "VALIDATION_FAILED",
            message: "项目归档包含非有限数字（NaN/Infinity），已拒绝解析。",
            retryable: false,
            scope: {},
            detail: {},
          },
          422,
        );
      }
      if (url.endsWith("/api/v1/projects")) return jsonResponse({ items: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage();

    await userEvent.upload(
      screen.getByLabelText("项目归档 JSON 文件"),
      new File([RAW_ARCHIVE], "raw-archive.json", { type: "application/json" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "恢复项目" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("非有限数字");
    expect(screen.queryByText(/恢复完成/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "打开恢复的项目" })).not.toBeInTheDocument();
  });
});
