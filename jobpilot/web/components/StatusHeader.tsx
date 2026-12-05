"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { Status } from "@/lib/types";
import { Badge } from "./ui";

export function StatusHeader() {
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const next = await api.status();
        if (!cancelled) {
          setStatus(next);
          setError("");
        }
      } catch (caught) {
        if (!cancelled) setError(caught instanceof Error ? caught.message : String(caught));
      }
    };
    void load();
    const timer = window.setInterval(load, 20_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  const budget = status?.claude.budget;
  const used = budget ? budget.fraction_used : 0;
  const tone = used > 0.9 ? "bad" : used > 0.7 ? "warn" : "good";

  return (
    <header className="border-b border-line bg-panel">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-5 py-4">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">JobPilot</h1>
          <p className="text-xs text-ink-soft">
            Job discovery, resume building and assisted applications — each section starts when
            you say so.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {error && <Badge tone="bad">API unreachable</Badge>}

          {status && (
            <>
              <Badge tone="accent">
                {status.claude.mode === "cli" ? "Claude Pro subscription" : "Anthropic API"}
              </Badge>
              <Badge>{status.claude.model}</Badge>

              {budget && (
                <span
                  title={`${budget.used_tokens.toLocaleString()} of ${budget.limit_tokens.toLocaleString()} tokens used in the last ${budget.window_hours}h`}
                >
                  <Badge tone={budget.exhausted ? "bad" : tone}>
                    {budget.exhausted
                      ? "budget spent"
                      : `${Math.round(used * 100)}% of ${budget.window_hours}h budget`}
                  </Badge>
                </span>
              )}

              {status.apply_dry_run_only && (
                <span title="Forms are filled and screenshotted, but never submitted. Set APPLY_DRY_RUN_ONLY=false when you are ready.">
                  <Badge tone="warn">dry run — nothing is submitted</Badge>
                </span>
              )}

              {status.master_resume ? (
                <Badge tone={(status.master_resume.ats_score ?? 0) >= 75 ? "good" : "warn"}>
                  ATS {Math.round(status.master_resume.ats_score ?? 0)} · v
                  {status.master_resume.version}
                </Badge>
              ) : (
                <Badge tone="warn">no resume yet</Badge>
              )}

              {(status.queue.pending ?? 0) > 0 && (
                <Badge>{status.queue.pending} queued</Badge>
              )}
            </>
          )}
        </div>
      </div>
    </header>
  );
}
