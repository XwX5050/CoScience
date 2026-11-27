import { test, expect, request as playwrightRequest, type APIRequestContext } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const API = "http://localhost:5173";
const papersDir = path.resolve(here, "../../../fixtures/open-papers");
const REAL_P2 = path.join(papersDir, "P2_generic_feedback_children.pdf");

let api: APIRequestContext;

test.beforeEach(async () => {
  api = await playwrightRequest.newContext({ baseURL: API });
});

test.afterEach(async () => {
  await api?.dispose();
});

test("模板 figure_caption 来源真实驱动矩阵列与证据类型", async () => {
  const project = await api
    .post("/api/v1/projects", {
      data: { name: "来源E2E", research_direction: "反馈与学习", research_question: "图注说了什么？", purpose: "综述" },
    })
    .then((response) => response.json());

  // import the real P2 paper
  const fs = await import("node:fs/promises");
  const form = new FormData();
  const bytes = await fs.readFile(REAL_P2);
  form.append("files", new Blob([bytes], { type: "application/pdf" }), "P2_generic_feedback_children.pdf");
  const imported = await fetch(`${API}/api/v1/projects/${project.id}/imports`, { method: "POST", body: form }).then((response) => response.json());
  const documentId = imported.files[0].document_id;
  const parseTask = await api.post(`/api/v1/documents/${documentId}/reprocess`, { data: { stage: "parse" } }).then((response) => response.json());
  await expect
    .poll(async () => (await api.get(`/api/v1/tasks/${parseTask.task_id}`).then((response) => response.json())).state, { timeout: 60_000 })
    .toBe("complete");

  // the parsed document really has a figure_caption block
  const pageData = await api.get(`/api/v1/documents/${documentId}/pages/1`).then((response) => response.json());
  const blockKinds: string[] = pageData.blocks.map((block: { kind: string }) => block.kind);
  expect(blockKinds).toContain("figure_caption");

  // a second document is required for the matrix
  const synthetic = path.resolve(here, "../../../fixtures/papers/P1_immediate_feedback.pdf");
  const syntheticBytes = await fs.readFile(synthetic);
  const form2 = new FormData();
  form2.append("files", new Blob([syntheticBytes], { type: "application/pdf" }), "P1_immediate_feedback.pdf");
  const imported2 = await fetch(`${API}/api/v1/projects/${project.id}/imports`, { method: "POST", body: form2 }).then((response) => response.json());
  const documentId2 = imported2.files[0].document_id;
  for (const id of [documentId, documentId2]) {
    const alreadyParsed = id === documentId;
    if (alreadyParsed) continue;
    const task = await api.post(`/api/v1/documents/${id}/reprocess`, { data: { stage: "parse" } }).then((response) => response.json());
    await expect
      .poll(async () => (await api.get(`/api/v1/tasks/${task.task_id}`).then((response) => response.json())).state, { timeout: 60_000 })
      .toBe("complete");
  }

  // create a template with a figure_caption field and run the analysis
  const template = await api
    .post(`/api/v1/projects/${project.id}/templates`, {
      data: {
        name: "图注来源模板",
        fields: [
          { key: "figure_takeaway", label: "图注要点", source: "figure_caption", depends_on: [] },
          { key: "core_claim", label: "核心论点", source: "body", depends_on: [] },
        ],
      },
    })
    .then((response) => response.json());
  const analyze = await api
    .post(`/api/v1/projects/${project.id}/analyze`, { data: { document_ids: [documentId, documentId2], template_id: template.id } })
    .then((response) => response.json());
  await expect
    .poll(
      async () => {
        const task = await api.get(`/api/v1/tasks/${analyze.task_id}`).then((response) => response.json());
        return task.state;
      },
      { timeout: 180_000 },
    )
    .toBe("complete");

  // the matrix has the figure column; its cell for the real P2 paper cites
  // ONLY figure_caption evidence of that paper
  const detail = await api.get(`/api/v1/projects/${project.id}`).then((response) => response.json());
  expect(detail.matrix).not.toBeNull();
  const matrix = await api.get(`/api/v1/matrices/${detail.matrix.id}`).then((response) => response.json());
  const figureCells = matrix.cells.filter((cell: { dimension_key: string }) => cell.dimension_key === "figure_takeaway");
  expect(figureCells.length).toBe(2);
  const p2Cell = figureCells.find((cell: { document_id: string }) => cell.document_id === documentId);
  expect(p2Cell).toBeTruthy();
  expect(p2Cell.evidence_ids.length).toBeGreaterThan(0);
  for (const evidenceId of p2Cell.evidence_ids) {
    const evidence = await api.get(`/api/v1/evidence/${encodeURIComponent(evidenceId)}`).then((response) => response.json());
    // the cited evidence must come from the real P2 paper's figure caption
    const page = await api.get(`/api/v1/documents/${documentId}/pages/${evidence.page_index}`).then((response) => response.json());
    const citation = page.blocks.find((block: { text: string }) => block.text.includes(evidence.quote.slice(0, 20)));
    expect(citation).toBeDefined();
    expect(citation.kind).toBe("figure_caption");
  }
});
