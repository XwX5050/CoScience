/** Domain types mirrored from the FastAPI contract (see artifacts/openapi.json). */

export interface ProjectSummary {
  id: string;
  name: string;
  research_direction: string;
  research_question: string;
  purpose: string;
  status: string;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ProjectRestoreCounts {
  documents: number;
  evidence: number;
  questions: number;
  question_links: number;
  conversations: number;
  messages: number;
  message_evidence_links: number;
  annotations: number;
  notes: number;
}

export interface ProjectRestoreResult {
  status: "restored" | "duplicate";
  archive_sha256: string;
  project_id: string;
  project: { id: string; name: string; research_direction: string };
  counts: ProjectRestoreCounts;
  assets: {
    pdf_included: boolean;
    pdf_missing_document_ids: string[];
    note: string;
  };
  unrestored: Array<{ section: string; reason: string }>;
  warnings: Array<{
    code: string;
    message: string;
    count?: number;
    question_ids?: string[];
    messages?: number;
    evidence_count?: number;
    document_count?: number;
    evidence_ids?: string[];
    document_ids?: string[];
  }>;
}

export interface DocumentSummary {
  id: string;
  paper_no: string;
  title: string;
  authors: string[];
  year: number | null;
  doi: string | null;
  status: string;
  quality: string;
  page_count: number;
  has_card: boolean;
  last_page_index: number;
  reading_status: string;
  deleted?: boolean;
}

export interface SummarySentence {
  slot: string;
  text: string;
  statement_type: string;
  status: string;
}

export interface CardItem {
  text: string;
  evidence_ids?: string[];
  statement_type?: string;
}

export interface PaperCard {
  schema_version: string;
  document_id: string;
  paper_no: string;
  title: string;
  background_and_problem?: CardItem[];
  research_question?: string;
  core_contribution?: CardItem[];
  theoretical_framework?: CardItem[];
  methods?: CardItem[];
  sample_and_data?: CardItem[];
  main_results?: CardItem[];
  claims?: Array<{ topic: string; text: string; evidence_ids?: string[]; statement_type?: string }>;
  conclusions?: CardItem[];
  limitations?: CardItem[];
  applicability?: CardItem[];
  summary_sentences: Array<{ slot: string; text: string; evidence_ids?: string[]; statement_type?: string; verification_note?: string }>;
}

export interface DocumentDetail {
  id: string;
  project_id: string;
  paper_no: string;
  title: string;
  authors: string[];
  year: number | null;
  doi: string | null;
  status: string;
  quality: string;
  page_count: number;
  card: PaperCard | null;
  card_meta: {
    artifact_version: number;
    provider_mode: string;
    model_id: string;
    run_id: string | null;
    validity_key: string;
    is_current?: boolean;
    stale?: boolean;
  } | null;
  summary: SummarySentence[];
}

export interface MatrixCell {
  id: string;
  document_id: string;
  dimension_key: string;
  text: string;
  stance: string;
  review_state: string;
  evidence_count: number;
  evidence_ids: string[];
}

export interface DifferenceSide {
  document_id: string;
  side: number;
  position: string;
  evidence_ids: string[];
}

export interface DifferenceGroup {
  id: string;
  dimension_key: string;
  relation: string;
  comparability: string;
  rationale: string;
  sides: DifferenceSide[];
}

export interface TemplateField {
  key: string;
  label: string;
  source: string;
  depends_on: string[];
}

export interface TemplateSummary {
  id: string;
  name: string;
  version: number;
  fields: TemplateField[];
  content_hash?: string;
}

export interface TemplatePatchResult {
  id: string;
  name: string;
  version: number;
  fields: TemplateField[];
  content_hash: string;
  previous_content_hash: string;
  changed: boolean;
  affected: { added: string[]; removed: string[]; modified: string[] };
  reordered?: boolean;
}

export interface MatrixDetail {
  id: string;
  project_id: string;
  status: string;
  artifact_version: number;
  provider_mode: string;
  model_id: string;
  template_id?: string | null;
  template_version?: number | null;
  template_name?: string | null;
  documents: Array<{ id: string; paper_no: string; title: string }>;
  dimensions: Array<{ key: string; label: string } & Partial<TemplateField>>;
  cells: MatrixCell[];
  difference_groups: DifferenceGroup[];
}

export interface EvidenceDetail {
  id: string;
  project_id: string;
  document_id: string;
  paper_no: string;
  title: string;
  page_index: number;
  page_number: number;
  bbox: number[];
  quote: string;
  state: string;
  confidence: string;
  section: string | null;
  quote_hash: string;
  backlinks: Array<
    | { type: "claim"; claim_id: string; relation: string; origin: string }
    | {
        type: "message";
        message_id: string;
        conversation_id: string;
        question_id: string | null;
        support_level: string;
        citation_state: string;
        preview: string;
        created_at: string | null;
      }
    | { type: "note"; note_id: string; title: string; excerpt: string }
  >;
}

export type VerificationCheckKind = "numeric" | "direction";

/** Deterministic numeric/direction check attached to one chat citation block. */
export interface VerificationCheck {
  kind: VerificationCheckKind;
  detail: string;
}

/** Per-citation verification (chat contract, plan Task 7). */
export interface CitationVerification {
  model_note?: string | null;
  checks?: VerificationCheck[];
  needs_review?: boolean;
}

/** Message-level aggregate used by the one review disclosure in the thread. */
export interface VerificationSummary {
  needs_review_count: number;
  model_notes: string[];
  deterministic_checks: VerificationCheck[];
}

export interface MessageBlock {
  type: "text" | "citation" | "run_status" | "tool_trace" | "error";
  text?: string;
  evidence_ids?: string[];
  citation_state?: string;
  verification_note?: string | null;
  verification?: CitationVerification;
  uncited?: boolean;
  state?: string;
  label?: string;
  code?: string;
  retryable?: boolean;
}

export interface ChatMessage {
  id: string;
  seq: number;
  role: "user" | "assistant";
  status: string;
  run_id: string | null;
  content: {
    kind?: string;
    text?: string;
    blocks?: MessageBlock[];
    answer_status?: string;
    uncertainties?: string[];
    used_document_ids?: string[];
    used_paper_nos?: string[];
    omissions?: Array<{ text: string; evidence_ids: string[] }>;
    scope?: {
      used_document_ids: string[];
      retrieved_not_used_document_ids: string[];
      not_retrieved_document_ids: string[];
    };
    provider_mode?: string;
    provisional?: boolean;
    stream_revision?: number;
    stream_label?: string;
    citation_state?: string;
    cited_evidence_ids?: string[];
    unverified_evidence_ids?: string[];
    verification_notes?: string[];
    verification_summary?: VerificationSummary;
    truncated?: boolean;
    reply_mode?: string;
  };
  used_document_ids: string[];
  created_at?: string | null;
}

export interface TaskStep {
  id: string;
  stage: string;
  stage_label: string;
  document_id: string | null;
  paper_no: string | null;
  state: string;
  attempt: number;
  error_code: string | null;
  error_message: string | null;
  started_at: string | null;
  finished_at: string | null;
  detail?: Record<string, unknown>;
}

export interface TaskDetail {
  id: string;
  project_id: string;
  kind: string;
  state: string;
  provider_mode: string;
  units_total: number;
  units_completed: number;
  error_code: string | null;
  error_message: string | null;
  deadline_at: string | null;
  created_at: string | null;
  finished_at: string | null;
  steps: TaskStep[];
}

export interface Bootstrap {
  model_mode: string;
  live_configured: boolean;
  parser_version: string;
  recent_project: ProjectSummary | null;
  recent_conversation: { id: string; title: string; project_id: string | null } | null;
  last_message_preview: string | null;
  unfinished_tasks: Array<{ id: string; kind: string; state: string; project_id: string; units_completed: number; units_total: number }>;
  recent_documents: Array<{ id: string; paper_no: string; title: string; status: string }>;
  errors: Record<string, { status: number; message: string; retryable: boolean }>;
  server_time: string;
}

export interface Question {
  id: string;
  project_id: string;
  document_id: string | null;
  body: string;
  status: "open" | "partial" | "resolved";
  answer_note: string;
  created_at: string | null;
  updated_at: string | null;
  conversation_id?: string | null;
  answer_message_id?: string | null;
  evidence_ids?: string[];
}

export interface Annotation {
  id: string;
  project_id: string;
  document_id: string;
  evidence_id: string | null;
  kind: string;
  comment: string;
  quote: string;
  created_at: string | null;
  locator?: { page_index?: number; block_id?: string; evidence_ids?: string[]; rects?: number[][] };
}

export interface SideConversationResponse {
  id: string;
  project_id: string | null;
  document_id: string;
  title: string;
  created: boolean;
}

export interface PagePayload {
  page_index: number;
  width: number;
  height: number;
  rotation: number;
  text: string;
  text_source: string;
  blocks: Array<{
    id: string;
    block_no: number;
    kind: string;
    bbox: number[];
    text: string;
    section: string | null;
    indexed: boolean;
    block_type?: string | null;
  }>;
  evidence: Array<{ id: string; block_id?: string | null; bbox: number[]; quote: string; state: string }>;
}

export interface SearchResult {
  evidence_id: string;
  document_id: string;
  paper_no: string;
  page_index: number;
  page_number: number;
  bbox: number[];
  quote: string;
  section?: string | null;
}

/**
 * Readiness of the Bun AI runtime sidecar (additive to the desktop status).
 * Mirrors `AiRuntimeStatusView` in `apps/desktop/src-tauri/src/lib.rs`.
 */
export interface AiRuntimeStatus {
  ready: boolean;
  process_alive: boolean;
  starting: boolean;
  error: string | null;
  warning: string | null;
  port: number | null;
  revision: string | null;
  key_configured: boolean;
  protocol_version: number | null;
  version: string | null;
  status: "ready" | "degraded" | "starting" | "stopped";
}

/** Desktop sidecar status returned by `get_sidecar_status`. */
export interface SidecarStatus {
  ready: boolean;
  process_alive: boolean;
  starting: boolean;
  error: string | null;
  warning: string | null;
  port: number | null;
  hot_applied?: boolean;
  ai_runtime: AiRuntimeStatus;
}
