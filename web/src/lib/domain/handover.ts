/**
 * The engineering handover report: one structured reading of a run, used by both the report screen and its
 * Markdown export, so the two can never disagree. Every value comes from a recorded field. When a value was not
 * recorded, the report says "Not recorded" (or names what Noxx does not measure). It never shows zero in its place.
 */
import type { IssueView, ProofState, RunView } from "./model";
import { counts } from "./narrative";
import { attentionPlain, issuePlain } from "./plain";
import { dur } from "@/lib/format";

export type Tone = "ok" | "warn" | "bad" | "muted" | "neutral";
export type Fact = { label: string; value: string; tone?: Tone; mono?: boolean };
export type Check = { title: string; result: string; tone: Tone; detail: string | null };

export type HandoverIssue = {
  id: number;
  title: string;
  url: string | null;
  repo: string | null;
  author: string | null;
  fetchedAt: string | null;
  outcome: { text: string; tone: Tone };
  headline: string;
  explanation: string;
  /** The issue text as fetched from GitHub. It was written by the issue's author, not by Noxx. */
  problem: { excerpt: string; full: string; truncated: boolean } | null;
  reproduction: { reproducer: string | null; command: string | null; expectedFailure: string | null; result: string; tone: Tone; category: string | null; outputTail: string | null };
  rootCause: { established: false; note: string; modelAccount: string | null };
  repair: { candidate: string; baseline: string | null; files: string[]; model: string | null; provider: string | null; attempts: string; explanation: string | null; inference: IssueView["inference"] } | null;
  repairNote: string | null;
  checks: Check[];
  gate: { status: string; analysis: string | null; conditions: { metric: string; result: string; tone: Tone }[] } | null;
  risks: string[];
};

export type Handover = {
  title: string;
  repo: string;
  repoUrl: string | null;
  runId: string;
  recorded: boolean;
  inference: string;
  window: { start: string; end: string };
  status: { text: string; tone: Tone };
  summary: { headline: string; explanation: string; facts: Fact[]; next: { title: string; body: string } };
  issues: HandoverIssue[];
  notEligible: { id: number; reason: string }[];
  operations: { split: { activeS: number | null; idleS: number | null; downtimeS: number | null; elapsedS: number | null }; facts: Fact[] };
  handover: { ready: string[]; intervention: string[]; unresolved: string[]; next: string[] };
  provenance: string[];
};

const NR = "Not recorded";
const iso = (t: number | null) => (t == null ? NR : new Date(t * 1000).toISOString().replace(/\.\d{3}Z$/, "Z").replace("T", " ").replace("Z", " UTC"));
const sha = (s: string | null | undefined, n = 7) => (s ? s.slice(0, n) : NR);
const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

const METRIC: Record<string, string> = {
  new_coverage: "Coverage on new code",
  new_duplicated_lines_density: "Duplicated lines on new code",
  new_violations: "New issues",
  new_reliability_rating: "Reliability rating on new code",
  new_security_rating: "Security rating on new code",
  new_maintainability_rating: "Maintainability rating on new code",
  new_security_hotspots_reviewed: "Security hotspots reviewed",
};
const CMP: Record<string, string> = { LT: "below", GT: "above", EQ: "equal to", NE: "not equal to" };

function inferenceLabel(i: RunView["inference"]): string {
  return i === "real" ? "Real model inference" : i === "fixture" ? "Test fixture (no AI model)" : i === "none" ? "No model inference" : "Inference not recorded";
}

function outcomeOf(i: IssueView): { text: string; tone: Tone } {
  if (i.excludedRecords.length) return { text: "No claim (evidence failed integrity checks)", tone: "bad" };
  switch (i.productOutcome) {
    case "reproduced and fixed":
      return { text: "Reproduced and fixed", tone: "ok" };
    case "reproduced only":
      return { text: "Reproduced, not fixed", tone: "warn" };
    case "couldn't reproduce":
      return { text: "Could not reproduce", tone: "muted" };
    default:
      return { text: "No outcome yet", tone: "muted" };
  }
}

