"use client";

import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useRun } from "@/lib/useRun";
import type { Job, Source } from "@/lib/types";
import { ApprovalGate } from "./ApprovalGate";
import { RunSection } from "./RunSection";
import { Badge, Empty, Likelihood, Panel } from "./ui";

export function DiscoverSection() {
  const run = useRun("discover");
  const [jobs, setJobs] = useState<Job[]>([]);
  const [sources, setSources] = useState<Source[]>([]);
  const [scoredOnly, setScoredOnly] = useState(true);

  const loadJobs = useCallback(async () => {
    try {
      const { jobs: list } = await api.jobs({ limit: 100, scored_only: scoredOnly });
      setJobs(list);
    } catch {
      /* the header already reports an unreachable API */
    }
  }, [scoredOnly]);

  useEffect(() => {
    void loadJobs();
  }, [loadJobs]);

  useEffect(() => {
    void api
      .sources()
      .then(({ sources: list }) => setSources(list))
      .catch(() => undefined);
  }, []);

  // Refresh the board when a run finishes, so results appear without a reload.
  useEffect(() => {
    if (run.run?.status === "done") void loadJobs();
  }, [run.run?.status, loadJobs]);

  const enabled = sources.filter((source) => source.enabled);
  const noSources = sources.length > 0 && enabled.length === 0;

  return (
    <div className="space-y-4">
      <RunSection
        title="1 · Find jobs"
        description="Queries every configured board live, filters against your preferences without spending a token, then has Claude screen the survivors the way a recruiter would — with a second agent checking the first one's optimism."
        status={run.run?.status ?? null}
        phase={run.run?.phase ?? ""}
        progress={run.run?.progress ?? 0}
        events={run.events}
        busy={run.busy}
        error={run.error}
        onStart={() => void run.start()}
        onStop={() => void run.stop()}
        onDismissError={run.clearError}
        disabled={noSources}
        disabledReason={
          noSources
            ? "No job sources are configured. Set COMPANY_BOARDS (for example 'greenhouse:stripe,lever:netflix') or add credentials for Adzuna, Jooble or USAJobs."
            : undefined
        }
        startLabel="Start search"
      >
        {enabled.length > 0 && (
          <p className="mt-3 flex flex-wrap items-center gap-1.5 text-xs text-ink-soft">
            <span>Searching:</span>
            {enabled.map((source) => (
              <Badge key={source.name}>{source.label}</Badge>
            ))}
          </p>
        )}

        {run.approval && (
          <ApprovalGate
            approval={run.approval}
            onDecided={() => {
              void run.refresh();
              void loadJobs();
            }}
          />
        )}
      </RunSection>

      <Panel
        title="Matches"
        subtitle="Scored by how likely a recruiter is to call you, not by how well the keywords line up."
        actions={
          <label className="flex items-center gap-1.5 text-xs text-ink-soft">
            <input
              type="checkbox"
              checked={scoredOnly}
              onChange={(event) => setScoredOnly(event.target.checked)}
              className="h-3.5 w-3.5 accent-[var(--color-accent)]"
            />
            Screened only
          </label>
        }
      >
        {jobs.length === 0 ? (
          <Empty
            title="No matches yet."
            hint="Press Start search above. Discovery is free until the screening stage, so an empty run costs you nothing."
          />
        ) : (
          <ul className="divide-y divide-line">
            {jobs.map((job) => (
              <JobRow key={job.id} job={job} />
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}

function JobRow({ job }: { job: Job }) {
  const [open, setOpen] = useState(false);
  const pay =
    job.salary_min || job.salary_max
      ? `${job.salary_currency ?? ""} ${(job.salary_min ?? 0).toLocaleString()}–${(
          job.salary_max ?? 0
        ).toLocaleString()}`.trim()
      : "";

  return (
    <li className="py-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <a
              href={job.url}
              target="_blank"
              rel="noreferrer noopener"
              className="text-sm font-medium hover:text-accent hover:underline"
            >
              {job.title}
            </a>
            <Likelihood value={job.interview_likelihood} />
            {job.verdict && <Badge>{job.verdict}</Badge>}
            {job.apply_recommended && <Badge tone="good">worth applying</Badge>}
            {job.critic_adjustment != null && job.critic_adjustment !== 0 && (
              <span title="How much the reviewing agent corrected the first score">
                <Badge tone={job.critic_adjustment < 0 ? "warn" : "good"}>
                  {job.critic_adjustment > 0 ? "+" : ""}
                  {Math.round(job.critic_adjustment)} after review
                </Badge>
              </span>
            )}
          </div>
          <p className="mt-0.5 text-xs text-ink-soft">
            {job.company}
            {job.location && ` · ${job.location}`}
            {job.remote && " · remote"}
            {pay && ` · ${pay}`}
            {job.ats_vendor && job.ats_vendor !== "unknown" && ` · ${job.ats_vendor}`}
          </p>
        </div>
        {job.reasoning && (
          <button
            onClick={() => setOpen((previous) => !previous)}
            className="shrink-0 text-xs text-accent hover:underline"
          >
            {open ? "Hide" : "Why this score"}
          </button>
        )}
      </div>

      {open && job.reasoning && (
        <p className="mt-2 rounded-lg bg-surface px-3 py-2 text-xs leading-relaxed text-ink-soft">
          {job.reasoning}
        </p>
      )}
    </li>
  );
}
