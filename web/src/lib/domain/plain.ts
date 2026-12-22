/**
 * Plain-language reading of the evidence, for people who do not know Noxx's internals.
 * Every sentence here is chosen from recorded fields only; the exact technical state stays
 * available next to it (see `technical`). Nothing is optimistic by default.
 */
import type { AttentionItem, IssueView, ProofItem, RunStatus, RunView, StageName } from "./model";
import type { StatusKind } from "@/components/ui/status";
import { plural } from "@/lib/format";

export type Plain = { headline: string; explanation: string; kind: StatusKind };

/** Why an issue ended where it did, in words; the reason drives the headline's second sentence. */
function blocker(i: IssueView): "excluded" | "interrupted" | "no-provider" | "budget" | "rate-limited" | "gate-incomplete" | "gate-failed" | "repro-fails" | "tests-fail" | "no-candidate" | null {
  if (i.excludedRecords.length) return "excluded";
  const last = i.attempts[i.attempts.length - 1];
  if (last && (last.uncertain || last.status === "interrupted") && i.disposition === "blocked") return "interrupted";
  if (i.outcome === "REPAIR_BLOCKED" && i.providerMode === "disabled") return "no-provider";
  if (last?.status === "request_budget_exhausted") return "budget";
  if (last?.status === "provider_rate_limited") return "rate-limited";
  const st = (k: string) => i.proof.find((p) => p.key === k)?.state;
  if (i.candidate && st("rerun") === "failed") return "repro-fails";
  if (i.candidate && st("regression") === "failed") return "tests-fail";
  if (i.candidate && i.sonar?.status === "FAILED") return "gate-failed";
  if (i.candidate && (i.sonar?.status === "INCOMPLETE" || i.sonar?.status === "ERROR")) return "gate-incomplete";
  if (!i.candidate && st("reproduced") === "verified") return "no-candidate";
  return null;
}

const FIXTURE_NOTE = "The change came from a test fixture, not an AI model.";

export function issuePlain(i: IssueView): Plain {
  const b = blocker(i);
  if (b === "excluded")
    return { kind: "failed", headline: "Evidence failed integrity checks.", explanation: `Part of the recorded evidence for #${i.id} no longer matches the hash stored with it, so Noxx makes no claim about this issue.` };
  const running = i.stages.find((s) => s.status === "running");
  if (running) return { kind: "running", headline: `Working on #${i.id}: ${STAGE_VERB[running.name]}.`, explanation: STAGE_PLAIN[running.name] };
  const fixture = i.inference === "fixture" && i.candidate ? ` ${FIXTURE_NOTE}` : "";
  switch (i.productOutcome) {
    case "reproduced and fixed":
      return {
        kind: "verified",
        headline: "Defect reproduced. Fix verified.",
        explanation: `Noxx confirmed the bug, produced a change, and re-ran the original failing test and the existing tests on that exact change${i.sonar?.status === "OK" ? ", with the code-quality gate passing" : ""}.${fixture}`,
      };
    case "couldn't reproduce":
      return { kind: "none", headline: "Defect not reproduced.", explanation: "The supplied test did not fail on the original code, so there was nothing for Noxx to fix." };
    case "reproduced only":
    case null: {
      const reproduced = i.proof.find((p) => p.key === "reproduced")?.state === "verified";
      const first = reproduced ? "Defect reproduced." : i.productOutcome === null ? "No outcome yet." : "Defect reproduced.";
      const tail: Record<NonNullable<ReturnType<typeof blocker>>, [string, string]> = {
        excluded: ["", ""],
        interrupted: ["Repair interrupted.", "Noxx confirmed the original issue and saved its progress. It needs your approval before trying the repair again."],
        "no-provider": ["Repair not attempted.", "Noxx confirmed the issue in an isolated machine. No AI model is configured, so it did not attempt a repair."],
        budget: ["Repair ran out of requests.", "The repair used its whole request allowance before producing a verified change."],
        "rate-limited": ["Repair paused by the provider.", "The AI provider asked Noxx to slow down, so the repair stopped. It can be retried later."],
        "gate-incomplete": ["Fix not fully verified.", `The change passes the original failing test and the existing tests, but code-quality analysis did not finish for that exact change, so it is not counted as fixed.${fixture}`],
        "gate-failed": ["Fix failed the quality gate.", `The change passes the tests but fails the code-quality gate, so it is not counted as fixed.${fixture}`],
        "repro-fails": ["Fix did not work.", `The original failing test still fails on the proposed change.${fixture}`],
        "tests-fail": ["Fix breaks existing tests.", `The original failing test passes on the change, but some existing tests now fail.${fixture}`],
        "no-candidate": ["No fix produced.", "Noxx confirmed the issue, but the repair did not produce a change to verify."],
      };
      if (b) return { kind: b === "interrupted" ? "interrupted" : "partial", headline: `${first} ${tail[b][0]}`, explanation: tail[b][1] };
      if (i.productOutcome === "reproduced only") return { kind: "partial", headline: "Defect reproduced. No verified fix.", explanation: "Noxx confirmed the original issue, but no change has passed every verification step." };
      return { kind: "pending", headline: first, explanation: "Noxx has not reached an outcome for this issue yet." };
    }
  }
}

