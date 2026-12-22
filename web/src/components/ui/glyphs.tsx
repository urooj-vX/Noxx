import type { ProofState, StageStatus } from "@/lib/domain/model";

/**
 * Status glyphs: every state has its own shape, so status never depends on colour alone.
 */
const STAGE_COLOR: Record<StageStatus, string> = {
  completed: "var(--ok)",
  running: "var(--accent)",
  pending: "var(--neutral)",
  interrupted: "var(--halt)",
  blocked: "var(--warn)",
  failed: "var(--bad)",
  skipped: "var(--neutral)",
};

export const STAGE_LABEL: Record<StageStatus, string> = {
  completed: "Completed",
  running: "Running",
  pending: "Pending",
  interrupted: "Interrupted",
  blocked: "Blocked",
  failed: "Failed",
  skipped: "Skipped",
};

export function StageGlyph({ status, size = 14 }: { status: StageStatus; size?: number }) {
  const c = STAGE_COLOR[status];
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" aria-hidden="true" className="shrink-0" fill="none">
      {status === "completed" && (
        <>
          <circle cx="8" cy="8" r="7" fill={c} />
          <path d="M5 8.3l2 2 4-4.4" stroke="var(--canvas)" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
        </>
      )}
      {status === "running" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.4" opacity="0.5" />
          <circle cx="8" cy="8" r="3" fill={c} />
        </>
      )}
      {status === "pending" && <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.3" strokeDasharray="1.6 2.2" strokeLinecap="round" />}
      {status === "interrupted" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.4" />
          <rect x="5.6" y="5" width="1.7" height="6" rx="0.5" fill={c} />
          <rect x="8.7" y="5" width="1.7" height="6" rx="0.5" fill={c} />
        </>
      )}
      {status === "blocked" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.5" />
          <rect x="4.6" y="7.15" width="6.8" height="1.7" rx="0.6" fill={c} />
        </>
      )}
      {status === "failed" && (
        <>
          <circle cx="8" cy="8" r="7" fill={c} />
          <path d="M5.6 5.6l4.8 4.8M10.4 5.6l-4.8 4.8" stroke="var(--canvas)" strokeWidth="1.6" strokeLinecap="round" />
        </>
      )}
      {status === "skipped" && (
        <>
          <circle cx="8" cy="8" r="6.3" stroke={c} strokeWidth="1.3" strokeDasharray="2.4 2" opacity="0.8" />
          <path d="M4.2 11.8l7.6-7.6" stroke={c} strokeWidth="1.3" strokeLinecap="round" opacity="0.8" />
        </>
      )}
    </svg>
  );
}

const PROOF_COLOR: Record<ProofState, string> = { verified: "var(--ok)", failed: "var(--bad)", incomplete: "var(--warn)", not_evaluated: "var(--neutral)" };
export const PROOF_LABEL: Record<ProofState, string> = { verified: "Verified", failed: "Failed", incomplete: "Incomplete", not_evaluated: "Not evaluated" };

export function ProofGlyph({ state, size = 16 }: { state: ProofState; size?: number }) {
  const c = PROOF_COLOR[state];
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" aria-hidden="true" className="shrink-0">
      {state === "verified" && (
        <>
          <circle cx="8" cy="8" r="7" fill={c} />
          <path d="M4.8 8.3l2.2 2.2 4.2-4.6" stroke="var(--canvas)" strokeWidth="1.8" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        </>
      )}
      {state === "failed" && (
        <>
          <circle cx="8" cy="8" r="7" fill={c} />
          <path d="M5.5 5.5l5 5M10.5 5.5l-5 5" stroke="var(--canvas)" strokeWidth="1.7" strokeLinecap="round" />
        </>
      )}
      {state === "incomplete" && (
        <>
          <circle cx="8" cy="8" r="6.25" fill="none" stroke={c} strokeWidth="1.5" />
          <path d="M8 1.75a6.25 6.25 0 010 12.5z" fill={c} />
        </>
      )}
      {state === "not_evaluated" && <circle cx="8" cy="8" r="6.25" fill="none" stroke={c} strokeWidth="1.3" strokeDasharray="2.2 2.2" />}
    </svg>
  );
}
