"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, API_BASE, ApiError } from "./api";
import type { Approval, Pipeline, Run, RunEvent, RunStatus } from "./types";

const TERMINAL: RunStatus[] = ["done", "failed", "cancelled"];

export interface RunState {
  run: Run | null;
  events: RunEvent[];
  approval: Approval | null;
  busy: boolean;
  error: string;
  start: (params?: Record<string, unknown>) => Promise<void>;
  stop: () => Promise<void>;
  refresh: () => Promise<void>;
  clearError: () => void;
}

/**
 * Drives one section's Start button.
 *
 * Progress arrives over SSE from the API, which tails the run_events table —
 * so the log survives a reload, a reconnect, and the API scaling across
 * replicas. The cursor is the last event id we saw, so reconnecting resumes
 * rather than replaying.
 */
export function useRun(pipeline: Pipeline): RunState {
  const [run, setRun] = useState<Run | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [approval, setApproval] = useState<Approval | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const sourceRef = useRef<EventSource | null>(null);
  const cursorRef = useRef(0);
  const runIdRef = useRef<string | null>(null);

  const closeStream = useCallback(() => {
    sourceRef.current?.close();
    sourceRef.current = null;
  }, []);

  const loadApproval = useCallback(async (runId: string) => {
    try {
      const detail = await api.run(runId);
      setRun(detail);
      setApproval(detail.pending_approval ?? null);
    } catch {
      /* the periodic refresh will pick it up */
    }
  }, []);

  const connect = useCallback(
    (runId: string) => {
      closeStream();
      runIdRef.current = runId;

      const source = new EventSource(
        `${API_BASE}/runs/${runId}/stream?after=${cursorRef.current}`,
        { withCredentials: true },
      );
      sourceRef.current = source;

      source.addEventListener("log", (raw) => {
        const event = JSON.parse((raw as MessageEvent).data) as RunEvent;
        cursorRef.current = Math.max(cursorRef.current, event.id);
        setEvents((previous) =>
          previous.some((item) => item.id === event.id) ? previous : [...previous, event],
        );
      });

      source.addEventListener("state", (raw) => {
        const state = JSON.parse((raw as MessageEvent).data) as Partial<Run>;
        setRun((previous) => (previous ? { ...previous, ...state } : previous));
      });

      // The run has parked at a gate and is waiting for the user.
      source.addEventListener("approval", () => {
        closeStream();
        void loadApproval(runId);
      });

      source.addEventListener("end", (raw) => {
        const state = JSON.parse((raw as MessageEvent).data) as Partial<Run>;
        setRun((previous) => (previous ? { ...previous, ...state } : previous));
        closeStream();
      });

      // A dropped connection is normal (idle proxies, a sleeping laptop).
      // Reconnect from the cursor unless the run is already finished.
      source.onerror = () => {
        closeStream();
        setRun((current) => {
          if (current && !TERMINAL.includes(current.status)) {
            window.setTimeout(() => {
              if (runIdRef.current === runId) connect(runId);
            }, 2000);
          }
          return current;
        });
      };
    },
    [closeStream, loadApproval],
  );

  const refresh = useCallback(async () => {
    try {
      const active = await api.activeRuns();
      const current = active[pipeline];
      if (current) {
        setRun(current);
        if (current.status === "awaiting_approval") {
          closeStream();
          await loadApproval(current.id);
        } else if (!TERMINAL.includes(current.status) && !sourceRef.current) {
          connect(current.id);
        }
      }
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : String(caught));
    }
  }, [pipeline, connect, closeStream, loadApproval]);

  const start = useCallback(
    async (params: Record<string, unknown> = {}) => {
      setBusy(true);
      setError("");
      try {
        const started = await api.startRun(pipeline, params);
        if (!started.already_running) {
          // A fresh run: clear the previous run's log rather than appending.
          cursorRef.current = 0;
          setEvents([]);
          setApproval(null);
        }
        setRun({
          id: started.run_id,
          pipeline,
          status: (started.status as RunStatus) ?? "queued",
          phase: started.phase ?? "",
          progress: 0,
        });
        connect(started.run_id);
      } catch (caught) {
        setError(caught instanceof ApiError ? caught.message : String(caught));
      } finally {
        setBusy(false);
      }
    },
    [pipeline, connect],
  );

  const stop = useCallback(async () => {
    if (!run) return;
    setBusy(true);
    try {
      // A cooperative stop: the run halts at its next checkpoint rather than
      // being killed, so nothing is left half-written.
      const result = await api.stopRun(run.id);
      setRun((previous) =>
        previous ? { ...previous, status: result.status as RunStatus } : previous,
      );
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  }, [run]);

  useEffect(() => {
    void refresh();
    return closeStream;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pipeline]);

  return {
    run,
    events,
    approval,
    busy,
    error,
    start,
    stop,
    refresh,
    clearError: () => setError(""),
  };
}
