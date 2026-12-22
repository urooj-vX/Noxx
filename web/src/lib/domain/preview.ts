import type { CandidateFiles } from "@/lib/evidence/git-blobs";
import { diffLines, visibleMask, type DiffLine } from "@/lib/diff";
import type { InferenceClass, IssueView, RunView, StageName, StageStatus } from "@/lib/domain/model";

/**
 * A compact, serialisable slice of one recorded run, used by the home page product preview.
 * Every value comes from the run's evidence; nothing here is invented. Fields that were not
 * recorded stay null and the preview says so.
 */
export type PreviewStage = { name: StageName; status: StageStatus; note: string; at: number | null; hash: string | null; durationS: number | null };
export type PreviewData = {
  runId: string;
  source: "demo" | "live";
  repo: string;
  issueId: number;
  title: string;
  inference: InferenceClass;
  outcome: IssueView["productOutcome"];
  stages: PreviewStage[];
  baseline: string | null;
  candidate: string | null;
  reproducer: string | null;
  before: { rc: number | null; tail: string | null };
  after: { rc: number | null; tail: string | null; testsRc: number | null };
  diff: { path: string; verified: boolean; lines: DiffLine[]; added: number; removed: number } | null;
  gate: { status: string; bound: boolean; analysis: string | null; conditions: { metric: string; actual: string | null; ok: boolean }[] } | null;
  proof: { key: string; title: string; state: string }[];
};

const tail = (s: string | null | undefined, n: number) => (s ? s.trimEnd().split("\n").slice(-n).join("\n") : null);

export function previewFrom(run: RunView, files: CandidateFiles | null): PreviewData | null {
  const i = run.issues[0];
  if (!i) return null;
  const f = files?.files.find((x) => !x.binary && x.before.text != null && x.after.text != null) ?? null;
  let diff: PreviewData["diff"] = null;
  if (f) {
    const all = diffLines(f.before.text!, f.after.text!);
    if (all) {
      const mask = visibleMask(all, 2);
      const lines = all.filter((_, k) => mask[k]).slice(0, 16);
      diff = { path: f.path, verified: f.before.verified && f.after.verified, lines, added: all.filter((l) => l.kind === "add").length, removed: all.filter((l) => l.kind === "del").length };
    }
  }
  return {
    runId: run.id,
    source: run.source,
    repo: run.repo.label,
    issueId: i.id,
    title: i.title ?? "Untitled issue",
    inference: i.inference,
    outcome: i.productOutcome,
    stages: i.stages.map((s) => ({ name: s.name, status: s.status, note: s.note, at: s.checkpoint?.completedAt ?? null, hash: s.checkpoint?.recordSha256?.slice(0, 8) ?? null, durationS: s.durationS })),
    baseline: i.baseline?.slice(0, 7) ?? null,
    candidate: i.candidate?.slice(0, 7) ?? null,
    reproducer: i.reproducerPath,
    before: { rc: i.baselineOutput?.rc ?? null, tail: tail(i.baselineOutput?.tail, 7) },
    after: { rc: i.candidateOutput?.reproRc ?? null, tail: tail(i.candidateOutput?.reproTail, 5), testsRc: i.candidateOutput?.testsRc ?? null },
    diff,
    gate: i.sonar ? { status: i.sonar.status, bound: i.sonar.boundToCandidate, analysis: i.sonar.analysisId, conditions: i.sonar.conditions.slice(0, 4).map((c) => ({ metric: c.metric, actual: c.actual, ok: c.status === "OK" })) } : null,
    proof: i.proof.map((p) => ({ key: p.key, title: p.title, state: p.state })),
  };
}
