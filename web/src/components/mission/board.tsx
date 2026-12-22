"use client";

import { AnimatePresence, motion } from "motion/react";
import { useReducedMotionSafe } from "@/lib/motion";
import { ArrowUpRight, RotateCcw, ShieldCheck, X } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useState } from "react";
import type { IssueView, RunView, StageName, StageStatus, StageView } from "@/lib/domain/model";
import { STAGES } from "@/lib/domain/model";
import { clock, dur } from "@/lib/format";
import { href, issueHref } from "@/lib/nav";
import { PROOF_LABEL, ProofGlyph, STAGE_LABEL, StageGlyph } from "@/components/ui/glyphs";
import { CopyButton, Hash } from "@/components/ui/copy";
import { Field, InferenceTag, OutcomeTag, Pill } from "@/components/ui/kit";
import { Hint } from "@/components/ui/hint";
import { GLOSSARY, STAGE_PLAIN } from "@/lib/domain/plain";

const STAGE_TITLE: Record<StageName, string> = { triage: "Triage", reproduce: "Reproduce", repair: "Repair", verify: "Verify" };
const STAGE_PURPOSE: Record<StageName, string> = {
  triage: "Reads the issue and locks the failing test",
  reproduce: "Confirms the bug on the original code",
  repair: "Proposes a change in a disposable machine",
  verify: "Re-runs the original test on the change",
};
const TONE: Record<StageStatus, string> = {
  completed: "border-line-strong",
  running: "border-accent/60 shadow-[0_0_0_1px_var(--accent-dim)]",
  pending: "border-line border-dashed",
  interrupted: "border-halt/50 hatch-halt",
  blocked: "border-warn/50 hatch-warn",
  failed: "border-bad/50",
  skipped: "border-line border-dashed opacity-70",
};

type Sel = { issue: number; stage: StageName } | null;

/** The step a person most likely wants first: the one that stopped, is running, or otherwise the last with evidence. */
export function focusStage(run: RunView): Sel {
  for (const i of run.issues) {
    const s = i.stages.find((x) => ["running", "interrupted", "failed", "blocked"].includes(x.status));
    if (s) return { issue: i.id, stage: s.name };
  }
  const i = run.issues[0];
  if (!i) return null;
  const withCp = [...i.stages].reverse().find((x) => x.checkpoint);
  return { issue: i.id, stage: (withCp ?? i.stages[0]!).name };
}

export function MissionBoard({ run }: { run: RunView }) {
  const params = useSearchParams();
  const [sel, setSel] = useState<Sel>(() => {
    const st = params.get("stage") as StageName | null;
    const is = Number(params.get("issue") ?? run.issues[0]?.id);
    return st && STAGES.includes(st) && run.issues.some((i) => i.id === is) ? { issue: is, stage: st } : focusStage(run);
  });
  const select = (s: Sel) => {
    setSel(s);
    const u = new URL(window.location.href);
    if (s) {
      u.searchParams.set("issue", String(s.issue));
      u.searchParams.set("stage", s.stage);
    } else {
      u.searchParams.delete("issue");
      u.searchParams.delete("stage");
    }
    window.history.replaceState(null, "", u);
  };
  const selIssue = sel ? run.issues.find((i) => i.id === sel.issue) ?? null : null;
  const selStage = selIssue && sel ? selIssue.stages.find((s) => s.name === sel.stage) ?? null : null;

  return (
    <div className="flex flex-col gap-3">
      <section aria-label="Execution" className="@container relative min-w-0 overflow-hidden rounded-lg border border-line bg-s1">
        <header className="flex h-10 items-center gap-3 border-b border-line px-4">
          <h2 className="shrink-0 whitespace-nowrap text-[13px] font-medium">Execution</h2>
          <span className="hidden truncate text-[12px] text-fg-3 md:inline">Four steps per issue. Select one to see its evidence.</span>
        </header>
        <div className="grid-field">
          {run.issues.length === 0 ? (
            <div className="px-6 py-16 text-center text-[13px] text-fg-2">No issue has been admitted to this run{run.notEligible.length ? `; ${run.notEligible.length} item(s) were found but not admitted` : ""}.</div>
          ) : (
            run.issues.map((issue, idx) => <Lane key={issue.id} run={run} issue={issue} index={idx} sel={sel} onSelect={select} />)
          )}
        </div>
      </section>
      <AnimatePresence mode="wait" initial={false}>
        {selIssue && selStage && (
          <motion.section
            key={`${selIssue.id}-${selStage.name}`}
            aria-label={`${STAGE_TITLE[selStage.name]} evidence for issue ${selIssue.id}`}
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.16, ease: [0.25, 1, 0.5, 1] }}
            className="overflow-hidden rounded-lg border border-line bg-s1"
          >
            <StageInspector run={run} issue={selIssue} stage={selStage} onClose={() => select(null)} />
          </motion.section>
        )}
      </AnimatePresence>
    </div>
  );
}

