import type {
  Application,
  Approval,
  ChatMessage,
  ChatThread,
  Job,
  Pipeline,
  Preferences,
  ResumeVersion,
  Run,
  RunEvent,
  Source,
  Status,
  Suggestion,
} from "./types";

const BASE = process.env.NEXT_PUBLIC_API_BASE ?? "/api";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });
  if (!response.ok) {
    // FastAPI puts the useful text in `detail`, and several endpoints use it
    // to explain what the user should do next — so surface it, don't swallow it.
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === "string") detail = body.detail;
      else if (Array.isArray(body?.detail)) detail = JSON.stringify(body.detail);
    } catch {
      /* a non-JSON error body is fine; the status line will do */
    }
    throw new ApiError(detail, response.status);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export const api = {
  status: () => request<Status>("/status"),
  claudeHealth: () =>
    request<{ ok: boolean; mode: string; detail?: string; model?: string }>("/status/claude"),
  sources: () => request<{ sources: Source[]; company_boards: string[] }>("/sources"),

  // --- runs ---
  startRun: (pipeline: Pipeline, params: Record<string, unknown> = {}) =>
    request<{ run_id: string; status: string; already_running: boolean; phase?: string }>(
      "/runs",
      { method: "POST", body: JSON.stringify({ pipeline, params }) },
    ),
  stopRun: (runId: string) =>
    request<{ status: string; changed: boolean }>(`/runs/${runId}/stop`, { method: "POST" }),
  activeRuns: () => request<Record<Pipeline, Run | null>>("/runs/active"),
  run: (runId: string) => request<Run>(`/runs/${runId}`),
  runs: (pipeline?: Pipeline, limit = 25) =>
    request<{ runs: Run[] }>(
      `/runs?limit=${limit}${pipeline ? `&pipeline=${pipeline}` : ""}`,
    ),
  runEvents: (runId: string, after = 0) =>
    request<{ events: RunEvent[] }>(`/runs/${runId}/events?after=${after}`),

  // --- approvals ---
  approvals: (status = "pending") =>
    request<{ approvals: Approval[] }>(`/approvals?status_filter=${status}`),
  decide: (
    approvalId: string,
    decision: "approved" | "rejected" | "changes_requested",
    selectedIds: string[] = [],
    note = "",
  ) =>
    request<{ approval_id: string; decision: string; run_id: string | null; selected: number }>(
      `/approvals/${approvalId}/decide`,
      {
        method: "POST",
        body: JSON.stringify({ decision, note, selected_ids: selectedIds }),
      },
    ),

  // --- data ---
  profile: () =>
    request<{ profile: Record<string, unknown> | null; preferences: Preferences }>("/profile"),
  savePreferences: (preferences: Preferences) =>
    request<{ preferences: Preferences }>("/profile/preferences", {
      method: "PUT",
      body: JSON.stringify(preferences),
    }),

  jobs: (params: { min_likelihood?: number; limit?: number; scored_only?: boolean } = {}) => {
    const query = new URLSearchParams();
    if (params.min_likelihood !== undefined)
      query.set("min_likelihood", String(params.min_likelihood));
    if (params.limit !== undefined) query.set("limit", String(params.limit));
    if (params.scored_only) query.set("scored_only", "true");
    return request<{ jobs: Job[] }>(`/jobs?${query}`);
  },
  job: (jobId: string) => request<Job & Record<string, unknown>>(`/jobs/${jobId}`),

  resumes: () => request<{ resumes: ResumeVersion[] }>("/resumes"),
  resume: (resumeId: string) =>
    request<ResumeVersion & { content: Record<string, unknown> }>(`/resumes/${resumeId}`),
  makeMaster: (resumeId: string) =>
    request<{ id: string; version: number }>(`/resumes/${resumeId}/make-master`, {
      method: "POST",
    }),
  renderUrl: (resumeId: string, extension: "pdf" | "html" | "txt" | "docx") =>
    `${BASE}/resumes/${resumeId}/render.${extension}`,
  suggestions: (status = "pending", runId?: string) =>
    request<{ suggestions: Suggestion[] }>(
      `/suggestions?status_filter=${status}${runId ? `&run_id=${runId}` : ""}`,
    ),
  decideSuggestions: (ids: string[], decision: "approved" | "rejected", note = "") =>
    request<{ updated: number }>("/suggestions/decide", {
      method: "POST",
      body: JSON.stringify({ ids, decision, note }),
    }),

  applications: () => request<{ applications: Application[] }>("/applications"),
  answers: () =>
    request<{ answers: { question_key: string; question_text: string; answer: string }[] }>(
      "/answers",
    ),
  saveAnswer: (questionKey: string, answer: string, questionText = "") =>
    request<{ ok: boolean }>("/answers", {
      method: "PUT",
      body: JSON.stringify({
        question_key: questionKey,
        question_text: questionText || questionKey,
        answer,
      }),
    }),
  deleteAnswer: (questionKey: string) =>
    request<{ ok: boolean }>(`/answers/${encodeURIComponent(questionKey)}`, {
      method: "DELETE",
    }),

  uploadResume: async (file: File) => {
    const form = new FormData();
    form.append("file", file);
    const response = await fetch(`${BASE}/uploads/resume`, { method: "POST", body: form });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new ApiError(body?.detail ?? `Upload failed (${response.status})`, response.status);
    }
    return (await response.json()) as { upload_id: string; page_count: number; chars: number };
  },

  uploadClaudeExport: async (file: File) => {
    const form = new FormData();
    form.append("file", file);
    const response = await fetch(`${BASE}/uploads/claude-export`, {
      method: "POST",
      body: form,
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new ApiError(body?.detail ?? `Upload failed (${response.status})`, response.status);
    }
    return (await response.json()) as {
      conversations: number;
      messages: number;
      imported: number;
    };
  },

  fileUrl: (key: string) => `${BASE}/files?key=${encodeURIComponent(key)}`,

  // --- chat ---
  threads: () => request<{ threads: ChatThread[] }>("/chat/threads"),
  threadMessages: (threadId: string) =>
    request<{ thread: ChatThread; messages: ChatMessage[] }>(
      `/chat/threads/${threadId}/messages`,
    ),
  createThread: (title = "New chat") =>
    request<{ thread: ChatThread }>(`/chat/threads?title=${encodeURIComponent(title)}`, {
      method: "POST",
    }),
  // Archived, never deleted: the history is evidence the resume agents mine.
  archiveThread: (threadId: string) =>
    request<{ ok: boolean }>(`/chat/threads/${threadId}`, { method: "DELETE" }),
  chatStreamUrl: () => `${BASE}/chat/stream`,
};

export { BASE as API_BASE };
