"use client";

import type { ReactNode } from "react";

export function Panel({
  title,
  subtitle,
  actions,
  children,
  className = "",
}: {
  title?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section
      className={`rounded-xl border border-line bg-panel shadow-sm ${className}`}
    >
      {(title || actions) && (
        <header className="flex items-start justify-between gap-4 border-b border-line px-5 py-3.5">
          <div className="min-w-0">
            {title && <h2 className="text-sm font-semibold tracking-tight">{title}</h2>}
            {subtitle && (
              <p className="mt-0.5 text-xs leading-relaxed text-ink-soft">{subtitle}</p>
            )}
          </div>
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className="px-5 py-4">{children}</div>
    </section>
  );
}

type ButtonVariant = "primary" | "ghost" | "danger" | "good";

export function Button({
  children,
  onClick,
  disabled,
  variant = "ghost",
  type = "button",
  title,
  className = "",
}: {
  children: ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  variant?: ButtonVariant;
  type?: "button" | "submit";
  title?: string;
  className?: string;
}) {
  const styles: Record<ButtonVariant, string> = {
    primary: "bg-accent text-white hover:opacity-90",
    good: "bg-good text-white hover:opacity-90",
    danger: "border border-bad/40 text-bad hover:bg-bad/10",
    ghost: "border border-line hover:bg-accent-soft",
  };
  return (
    <button
      type={type}
      title={title}
      onClick={onClick}
      disabled={disabled}
      className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium
        transition disabled:cursor-not-allowed disabled:opacity-45 ${styles[variant]} ${className}`}
    >
      {children}
    </button>
  );
}

export function Badge({
  children,
  tone = "neutral",
}: {
  children: ReactNode;
  tone?: "neutral" | "good" | "warn" | "bad" | "accent";
}) {
  const tones = {
    neutral: "bg-line/50 text-ink-soft",
    good: "bg-good/15 text-good",
    warn: "bg-warn/15 text-warn",
    bad: "bg-bad/15 text-bad",
    accent: "bg-accent-soft text-accent",
  };
  return (
    <span
      className={`inline-flex items-center rounded-md px-1.5 py-0.5 text-[11px] font-medium ${tones[tone]}`}
    >
      {children}
    </span>
  );
}

export function Empty({ title, hint }: { title: string; hint?: ReactNode }) {
  return (
    <div className="rounded-lg border border-dashed border-line px-4 py-8 text-center">
      <p className="text-sm text-ink-soft">{title}</p>
      {hint && <p className="mx-auto mt-1.5 max-w-md text-xs text-ink-soft/80">{hint}</p>}
    </div>
  );
}

export function Progress({ value }: { value: number }) {
  const clamped = Math.max(0, Math.min(1, value));
  return (
    <div
      className="h-1 w-full overflow-hidden rounded-full bg-line"
      role="progressbar"
      aria-valuenow={Math.round(clamped * 100)}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <div
        className="h-full rounded-full bg-accent transition-[width] duration-500"
        style={{ width: `${clamped * 100}%` }}
      />
    </div>
  );
}

/** A likelihood is a probability, not a grade. Colour it honestly. */
export function Likelihood({ value }: { value: number | null | undefined }) {
  if (value === null || value === undefined) return <Badge>unscored</Badge>;
  const tone = value >= 55 ? "good" : value >= 30 ? "warn" : "bad";
  return (
    <Badge tone={tone}>
      {Math.round(value)}% interview
    </Badge>
  );
}

export function ErrorNote({ message, onDismiss }: { message: string; onDismiss?: () => void }) {
  if (!message) return null;
  return (
    <div className="mb-3 flex items-start justify-between gap-3 rounded-lg border border-bad/30 bg-bad/10 px-3 py-2">
      <p className="text-xs leading-relaxed text-bad">{message}</p>
      {onDismiss && (
        <button
          onClick={onDismiss}
          className="shrink-0 text-xs text-bad/70 hover:text-bad"
          aria-label="Dismiss"
        >
          ✕
        </button>
      )}
    </div>
  );
}