function Lane({ run, issue, index, sel, onSelect }: { run: RunView; issue: IssueView; index: number; sel: Sel; onSelect: (s: Sel) => void }) {
  const reduce = useReducedMotionSafe();
  const restarts = run.driver.crashRecoveries + run.driver.operatorRestarts;
  const reused = issue.stages.filter((s) => s.reusedAfterRestart).map((s) => STAGE_TITLE[s.name]);
  return (
    <div className={`px-5 pb-5 pt-4 ${index > 0 ? "border-t border-line" : ""}`}>
      <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-2">
        <Link href={issueHref(run.source, run.id, issue.id)} className="group flex min-w-0 items-baseline gap-2">
          <span className="font-mono text-[13px] text-fg-3">#{issue.id}</span>
          <span className="text-[15px] font-medium text-fg sm:truncate group-hover:underline group-hover:decoration-line-strong group-hover:underline-offset-4">{issue.title ?? "Untitled issue"}</span>
        </Link>
        <span className="text-[12px] text-fg-3">{issue.sourceLabel}</span>
        <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
          <InferenceTag value={issue.inference} />
          <OutcomeTag value={issue.productOutcome} excluded={issue.excludedRecords.length > 0} />
        </div>
      </div>
      <ol className="grid grid-cols-1 gap-3 @xl:grid-cols-2 @4xl:gap-0 @4xl:grid-cols-[minmax(0,1fr)_32px_minmax(0,1fr)_32px_minmax(0,1fr)_32px_minmax(0,1fr)]">
        {issue.stages.map((st, i) => (
          <li key={st.name} className="contents">
            <motion.button
              type="button"
              layout={!reduce}
              initial={reduce ? false : { opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: reduce ? 0 : i * 0.05 + index * 0.08, duration: 0.24, ease: [0.25, 1, 0.5, 1] }}
              onClick={() => onSelect(sel?.issue === issue.id && sel.stage === st.name ? null : { issue: issue.id, stage: st.name })}
              aria-pressed={sel?.issue === issue.id && sel.stage === st.name}
              aria-label={`${STAGE_TITLE[st.name]}: ${STAGE_LABEL[st.status]}. ${st.note}`}
              className={`group relative flex min-h-[148px] flex-col rounded-md border bg-s1/90 p-3 text-left backdrop-blur-[1px] transition-[border-color,background-color,box-shadow] hover:bg-s2 ${TONE[st.status]} ${sel?.issue === issue.id && sel.stage === st.name ? "!border-fg-2 bg-s2" : ""}`}
            >
              <span className="flex items-center gap-2">
                <motion.span key={st.status} initial={reduce ? false : { scale: 0.6, opacity: 0 }} animate={{ scale: 1, opacity: 1 }} transition={{ type: "spring", stiffness: 520, damping: 28 }}>
                  <StageGlyph status={st.status} />
                </motion.span>
                <span className="label truncate !text-fg-2">{STAGE_TITLE[st.name]}</span>
                {st.status !== "completed" && <span className={`ml-auto shrink-0 text-[11.5px] ${st.status === "pending" || st.status === "skipped" ? "text-fg-3" : "font-medium text-fg"}`}>{STAGE_LABEL[st.status]}</span>}
              </span>
              <span className="mt-2 line-clamp-2 text-[13px] leading-snug text-fg first-letter:uppercase">{st.note}</span>
              <span className="mt-1 line-clamp-1 text-[12px] text-fg-3">{STAGE_PURPOSE[st.name]}</span>
              <span className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-0.5 pt-3 font-mono text-[11.5px] text-fg-3">
                {st.checkpoint ? (
                  <>
                    <Seal ok={st.checkpoint.seal === "verified" && st.checkpoint.chainOk} />
                    <span className="tabular text-fg-2">{st.checkpoint.recordSha256?.slice(0, 8) ?? "unsealed"}</span>
                    <span className="tabular">{clock(st.checkpoint.completedAt)}</span>
                    {st.durationS != null && <span className="ml-auto whitespace-nowrap tabular">{dur(st.durationS)}</span>}
                  </>
                ) : (
                  <span>No checkpoint yet</span>
                )}
              </span>
              {st.reusedAfterRestart && (
                <span className="absolute -top-2.5 right-2 inline-flex items-center gap-1 rounded-[4px] border border-halt/40 bg-canvas px-1.5 py-px text-[10.5px] font-medium text-halt">
                  <RotateCcw size={10} /> Reused after restart
                </span>
              )}
            </motion.button>
            {i < 3 && <Connector from={st.status} to={issue.stages[i + 1]!.status} />}
          </li>
        ))}
      </ol>
      {(issue.attempts.length > 0 || restarts > 0) && (
        <div className="mt-4 flex flex-wrap items-center gap-2 text-[12px]">
          {issue.attempts.map((a) => (
            <span key={a.attempt} className={`inline-flex max-w-full flex-wrap items-center gap-x-1.5 rounded-[5px] border px-2 py-0.5 [&>span]:whitespace-nowrap ${a.status === "completed" || (!a.status && !a.uncertain) ? "border-line text-fg-2" : "border-halt/40 text-halt"}`}>
              <StageGlyph status={a.status === "completed" ? "completed" : a.uncertain ? "interrupted" : a.status === "interrupted" ? "interrupted" : a.status ? "failed" : "running"} size={11} />
              <span>Repair attempt {a.attempt}</span>
              <span>{a.status ? a.status.replace(/_/g, " ") : a.uncertain ? "never finished" : "in progress"}</span>
              {a.requestsSent != null && <span className="text-fg-3">· {a.requestsSent} request{a.requestsSent === 1 ? "" : "s"}</span>}
              {a.replayAuthorized && <span className="text-fg-3">· retry approved by {a.replayAuthorized.by}</span>}
            </span>
          ))}
          {restarts > 0 && (
            <span className="inline-flex items-center gap-1.5 text-fg-3">
              <RotateCcw size={12} />
              Noxx restarted {restarts === 1 ? "once" : `${restarts} times`} ({run.driver.crashRecoveries} after a crash, {run.driver.operatorRestarts} by an operator)
              {reused.length > 0 && <> · {reused.join(" and ")} resumed from saved checkpoints, not repeated</>}
            </span>
          )}
        </div>
      )}
      <ProofRibbon run={run} issue={issue} />
    </div>
  );
}

