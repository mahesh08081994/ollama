"use client";

import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { Preferences, Source } from "@/lib/types";
import { Badge, Button, Empty, ErrorNote, Panel } from "./ui";

const BLANK: Preferences = {
  titles: [],
  seniority: "",
  locations: [],
  remote_only: false,
  hybrid_ok: true,
  relocate_ok: false,
  min_salary: null,
  salary_currency: "",
  must_have_skills: [],
  nice_to_have_skills: [],
  exclude_keywords: [],
  exclude_companies: [],
  visa_status: "",
  needs_sponsorship: false,
  adzuna_country: "gb",
  notes: "",
};

export function SettingsPanel() {
  const [prefs, setPrefs] = useState<Preferences>(BLANK);
  const [sources, setSources] = useState<Source[]>([]);
  const [boards, setBoards] = useState<string[]>([]);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const [profile, sourceList] = await Promise.all([api.profile(), api.sources()]);
      if (profile.preferences) setPrefs({ ...BLANK, ...profile.preferences });
      setSources(sourceList.sources);
      setBoards(sourceList.company_boards);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    setBusy(true);
    setError("");
    try {
      await api.savePreferences(prefs);
      setSaved(true);
      window.setTimeout(() => setSaved(false), 2500);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  const set = <K extends keyof Preferences>(key: K, value: Preferences[K]) =>
    setPrefs((previous) => ({ ...previous, [key]: value }));

  return (
    <div className="space-y-4">
      <Panel
        title="What you are looking for"
        subtitle="This drives the free prefilter, so getting it right is what keeps the screening stage cheap."
        actions={
          <>
            {saved && <Badge tone="good">saved</Badge>}
            <Button variant="primary" onClick={() => void save()} disabled={busy}>
              {busy ? "Saving…" : "Save"}
            </Button>
          </>
        }
      >
        <ErrorNote message={error} onDismiss={() => setError("")} />

        <div className="grid gap-4 sm:grid-cols-2">
          <ListField
            label="Target titles"
            hint="The roles you want. A posting whose title is nothing like these is dropped before it costs anything."
            value={prefs.titles}
            onChange={(value) => set("titles", value)}
          />
          <TextField
            label="Seniority"
            hint="junior · mid · senior · staff · principal"
            value={prefs.seniority}
            onChange={(value) => set("seniority", value)}
          />
          <ListField
            label="Locations"
            hint="Cities you would work in. Add 'Remote' if that suits you."
            value={prefs.locations}
            onChange={(value) => set("locations", value)}
          />
          <div className="space-y-2">
            <Toggle
              label="Remote only"
              checked={prefs.remote_only}
              onChange={(value) => set("remote_only", value)}
            />
            <Toggle
              label="Hybrid is fine"
              checked={prefs.hybrid_ok}
              onChange={(value) => set("hybrid_ok", value)}
            />
            <Toggle
              label="Willing to relocate"
              checked={prefs.relocate_ok}
              onChange={(value) => set("relocate_ok", value)}
            />
            <Toggle
              label="I need visa sponsorship"
              checked={prefs.needs_sponsorship}
              onChange={(value) => set("needs_sponsorship", value)}
            />
          </div>
          <ListField
            label="Must have"
            hint="Skills a role has to involve. Their absence costs a posting most of its score."
            value={prefs.must_have_skills}
            onChange={(value) => set("must_have_skills", value)}
          />
          <ListField
            label="Nice to have"
            value={prefs.nice_to_have_skills}
            onChange={(value) => set("nice_to_have_skills", value)}
          />
          <div className="grid grid-cols-2 gap-2">
            <TextField
              label="Minimum salary"
              value={prefs.min_salary === null ? "" : String(prefs.min_salary)}
              onChange={(value) => set("min_salary", value.trim() ? Number(value) : null)}
              hint="Postings whose stated top is well below this are dropped."
            />
            <TextField
              label="Currency"
              value={prefs.salary_currency}
              onChange={(value) => set("salary_currency", value)}
            />
          </div>
          <ListField
            label="Exclude keywords"
            hint="A posting containing any of these is dropped outright."
            value={prefs.exclude_keywords}
            onChange={(value) => set("exclude_keywords", value)}
          />
          <ListField
            label="Exclude companies"
            value={prefs.exclude_companies}
            onChange={(value) => set("exclude_companies", value)}
          />
          <TextField
            label="Work authorisation"
            hint="For example: 'Indian citizen, needs UK sponsorship'. The screening agent weighs this, and a visa mismatch is usually fatal — better to know before you apply."
            value={prefs.visa_status}
            onChange={(value) => set("visa_status", value)}
          />
        </div>

        <div className="mt-4">
          <label className="text-xs font-medium">Anything else the agents should know</label>
          <textarea
            value={prefs.notes}
            onChange={(event) => set("notes", event.target.value)}
            rows={3}
            className="mt-1 w-full rounded-lg border border-line bg-panel px-3 py-2 text-xs
              focus:border-accent focus:outline-none"
            placeholder="Constraints, dealbreakers, the kind of team you want to join…"
          />
        </div>
      </Panel>

      <Panel
        title="Job sources"
        subtitle="Company boards need no credentials and are the most useful, because they are where an application can actually be submitted."
      >
        {boards.length > 0 && (
          <p className="mb-3 flex flex-wrap items-center gap-1.5 text-xs text-ink-soft">
            <span>Company boards:</span>
            {boards.map((board) => (
              <Badge key={board}>{board}</Badge>
            ))}
          </p>
        )}
        {sources.length === 0 ? (
          <Empty title="Could not read the source list." />
        ) : (
          <ul className="divide-y divide-line">
            {sources.map((source) => (
              <li key={source.name} className="flex items-start justify-between gap-3 py-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-medium">{source.label}</span>
                    <Badge tone={source.enabled ? "good" : "neutral"}>
                      {source.enabled ? "on" : "off"}
                    </Badge>
                  </div>
                  {(source.reason || source.notes) && (
                    <p className="mt-0.5 text-[11px] leading-relaxed text-ink-soft">
                      {source.reason || source.notes}
                    </p>
                  )}
                </div>
                {source.requires.length > 0 && (
                  <code className="shrink-0 text-[10px] text-ink-soft/70">
                    {source.requires.join(", ")}
                  </code>
                )}
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <AnswerBank />
    </div>
  );
}

/**
 * Answers to the questions application forms ask over and over.
 *
 * The form agent uses these instead of guessing, and where it has no answer
 * it raises an open question rather than inventing one.
 */
function AnswerBank() {
  const [answers, setAnswers] = useState<
    { question_key: string; question_text: string; answer: string }[]
  >([]);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const { answers: list } = await api.answers();
      setAnswers(list);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const add = async () => {
    if (!question.trim() || !answer.trim()) return;
    try {
      await api.saveAnswer(question.trim(), answer.trim(), question.trim());
      setQuestion("");
      setAnswer("");
      await load();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  };

  return (
    <Panel
      title="Answer bank"
      subtitle="Standard form answers, so the agent uses your words rather than guessing. When it has no answer, it asks you instead of making one up."
    >
      <ErrorNote message={error} onDismiss={() => setError("")} />

      {answers.length > 0 && (
        <ul className="mb-3 divide-y divide-line">
          {answers.map((item) => (
            <li key={item.question_key} className="flex items-start justify-between gap-3 py-2">
              <div className="min-w-0">
                <p className="text-xs font-medium">{item.question_text || item.question_key}</p>
                <p className="mt-0.5 whitespace-pre-wrap text-[11px] leading-relaxed text-ink-soft">
                  {item.answer}
                </p>
              </div>
              <button
                onClick={async () => {
                  await api.deleteAnswer(item.question_key);
                  await load();
                }}
                className="shrink-0 text-[11px] text-bad hover:underline"
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}

      <div className="space-y-2">
        <input
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          placeholder="Question, e.g. 'Why do you want to work here?'"
          className="w-full rounded-lg border border-line bg-panel px-3 py-2 text-xs
            focus:border-accent focus:outline-none"
        />
        <textarea
          value={answer}
          onChange={(event) => setAnswer(event.target.value)}
          rows={2}
          placeholder="Your answer, in your words."
          className="w-full rounded-lg border border-line bg-panel px-3 py-2 text-xs
            focus:border-accent focus:outline-none"
        />
        <Button variant="primary" onClick={() => void add()} disabled={!question || !answer}>
          Add answer
        </Button>
      </div>
    </Panel>
  );
}

function TextField({
  label,
  hint,
  value,
  onChange,
}: {
  label: string;
  hint?: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <div>
      <label className="text-xs font-medium">{label}</label>
      <input
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="mt-1 w-full rounded-lg border border-line bg-panel px-3 py-1.5 text-xs
          focus:border-accent focus:outline-none"
      />
      {hint && <p className="mt-1 text-[11px] leading-relaxed text-ink-soft/80">{hint}</p>}
    </div>
  );
}

function ListField({
  label,
  hint,
  value,
  onChange,
}: {
  label: string;
  hint?: string;
  value: string[];
  onChange: (value: string[]) => void;
}) {
  return (
    <div>
      <label className="text-xs font-medium">{label}</label>
      <input
        value={value.join(", ")}
        onChange={(event) =>
          onChange(
            event.target.value
              .split(",")
              .map((part) => part.trim())
              .filter(Boolean),
          )
        }
        placeholder="comma separated"
        className="mt-1 w-full rounded-lg border border-line bg-panel px-3 py-1.5 text-xs
          placeholder:text-ink-soft/50 focus:border-accent focus:outline-none"
      />
      {hint && <p className="mt-1 text-[11px] leading-relaxed text-ink-soft/80">{hint}</p>}
    </div>
  );
}

function Toggle({
  label,
  checked,
  onChange,
}: {
  label: string;
  checked: boolean;
  onChange: (value: boolean) => void;
}) {
  return (
    <label className="flex cursor-pointer items-center gap-2 text-xs">
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        className="h-3.5 w-3.5 accent-[var(--color-accent)]"
      />
      {label}
    </label>
  );
}
