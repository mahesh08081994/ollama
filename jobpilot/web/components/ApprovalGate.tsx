"use client";

import { useMemo, useState } from "react";
import { api } from "@/lib/api";
import type {
  Approval,
  ScoredJob,
  OpenQuestion,
  PreparedApplication,
  Suggestion,
} from "@/lib/types";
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
  const initialIds = useMemo(() => {
    const anyFlagged = items.some((item) => item.preselected !== undefined);
    if (!anyFlagged) return applicableIds;
    return items
      .filter((item) => item.selectable && item.preselected)
      .map((item) => item.id);
  }, [items, applicableIds]);
  const [selected, setSelected] = useState<Set<string>>(new Set(initialIds));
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
  /** Ticked when the gate opens. Defaults to every selectable item; a
   *  shortlist of twenty screened roles sets it only on the recommended
   *  ones, so approving does not mean applying to all twenty. */
  preselected?: boolean;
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
  if (payload.scored?.length) {
    return payload.scored.map((job) => ({
      id: job.job_id,
      selectable: true,
      // Every screened role can be chosen; the ones the recruiter and the
      // critic both back start ticked, so the common case is one click.
      preselected: job.apply_recommended === true,
      body: <JobReview job={job} />,
    }));
  }
  if (payload.applications?.length) {
    return payload.applications.map((application) => ({
      id: application.application_id,
      // Only an application the pipeline parked as awaiting_approval can be
      // submitted. Ticking one that still needs an answer would promise
      // something the submit step then silently drops.
      selectable: application.status === "awaiting_approval",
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

function JobReview({ job }: { job: ScoredJob }) {
  const unmet = (job.requirements || []).filter(
    (item) => item.kind === "hard" && item.status !== "met",
  );
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{job.title}</span>
        <span className="text-xs text-ink-soft">{job.company}</span>
        <Likelihood value={job.interview_likelihood} />
        {job.verdict && <Badge>{job.verdict}</Badge>}
        {job.apply_recommended === false && <Badge tone="warn">not recommended</Badge>}
        {job.ats_vendor && job.ats_vendor !== "unknown" && (
          <Badge tone="good">{job.ats_vendor} form</Badge>
        )}
      </div>
      <p className="text-xs text-ink-soft">
        {job.location}
        {job.also_posted_in && job.also_posted_in.length > 0 && (
          <span className="opacity-70">
            {" "}
            · also in {job.also_posted_in.join(", ")}
          </span>
        )}
      </p>
      {job.reasoning && <p className="text-xs leading-relaxed">{job.reasoning}</p>}
      {job.critic_notes && (
        <p className="rounded bg-accent-soft px-2 py-1 text-[11px] leading-relaxed text-ink-soft">
          <strong className="font-medium">Second opinion:</strong> {job.critic_notes}
        </p>
      )}
      {typeof job.critic_adjustment === "number" && job.critic_adjustment !== 0 && (
        <p className="text-[10px] text-ink-soft/70">
          The critic moved this {job.critic_adjustment > 0 ? "up" : "down"} by{" "}
          {Math.abs(Math.round(job.critic_adjustment))} points from{" "}
          {/* Derived, not defaulted. The field is only present on a payload
              fresh from merge_assessment; job_scores has no column for it, so
              a reloaded shortlist arrives without it. `?? 0` printed "from
              0%" — a precise, confident, wrong number — where subtracting the
              adjustment from the final score gives the right one every time. */}
          {Math.round(
            job.interview_likelihood_before_critique ??
              (job.interview_likelihood ?? 0) - job.critic_adjustment,
          )}
          %.
        </p>
      )}

      {job.red_flags && job.red_flags.length > 0 && (
        <ul className="list-inside list-disc text-[11px] text-bad">
          {job.red_flags.map((flag, index) => (
            <li key={index}>{flag}</li>
          ))}
        </ul>
      )}

      {unmet.length > 0 && (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            {unmet.length} hard requirement(s) not fully met
          </summary>
          <ul className="mt-1 space-y-0.5 border-l border-line pl-3 text-ink-soft">
            {unmet.map((item, index) => (
              <li key={index}>
                {item.requirement}{" "}
                <span className="opacity-70">({item.status.replace(/_/g, " ")})</span>
              </li>
            ))}
          </ul>
        </details>
      )}

      {job.tailoring_advice && job.tailoring_advice.length > 0 && (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            How to make this application stronger
          </summary>
          <ul className="mt-1 list-inside list-disc space-y-0.5 pl-1 text-ink-soft">
            {job.tailoring_advice.map((item, index) => (
              <li key={index}>{item}</li>
            ))}
          </ul>
        </details>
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

const APPLICATION_TONE: Record<string, "good" | "warn" | "bad" | "accent"> = {
  awaiting_approval: "good",
  needs_input: "warn",
  manual_handoff: "warn",
  blocked: "bad",
  failed: "bad",
};

const APPLICATION_LABEL: Record<string, string> = {
  awaiting_approval: "ready to submit",
  needs_input: "needs your answer",
  manual_handoff: "apply by hand",
  blocked: "not worth sending",
  failed: "could not be prepared",
};

/** The screenshot of the form as the agent left it — the thing worth looking
 *  at before approving. Falls back to the empty form it first read. */
function filledShot(application: PreparedApplication): string | undefined {
  const artifacts = application.artifacts || [];
  return (
    artifacts.find((item) => item.kind === "screenshot_filled")?.key ||
    artifacts.find((item) => item.kind === "screenshot_form")?.key
  );
}

/** One unanswered question, answerable here.
 *
 *  Without this the questions were a dead end: the gate listed them, and the
 *  only way to act was to retype each one in Settings. The answer bank is
 *  what the form agent reads on the next run, so saving from here closes the
 *  loop — and the draft answer is already in the box when there is one.
 */
function OpenQuestionAnswer({ question }: { question: OpenQuestion }) {
  const text = question.question || question.label || "";
  const [answer, setAnswer] = useState(question.suggested_answer || "");
  const [state, setState] = useState<"idle" | "saving" | "saved" | "failed">("idle");

  const save = async () => {
    if (!answer.trim()) return;
    setState("saving");
    try {
      await api.saveAnswer(question.label || text, answer.trim(), text);
      setState("saved");
    } catch {
      setState("failed");
    }
  };

  return (
    <div className="space-y-1">
      <p className="text-[11px] text-ink-soft">
        • {text}
        {question.required && <span className="ml-1 text-warn">(required)</span>}
      </p>
      <div className="flex gap-1.5">
        {question.options && question.options.length > 0 ? (
          <select
            value={answer}
            onChange={(event) => {
              setAnswer(event.target.value);
              setState("idle");
            }}
            className="flex-1 rounded border border-line bg-surface px-2 py-1 text-[11px]"
          >
            <option value="">Choose…</option>
            {question.options.map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        ) : (
          <input
            value={answer}
            onChange={(event) => {
              setAnswer(event.target.value);
              setState("idle");
            }}
            placeholder="Your answer"
            className="flex-1 rounded border border-line bg-surface px-2 py-1 text-[11px]"
          />
        )}
        <Button
          variant="ghost"
          onClick={save}
          disabled={state === "saving" || !answer.trim()}
        >
          {state === "saved" ? "Saved" : state === "saving" ? "Saving…" : "Save"}
        </Button>
      </div>
      {state === "failed" && (
        <p className="text-[10px] text-bad">That did not save. Try again.</p>
      )}
    </div>
  );
}

function ApplicationReview({ application }: { application: PreparedApplication }) {
  const questions = application.open_questions || [];
  // The page's verdict decides what blocks; the planner's questions are
  // preparation and never hold up a form that is filled in.
  const blocking = questions.filter(
    (item) => item.required && item.kind !== "preparation",
  );
  const preparation = questions.filter(
    (item) => !item.required || item.kind === "preparation",
  );

  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{application.title}</span>
        <span className="text-xs text-ink-soft">{application.company}</span>
        <Badge tone={APPLICATION_TONE[application.status] ?? "warn"}>
          {APPLICATION_LABEL[application.status] ?? application.status}
        </Badge>
        {application.filled_count !== undefined && application.filled_count > 0 && (
          <Badge>
            {application.filled_count}
            {application.field_count ? ` of ${application.field_count}` : ""} field(s)
            filled
          </Badge>
        )}
      </div>

      {application.blocked_reason && (
        <p className="text-xs leading-relaxed text-warn">{application.blocked_reason}</p>
      )}

      {application.summary && (
        <p className="text-xs leading-relaxed text-ink-soft">{application.summary}</p>
      )}

      {blocking.length > 0 && (
        <div className="space-y-2 rounded border border-warn/30 bg-warn/5 px-2.5 py-2">
          <p className="text-[11px] font-medium text-warn">
            The form will not go until these are answered:
          </p>
          {blocking.map((item, index) => (
            <OpenQuestionAnswer key={index} question={item} />
          ))}
          <p className="text-[10px] text-ink-soft/70">
            Saved answers go to your answer bank, so the agent uses your words
            on the next run instead of asking again.
          </p>
        </div>
      )}

      {preparation.length > 0 && (
        <details className="rounded border border-line px-2.5 py-1.5 text-[11px]">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            {preparation.length} question(s) worth having an answer to
          </summary>
          <p className="mt-1 text-[10px] text-ink-soft/70">
            Not fields on this form — what an interviewer is likely to ask.
            Answering them here teaches the agent for next time.
          </p>
          <div className="mt-1.5 space-y-2">
            {preparation.map((item, index) => (
              <OpenQuestionAnswer key={index} question={item} />
            ))}
          </div>
        </details>
      )}

      {application.skipped && application.skipped.length > 0 && (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-ink-soft hover:text-accent">
            {application.skipped.length} field(s) deliberately left alone
          </summary>
          <ul className="mt-1 space-y-0.5 border-l border-line pl-3 text-ink-soft">
            {application.skipped.map((item, index) => (
              <li key={index}>
                <strong className="font-medium">
                  {item.label || item.selector || "(unlabelled)"}
                </strong>{" "}
                — {item.reason}
              </li>
            ))}
          </ul>
        </details>
      )}

      <div className="flex flex-wrap gap-3">
        {filledShot(application) && (
          <a
            href={api.fileUrl(filledShot(application)!)}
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
