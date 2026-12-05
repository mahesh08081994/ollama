"use client";

import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { RunEvent, RunStatus } from "@/lib/types";
import { Badge, Button, ErrorNote, Panel, Progress } from "./ui";

const STATUS_TONE: Record<RunStatus, "neutral" | "good" | "warn" | "bad" | "accent"> = {
  queued: "neutral",
  running: "accent",
  awaiting_approval: "warn",
  cancelling: "warn",
  done: "good",
  failed: "bad",
  cancelled: "neutral",
};

const STATUS_LABEL: Record<RunStatus, string> = {
  queued: "queued",
  running: "running",
  awaiting_approval: "waiting for you",
  cancelling: "stopping…",
  done: "done",
  failed: "failed",
  cancelled: "stopped",
};

export function RunSection({
  title,
  description,
  status,
  phase,
  progress,
  events,
  busy,
  error,
  onStart,
  onStop,
  onDismissError,
  startLabel = "Start",
  disabled,
  disabledReason,
  children,
}: {
  title: string;
  description: string;
  status: RunStatus | null;
  phase: string;
  progress: number;
  events: RunEvent[];
  busy: boolean;
  error: string;
  onStart: () => void;
  onStop: () => void;
  onDismissError: () => void;
  startLabel?: string;
  disabled?: boolean;
  disabledReason?: string;
  children?: ReactNode;
}) {
  const live = status === "running" || status === "queued";
  const stopping = status === "cancelling";

  return (
    <Panel
      title={
        <span className="flex items-center gap-2">
          {title}
          {status && <Badge tone={STATUS_TONE[status]}>{STATUS_LABEL[status]}</Badge>}
        </span>
      }
      subtitle={description}
      actions={
        <>
          {stopping ? (
            <Button disabled variant="danger">
              Stopping…
            </Button>
          ) : live ? (
            <Button onClick={onStop} disabled={busy} variant="danger">
              Stop
            </Button>
          ) : (
            <Button
              onClick={onStart}
              disabled={busy || disabled}
              variant="primary"
              title={disabled ? disabledReason : undefined}
            >
              {live ? "Running…" : startLabel}
            </Button>
          )}
        </>
      }
    >
      <ErrorNote message={error} onDismiss={onDismissError} />
      {disabled && disabledReason && !error && (
        <p className="mb-3 rounded-lg border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          {disabledReason}
        </p>
      )}

      {(live || stopping || phase) && (
        <div className="mb-3 space-y-1.5">
          <div className="flex items-center justify-between text-xs text-ink-soft">
            <span className="flex items-center gap-1.5">
              {(live || stopping) && (
                <span className="running-dot inline-block h-1.5 w-1.5 rounded-full bg-accent" />
              )}
              {phase || "working"}
            </span>
            <span>{Math.round((progress ?? 0) * 100)}%</span>
          </div>
          <Progress value={progress ?? 0} />
        </div>
      )}

      {events.length > 0 && <RunLog events={events} live={live || stopping} />}
      {children}
    </Panel>
  );
}

const LEVEL_STYLE: Record<string, string> = {
  info: "text-ink-soft",
  debug: "text-ink-soft/60",
  warn: "text-warn",
  error: "text-bad",
  result: "text-good font-medium",
};

export function RunLog({ events, live }: { events: RunEvent[]; live: boolean }) {
  const endRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const [pinned, setPinned] = useState(true);

  // Follow the tail, but stop fighting the user the moment they scroll up to
  // read something.
  useEffect(() => {
    if (pinned) endRef.current?.scrollIntoView({ block: "nearest" });
  }, [events, pinned]);

  return (
    <div
      ref={scrollRef}
      onScroll={(event) => {
        const el = event.currentTarget;
        setPinned(el.scrollHeight - el.scrollTop - el.clientHeight < 40);
      }}
      className="max-h-64 overflow-y-auto rounded-lg border border-line bg-surface px-3 py-2"
    >
      {events.map((event) => (
        <div key={event.id} className="log-line flex gap-2.5">
          <time className="shrink-0 tabular-nums text-ink-soft/50" dateTime={event.created_at}>
            {new Date(event.created_at).toLocaleTimeString([], {
              hour: "2-digit",
              minute: "2-digit",
              second: "2-digit",
            })}
          </time>
          <span className={LEVEL_STYLE[event.level] ?? "text-ink-soft"}>{event.message}</span>
        </div>
      ))}
      {live && !pinned && (
        <button
          onClick={() => {
            setPinned(true);
            endRef.current?.scrollIntoView({ block: "nearest" });
          }}
          className="log-line mt-1 text-accent hover:underline"
        >
          ↓ jump to latest
        </button>
      )}
      <div ref={endRef} />
    </div>
  );
}