const stateTone = (s: ProofState | undefined): Tone => (s === "verified" ? "ok" : s === "failed" ? "bad" : s === "incomplete" ? "warn" : "muted");
const stateWord = (s: ProofState | undefined): string => (s === "verified" ? "Passed" : s === "failed" ? "Failed" : s === "incomplete" ? "Incomplete" : "Not run");

function problemOf(body: string | null): HandoverIssue["problem"] {
  if (!body) return null;
  const full = body.replace(/\r\n/g, "\n").trim();
  // An issue that opens with a quoted note (for example a mirror's preamble) is excerpted from after that note.
  const rule = full.indexOf("\n---\n");
  const lead = rule > 0 ? full.slice(0, rule) : "";
  const text = lead && lead.split("\n").every((l) => l.startsWith(">") || !l.trim()) ? full.slice(rule + 5).trim() : full;
  // The excerpt is the issue's own text up to its first heading or about 700 characters, never rewritten.
  const cut = text.search(/\n#{1,6} |\n---\n/);
  let excerpt = cut > 0 && cut < 900 ? text.slice(0, cut) : text;
  if (excerpt.length > 700) excerpt = excerpt.slice(0, 700).replace(/\s+\S*$/, "") + " …";
  return { excerpt: excerpt.trim(), full, truncated: excerpt.trim() !== full };
}

function reproductionOf(i: IssueView): HandoverIssue["reproduction"] {
  const b = i.baselineOutput;
  const state = i.proof.find((p) => p.key === "reproduced")?.state;
  const result =
    state === "verified"
      ? `Failed on the original code as expected${b?.rc != null ? ` (exit ${b.rc}` : ""}${b?.category ? `${b?.rc != null ? ", " : " ("}${b.category.replace(/_/g, " ")}` : ""}${b?.rc != null || b?.category ? ")" : ""}${b?.matched ? ", matching the expected failure" : ""}. The bug is real.`
      : state === "failed"
        ? `Did not fail on the original code${b?.rc != null ? ` (exit ${b.rc})` : ""}, so there was nothing to repair.`
        : "Not run.";
  return {
    reproducer: i.reproducerPath,
    command: i.testsCommand?.length ? i.testsCommand.join(" ") : null,
    expectedFailure: i.expectedFailure,
    result,
    tone: stateTone(state),
    category: b?.category ?? null,
    outputTail: b?.tail ?? null,
  };
}

function gateOf(i: IssueView): HandoverIssue["gate"] {
  const g = i.sonar;
  if (!g || g.status === "NOT_EVALUATED") return null;
  return {
    status: g.status === "OK" && g.boundToCandidate ? "Passed, bound to this candidate" : g.status === "OK" ? "Passed, not bound to this candidate" : g.status === "FAILED" ? "Failed" : g.status === "ERROR" ? "Error" : "Incomplete",
    analysis: g.analysisId,
    conditions: g.conditions.map((c) => ({
      metric: METRIC[c.metric] ?? c.metric,
      result: `${c.actual ?? NR}${c.threshold != null ? ` (fails if ${CMP[c.comparator ?? ""] ?? c.comparator ?? ""} ${c.threshold})` : ""}`,
      tone: c.status === "OK" ? "ok" : c.status === "ERROR" ? "bad" : "warn",
    })),
  };
}

function risksOf(i: IssueView, run: RunView): string[] {
  const r: string[] = [];
  if (i.excludedRecords.length) r.push(`Records ${i.excludedRecords.join(", ")} failed integrity checks, so this issue carries no claim.`);
  if (i.candidate) r.push("The candidate has passed automated checks only. A person should read the diff before anything is published.");
  if (i.candidate && i.inference === "real") r.push("An AI model wrote the change. Its explanation is its own account; Noxx verified the test outcomes, not the reasoning.");
  if (i.candidate && i.inference === "fixture") r.push("The change came from a deterministic test fixture, not an AI model. It demonstrates the pipeline, not a model's ability.");
  for (const c of i.sonar?.conditions ?? []) {
    if (c.metric === "new_coverage" && c.actual != null && Number(c.actual) === 0)
      r.push("SonarQube recorded 0.0% coverage on new code for this change, and the gate still reported this condition as OK. Coverage of the changed lines was not demonstrated.");
  }
  if (i.candidate && i.changedFiles.length && i.proof.find((p) => p.key === "regression")?.state === "verified")
    r.push(`Existing tests pass on the candidate, but they only cover what they cover. Behaviour outside ${plural(i.changedFiles.length, "changed file")} and the supplied reproducer is not separately tested.`);
  if (!i.candidate && i.productOutcome === "reproduced only") r.push("The defect is confirmed but still present. No change has passed verification.");
  if (run.inference === "real" && i.provider?.statuses.some((s) => s >= 500)) r.push("The model provider returned server errors during the repair. Noxx retried within the request budget; the recorded attempt status is shown above.");
  return r;
}

function issueOf(i: IssueView, run: RunView): HandoverIssue {
  const plain = issuePlain(i);
  const last = i.attempts[i.attempts.length - 1];
  const attempts = i.attempts.length ? `${plural(i.attempts.length, "attempt")}; last ${last?.status ? last.status.replace(/_/g, " ") : "unfinished"}` : "No repair attempt";
  const order = ["reproduced", "locked", "candidate", "integrity", "rerun", "regression", "revision", "sonar"];
  const checks: Check[] = [...i.proof]
    .sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key))
    .map((p) => ({ title: p.title, result: stateWord(p.state), tone: stateTone(p.state), detail: p.detail || null }));
  return {
    id: i.id,
    title: i.title ?? `Issue #${i.id}`,
    url: i.url,
    repo: i.githubRepo,
    author: i.author,
    fetchedAt: i.fetchedAt,
    outcome: outcomeOf(i),
    headline: plain.headline,
    explanation: plain.explanation,
    problem: problemOf(i.body),
    reproduction: reproductionOf(i),
    rootCause: {
      established: false,
      note: i.candidate
        ? "Noxx does not determine root causes independently. It proves that the change makes the failing test pass without breaking the existing tests. The account below is the model's own and is not verified."
        : "Not established. Noxx does not determine root causes independently, and no repair was verified for this issue.",
      modelAccount: i.tirionClaim?.text ?? null,
    },
    repair: i.candidate
      ? { candidate: i.candidate, baseline: i.baseline, files: i.changedFiles.map((f) => f.path), model: i.provider?.model ?? null, provider: i.provider?.provider ?? i.providerMode, attempts, explanation: i.tirionClaim?.text ?? null, inference: i.inference }
      : null,
    repairNote: i.candidate ? null : i.attempts.length ? `${attempts}. No candidate change was produced.` : i.providerMode === "disabled" ? "No model was configured for this shift, so no repair was attempted." : "No repair was attempted.",
    checks,
    gate: gateOf(i),
    risks: risksOf(i, run),
  };
}

