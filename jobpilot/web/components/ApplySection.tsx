"use client";

import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useRun } from "@/lib/useRun";
import type { Application } from "@/lib/types";
import { ApprovalGate } from "./ApprovalGate";
import { RunSection } from "./RunSection";
import { Badge, Empty, Panel } from "./ui";

const STATUS_TONE: Record<string, "neutral" | "good" | "warn" | "bad" | "accent"> = {
  prepared: "accent",
  awaiting_approval: "warn",
  submitted: "good",
  needs_input: "warn",
  manual_handoff: "warn",
  blocked: "bad",
  failed: "bad",
};

export function ApplySection() {
  const run = useRun("apply");
  const [applications, setApplications] = useState<Application[]>([]);

  const load = useCallback(async () => {
    try {
      const { applications: list } = await api.applications();
      setApplications(list);
    } catch {
      /* the header reports an unreachable API */
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (run.run?.status === "done") void load();
  }, [run.run?.status, load]);

  return (
    <div className="space-y-4">
      <RunSection
        title="3 · Apply"
        description="Tailors your resume to each role, fills the application form in a real browser and screenshots it — then stops. Nothing is submitted until you have seen what it filled in and approved it."
        status={run.run?.status ?? null}
        phase={run.run?.phase ?? ""}
        progress={run.run?.progress ?? 0}
        events={run.events}
        busy={run.busy}
        error={run.error}
        onStart={() => void run.start()}
        onStop={() => void run.stop()}
        onDismissError={run.clearError}
        startLabel="Prepare applications"
      >
        <p className="mt-3 rounded-lg border border-line bg-surface px-3 py-2 text-[11px] leading-relaxed text-ink-soft">
          Only vendor forms that need no account are automated — Greenhouse, Lever, Ashby,
          SmartRecruiters and Workable. LinkedIn, Indeed, Glassdoor and Naukri forbid automated
          applications in their terms, so those are handed back for you to do by hand. Passwords,
          national IDs, legal attestations and demographic questions are never filled by an agent,
          and that rule is enforced in code, not just asked for in a prompt.
        </p>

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

      <Panel title="Applications" subtitle="What has been prepared, sent, or handed back to you.">
        {applications.length === 0 ? (
          <Empty
            title="Nothing prepared yet."
            hint="Approve some matches in section 1 first, then press Prepare applications."
          />
        ) : (
          <ul className="divide-y divide-line">
            {applications.map((application) => (
              <li
                key={application.id}
                className="flex flex-wrap items-center justify-between gap-2 py-2.5"
              >
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium">{application.title}</span>
                    <Badge tone={STATUS_TONE[application.status] ?? "neutral"}>
                      {application.status.replace(/_/g, " ")}
                    </Badge>
                    {application.route && <Badge>{application.route.replace(/_/g, " ")}</Badge>}
                  </div>
                  <p className="mt-0.5 text-xs text-ink-soft">
                    {application.company}
                    {application.submitted_at &&
                      ` · sent ${new Date(application.submitted_at).toLocaleString()}`}
                  </p>
                  {application.confirmation && (
                    <p className="mt-1 text-[11px] leading-relaxed text-good">
                      {application.confirmation}
                    </p>
                  )}
                  {application.error && (
                    <p className="mt-1 text-[11px] leading-relaxed text-bad">
                      {application.error}
                    </p>
                  )}
                  {application.open_questions && application.open_questions.length > 0 && (
                    <p className="mt-1 text-[11px] leading-relaxed text-warn">
                      {application.open_questions.length} question
                      {application.open_questions.length === 1 ? "" : "s"} still need your answer:{" "}
                      {application.open_questions.map((item) => item.question).join(" · ")}
                    </p>
                  )}
                  {application.artifacts && application.artifacts.length > 0 && (
                    <p className="mt-1 flex flex-wrap gap-2.5">
                      {application.artifacts.map((artifact, index) =>
                        artifact.key ? (
                          <a
                            key={index}
                            href={api.fileUrl(artifact.key)}
                            target="_blank"
                            rel="noreferrer noopener"
                            className="text-[11px] text-accent hover:underline"
                          >
                            {artifact.label || artifact.kind || "attachment"} ↗
                          </a>
                        ) : null,
                      )}
                    </p>
                  )}
                </div>
                {application.apply_url && (
                  <a
                    href={application.apply_url}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="shrink-0 text-xs text-accent hover:underline"
                  >
                    Open ↗
                  </a>
                )}
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