function ProofRibbon({ run, issue }: { run: RunView; issue: IssueView }) {
  const ok = issue.proof.filter((p) => p.state === "verified").length;
  return (
    <Link href={href(run.source, "proof", run.id, issue.id)} className="group mt-5 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-md border border-line bg-canvas/60 px-3 py-2.5 hover:border-line-strong">
      <span className="flex items-center gap-2 text-[12.5px] text-fg-2">
        <ShieldCheck size={14} className="text-fg-3" /> Proof chain
        <span className="font-mono tabular text-fg">{ok}/{issue.proof.length}</span>
      </span>
      <ol className="flex flex-1 flex-wrap items-center gap-x-3 gap-y-1.5">
        {issue.proof.map((p) => (
          <li key={p.key} className="flex items-center gap-1.5 text-[12px] text-fg-3" title={`${p.title}: ${PROOF_LABEL[p.state]}`}>
            <ProofGlyph state={p.state} size={13} />
            <span className="hidden 2xl:inline">{p.title.replace(/^(Original |Same |Existing |Candidate |SonarQube )/, "")}</span>
          </li>
        ))}
      </ol>
      <span className="text-[12px] text-fg-3 group-hover:text-fg">Open Proof Engine →</span>
    </Link>
  );
}

function Seal({ ok }: { ok: boolean }) {
  return (
    <svg className="shrink-0" width="11" height="11" viewBox="0 0 11 11" aria-label={ok ? "Seal verified" : "Seal not verified"} role="img">
      <rect x="0.75" y="0.75" width="9.5" height="9.5" rx="2" fill="none" stroke={ok ? "var(--ok)" : "var(--bad)"} strokeWidth="1.2" />
      {ok ? <path d="M3 5.6l1.6 1.5L8 3.6" stroke="var(--ok)" strokeWidth="1.2" fill="none" /> : <path d="M3.2 3.2l4.6 4.6M7.8 3.2L3.2 7.8" stroke="var(--bad)" strokeWidth="1.2" />}
    </svg>
  );
}

