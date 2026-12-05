"use client";

import { useState } from "react";
import { ApplySection } from "@/components/ApplySection";
import { ChatPane } from "@/components/ChatPane";
import { DiscoverSection } from "@/components/DiscoverSection";
import { ResumeSection } from "@/components/ResumeSection";
import { SettingsPanel } from "@/components/SettingsPanel";
import { StatusHeader } from "@/components/StatusHeader";

const TABS = [
  { id: "discover", label: "Find jobs" },
  { id: "resume", label: "Resume" },
  { id: "apply", label: "Apply" },
  { id: "chat", label: "Chat" },
  { id: "settings", label: "Settings" },
] as const;

type TabId = (typeof TABS)[number]["id"];

export default function Home() {
  const [tab, setTab] = useState<TabId>("discover");

  return (
    <div className="min-h-screen">
      <StatusHeader />

      <nav className="sticky top-0 z-10 border-b border-line bg-panel/90 backdrop-blur">
        <div className="mx-auto flex max-w-6xl gap-1 overflow-x-auto px-5">
          {TABS.map((item) => (
            <button
              key={item.id}
              onClick={() => setTab(item.id)}
              aria-current={tab === item.id ? "page" : undefined}
              className={`-mb-px border-b-2 px-3 py-2.5 text-xs font-medium whitespace-nowrap transition
                ${
                  tab === item.id
                    ? "border-accent text-accent"
                    : "border-transparent text-ink-soft hover:text-ink"
                }`}
            >
              {item.label}
            </button>
          ))}
        </div>
      </nav>

      {/* Each section keeps its own run state, so switching tabs mid-run does
          not interrupt anything — the run lives on the server, and the log is
          re-read from the database when you come back. */}
      <main className="mx-auto max-w-6xl px-5 py-6">
        <div hidden={tab !== "discover"}>
          <DiscoverSection />
        </div>
        <div hidden={tab !== "resume"}>
          <ResumeSection />
        </div>
        <div hidden={tab !== "apply"}>
          <ApplySection />
        </div>
        <div hidden={tab !== "chat"}>
          <ChatPane />
        </div>
        <div hidden={tab !== "settings"}>
          <SettingsPanel />
        </div>
      </main>

      <footer className="mx-auto max-w-6xl px-5 pb-10 text-[11px] leading-relaxed text-ink-soft/70">
        Every score here is an estimate of how a recruiter would read your application — no system
        can promise an interview, and anything claiming otherwise is guessing. Nothing is written
        to your resume or sent to an employer without your approval.
      </footer>
    </div>
  );
}
