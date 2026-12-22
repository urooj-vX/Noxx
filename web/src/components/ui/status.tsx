import type { ReactNode } from "react";

/**
 * The Noxx status language. A status is a glyph plus plain words, never a tinted pill.
 * Every kind has its own shape, so meaning never depends on colour alone:
 *   finished      check in a circle, neutral: a run ending says nothing about whether a fix worked
 *   verified      shield with check: a repair whose evidence was verified
 *   partial       half-filled circle: reproduced, not proven fixed
 *   interrupted   pause bars in a circle
 *   running       solid dot inside a ring
 *   attention     triangle with a bang
 *   failed        cross in a circle
 *   pending       dotted circle
 *   none          dashed circle cut by a slash: nothing to show (e.g. could not reproduce)
 */
export type StatusKind = "finished" | "verified" | "partial" | "interrupted" | "running" | "attention" | "failed" | "pending" | "none";

const COLOR: Record<StatusKind, string> = {
  finished: "var(--text-2)",
  verified: "var(--ok)",
  partial: "var(--warn)",
  interrupted: "var(--halt)",
  running: "var(--accent)",
  attention: "var(--warn)",
  failed: "var(--bad)",
  pending: "var(--neutral)",
  none: "var(--neutral)",
};

export function StatusGlyph({ kind, size = 14, className = "" }: { kind: StatusKind; size?: number; className?: string }) {
  const c = COLOR[kind];
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" aria-hidden="true" className={`shrink-0 ${className}`} fill="none">
      {kind === "finished" && (
        <>
          <circle cx="8" cy="8" r="6.4" stroke={c} strokeWidth="1.4" />
          <path d="M5.3 8.2l1.8 1.8 3.6-3.9" stroke={c} strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
        </>
      )}
      {kind === "verified" && (
        <>
          <path d="M8 1.4l5.4 2v4.2c0 3.3-2.3 5.8-5.4 7-3.1-1.2-5.4-3.7-5.4-7V3.4z" fill={c} />
          <path d="M5.4 8.1l1.8 1.8 3.5-3.8" stroke="var(--canvas)" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
        </>
      )}
      {kind === "partial" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.4" />
          <path d="M8 1.7a6.3 6.3 0 010 12.6z" fill={c} />
        </>
      )}
      {kind === "interrupted" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.4" />
          <rect x="5.6" y="5" width="1.7" height="6" rx="0.5" fill={c} />
          <rect x="8.7" y="5" width="1.7" height="6" rx="0.5" fill={c} />
        </>
      )}
      {kind === "running" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.4" opacity="0.5" />
          <circle cx="8" cy="8" r="3" fill={c} />
        </>
      )}
      {kind === "attention" && (
        <>
          <path d="M8 1.8l6.4 11.4H1.6z" fill={c} strokeLinejoin="round" stroke={c} strokeWidth="1" />
          <rect x="7.25" y="6" width="1.5" height="4" rx="0.6" fill="var(--canvas)" />
          <circle cx="8" cy="11.7" r="0.85" fill="var(--canvas)" />
        </>
      )}
      {kind === "failed" && (
        <>
          <circle cx="8" cy="8" r="7" fill={c} />
          <path d="M5.6 5.6l4.8 4.8M10.4 5.6l-4.8 4.8" stroke="var(--canvas)" strokeWidth="1.6" strokeLinecap="round" />
        </>
      )}
      {kind === "pending" && <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.3" strokeDasharray="1.6 2.2" strokeLinecap="round" />}
      {kind === "none" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.3" strokeDasharray="2.4 2" />
          <path d="M4.2 11.8l7.6-7.6" stroke={c} strokeWidth="1.3" strokeLinecap="round" />
        </>
      )}
    </svg>
  );
}

/** Glyph + words. Text stays neutral; only the glyph carries the semantic colour. */
export function StatusMark({ kind, children, title, size = "md", strong = false, className = "" }: { kind: StatusKind; children: ReactNode; title?: string; size?: "sm" | "md" | "lg"; strong?: boolean; className?: string }) {
  const text = size === "lg" ? "text-[14px] gap-2" : size === "sm" ? "text-[12px] gap-1.5" : "text-[12.5px] gap-1.5";
  return (
    <span title={title} className={`inline-flex shrink-0 items-center whitespace-nowrap leading-none ${text} ${strong ? "font-medium text-fg" : "text-fg-2"} ${className}`}>
      {kind === "running" ? <LiveDot size={size === "lg" ? 16 : 14} /> : <StatusGlyph kind={kind} size={size === "lg" ? 16 : 14} />}
      {children}
    </span>
  );
}

function LiveDot({ size }: { size: number }) {
  return (
    <span className="relative inline-flex shrink-0 items-center justify-center" style={{ width: size, height: size }} aria-hidden>
      <span className="absolute inline-flex size-full animate-ping rounded-full bg-accent opacity-30" />
      <StatusGlyph kind="running" size={size} />
    </span>
  );
}
