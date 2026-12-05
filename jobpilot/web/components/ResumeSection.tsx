"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { useRun } from "@/lib/useRun";
import type { AtsReport, ResumeDetail, ResumeVersion } from "@/lib/types";
import { ApprovalGate } from "./ApprovalGate";
import { RunSection } from "./RunSection";
import { Badge, Button, Empty, ErrorNote, Panel } from "./ui";

export function ResumeSection() {
  const run = useRun("resume");
  const [versions, setVersions] = useState<ResumeVersion[]>([]);
  // The list carries only score and grade; the issues and keyword coverage
  // the panel shows come from the master's own record.
  const [masterDetail, setMasterDetail] = useState<ResumeDetail | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const { resumes } = await api.resumes();
      setVersions(resumes);
      const current = resumes.find((version) => version.is_master);
      setMasterDetail(current ? await api.resume(current.id) : null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (run.run?.status === "done") void load();
  }, [run.run?.status, load]);

  const hasResume = versions.length > 0;

  return (
    <div className="space-y-4">
      <Uploads
        onUploaded={(message) => {
          setNotice(message);
          void load();
        }}
      />

      {notice && (
        <p className="rounded-lg border border-good/30 bg-good/10 px-3 py-2 text-xs text-good">
          {notice}
        </p>
      )}

      <RunSection
        title="2 · Build the resume"
        description="Reads your uploaded resume, mines this platform's chat history and your claude.ai export for things it does not already say, audits it for ATS friendliness, then proposes each change for your approval. Every suggestion has to cite a source, or it is refused before it reaches the file."
        status={run.run?.status ?? null}
        phase={run.run?.phase ?? ""}
        progress={run.run?.progress ?? 0}
        events={run.events}
        busy={run.busy}
        error={run.error}
        onStart={() => void run.start()}
        onStop={() => void run.stop()}
        onDismissError={run.clearError}
        disabled={!hasResume}
        disabledReason={
          !hasResume ? "Upload your current resume first — it is the starting point." : undefined
        }
        startLabel="Start builder"
      >
        {run.approval && (
          <ApprovalGate
            approval={run.approval}
            onDecided={() => {
              void run.refresh();
              void load();
            }}
          />
        )}
      </RunSection>

      <ErrorNote message={error} onDismiss={() => setError("")} />

      {masterDetail?.ats && (
        <AtsPanel report={masterDetail.ats} version={masterDetail.version} />
      )}

      <Panel
        title="Versions"
        subtitle="Every run adds a version and never overwrites one. Roll back whenever you like."
      >
        {versions.length === 0 ? (
          <Empty title="No resume yet." hint="Upload one above to get started." />
        ) : (
          <ul className="divide-y divide-line">
            {versions.map((version) => (
              <li key={version.id} className="flex flex-wrap items-center justify-between gap-2 py-2.5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium">v{version.version}</span>
                  {version.is_master && <Badge tone="good">current</Badge>}
                  {version.label && <span className="text-xs text-ink-soft">{version.label}</span>}
                  {version.ats_score != null && (
                    <Badge tone={version.ats_score >= 75 ? "good" : "warn"}>
                      ATS {Math.round(version.ats_score)}
                      {version.ats_grade ? ` · ${version.ats_grade}` : ""}
                    </Badge>
                  )}
                  <span className="text-[11px] text-ink-soft/70">
                    {new Date(version.created_at).toLocaleDateString()}
                  </span>
                </div>

                <div className="flex items-center gap-2">
                  {(["pdf", "docx", "html", "txt"] as const).map((extension) => (
                    <a
                      key={extension}
                      href={api.renderUrl(version.id, extension)}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="text-[11px] text-accent hover:underline"
                    >
                      {extension.toUpperCase()}
                    </a>
                  ))}
                  {!version.is_master && (
                    <Button
                      onClick={async () => {
                        try {
                          await api.makeMaster(version.id);
                          await load();
                        } catch (caught) {
                          setError(caught instanceof Error ? caught.message : String(caught));
                        }
                      }}
                    >
                      Make current
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}

function AtsPanel({ report, version }: { report: AtsReport; version: number }) {
  const [open, setOpen] = useState(false);
  const blockers = report.issues.filter((issue) => issue.severity === "blocker");
  const shown = open ? report.issues : report.issues.slice(0, 4);

  return (
    <Panel
      title={
        <span className="flex items-center gap-2">
          ATS readability
          <Badge tone={report.score >= 75 ? "good" : report.score >= 60 ? "warn" : "bad"}>
            {Math.round(report.score)} / 100 · {report.grade}
          </Badge>
        </span>
      }
      subtitle={`Resume v${version}. This measures whether a parser can read your resume, which is a different question from whether a person would like it.`}
    >
      {report.keyword_coverage != null && (
        <p className="mb-3 text-xs text-ink-soft">
          Keyword coverage against the target role:{" "}
          <strong className="font-medium">{Math.round(report.keyword_coverage * 100)}%</strong>
          {report.missing_keywords && report.missing_keywords.length > 0 && (
            <>
              {" "}
              — missing {report.missing_keywords.slice(0, 8).join(", ")}
            </>
          )}
        </p>
      )}

      {report.issues.length === 0 ? (
        <p className="text-xs text-good">Nothing to fix. A parser will read this cleanly.</p>
      ) : (
        <>
          {blockers.length > 0 && (
            <p className="mb-2 text-xs text-bad">
              {blockers.length} issue{blockers.length === 1 ? "" : "s"} would cost you a screening.
            </p>
          )}
          <ul className="space-y-1.5">
            {shown.map((issue) => (
              <li key={issue.code} className="flex gap-2 text-xs leading-relaxed">
                <Badge
                  tone={
                    issue.severity === "blocker"
                      ? "bad"
                      : issue.severity === "warning"
                        ? "warn"
                        : "neutral"
                  }
                >
                  {issue.severity}
                </Badge>
                <span>
                  {issue.message}
                  {issue.fix && <span className="text-ink-soft"> {issue.fix}</span>}
                </span>
              </li>
            ))}
          </ul>
          {report.issues.length > 4 && (
            <button
              onClick={() => setOpen((previous) => !previous)}
              className="mt-2 text-xs text-accent hover:underline"
            >
              {open ? "Show fewer" : `Show all ${report.issues.length}`}
            </button>
          )}
        </>
      )}
    </Panel>
  );
}

function Uploads({ onUploaded }: { onUploaded: (message: string) => void }) {
  const resumeInput = useRef<HTMLInputElement>(null);
  const exportInput = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const upload = async (kind: "resume" | "export", file: File) => {
    setBusy(kind);
    setError("");
    try {
      if (kind === "resume") {
        const result = await api.uploadResume(file);
        onUploaded(
          `Read ${file.name}: ${result.page_count} page(s), ${result.chars.toLocaleString()} characters.`,
        );
      } else {
        const result = await api.uploadClaudeExport(file);
        onUploaded(
          `Imported ${result.imported.toLocaleString()} message(s) from ${result.conversations.toLocaleString()} conversation(s).`,
        );
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy("");
    }
  };

  return (
    <Panel title="Source material" subtitle="What the resume agents are allowed to read.">
      <ErrorNote message={error} onDismiss={() => setError("")} />
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="rounded-lg border border-line p-3">
          <p className="text-xs font-medium">Your current resume</p>
          <p className="mb-2 mt-0.5 text-[11px] leading-relaxed text-ink-soft">
            PDF or DOCX. It is parsed on upload, so an unreadable file is rejected immediately
            rather than halfway through a run.
          </p>
          <input
            ref={resumeInput}
            type="file"
            accept=".pdf,.docx"
            className="hidden"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void upload("resume", file);
              event.target.value = "";
            }}
          />
          <Button
            variant="primary"
            disabled={busy === "resume"}
            onClick={() => resumeInput.current?.click()}
          >
            {busy === "resume" ? "Reading…" : "Upload resume"}
          </Button>
        </div>

        <div className="rounded-lg border border-line p-3">
          <p className="text-xs font-medium">Your claude.ai export (optional)</p>
          <p className="mb-2 mt-0.5 text-[11px] leading-relaxed text-ink-soft">
            Get it from claude.ai → Settings → Privacy → Export data. No API can read those
            conversations, so this upload is the only honest way to mine them.
          </p>
          <input
            ref={exportInput}
            type="file"
            accept=".zip,.json"
            className="hidden"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void upload("export", file);
              event.target.value = "";
            }}
          />
          <Button disabled={busy === "export"} onClick={() => exportInput.current?.click()}>
            {busy === "export" ? "Importing…" : "Import export zip"}
          </Button>
        </div>
      </div>
    </Panel>
  );
}