function statusOf(run: RunView): { text: string; tone: Tone } {
  switch (run.status) {
    case "completed":
      return { text: run.mode === "watch" ? "Finished: the watch window ended" : "Finished", tone: "ok" };
    case "running":
      return { text: "Still running", tone: "warn" };
    case "interrupted":
      return { text: "Stopped before finishing", tone: "bad" };
    case "unterminated":
      return { text: "Ended without a finish record", tone: "warn" };
    case "stale":
      return { text: "No recent activity", tone: "warn" };
    default:
      return { text: "No activity recorded", tone: "muted" };
  }
}

function responses(run: RunView): string {
  const all = run.issues.flatMap((i) => i.provider?.statuses ?? []);
  if (!all.length) return NR;
  const by = new Map<number, number>();
  for (const s of all) by.set(s, (by.get(s) ?? 0) + 1);
  return `${[...by.entries()].sort((a, b) => a[0] - b[0]).map(([s, n]) => `${n} × HTTP ${s}`).join(", ")} (${all.length} recorded)`;
}

export function buildHandover(run: RunView): Handover {
  const c = counts(run);
  const issues = run.issues.map((i) => issueOf(i, run));
  const fixed = run.issues.filter((i) => i.productOutcome === "reproduced and fixed" && !i.excludedRecords.length);
  const unresolved = run.issues.filter((i) => i.productOutcome !== "reproduced and fixed" || i.excludedRecords.length);
  const actionable = run.attention.filter((a) => a.actionable).map((a) => ({ a, p: attentionPlain(a) }));

  const headline =
    run.issues.length === 0
      ? run.status === "running"
        ? "Still running. No issue has been admitted yet."
        : "No issue was admitted, so nothing was repaired."
      : `${plural(run.issues.length, "issue")} investigated. ${fixed.length ? `${plural(fixed.length, "verified repair")}.` : "No verified repair."}${unresolved.length ? ` ${unresolved.length} unresolved.` : ""}`;
  const explanation = run.issues.length === 1 ? issues[0]!.explanation : run.issues.length ? `${c.processed} of ${run.issues.length} issues reached an outcome. ${c.attention ? `${plural(c.attention, "item")} ${c.attention === 1 ? "needs" : "need"} you.` : "Nothing is waiting on you."}` : run.notEligible.length ? `Noxx found ${plural(run.notEligible.length, "issue")}, none of which had a reproducer.` : "Nothing was recorded for this run.";

  const next =
    run.status === "running"
      ? { title: "Let it work", body: "The shift is still running. This report updates as evidence is recorded." }
      : actionable[0]
        ? { title: actionable[0].p.title, body: actionable[0].p.body }
        : fixed.length
          ? { title: `Review candidate ${sha(fixed[0]!.candidate)} for #${fixed[0]!.id}`, body: `Read the change and the verification below, then decide whether to publish it. Noxx pushed nothing, opened no pull request and posted no comment.${fixed.length > 1 ? ` ${fixed.length - 1} more candidate${fixed.length > 2 ? "s are" : " is"} ready too.` : ""}` }
          : unresolved.length
            ? { title: "Decide what to do with the unresolved issues", body: "Nothing was fixed. See each issue below for why, and whether a retry could help." }
            : { title: "Nothing needs you", body: "No issue needs a decision." };

  const cost = run.reportedCostUsd == null ? "Not reported" : `$${run.reportedCostUsd.toFixed(2)} (reported by the provider)`;
  const facts: Fact[] = [
    { label: "Repository", value: run.repo.label },
    { label: "Run", value: run.id, mono: true },
    { label: "Started", value: iso(run.window.first), mono: true },
    { label: "Ended", value: run.status === "running" ? "Still running" : iso(run.window.last), mono: true },
    { label: "Status", value: statusOf(run).text, tone: statusOf(run).tone },
    { label: "Issues investigated", value: String(run.issues.length) },
    { label: "Verified repairs", value: String(fixed.length), tone: fixed.length ? "ok" : "neutral" },
    { label: "Unresolved", value: String(unresolved.length), tone: unresolved.length ? "warn" : "neutral" },
    { label: "Model requests", value: run.providerRequests == null ? NR : `${run.providerRequests}${run.budget ? ` of ${run.budget.max}` : ""}${run.inference === "fixture" ? " (simulated)" : ""}` },
    { label: "Inference cost", value: cost },
  ];

  const attempts = run.issues.flatMap((i) => i.attempts);
  const failedAttempts = attempts.filter((a) => a.status && a.status !== "completed").length + attempts.filter((a) => a.uncertain).length;
  const recovery = run.timeline.filter((t) => t.category === "recovery").length;
  const ops: Fact[] = [
    { label: "Active work", value: dur(run.durations.activeS), mono: true },
    { label: "Monitoring and idle", value: run.durations.idleS == null ? "Not applicable (queue run)" : dur(run.durations.idleS), mono: true },
    ...(run.watch ? [{ label: "GitHub polls", value: run.watch.polls == null ? NR : `${run.watch.polls} (${run.watch.pollsFailed ?? 0} failed, ${run.watch.rateLimited ?? 0} rate-limited)` }] : []),
    { label: "Model requests", value: run.providerRequests == null ? NR : `${run.providerRequests}${run.budget ? ` of ${run.budget.max} budgeted` : ""}` },
    { label: "Provider responses", value: responses(run) },
    { label: "Repair attempts", value: attempts.length ? `${attempts.length} (${failedAttempts} not completed)` : "None" },
    { label: "Restarts and recovery", value: `${run.driver.crashRecoveries} crash recover${run.driver.crashRecoveries === 1 ? "y" : "ies"}, ${run.driver.operatorRestarts} operator restart${run.driver.operatorRestarts === 1 ? "" : "s"}, ${plural(recovery, "recovery event")}` },
    { label: "Resource usage", value: "Not measured by Noxx" },
    { label: "Reported cost", value: cost },
    { label: "Provider quota", value: "Not recorded in the run's evidence" },
    { label: "Shutdown", value: run.status === "running" ? "Still running" : run.driver.finished ? `Clean finish${run.vmCleanupClean == null ? "; VM cleanup not recorded" : run.vmCleanupClean ? "; no VMs left running" : "; VMs remained at finish"}` : "No finish was recorded", tone: run.driver.finished ? "ok" : "warn" },
  ];

  const ready = fixed.map((i) => `#${i.id} ${i.title ?? ""}: candidate ${sha(i.candidate, 12)} on ${sha(i.baseline, 12)}, ${plural(i.changedFiles.length, "changed file")}. Verified, unpublished.`.replace(/\s+:/, ":"));
  const intervention = actionable.map(({ p, a }) => `${p.title}${a.command ? ` Command: ${a.command}` : ""}`);
  const open = unresolved.map((i) => `#${i.id}: ${issuePlain(i).headline}`);
  const nextSteps = [
    ...(fixed.length ? [`Review the diff of each verified candidate (shown in this report), then publish it yourself if you agree. In the local workspace the candidate is a commit in the run's repository copy.`] : []),
    ...actionable.map(({ p }) => p.title),
    ...(unresolved.length ? ["For unresolved issues, read why each stopped before deciding on a retry."] : []),
    ...(run.notEligible.length ? [`Add a reproducer for the ${plural(run.notEligible.length, "issue")} Noxx could not admit, if you want them worked on.`] : []),
  ];

  return {
    title: "Engineering handover",
    repo: run.repo.label,
    repoUrl: run.repo.url,
    runId: run.id,
    recorded: run.source === "demo",
    inference: inferenceLabel(run.inference),
    window: { start: iso(run.window.first), end: run.status === "running" ? "Still running" : iso(run.window.last) },
    status: statusOf(run),
    summary: { headline, explanation, facts, next },
    issues,
    notEligible: run.notEligible,
    operations: { split: { ...run.durations }, facts: ops },
    handover: { ready, intervention, unresolved: open, next: nextSteps.length ? nextSteps : ["Nothing needs you."] },
    provenance: [
      run.source === "demo" ? "Recorded run: an exported state directory with local paths removed. Nothing here is executing." : "Read from this Mac's Noxx state directory.",
      `${run.integrity.verified} of ${run.integrity.checked} sealed records verified${run.integrity.redacted.length ? `; ${run.integrity.redacted.length} redacted in export` : ""}${run.integrity.problems.length ? `; ${run.integrity.problems.length} failed and excluded from every claim` : ""}.`,
      run.window.generatedAt ? `The backend wrote its own morning report at ${run.window.generatedAt}.` : "No backend morning report was written; this report is composed from the hashed records and the event log.",
    ],
  };
}

