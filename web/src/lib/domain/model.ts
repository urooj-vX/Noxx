/**
 * Noxx frontend domain model. Every value is derived from a backend artifact named in
 * docs/FRONTEND_HANDOFF.md; `null` always means "not recorded", never zero or false.
 */

export type SourceId = "live" | "demo";
export const STAGES = ["triage", "reproduce", "repair", "verify"] as const;
export type StageName = (typeof STAGES)[number];

export type StageStatus = "pending" | "running" | "completed" | "interrupted" | "blocked" | "failed" | "skipped";

/** What kind of repair produced the candidate. Never collapse fixture into "AI". */
export type InferenceClass = "real" | "fixture" | "none" | "unknown";

export type SealState = "verified" | "mismatch" | "unsealed" | "unreadable" | "redacted" | "absent";

export type ProductOutcome = "reproduced and fixed" | "reproduced only" | "couldn't reproduce";

export type RunStatus =
  | "running" // driver started, no end recorded, recent activity (live only)
  | "stale" // live: no end recorded and no activity for a long time
  | "completed"
  | "interrupted" // driver_interrupted recorded
  | "unterminated" // recorded evidence ends without a driver_finished event
  | "empty";

export interface Checkpoint {
  stage: StageName;
  completedAt: number;
  recordSha256: string | null;
  prevRecordSha256: string | null;
  chainOk: boolean;
  seal: SealState;
}

export interface StageView {
  name: StageName;
  status: StageStatus;
  /** One-line, evidence-derived explanation of the status. */
  note: string;
  checkpoint: Checkpoint | null;
  startedAt: number | null;
  durationS: number | null;
  /** When resumed after a crash, the checkpoint was reused rather than re-executed. */
  reusedAfterRestart: boolean;
  vmRuns: string[];
}

export interface AttemptView {
  attempt: number;
  startedAt: number | null;
  finishedAt: number | null;
  status: string | null; // completed | interrupted | provider_rate_limited | request_budget_exhausted | ...
  uncertain: boolean; // started, never finished
  requestsSent: number | null;
  replayAuthorized: { by: string; reason: string; at: number | null } | null;
}

export type ProofState = "verified" | "failed" | "incomplete" | "not_evaluated";

export interface ProofItem {
  key: string;
  title: string;
  state: ProofState;
  detail: string;
  source: string; // artifact and field path the claim is read from
  facts: { label: string; value: string; mono?: boolean }[];
}

export interface SonarGateView {
  status: "OK" | "FAILED" | "INCOMPLETE" | "ERROR" | "NOT_EVALUATED" | string;
  candidate: string | null;
  boundToCandidate: boolean;
  analysisId: string | null;
  ceTaskId: string | null;
  projectKey: string | null;
  baseline: { analysisId: string | null; revision: string | null; status: string | null } | null;
  conditions: { metric: string; status: string; actual: string | null; comparator: string | null; threshold: string | null }[];
  reason: string | null;
}

export interface ProviderUsage {
  provider: string | null;
  mode: string | null;
  model: string | null;
  requests: number | null;
  statuses: number[];
  reportedCostUsd: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  consecutive429: number | null;
}

export interface IssueView {
  id: number;
  title: string | null;
  body: string | null;
  url: string | null;
  isGithub: boolean;
  sourceLabel: string; // "GitHub issue" | "Test fixture" | ...
  author: string | null;
  githubRepo: string | null;
  fetchedAt: string | null;
  baseline: string | null;
  upstream: string | null;
  candidate: string | null;
  reproducerPath: string | null;
  reproducerSha256: string | null;
  expectedFailure: string | null;
  testsCommand: string[] | null;
  disposition: "done" | "blocked" | "authorized_replay" | "pending" | "not_eligible";
  outcome: string | null; // backend outcome code
  productOutcome: ProductOutcome | null;
  reason: string | null;
  failedGates: string[];
  inference: InferenceClass;
  providerMode: string | null;
  stages: StageView[];
  attempts: AttemptView[];
  budget: { max: number | null; used: number | null };
  proof: ProofItem[];
  sonar: SonarGateView | null;
  provider: ProviderUsage | null;
  baselineOutput: { rc: number | null; tail: string | null; category: string | null; matched: boolean | null } | null;
  candidateOutput: { reproRc: number | null; reproTail: string | null; testsRc: number | null; testsTail: string | null } | null;
  changedFiles: { path: string; beforeSha256: string | null; afterSha256: string | null }[];
  tirionClaim: { text: string | null; status: string | null; tools: string[] } | null;
  dispatches: { kind: string; omegaRunId: string | null; t: string | null }[];
  lastActivity: number | null;
  notEligibleReason: string | null;
  /** Sealed records that failed verification or could not be read; excluded from every claim. */
  excludedRecords: string[];
}

export type EventCategory = "agent" | "system" | "verification" | "recovery" | "provider" | "watch";

export interface TimelineItem {
  id: string;
  t: number;
  ts: string;
  kind: string; // backend event name, or checkpoint:<stage> / attempt_started / attempt_finished
  category: EventCategory;
  title: string;
  detail: string | null;
  issue: number | null;
  stage: StageName | null;
  derived: boolean; // true when taken from a sealed record rather than events.jsonl
  source: string;
  severity: "info" | "success" | "warning" | "danger";
}

export interface AttentionItem {
  id: string;
  actionable: boolean;
  title: string;
  detail: string;
  issue: number | null;
  /** The exact CLI an operator would run; the UI never runs it. */
  command: string | null;
  /** Structured form of an operator action, when one exists (used by execution control). */
  action?: { kind: "authorize-replay"; issue: number; attempt: number };
  source: string;
}

export interface IntegrityProblem {
  path: string;
  problem: string;
}

export interface RunView {
  source: SourceId;
  id: string;
  label: string | null; // bundle label (demo) or null
  queueId: string | null;
  mode: "queue" | "watch";
  repo: { label: string; kind: "github" | "fixture" | "unknown"; url: string | null };
  status: RunStatus;
  statusNote: string;
  inference: InferenceClass;
  providerMode: string | null;
  model: string | null;
  window: { first: number | null; last: number | null; generatedAt: string | null };
  durations: { elapsedS: number | null; idleS: number | null; downtimeS: number | null; activeS: number | null };
  driver: { starts: number; crashRecoveries: number; operatorRestarts: number; finished: boolean };
  issues: IssueView[];
  notEligible: { id: number; reason: string }[];
  timeline: TimelineItem[];
  attention: AttentionItem[];
  integrity: { verified: number; problems: IntegrityProblem[]; redacted: string[]; checked: number };
  watch: {
    label: string | null;
    durationS: number | null;
    deadline: string | null;
    polls: number | null;
    pollsFailed: number | null;
    rateLimited: number | null;
    finishedReason: string | null;
  } | null;
  report: { json: boolean; md: boolean };
  budget: { used: number; max: number } | null;
  providerRequests: number | null;
  reportedCostUsd: number | null;
  vmCleanupClean: boolean | null;
}

export interface RunListItem {
  source: SourceId;
  id: string;
  label: string | null;
  mode: "queue" | "watch";
  repoLabel: string;
  status: RunStatus;
  first: number | null;
  last: number | null;
  issues: number;
  fixed: number;
  inference: InferenceClass;
}