function Connector({ from, to }: { from: StageStatus; to: StageStatus }) {
  const live = from === "completed" && to === "running";
  const broken = to === "interrupted" || to === "failed";
  const done = from === "completed" && to === "completed";
  return (
    <div aria-hidden className="relative hidden items-center @4xl:flex">
      {live ? (
        <span className="flow-line h-[2px] w-full" />
      ) : broken ? (
        <span className="flex w-full items-center">
          <span className="h-px flex-1 bg-line-strong" />
          <span className={`mx-1 font-mono text-[11px] ${to === "failed" ? "text-bad" : "text-halt"}`}>⌁</span>
          <span className="h-px flex-1 border-t border-dashed border-line-strong" />
        </span>
      ) : (
        <span className={`h-px w-full ${done ? "bg-ok/55" : "border-t border-dashed border-line-strong bg-transparent"}`} />
      )}
    </div>
  );
}

export function RunContext({ run }: { run: RunView }) {
  const current = run.issues.find((i) => i.stages.some((s) => s.status === "running")) ?? run.issues[run.issues.length - 1];
  const sealed = run.issues.reduce((a, i) => a + i.stages.filter((s) => s.checkpoint).length, 0);
  const budgetPct = run.budget && run.budget.max ? Math.min(100, (run.budget.used / run.budget.max) * 100) : null;
  return (
    <div className="flex h-full flex-col">
      <dl className="flex-1 divide-y divide-line/60 overflow-y-auto px-4 py-2">
        <Field label="Run">
          <span className="inline-flex items-center gap-1 font-mono">
            {run.id}
            <CopyButton value={run.id} label="Copy run identifier" />
          </span>
        </Field>
        {run.queueId && <Field label="Queue" mono>{run.queueId}</Field>}
        <Field label="Repository">{run.repo.label}</Field>
        <Field label="Current issue">{current ? `#${current.id}` : "—"}</Field>
        <Field label="Mode">{run.mode === "watch" ? `Watch${run.watch?.label ? ` · label “${run.watch.label}”` : ""}` : "Queue"}</Field>
        <Field label="Elapsed" mono>{dur(run.durations.elapsedS)}</Field>
        <Field label="Active" mono>{dur(run.durations.activeS)}</Field>
        <Field label="Idle" mono>{run.durations.idleS == null ? "n/a (queue mode)" : dur(run.durations.idleS)}</Field>
        <Field label="Downtime between restarts" mono>{dur(run.durations.downtimeS)}</Field>
        <div className="py-2">
          <div className="flex items-baseline justify-between">
            <span className="text-[12.5px] text-fg-3">Request budget</span>
            <span className="font-mono text-[13px] tabular">{run.budget ? `${run.budget.used} / ${run.budget.max}` : "—"}</span>
          </div>
          {budgetPct != null && (
            <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-s3" role="meter" aria-valuenow={run.budget!.used} aria-valuemin={0} aria-valuemax={run.budget!.max} aria-label="Request budget used">
              <div className={`h-full rounded-full ${budgetPct >= 100 ? "bg-bad" : budgetPct > 75 ? "bg-warn" : "bg-fg-2"}`} style={{ width: `${budgetPct}%` }} />
            </div>
          )}
        </div>
        <Field label="Provider">{run.providerMode ?? "—"}{run.model ? <span className="ml-1 font-mono text-[12px] text-fg-3">{run.model}</span> : null}</Field>
        <Field label="Inference"><InferenceTag value={run.inference} /></Field>
        <Field label={<span className="inline-flex items-center gap-1.5">Checkpoints <Hint label="What is a checkpoint?">{GLOSSARY.checkpoint}</Hint></span>} mono>{sealed} saved</Field>
        <Field label={<span className="inline-flex items-center gap-1.5">Records intact <Hint label="What does records intact mean?">{GLOSSARY.sealed}</Hint></span>} mono>{run.integrity.verified} of {run.integrity.checked}{run.integrity.redacted.length ? ` (${run.integrity.redacted.length} redacted)` : ""}</Field>
        <Field label="Integrity">
          {run.integrity.problems.length ? <span className="text-bad">{run.integrity.problems.length} problem(s)</span> : <span className="text-ok">No problems found</span>}
          {run.integrity.redacted.length ? <span className="ml-1 text-fg-3">· {run.integrity.redacted.length} redacted in export</span> : null}
        </Field>
        <Field label="Outcome">{current ? <OutcomeTag value={current.productOutcome} excluded={current.excludedRecords.length > 0} /> : "—"}</Field>
      </dl>
    </div>
  );
}

