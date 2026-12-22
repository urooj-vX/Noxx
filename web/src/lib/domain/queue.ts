import type { AttentionItem, InferenceClass, IssueView, ProductOutcome, RunView, StageStatus } from "./model";

export interface QueueRow {
  key: string;
  run: string;
  runLabel: string | null;
  repo: string;
  id: number;
  title: string | null;
  url: string | null;
  sourceLabel: string;
  eligible: boolean;
  eligibility: string;
  stages: StageStatus[];
  disposition: IssueView["disposition"];
  outcome: ProductOutcome | null;
  outcomeCode: string | null;
  reason: string | null;
  lastActivity: number | null;
  proofVerified: number;
  proofTotal: number;
  inference: InferenceClass;
  baseline: string | null;
  candidate: string | null;
  body: string | null;
  attention: AttentionItem[];
}

export function queueRows(run: RunView): QueueRow[] {
  const rows: QueueRow[] = run.issues.map((i) => ({
    key: `${run.id}#${i.id}`,
    run: run.id,
    runLabel: run.label,
    repo: run.repo.label,
    id: i.id,
    title: i.title,
    url: i.isGithub ? i.url : null,
    sourceLabel: i.sourceLabel,
    eligible: true,
    eligibility: i.reproducerPath ? "Reproducer supplied" : "Eligible",
    stages: i.stages.map((s) => s.status),
    disposition: i.disposition,
    outcome: i.productOutcome,
    outcomeCode: i.outcome,
    reason: i.reason,
    lastActivity: i.lastActivity,
    proofVerified: i.proof.filter((p) => p.state === "verified").length,
    proofTotal: i.proof.length,
    inference: i.inference,
    baseline: i.baseline,
    candidate: i.candidate,
    body: i.body,
    attention: run.attention.filter((a) => a.issue === i.id),
  }));
  for (const ne of run.notEligible) {
    const ev = [...run.timeline].reverse().find((t) => t.kind === "issue_not_eligible" && t.issue === ne.id);
    rows.push({
      key: `${run.id}#${ne.id}`,
      run: run.id,
      runLabel: run.label,
      repo: run.repo.label,
      id: ne.id,
      title: null,
      url: null,
      sourceLabel: "Watch feed",
      eligible: false,
      eligibility: ne.reason,
      stages: [],
      disposition: "not_eligible",
      outcome: null,
      outcomeCode: null,
      reason: ne.reason,
      lastActivity: ev?.t ?? null,
      proofVerified: 0,
      proofTotal: 0,
      inference: "none",
      baseline: null,
      candidate: null,
      body: null,
      attention: run.attention.filter((a) => a.issue === ne.id),
    });
  }
  return rows;
}
