// Shapes the API actually returns. Kept hand-written rather than generated so
// the field names here are the ones the Python routers emit.

export type Pipeline = "discover" | "resume" | "apply";

export type RunStatus =
  | "queued"
  | "running"
  | "awaiting_approval"
  | "cancelling"
  | "done"
  | "failed"
  | "cancelled";

export interface Run {
  id: string;
  pipeline: Pipeline;
  status: RunStatus;
  phase: string;
  progress: number;
  error?: string | null;
  tokens_in?: number;
  tokens_out?: number;
  result?: Record<string, unknown> | null;
  created_at?: string;
  started_at?: string | null;
  finished_at?: string | null;
  pending_approval?: Approval | null;
}

export interface RunEvent {
  id: number;
  level: "info" | "warn" | "error" | "result" | "debug";
  message: string;
  data?: Record<string, unknown> | null;
  created_at: string;
}

export interface Approval {
  id: string;
  run_id: string | null;
  subject_type: string;
  subject_id?: string | null;
  summary: string;
  payload: ApprovalPayload;
  status: "pending" | "approved" | "rejected" | "changes_requested";
  decision_note?: string;
  created_at: string;
}

export interface ApprovalPayload {
  kind?: string;
  suggestions?: Suggestion[];
  jobs?: ApprovalJob[];
  applications?: PreparedApplication[];
  /** The resume's ATS report as it stands today. There is no "after" until
   *  the approved changes are applied. */
  ats?: AtsReport | null;
  ats_review?: Record<string, unknown> | null;
  summary_of_changes?: string;
  /** What the history miner could not work out and wants you to answer. */
  mining_questions?: string[];
  base_resume_id?: string;
  selected_ids?: string[];
  [key: string]: unknown;
}

export interface Evidence {
  source: "resume" | "chat" | "upload" | "job_description";
  reference: string;
  quote?: string;
}

export interface Suggestion {
  id: string;
  path: string;
  kind: "rewrite" | "add" | "remove";
  before_text: string;
  after_text: string;
  rationale: string;
  confidence: number;
  evidence: Evidence[];
  applicable?: boolean;
  problem?: string;
}

export interface ApprovalJob {
  id: string;
  title: string;
  company: string;
  location?: string;
  url?: string;
  interview_likelihood?: number;
  verdict?: string;
  reasoning?: string;
  critic_notes?: string;
  red_flags?: string[];
  gaps?: string[];
  ats_vendor?: string;
  route?: string;
}

export interface PreparedApplication {
  id: string;
  job_id: string;
  title: string;
  company: string;
  route: "auto_form" | "manual_handoff" | "blocked";
  apply_url?: string;
  fields_filled?: number;
  open_questions?: { question: string; why: string }[];
  rejected_fields?: { label: string; reason: string }[];
  screenshot_key?: string;
  blocked_reason?: string;
}

export interface AtsIssue {
  code: string;
  severity: "blocker" | "warning" | "polish";
  message: string;
  fix: string;
  where: string;
  weight: number;
}

export interface AtsReport {
  score: number;
  max_score: number;
  grade: string;
  issues: AtsIssue[];
  keyword_coverage?: number | null;
  matched_keywords?: string[];
  missing_keywords?: string[];
  stats?: Record<string, unknown>;
}

export interface Job {
  id: string;
  title: string;
  company: string;
  location?: string;
  remote?: boolean | null;
  url: string;
  apply_url?: string;
  ats_vendor?: string;
  salary_min?: number | null;
  salary_max?: number | null;
  salary_currency?: string;
  posted_at?: string | null;
  source: string;
  interview_likelihood?: number | null;
  verdict?: string | null;
  reasoning?: string | null;
  apply_recommended?: boolean | null;
  critic_adjustment?: number | null;
}

/** A row in the versions list. The list carries only the headline numbers;
 *  the full report comes from GET /resumes/{id}. */
export interface ResumeVersion {
  id: string;
  version: number;
  is_master: boolean;
  label?: string;
  tailored_for_job_id?: string | null;
  ats_score?: number | null;
  ats_grade?: string | null;
  created_at: string;
}

export interface ResumeDetail extends ResumeVersion {
  ats?: AtsReport | null;
  content?: Record<string, unknown>;
  source_upload_id?: string | null;
}

export interface Application {
  id: string;
  job_id: string;
  run_id?: string | null;
  resume_id?: string | null;
  title: string;
  company: string;
  location?: string;
  status: string;
  route?: string;
  url?: string;
  apply_url?: string;
  submitted_at?: string | null;
  confirmation?: string;
  error?: string | null;
  open_questions?: { question: string; why?: string }[];
  artifacts?: { kind?: string; key?: string; label?: string }[];
  created_at: string;
  updated_at?: string;
}

export interface Status {
  claude: {
    mode: "cli" | "api";
    model: string;
    budget: {
      window_hours: number;
      limit_tokens: number;
      used_tokens: number;
      remaining_tokens: number;
      fraction_used: number;
      exhausted: boolean;
    };
  };
  counts: Record<string, number>;
  master_resume: { id: string; version: number; ats_score?: number; ats_grade?: string } | null;
  queue: Record<string, number>;
  apply_dry_run_only: boolean;
  storage_backend: string;
}

export interface Source {
  name: string;
  label: string;
  enabled: boolean;
  reason: string;
  board_driven: boolean;
  requires: string[];
  notes: string;
}

export interface Preferences {
  titles: string[];
  seniority: string;
  locations: string[];
  remote_only: boolean;
  hybrid_ok: boolean;
  relocate_ok: boolean;
  min_salary: number | null;
  salary_currency: string;
  must_have_skills: string[];
  nice_to_have_skills: string[];
  exclude_keywords: string[];
  exclude_companies: string[];
  visa_status: string;
  needs_sponsorship: boolean;
  adzuna_country: string;
  notes: string;
}

export interface ChatThread {
  id: string;
  title: string;
  message_count?: number;
  updated_at?: string;
  created_at: string;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
}