function StageInspector({ run, issue, stage, onClose }: { run: RunView; issue: IssueView; stage: StageView; onClose: () => void }) {
  const cp = stage.checkpoint;
  return (
    <div className="flex h-full flex-col">
      <header className="flex h-10 shrink-0 items-center gap-2 border-b border-line px-4">
        <StageGlyph status={stage.status} />
        <h2 className="text-[13px] font-medium">
          {STAGE_TITLE[stage.name]} <span className="font-mono text-fg-3">#{issue.id}</span>
        </h2>
        <button type="button" onClick={onClose} aria-label="Hide step evidence" className="ml-auto flex size-7 items-center justify-center rounded-md text-fg-3 hover:bg-s3 hover:text-fg">
          <X size={15} />
        </button>
      </header>
      <div className="flex-1 overflow-y-auto px-4 py-3">
        <p className="text-[13px] text-fg">{stage.note}</p>
        <p className="mt-1 text-[12.5px] leading-relaxed text-fg-3">{STAGE_PLAIN[stage.name]}</p>
        <h3 className="label mb-1 mt-5">Checkpoint</h3>
        {cp ? (
          <dl className="divide-y divide-line/60">
            <Field label="Record SHA-256"><Hash value={cp.recordSha256} len={16} /></Field>
            <Field label="Chains to">{cp.prevRecordSha256 ? <Hash value={cp.prevRecordSha256} len={16} /> : <span className="text-fg-3">genesis</span>}</Field>
            <Field label="Seal">{cp.seal === "verified" ? <span className="text-ok">Recomputed and verified</span> : <span className="text-bad">{cp.seal}</span>}</Field>
            <Field label="Chain">{cp.chainOk ? <span className="text-ok">Intact</span> : <span className="text-bad">Broken</span>}</Field>
            <Field label="Sealed at" mono>{clock(cp.completedAt)} UTC</Field>
            <Field label="Duration" mono>{dur(stage.durationS)}</Field>
            {stage.vmRuns.length > 0 && <Field label="Disposable VM" mono>{stage.vmRuns.join(", ")}</Field>}
            {stage.reusedAfterRestart && <Field label="Recovery"><span className="text-halt">Reused after a driver restart</span></Field>}
          </dl>
        ) : (
          <p className="text-[12.5px] text-fg-3">No sealed record exists for this stage, so nothing is claimed about it.</p>
        )}
        <StageEvidence issue={issue} stage={stage.name} />
        <p className="mt-5 font-mono text-[11px] text-fg-3">Source: issues/{issue.id}/stages/{stage.name}.json</p>
      </div>
      <footer className="flex shrink-0 gap-2 border-t border-line p-3">
        <Link href={href(run.source, "proof", run.id, issue.id)} className="inline-flex h-8 flex-1 items-center justify-center gap-2 rounded-md border border-line bg-s2 text-[13px] hover:bg-s3">
          <ShieldCheck size={14} /> Proof Engine
        </Link>
        <Link href={issueHref(run.source, run.id, issue.id)} className="inline-flex h-8 flex-1 items-center justify-center gap-2 rounded-md border border-line bg-s2 text-[13px] hover:bg-s3">
          Issue <ArrowUpRight size={14} />
        </Link>
      </footer>
    </div>
  );
}

