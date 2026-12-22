import type { ReactNode } from "react";
import type { InferenceClass, ProductOutcome, RunStatus, SourceId } from "@/lib/domain/model";
import { StatusMark, type StatusKind } from "./status";

type Tone = "ok" | "warn" | "bad" | "halt" | "accent" | "neutral";
const TONE: Record<Tone, string> = {
  ok: "text-ok border-ok/30",
  warn: "text-warn border-warn/30",
  bad: "text-bad border-bad/35",
  halt: "text-halt border-halt/30",
  accent: "text-accent border-accent/35",
  neutral: "text-fg-2 border-line-strong",
};

/** A boxed label. Reserved for classifications (source, inference) and exceptional markers; statuses use StatusMark. */
export function Pill({ tone = "neutral", children, className = "", title }: { tone?: Tone; children: ReactNode; className?: string; title?: string }) {
  return (
    <span title={title} className={`inline-flex h-[22px] shrink-0 items-center gap-1.5 whitespace-nowrap rounded-[4px] border px-1.5 text-[11.5px] font-medium leading-none ${TONE[tone]} ${className}`}>
      {children}
    </span>
  );
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="inline-flex h-5 min-w-5 items-center justify-center rounded-[4px] border border-line-strong bg-s2 px-1 font-mono text-[11px] text-fg-2">{children}</kbd>;
}

export function Panel({ title, meta, actions, children, className = "", bodyClass = "" }: { title?: ReactNode; meta?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string; bodyClass?: string }) {
  return (
    <section className={`flex min-h-0 flex-col rounded-lg border border-line bg-s1 ${className}`}>
      {(title || actions) && (
        <header className="flex h-10 shrink-0 items-center gap-3 border-b border-line px-4">
          {title && <h2 className="text-[13px] font-medium text-fg">{title}</h2>}
          {meta && <span className="text-[12px] text-fg-3">{meta}</span>}
          <div className="ml-auto flex items-center gap-1">{actions}</div>
        </header>
      )}
      <div className={`min-h-0 flex-1 ${bodyClass}`}>{children}</div>
    </section>
  );
}

export function Field({ label, children, mono = false }: { label: ReactNode; children: ReactNode; mono?: boolean }) {
  return (
    <div className="flex min-w-0 items-baseline justify-between gap-4 py-1.5">
      <dt className="shrink-0 text-[12.5px] text-fg-3">{label}</dt>
      <dd className={`min-w-0 truncate text-right text-[13px] text-fg ${mono ? "font-mono tabular" : ""}`}>{children}</dd>
    </div>
  );
}

const INF: Record<InferenceClass, { text: string; title: string }> = {
  real: { text: "Model-driven repair", title: "A real model produced the candidate, through Noxx's restricted model gateway" },
  fixture: { text: "Fixture repair · not AI-generated", title: "A deterministic test fixture produced the candidate. No AI model was involved." },
  none: { text: "No inference performed", title: "No AI provider was configured, so no repair was attempted" },
  unknown: { text: "Inference not recorded", title: "The records do not say how the candidate was produced" },
};
/** Classification: how the candidate was produced. Always visible wherever a repair is shown. */
export function InferenceTag({ value }: { value: InferenceClass }) {
  const v = INF[value];
  return (
    <Pill tone={value === "real" ? "accent" : "neutral"} title={v.title}>
      <svg width="9" height="9" viewBox="0 0 10 10" aria-hidden className="shrink-0">
        {value === "real" ? <path d="M5 0.5l1.2 3.3L9.5 5 6.2 6.2 5 9.5 3.8 6.2 0.5 5l3.3-1.2z" fill="currentColor" /> : value === "fixture" ? <rect x="1.5" y="1.5" width="7" height="7" rx="1" fill="none" stroke="currentColor" strokeWidth="1.3" /> : <circle cx="5" cy="5" r="3.6" fill="none" stroke="currentColor" strokeWidth="1.2" strokeDasharray="1.6 1.4" />}
      </svg>
      {v.text}
    </Pill>
  );
}

const OUTCOME: Record<ProductOutcome, { kind: StatusKind; text: string; title: string }> = {
  "reproduced and fixed": { kind: "verified", text: "Reproduced and fixed", title: "The original failing test passes on the candidate, existing tests pass, and every required gate is met" },
  "reproduced only": { kind: "partial", text: "Reproduced only", title: "The defect was confirmed, but no fix has been verified" },
  "couldn't reproduce": { kind: "none", text: "Could not reproduce", title: "The reproducer did not fail on the baseline, so there was nothing to fix" },
};
/** Issue outcome (what happened to the defect). Distinct from run lifecycle. */
export function OutcomeTag({ value, size = "md", excluded = false }: { value: ProductOutcome | null; size?: "md" | "lg"; excluded?: boolean }) {
  const sz = size === "lg" ? "lg" : "md";
  if (excluded) return <StatusMark kind="failed" size={sz} strong title="A sealed record failed integrity verification, so no outcome is claimed">No claim · evidence failed checks</StatusMark>;
  if (!value) return <StatusMark kind="pending" size={sz} title="No outcome has been recorded for this issue">No outcome yet</StatusMark>;
  const v = OUTCOME[value];
  return <StatusMark kind={v.kind} size={sz} strong title={v.title}>{v.text}</StatusMark>;
}