export function runLifecycle(status: RunStatus, mode: RunView["mode"]): { text: string; kind: StatusKind } {
  const what = mode === "watch" ? "Watch session" : "Run";
  switch (status) {
    case "running":
      return { text: `${what} in progress`, kind: "running" };
    case "completed":
      return { text: `${what} finished`, kind: "finished" };
    case "interrupted":
      return { text: `${what} stopped unexpectedly`, kind: "interrupted" };
    case "unterminated":
      return { text: "Recording ends before the run finished", kind: "interrupted" };
    case "stale":
      return { text: "No recent activity", kind: "attention" };
    case "empty":
      return { text: "Nothing recorded yet", kind: "pending" };
  }
}

/** Run-level outcome: one headline, one short explanation. */
export function runPlain(run: RunView): Plain {
  if (run.issues.length === 0) {
    if (run.status === "running") return { kind: "running", headline: "Watching for issues.", explanation: "Noxx is running and has not admitted an issue yet." };
    if (run.notEligible.length)
      return { kind: "none", headline: "No issue was ready for repair.", explanation: `Noxx found ${plural(run.notEligible.length, "item")}, but none could be admitted. The reasons are listed below.` };
    return { kind: "pending", headline: "Nothing ran yet.", explanation: "No issue has been admitted to this run." };
  }
  if (run.issues.length === 1) return issuePlain(run.issues[0]!);
  const fixed = run.issues.filter((i) => i.productOutcome === "reproduced and fixed").length;
  const excluded = run.issues.filter((i) => i.excludedRecords.length).length;
  return {
    kind: fixed === run.issues.length ? "verified" : fixed ? "partial" : "pending",
    headline: `${fixed} of ${run.issues.length} issues fixed and verified.`,
    explanation: excluded ? `${plural(excluded, "issue")} ${excluded === 1 ? "has" : "have"} evidence that failed integrity checks; no outcome is claimed for ${excluded === 1 ? "it" : "them"}.` : "Each outcome below links to the evidence behind it.",
  };
}

const STAGE_VERB: Record<StageName, string> = { triage: "reading the issue", reproduce: "reproducing the bug", repair: "attempting a repair", verify: "verifying the fix" };
export const STAGE_PLAIN: Record<StageName, string> = {
  triage: "Noxx reads the issue, decides whether it can work on it, and locks the test that shows the bug.",
  reproduce: "Noxx runs that test on the original code in a disposable virtual machine to confirm the bug is real.",
  repair: "An agent proposes a change in its own disposable machine. Its own claims are kept, but not trusted.",
  verify: "Noxx re-runs the same original test and the existing tests on the change, in a fresh machine.",
};

/** A human-first reading of an attention item. The original backend wording stays in `technical`. */
export function attentionPlain(a: AttentionItem): { title: string; body: string; technical: string; informational: boolean } {
  const n = a.issue != null ? `#${a.issue}` : "";
  const t = a.detail;
  const p = a.id.split("-")[0];
  switch (p) {
    case "replay":
      return { title: `Approve a retry for ${n}`, body: "The repair was interrupted. Noxx saved its progress and needs your approval before trying again.", technical: t, informational: false };
    case "provider":
      return { title: `Configure an AI provider for ${n}`, body: "No AI model is configured, so Noxx confirmed the bug but could not attempt a repair.", technical: t, informational: false };
    case "budget":
      return { title: `Request budget used up for ${n}`, body: "The repair used its whole request allowance before producing a verified change.", technical: t, informational: false };
    case "rl":
      return { title: `Provider slowed down ${n}`, body: "The AI provider asked Noxx to slow down, so the attempt stopped. Retry in a quieter window.", technical: t, informational: false };
    case "sonar":
      return { title: `Quality check unfinished for ${n}`, body: "Code-quality analysis did not finish for this exact change, so the fix cannot be counted as verified.", technical: t, informational: false };
    case "sonarf":
      return { title: `Quality gate failed for ${n}`, body: "The change failed the code-quality gate, so it is not counted as fixed.", technical: t, informational: false };
    case "fbo":
      return { title: `${n} stopped early`, body: "This issue stopped before Noxx reached an outcome.", technical: t, informational: false };
    case "integrity":
      return { title: `Evidence for ${n} failed integrity checks`, body: "Part of the recorded evidence no longer matches the hash stored with it. Noxx makes no claim about this issue until it is inspected.", technical: t, informational: false };
    case "ne":
      if (a.actionable) return { title: `${n} needs a reproducing test`, body: "Noxx needs a test that reproduces this issue before it can attempt a repair.", technical: t, informational: false };
      if (/pull request/i.test(t)) return { title: `${n} skipped: it is a pull request`, body: "Noxx works on issues, not pull requests, so it did not admit this item.", technical: t, informational: true };
      return { title: `${n} not admitted`, body: "This item does not meet the requirements for an autonomous repair.", technical: t, informational: true };
    case "driver":
      if (a.id === "driver-stale") return { title: "No recent activity", body: "Noxx has not recorded anything for a while. The run may have stopped.", technical: t, informational: false };
      return { title: "The run stopped unexpectedly", body: "Running the same command again resumes from the saved progress; finished steps are not repeated.", technical: t, informational: false };
    default:
      return { title: a.title, body: t, technical: t, informational: !a.actionable };
  }
}

