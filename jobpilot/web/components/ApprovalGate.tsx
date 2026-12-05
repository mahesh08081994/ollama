"use client";

import { useMemo, useState } from "react";
import { api } from "@/lib/api";
import type { Approval, ApprovalJob, PreparedApplication, Suggestion } from "@/lib/types";
import { Badge, Button, Empty, ErrorNote, Likelihood } from "./ui";

/**
 * Every pipeline parks here before it changes anything.
 *
 * Whatever the subject — resume edits, jobs to screen, applications to send —
 * the shape is the same: a list the user ticks, and a decision. The run
 * resumes from the stored decision, not from anything held in the browser,
 * so closing the tab mid-decision loses nothing.
 */
export function ApprovalGate({
  approval,
  onDecided,
}: {
  approval: Approval;
  onDecided: () => void;
}) {
  const items = useMemo(() => itemsOf(approval), [approval]);
  const applicableIds = useMemo(
    () => items.filter((item) => item.selectable).map((item) => item.id),
    [items],
  );
  const [selected, setSelected] = useState<Set<string>>(new Set(applicableIds));
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const unapplicable = items.length - applicableIds.length;

  const toggle = (id: string) =>
    setSelected((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const decide = async (decision: "approved" | "rejected") => {
    setBusy(true);
    setError("");
    try {
      await api.decide(
        approval.id,
        decision,
        decision === "approved" ? [...selected] : [],
        note,
      );
      onDecided();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-4 rounded-xl border border-warn/40 bg-warn/5 p-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold">Your decision</h3>
          <p className="mt-0.5 text-xs text-ink-soft">{approval.summary}</p>
          {approval.payload?.summary_of_changes && (
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-ink-soft/85">
              {approval.payload.summary_of_changes}
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {approval.payload?.ats && (
            <Badge tone={approval.payload.ats.score >= 75 ? "good" : "warn"}>
              ATS {Math.round(approval.payload.ats.score)} today
            </Badge>
          )}
          <Badge tone="warn">
            {selected.size} of {items.length} selected
          </Badge>
        </div>
      </div>

      {unapplicable > 0 && (
        <p className="mb-3 rounded-lg border border-line bg-panel px-3 py-2 text-xs text-ink-soft">
          {unapplicable} suggestion{unapplicable === 1 ? "" : "s"} cannot be applied to the
          resume as it stands. They are shown below with the reason, rather than dropped.
        </p>
      )}

      <ErrorNote message={error} onDismiss={() => setError("")} />

      {items.length === 0 ? (
        <Empty title="Nothing to review in this gate." />
      ) : (
        <ul className="space-y-2">
          {items.map((item) => (
            <li
              key={item.id}
              className={`rounded-lg border bg-panel p-3 ${
                item.selectable ? "border-line" : "border-bad/30 opacity-70"
              }`}
            >
              <label className="flex cursor-pointer items-start gap-3">
                <input
                  type="checkbox"
                  className="mt-0.5 h-4 w-4 shrink-0 accent-[var(--color-accent)]"
                  checked={selected.has(item.id)}
                  disabled={!item.selectable}
                  onChange={() => toggle(item.id)}
                />
                <div className="min-w-0 flex-1">{item.body}</div>
              </label>
            </li>
          ))}
        </ul>
      )}

      {(approval.payload?.mining_questions?.length ?? 0) > 0 && (
        <details className="mt-3 rounded-lg border border-line bg-panel px-3 py-2">
          <summary className="cursor-pointer text-xs font-medium">
            {approval.payload.mining_questions!.length} thing
            {approval.payload.mining_questions!.length === 1 ? "" : "s"} the agents could not
            work out
          </summary>
          <ul className="mt-2 space-y-1">
            {approval.payload.mining_questions!.map((question, index) => (
              <li key={index} className="text-[11px] leading-relaxed text-ink-soft">
                • {question}
              </li>
            ))}
          </ul>
          <p className="mt-2 text-[11px] leading-relaxed text-ink-soft/75">
            Answering these in the Chat tab gives the next run harder evidence to work from.
            Nothing here is guessed on your behalf.
          </p>
        </details>
      )}

      <div className="mt-3 space-y-2">
        <textarea
          value={note}
          onChange={(event) => setNote(event.target.value)}
          rows={2}
          placeholder="Anything the agents should know about this decision (optional)"
          className="w-full rounded-lg border border-line bg-panel px-3 py-2 text-xs
            placeholder:text-ink-soft/60 focus:border-accent focus:outline-none"
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="good"
            disabled={busy || selected.size === 0}
            onClick={() => decide("approved")}
            title={selected.size === 0 ? "Select at least one item to approve" : undefined}
          >
            Approve {selected.size > 0 && `(${selected.size})`}
          </Button>
          <Button variant="danger" disabled={busy} onClick={() => decide("rejected")}>
            Reject all
          </Button>
          <span className="text-xs text-ink-soft">
            Nothing is written or sent until you approve.
          </span>
        </div>
      </div>
    </div>
  );
}

interface GateItem {
  id: string;
  selectable: boolean;
  body: React.ReactNode;
}

function itemsOf(approval: Approval): GateItem[] {
  const payload = approval.payload ?? {};
  if (payload.suggestions?.length) {
    return payload.suggestions.map((suggestion) => ({
      id: suggestion.id,
      selectable: suggestion.applicable !== false,
      body: <SuggestionDiff suggestion={suggestion} />,
    }));
  }
  if (payload.jobs?.length) {
    return payload.jobs.map((job) => ({
      id: job.id,
      selectable: true,
      body: <JobReview job={job} />,
    }));
  }
  if (payload.applications?.length) {
    return payload.applications.map((application) => ({
      id: application.id,
      selectable: application.route === "auto_form",
      body: <ApplicationReview application={application} />,
    }));
  }
  return [];
}

function SuggestionDiff({ suggestion }: { suggestion: Suggestion }) {
  const kindTone = suggestion.kind === "remove" ? "bad" : suggestion.kind === "add" ? "good" : "accent";
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={kindTone}>{suggestion.kind}</Badge>
        <code className="text-[11px] text-ink-soft">{suggestion.path}</code>
        {suggestion.confidence > 0 && (
          <Badge>{Math.round(suggestion.confidence * 100)}% confident</Badge>
        )}
        {suggestion.applicable === false && (
          <Badge tone="bad">cannot apply: {suggestion.problem}</Badge>
        )}
      </div>

      {suggestion.before_text && (
        <p className="rounded border-l-2 border-bad/50 bg-bad/5 px-2.5 py-1.5 text-xs leading-relaxed">
          <span className="mr-1.5 select-none text-bad/70">−</span>
          <span className="text-ink-soft line-through decoration-bad/40">
            {suggestion.before_text}
          </span>
        </p>
      )}
      {suggestion.after_text && (
        <p className="rounded border-l-2 border-good/50 bg-good/5 px-2.5 py-1.5 text-xs leading-relaxed">
          <span className="mr-1.5 select-none text-good/70">+</span>
          {suggestion.after_text}
        </p>
      )}

      {suggestion.rationale && (
        <p className="text-xs leading-relaxed text-ink-soft">{suggestion.rationale}</p>
      )}

      {/* Evidence is not decoration. A suggestion with none is refused before
          it reaches the resume, so showing the source is how the user checks
          the claim is theirs. */}
      {suggestion.evidence?.length > 0 && (
        <details className="text-xs">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            Evidence ({suggestion.evidence.length})
          </summary>
          <ul className="mt-1.5 space-y-1 border-l border-line pl-3">
            {suggestion.evidence.map((item, index) => (
              <li key={index} className="text-ink-soft">
                <Badge>{item.source}</Badge>{" "}
                <span className="text-[11px]">{item.reference}</span>
                {item.quote && (
                  <blockquote className="mt-0.5 text-[11px] italic opacity-80">
                    “{item.quote}”
                  </blockquote>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function JobReview({ job }: { job: ApprovalJob }) {
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{job.title}</span>
        <span className="text-xs text-ink-soft">{job.company}</span>
        <Likelihood value={job.interview_likelihood} />
        {job.verdict && <Badge>{job.verdict}</Badge>}
        {job.route && <Badge tone={job.route === "auto_form" ? "good" : "warn"}>{job.route}</Badge>}
      </div>
      {job.location && <p className="text-xs text-ink-soft">{job.location}</p>}
      {job.reasoning && <p className="text-xs leading-relaxed">{job.reasoning}</p>}
      {job.critic_notes && (
        <p className="rounded bg-accent-soft px-2 py-1 text-[11px] leading-relaxed text-ink-soft">
          <strong className="font-medium">Second opinion:</strong> {job.critic_notes}
        </p>
      )}
      {job.red_flags && job.red_flags.length > 0 && (
        <ul className="list-inside list-disc text-[11px] text-bad">
          {job.red_flags.map((flag, index) => (
            <li key={index}>{flag}</li>
          ))}
        </ul>
      )}
      {job.url && (
        <a
          href={job.url}
          target="_blank"
          rel="noreferrer noopener"
          className="inline-block text-[11px] text-accent hover:underline"
        >
          View the posting ↗
        </a>
      )}
    </div>
  );
}

function ApplicationReview({ application }: { application: PreparedApplication }) {
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{application.title}</span>
        <span className="text-xs text-ink-soft">{application.company}</span>
        <Badge tone={application.route === "auto_form" ? "good" : "warn"}>
          {application.route === "auto_form"
            ? "ready to submit"
            : application.route === "manual_handoff"
              ? "apply by hand"
              : "blocked"}
        </Badge>
        {application.fields_filled !== undefined && (
          <Badge>{application.fields_filled} fields filled</Badge>
        )}
      </div>

      {application.blocked_reason && (
        <p className="text-xs leading-relaxed text-warn">{application.blocked_reason}</p>
      )}

      {application.open_questions && application.open_questions.length > 0 && (
        <div className="rounded border border-warn/30 bg-warn/5 px-2.5 py-1.5">
          <p className="text-[11px] font-medium text-warn">
            Needs your answer before this can be sent:
          </p>
          <ul className="mt-1 space-y-0.5">
            {application.open_questions.map((item, index) => (
              <li key={index} className="text-[11px] text-ink-soft">
                • {item.question}
                {item.why && <span className="opacity-70"> — {item.why}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {application.rejected_fields && application.rejected_fields.length > 0 && (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            {application.rejected_fields.length} field(s) deliberately left alone
          </summary>
          <ul className="mt-1 space-y-0.5 border-l border-line pl-3 text-ink-soft">
            {application.rejected_fields.map((item, index) => (
              <li key={index}>
                <strong className="font-medium">{item.label || "(unlabelled)"}</strong> —{" "}
                {item.reason}
              </li>
            ))}
          </ul>
        </details>
      )}

      <div className="flex flex-wrap gap-3">
        {application.screenshot_key && (
          <a
            href={api.fileUrl(application.screenshot_key)}
            target="_blank"
            rel="noreferrer noopener"
            className="text-[11px] text-accent hover:underline"
          >
            See the filled form ↗
          </a>
        )}
        {application.apply_url && (
          <a
            href={application.apply_url}
            target="_blank"
            rel="noreferrer noopener"
            className="text-[11px] text-accent hover:underline"
          >
            Open the application page ↗
          </a>
        )}
      </div>
    </div>
  );
}