const RUN: Record<RunStatus, { kind: StatusKind; text: string; title: string }> = {
  running: { kind: "running", text: "Running", title: "Noxx is running and recording events" },
  stale: { kind: "attention", text: "No recent activity", title: "No event for over 15 minutes and no recorded finish" },
  completed: { kind: "finished", text: "Run finished", title: "The run ended normally. This says nothing about whether any issue was fixed." },
  interrupted: { kind: "interrupted", text: "Interrupted", title: "Noxx stopped without recording a finish" },
  unterminated: { kind: "interrupted", text: "Recording ends unfinished", title: "The recording ends before Noxx finished" },
  empty: { kind: "pending", text: "No activity", title: "Nothing has been recorded yet" },
};
/** Run lifecycle (is the driver running, finished, interrupted). Never an outcome. */
export function RunStatusTag({ value }: { value: RunStatus }) {
  const v = RUN[value];
  return <StatusMark kind={v.kind} title={v.title}>{v.text}</StatusMark>;
}

/** Which data the page shows. "Live" is shown only when the workspace really reads a runs directory. */
export function SourceTag({ source, connected = true }: { source: SourceId; connected?: boolean }) {
  if (source === "live" && !connected) {
    return (
      <Pill tone="neutral" title="This workspace is not connected to a Noxx runtime">
        <span aria-hidden className="size-1.5 rounded-full border border-fg-3" />
        Workspace · not connected
      </Pill>
    );
  }
  return source === "live" ? (
    <Pill tone="accent" title="Reading state directories under NOXX_RUNS_DIR">
      <span aria-hidden className="size-1.5 rounded-full bg-accent" />
      Live
    </Pill>
  ) : (
    <Pill tone="neutral" title="Recorded Noxx runs bundled with the frontend, exported with local paths removed">
      <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden className="shrink-0"><rect x="0.8" y="1.8" width="8.4" height="6.4" rx="1" fill="none" stroke="currentColor" strokeWidth="1.1" /><path d="M4 3.6v2.8L6.4 5z" fill="currentColor" /></svg>
      Recorded · demo
    </Pill>
  );
}

export function EmptyState({ icon, title, children, actions }: { icon?: ReactNode; title: string; children?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center px-6 py-14 text-center">
      {icon && <div className="mb-4 text-fg-3">{icon}</div>}
      <h3 className="text-[15px] font-medium text-fg">{title}</h3>
      {children && <div className="mt-1.5 max-w-md text-[13px] leading-relaxed text-fg-2">{children}</div>}
      {actions && <div className="mt-5 flex flex-wrap items-center justify-center gap-2">{actions}</div>}
    </div>
  );
}

export function Button({ children, variant = "secondary", className = "", ...rest }: React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "secondary" | "ghost" }) {
  const v = variant === "primary" ? "bg-accent text-accent-ink hover:brightness-110 border-transparent" : variant === "ghost" ? "border-transparent text-fg-2 hover:bg-s2 hover:text-fg" : "border-line bg-s2 text-fg hover:bg-s3";
  return (
    <button {...rest} className={`inline-flex h-8 items-center gap-2 rounded-md border px-3 text-[13px] font-medium transition-[background,filter,color] disabled:cursor-not-allowed disabled:opacity-50 ${v} ${className}`}>
      {children}
    </button>
  );
}

/** Untrusted text (issue bodies, agent output) rendered as text with inline code spans only. No HTML. */
export function SafeText({ text, className = "" }: { text: string; className?: string }) {
  const parts = text.split(/(`[^`\n]{1,400}`)/g);
  return (
    <p className={`whitespace-pre-wrap break-words ${className}`}>
      {parts.map((p, i) =>
        p.startsWith("`") && p.endsWith("`") && p.length > 2 ? (
          <code key={i} className="rounded-[3px] border border-line bg-s2 px-1 py-px font-mono text-[0.88em] text-fg">
            {p.slice(1, -1)}
          </code>
        ) : (
          <span key={i}>{p}</span>
        ),
      )}
    </p>
  );
}

/** Progressive disclosure for technical detail. Native <details>: keyboard and screen-reader support with no script. */
export function Details({ summary = "Technical details", children, className = "", open = false }: { summary?: ReactNode; children: ReactNode; className?: string; open?: boolean }) {
  return (
    <details open={open} className={`group/details ${className}`}>
      <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-sm text-[12px] text-fg-3 transition-colors hover:text-fg [&::-webkit-details-marker]:hidden">
        <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden className="transition-transform group-open/details:rotate-90"><path d="M3.5 2l3 3-3 3" stroke="currentColor" strokeWidth="1.4" fill="none" strokeLinecap="round" strokeLinejoin="round" /></svg>
        {summary}
      </summary>
      <div className="mt-2">{children}</div>
    </details>
  );
}
