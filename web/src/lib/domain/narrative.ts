/** Evidence-derived sentences. Every clause maps to a recorded field; nothing is optimistic by default. */
import type { IssueView, RunView } from "./model";
import { short } from "./derive";
import { plural } from "@/lib/format";

export function counts(run: RunView) {
  const fixed = run.issues.filter((i) => i.productOutcome === "reproduced and fixed").length;
  const reproducedOnly = run.issues.filter((i) => i.productOutcome === "reproduced only").length;
  const notReproduced = run.issues.filter((i) => i.productOutcome === "couldn't reproduce").length;
  const processed = run.issues.filter((i) => i.productOutcome || i.disposition !== "pending").length;
  const attention = run.attention.filter((a) => a.actionable).length;
  return { processed, fixed, reproducedOnly, notReproduced, attention, admitted: run.issues.length, notEligible: run.notEligible.length };
}

export function issueSentence(i: IssueView): string {
  if (i.excludedRecords.length) return `No outcome is claimed for #${i.id}: ${i.excludedRecords.length} sealed record(s) failed integrity verification and were excluded.`;
  const cand = i.candidate ? ` ${short(i.candidate)}` : "";
  if (i.productOutcome === "reproduced and fixed") {
    const gate = i.sonar?.status === "OK" ? ", and the SonarQube Quality Gate is OK on that exact revision" : "";
    return `#${i.id} was reproduced and fixed: the unchanged reproducer passes on candidate${cand}, existing tests pass${gate}.`;
  }
  if (i.productOutcome === "reproduced only") {
    const why = i.failedGates[0] ?? i.reason;
    return `#${i.id} was reproduced but is not proven fixed${why ? `: ${why.replace(/\.$/, "")}` : ""}.`;
  }
  if (i.productOutcome === "couldn't reproduce") return `#${i.id} could not be reproduced${i.reason ? `: ${i.reason.replace(/\.$/, "")}` : ""}.`;
  const running = i.stages.find((s) => s.status === "running");
  if (running) return `#${i.id} is in ${running.name}${running.note ? ` (${running.note.toLowerCase()})` : ""}.`;
  const halted = i.stages.find((s) => s.status === "interrupted" || s.status === "blocked" || s.status === "failed");
  if (halted) return `#${i.id} stopped at ${halted.name}: ${halted.note.replace(/\.$/, "")}.`;
  return `#${i.id} has no outcome yet.`;
}

export function inferenceSentence(run: RunView): string {
  switch (run.inference) {
    case "real":
      return "Repairs were produced by a real model, through Noxx's restricted model gateway.";
    case "fixture":
      return "Repairs were produced by a deterministic fixture; no model inference was performed.";
    case "none":
      return "No inference was performed.";
    default:
      return "The records do not state how repairs were produced.";
  }
}

export function executiveConclusion(run: RunView): string {
  const c = counts(run);
  const parts: string[] = [];
  if (run.status === "running") parts.push("The night shift is still running.");
  if (run.issues.length === 0) {
    parts.push(c.notEligible ? `No issue was admitted; ${plural(c.notEligible, "item")} found ${c.notEligible === 1 ? "was" : "were"} not eligible.` : "No issue was admitted.");
  } else if (run.issues.length === 1) {
    parts.push(issueSentence(run.issues[0]!));
  } else {
    parts.push(`${plural(c.processed, "issue")} processed: ${c.fixed} reproduced and fixed, ${c.reproducedOnly} reproduced only, ${c.notReproduced} could not be reproduced.`);
  }
  if (run.issues.length) parts.push(inferenceSentence(run));
  const restarts = run.driver.crashRecoveries + run.driver.operatorRestarts;
  if (restarts) parts.push(`The driver restarted ${restarts === 1 ? "once" : `${restarts} times`} and resumed from sealed checkpoints.`);
  if (c.attention) parts.push(`${plural(c.attention, "item")} ${c.attention === 1 ? "needs" : "need"} a human.`);
  return parts.join(" ");
}

export function headline(run: RunView): string {
  if (run.status === "running") {
    const i = run.issues.find((x) => x.stages.some((s) => s.status === "running"));
    const st = i?.stages.find((s) => s.status === "running");
    return i && st ? `Working on #${i.id} · ${st.name}` : "Night shift running";
  }
  const c = counts(run);
  if (!run.issues.length) return run.status === "empty" ? "No activity yet" : "Nothing admitted";
  if (run.issues.length === 1) {
    const i = run.issues[0]!;
    if (i.excludedRecords.length) return `#${i.id} evidence failed integrity checks`;
    if (i.productOutcome === "reproduced and fixed") return `#${i.id} reproduced and fixed`;
    if (i.productOutcome === "reproduced only") return `#${i.id} reproduced, not proven fixed`;
    if (i.productOutcome === "couldn't reproduce") return `#${i.id} could not be reproduced`;
    return `#${i.id} waiting on a human`;
  }
  return `${c.fixed} of ${c.admitted} fixed`;
}