function Tail({ text, label }: { text: string | null; label: string }) {
  if (!text) return null;
  return (
    <details className="group mt-2 rounded-md border border-line bg-canvas">
      <summary className="flex cursor-pointer list-none items-center justify-between px-3 py-2 text-[12.5px] text-fg-2 hover:text-fg">
        {label}
        <span className="font-mono text-[11px] text-fg-3 group-open:hidden">show</span>
        <span className="hidden font-mono text-[11px] text-fg-3 group-open:inline">hide</span>
      </summary>
      <pre className="max-h-64 overflow-auto border-t border-line px-3 py-2 font-mono text-[11.5px] leading-relaxed text-fg-2">{text}</pre>
    </details>
  );
}

function StageEvidence({ issue, stage }: { issue: IssueView; stage: StageName }) {
  const h = <h3 className="label mb-1 mt-5">Evidence</h3>;
  if (stage === "triage")
    return (
      <>
        {h}
        <dl className="divide-y divide-line/60">
          <Field label="Reproducer" mono>{issue.reproducerPath ?? "—"}</Field>
          <Field label="Reproducer SHA-256"><Hash value={issue.reproducerSha256} len={16} /></Field>
          <Field label="Expected failure" mono>{issue.expectedFailure ?? "—"}</Field>
          <Field label="Baseline"><Hash value={issue.baseline} /></Field>
        </dl>
      </>
    );
  if (stage === "reproduce")
    return (
      <>
        {h}
        <dl className="divide-y divide-line/60">
          <Field label="Exit code" mono>{issue.baselineOutput?.rc ?? "—"}</Field>
          <Field label="Failure category">{issue.baselineOutput?.category ?? "—"}</Field>
          <Field label="Matched expected failure">{issue.baselineOutput?.matched == null ? "—" : issue.baselineOutput.matched ? "Yes" : "No"}</Field>
        </dl>
        <Tail text={issue.baselineOutput?.tail ?? null} label="Baseline reproducer output" />
      </>
    );
  if (stage === "repair")
    return (
      <>
        {h}
        <dl className="divide-y divide-line/60">
          <Field label="Candidate"><Hash value={issue.candidate} len={12} /></Field>
          <Field label="Files changed" mono>{issue.changedFiles.map((f) => f.path).join(", ") || "—"}</Field>
          <Field label="Provider requests" mono>{issue.provider?.requests ?? "—"}</Field>
          <Field label="HTTP statuses" mono>{issue.provider?.statuses.length ? issue.provider.statuses.join(" ") : "—"}</Field>
          <Field label="Reported cost" mono>{issue.provider?.reportedCostUsd == null ? "not reported" : `$${issue.provider.reportedCostUsd.toFixed(4)}`}</Field>
          <Field label="Mode"><InferenceTag value={issue.inference} /></Field>
        </dl>
        {issue.tirionClaim?.text && (
          <div className="mt-3 rounded-md border border-dashed border-line-strong p-3">
            <div className="mb-1 flex items-center gap-2">
              <span className="label">Agent claim</span>
              <Pill className="!h-[18px] !text-[10.5px]">Untrusted · not evidence</Pill>
            </div>
            <p className="text-[12.5px] text-fg-2">“{issue.tirionClaim.text}”</p>
          </div>
        )}
      </>
    );
  return (
    <>
      {h}
      <dl className="divide-y divide-line/60">
        <Field label="Reproducer on candidate" mono>{issue.candidateOutput?.reproRc == null ? "—" : `exit ${issue.candidateOutput.reproRc}`}</Field>
        <Field label="Existing tests" mono>{issue.candidateOutput?.testsRc == null ? "—" : `exit ${issue.candidateOutput.testsRc}`}</Field>
        <Field label="Quality Gate">{issue.sonar?.status ?? "—"}</Field>
      </dl>
      {issue.failedGates.length > 0 && (
        <ul className="mt-2 space-y-1">
          {issue.failedGates.map((g) => (
            <li key={g} className="rounded-md border border-warn/30 bg-warn-dim px-2.5 py-1.5 text-[12px] text-warn">{g}</li>
          ))}
        </ul>
      )}
      <Tail text={issue.candidateOutput?.reproTail ?? null} label="Reproducer output on candidate" />
      <Tail text={issue.candidateOutput?.testsTail ?? null} label="Regression test output" />
    </>
  );
}