/** Why each proof step matters, for readers new to test-based verification. */
export const PROOF_WHY: Record<string, string> = {
  reproduced: "Before fixing anything, Noxx runs a test that shows the bug happening. If the test does not fail, there is nothing to fix.",
  locked: "Noxx records a fingerprint (SHA-256) of that test, then checks it again inside the machine, so the same test is used from start to finish.",
  candidate: "The proposed change, made by an agent in a disposable machine. A change on its own proves nothing; the steps below check it.",
  integrity: "Checks that the change did not edit the original test or other protected files. A fix that rewrites the test would prove nothing.",
  rerun: "The same original failing test is run against the change. It should now pass.",
  regression: "The repository's own tests are run against the change, to catch anything the fix broke.",
  revision: "Ties every result above to the exact commit the repair produced, so the evidence cannot be swapped for another change.",
  sonar: "A SonarQube code-quality gate, analysed on that same exact commit.",
};

export function proofSummary(items: ProofItem[]): string {
  const v = items.filter((p) => p.state === "verified").length;
  const f = items.filter((p) => p.state === "failed").length;
  const open = items.length - v - f;
  if (v === items.length) return "Every verification step passed.";
  return [`${v} of ${items.length} steps verified`, f ? `${f} failed` : "", open ? `${open} not yet established` : ""].filter(Boolean).join(", ") + ".";
}

/** Glossary for inline help. Each entry describes what the implementation does, not more. */
export const GLOSSARY: Record<string, string> = {
  sealed: "Each stage record stores a SHA-256 hash of its own contents. Noxx recomputes it when you open a run and flags any record whose contents no longer match. This detects changes to the files; it is not a signature and does not prove who wrote them.",
  checkpoint: "A saved, hashed record of a finished stage. After a crash Noxx resumes from the last checkpoint instead of starting over.",
  candidate: "The commit a repair produced. Nothing about it is trusted until verification re-runs the original test against it.",
  baseline: "The exact commit Noxx started from, where the bug was reproduced.",
  reproducer: "A test that fails because of the bug. Noxx locks it at the start and uses the same file throughout.",
  idle: "In watch mode, time spent waiting for new issues. It is shown separately so active work is not overstated.",
  inference: "How the proposed change was produced: by a real AI model, by a deterministic test fixture, or not at all.",
  replay: "A repair interrupted mid-way may already have sent requests, so Noxx never retries it on its own. A person must approve the retry.",
  gate: "SonarQube's pass/fail check on code quality, run against the exact candidate commit.",
  demo: "These runs were recorded from real Noxx executions and bundled with the app. They are replayed from their files, not running now.",
};

/**
 * Why an item was not admitted, in plain language. Covers every reason the backend writes
 * (night_watch.py eligibility checks); anything unrecognised falls back to the recorded text.
 */
export function eligibilityPlain(reason: string | null): { title: string; body: string } {
  const r = reason ?? "";
  if (/reproducer harness/.test(r)) return { title: "Needs a reproducing test", body: "Noxx needs a test that reproduces this issue before it can attempt a repair." };
  if (/pull request/.test(r)) return { title: "Pull request, not an issue", body: "Noxx only works on issues. Pull requests in the feed are skipped." };
  const label = r.match(/^label '(.+)' missing$/);
  if (label) return { title: "Missing the watch label", body: `Noxx only admits issues labelled "${label[1]}". Add the label to include this issue.` };
  const state = r.match(/^state '(.+)'$/);
  if (state) return { title: "Issue is not open", body: `This issue is ${state[1]}. Noxx only admits open issues.` };
  if (/malformed/.test(r)) return { title: "Unreadable feed entry", body: "The feed entry could not be read, so Noxx skipped it." };
  return { title: "Not admitted", body: r ? `Noxx recorded this reason: ${r}` : "Noxx did not record a reason." };
}
