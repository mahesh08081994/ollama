"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, API_BASE } from "@/lib/api";
import type { ChatMessage, ChatThread } from "@/lib/types";
import { Badge, Button, Empty, ErrorNote, Panel } from "./ui";

/**
 * A Claude-style chat, inside the platform.
 *
 * Why this exists rather than reading claude.ai: no API exposes your
 * claude.ai conversations, and scraping them would breach Anthropic's terms
 * and put the account at risk. So the history the resume agents mine is the
 * history made here — plus whatever you import from the claude.ai data
 * export. Talking about your work in this pane is what teaches the resume
 * pipeline things your resume does not already say.
 */
export function ChatPane() {
  const [threads, setThreads] = useState<ChatThread[]>([]);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [partial, setPartial] = useState("");
  const [error, setError] = useState("");
  const [usage, setUsage] = useState<{ tokens_in: number; tokens_out: number } | null>(null);

  const endRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  const loadThreads = useCallback(async () => {
    try {
      const { threads: list } = await api.threads();
      setThreads(list);
      return list;
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
      return [];
    }
  }, []);

  const openThread = useCallback(async (id: string) => {
    setThreadId(id);
    setPartial("");
    try {
      const { messages: list } = await api.threadMessages(id);
      setMessages(list);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    void loadThreads();
  }, [loadThreads]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, partial]);

  const send = async () => {
    const message = draft.trim();
    if (!message || streaming) return;

    setDraft("");
    setError("");
    setUsage(null);
    setMessages((previous) => [
      ...previous,
      {
        id: `local-${Date.now()}`,
        role: "user",
        content: message,
        created_at: new Date().toISOString(),
      },
    ]);
    setStreaming(true);
    setPartial("");

    // POST + SSE, so EventSource is out; fetch streaming reads the same
    // event frames the run log uses.
    const controller = new AbortController();
    abortRef.current = controller;
    let text = "";
    let newThreadId = threadId;

    try {
      const response = await fetch(`${API_BASE}/chat/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: threadId, message, context: {} }),
        signal: controller.signal,
      });
      if (!response.ok || !response.body) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail?.detail ?? `Chat failed (${response.status})`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        // Frames are separated by a blank line; a partial frame stays in the
        // buffer until the rest of it arrives.
        const frames = buffer.split("\n\n");
        buffer = frames.pop() ?? "";

        for (const frame of frames) {
          let event = "message";
          const dataLines: string[] = [];
          for (const line of frame.split("\n")) {
            if (line.startsWith("event:")) event = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (dataLines.length === 0) continue;

          let payload: Record<string, unknown> = {};
          try {
            payload = JSON.parse(dataLines.join("\n"));
          } catch {
            continue;
          }

          if (event === "thread" && typeof payload.thread_id === "string") {
            newThreadId = payload.thread_id;
            setThreadId(payload.thread_id);
          } else if (event === "delta" && typeof payload.text === "string") {
            text += payload.text;
            setPartial(text);
          } else if (event === "usage") {
            setUsage({
              tokens_in: Number(payload.tokens_in ?? 0),
              tokens_out: Number(payload.tokens_out ?? 0),
            });
          } else if (event === "error") {
            throw new Error(String(payload.error ?? payload.detail ?? "chat failed"));
          }
        }
      }

      if (text.trim()) {
        setMessages((previous) => [
          ...previous,
          {
            id: `local-reply-${Date.now()}`,
            role: "assistant",
            content: text,
            created_at: new Date().toISOString(),
          },
        ]);
      }
      setPartial("");
      const list = await loadThreads();
      // A brand-new thread needs selecting so the next message continues it.
      if (newThreadId && !list.some((thread) => thread.id === newThreadId)) {
        setThreadId(newThreadId);
      }
    } catch (caught) {
      if ((caught as Error).name !== "AbortError") {
        setError(caught instanceof Error ? caught.message : String(caught));
        setPartial("");
      }
    } finally {
      setStreaming(false);
      abortRef.current = null;
    }
  };

  const newChat = () => {
    abortRef.current?.abort();
    setThreadId(null);
    setMessages([]);
    setPartial("");
    setError("");
  };

  return (
    <Panel
      title="Chat"
      subtitle="Talk about your work here, and the resume agents can use it as evidence. No API can read your claude.ai conversations, so this is the history they mine — along with anything you import from the claude.ai data export."
      actions={
        <>
          {streaming && (
            <Button variant="danger" onClick={() => abortRef.current?.abort()}>
              Stop
            </Button>
          )}
          <Button onClick={newChat}>New chat</Button>
        </>
      }
    >
      <ErrorNote message={error} onDismiss={() => setError("")} />

      <div className="grid gap-4 lg:grid-cols-[180px_1fr]">
        <aside className="order-2 lg:order-1">
          <p className="mb-1.5 text-[11px] font-medium uppercase tracking-wide text-ink-soft">
            Threads
          </p>
          {threads.length === 0 ? (
            <p className="text-xs text-ink-soft/70">No conversations yet.</p>
          ) : (
            <ul className="max-h-72 space-y-0.5 overflow-y-auto">
              {threads.map((thread) => (
                <li key={thread.id}>
                  <button
                    onClick={() => void openThread(thread.id)}
                    className={`w-full truncate rounded-md px-2 py-1.5 text-left text-xs transition
                      ${
                        thread.id === threadId
                          ? "bg-accent-soft font-medium text-accent"
                          : "hover:bg-line/40"
                      }`}
                    title={thread.title}
                  >
                    {thread.title}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </aside>

        <div className="order-1 min-w-0 lg:order-2">
          <div className="mb-3 max-h-[26rem] min-h-40 space-y-3 overflow-y-auto rounded-lg border border-line bg-surface p-3">
            {messages.length === 0 && !partial ? (
              <Empty
                title="Tell it about your work."
                hint="What you shipped, what you own, what you fixed — the specifics your resume leaves out. The resume pipeline reads this for evidence, and will only propose a change it can point at a source for."
              />
            ) : (
              <>
                {messages.map((message) => (
                  <Bubble key={message.id} role={message.role} content={message.content} />
                ))}
                {partial && <Bubble role="assistant" content={partial} pending />}
              </>
            )}
            <div ref={endRef} />
          </div>

          <form
            onSubmit={(event) => {
              event.preventDefault();
              void send();
            }}
            className="space-y-2"
          >
            <textarea
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  void send();
                }
              }}
              rows={3}
              placeholder="Ask about a job you matched, or tell it what you have been building…"
              className="w-full resize-y rounded-lg border border-line bg-panel px-3 py-2 text-sm
                placeholder:text-ink-soft/60 focus:border-accent focus:outline-none"
            />
            <div className="flex items-center justify-between gap-3">
              <span className="text-[11px] text-ink-soft/70">
                Enter to send, Shift+Enter for a new line.
              </span>
              <div className="flex items-center gap-2">
                {usage && (
                  <Badge>
                    {usage.tokens_in.toLocaleString()} in / {usage.tokens_out.toLocaleString()} out
                  </Badge>
                )}
                <Button type="submit" variant="primary" disabled={streaming || !draft.trim()}>
                  {streaming ? "Thinking…" : "Send"}
                </Button>
              </div>
            </div>
          </form>
        </div>
      </div>
    </Panel>
  );
}

function Bubble({
  role,
  content,
  pending,
}: {
  role: "user" | "assistant";
  content: string;
  pending?: boolean;
}) {
  const mine = role === "user";
  return (
    <div className={`flex ${mine ? "justify-end" : "justify-start"}`}>
      <div
        className={`max-w-[85%] whitespace-pre-wrap rounded-xl px-3 py-2 text-sm leading-relaxed
          ${mine ? "bg-accent text-white" : "border border-line bg-panel"}`}
      >
        {content}
        {pending && <span className="ml-0.5 inline-block animate-pulse">▍</span>}
      </div>
    </div>
  );
}