// ───────────────────────── Markdown ─────────────────────────

const esc = (s: string) => s.replace(/\|/g, "\\|").replace(/\n/g, " ");
const quote = (s: string) => s.split("\n").map((l) => `> ${l}`).join("\n");

/** The same report as Markdown, for pasting into a pull request, an issue or a team channel. */
export function handoverMarkdown(h: Handover): string {
  const out: string[] = [];
  out.push(`# ${h.title}: ${h.repo}`, "");
  out.push(`Run \`${h.runId}\` · ${h.window.start} → ${h.window.end} · ${h.status.text} · ${h.inference}${h.recorded ? " · recorded run" : ""}`, "");
  out.push("## 1. Executive summary", "", `**${h.summary.headline}** ${h.summary.explanation}`, "");
  out.push("| | |", "|---|---|", ...h.summary.facts.map((f) => `| ${f.label} | ${esc(f.value)} |`), "");
  out.push(`**Recommended next action: ${h.summary.next.title}.** ${h.summary.next.body}`, "");

  out.push("## 2. Issue-by-issue analysis", "");
  if (!h.issues.length) out.push("No issue was admitted.", "");
  for (const i of h.issues) {
    out.push(`### #${i.id} ${i.title}`, "");
    out.push(`**Outcome: ${i.outcome.text}.** ${i.headline} ${i.explanation}`, "");
    if (i.url) out.push(`- Issue: ${i.url}${i.author ? ` (opened by ${i.author})` : ""}${i.fetchedAt ? `, fetched ${i.fetchedAt}` : ""}`);
    if (i.repair?.baseline) out.push(`- Baseline commit: \`${i.repair.baseline}\``);
    out.push("");
    out.push("**Problem statement** (the issue's own text):", "", i.problem ? quote(i.problem.excerpt) : "_Not recorded._", "");
    out.push("**Reproduction**", "");
    out.push(`- Method: ${i.reproduction.reproducer ? `the failing test \`${i.reproduction.reproducer}\`` : "not recorded"}${i.reproduction.command ? `, run with \`${i.reproduction.command}\`` : ""}, on the original code in a fresh virtual machine.`);
    if (i.reproduction.expectedFailure) out.push(`- Expected failure: \`${i.reproduction.expectedFailure}\``);
    out.push(`- Result: ${i.reproduction.result}`, "");
    out.push("**Root cause**", "", i.rootCause.note, "");
    if (i.repair) {
      out.push("**Proposed repair**", "");
      out.push(`- Candidate commit: \`${i.repair.candidate}\` (unpublished)`, `- Changed files: ${i.repair.files.map((f) => `\`${f}\``).join(", ") || "none recorded"}`, `- Written by: ${i.repair.inference === "fixture" ? "a test fixture (no AI model)" : `${i.repair.model ?? "model not recorded"}${i.repair.provider ? ` via ${i.repair.provider}` : ""}`}; ${i.repair.attempts}`, "");
      if (i.repair.explanation) out.push("Technical explanation, in the model's own words (unverified):", "", quote(i.repair.explanation), "");
    } else if (i.repairNote) out.push("**Proposed repair**", "", i.repairNote, "");
    out.push("**Verification**", "", "| Check | Result |", "|---|---|", ...i.checks.map((c) => `| ${esc(c.title)} | ${c.result} |`), "");
    if (i.gate) out.push(`Quality gate: ${i.gate.status}${i.gate.analysis ? ` (analysis \`${i.gate.analysis}\`)` : ""}.`, "", ...i.gate.conditions.map((c) => `- ${c.metric}: ${c.result}`), "");
    if (i.risks.length) out.push("**Remaining risks and limitations**", "", ...i.risks.map((r) => `- ${r}`), "");
  }
  if (h.notEligible.length) out.push("### Not admitted", "", ...h.notEligible.map((n) => `- #${n.id}: ${n.reason}`), "");

  out.push("## 3. Operational summary", "", "| | |", "|---|---|", ...h.operations.facts.map((f) => `| ${f.label} | ${esc(f.value)} |`), "");
  out.push("## 4. Human handover", "");
  out.push("**Ready for review**", "", ...(h.handover.ready.length ? h.handover.ready.map((r) => `- ${r}`) : ["- Nothing."]), "");
  out.push("**Requires your intervention**", "", ...(h.handover.intervention.length ? h.handover.intervention.map((r) => `- ${r}`) : ["- Nothing."]), "");
  out.push("**Unresolved**", "", ...(h.handover.unresolved.length ? h.handover.unresolved.map((r) => `- ${r}`) : ["- Nothing."]), "");
  out.push("**What to do next**", "", ...h.handover.next.map((r, k) => `${k + 1}. ${r}`), "");
  out.push("---", "", ...h.provenance.map((p) => `_${p}_`), "", "_Noxx never pushes, opens pull requests or comments on GitHub. Every value above is read from the run's recorded evidence._", "");
  return out.join("\n");
}
