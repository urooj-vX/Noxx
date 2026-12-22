import type { IssueView, ProofState, RunView } from "@/lib/domain/model";
import { counts } from "@/lib/domain/narrative";
import { attentionPlain, issuePlain } from "@/lib/domain/plain";
import { cap, clock, day, dur } from "@/lib/format";

/**
 * The Morning Brief: one A4 page, editorial layout on ivory paper.
 * Organised as: what happened, what was verified, what remains unresolved, how execution behaved,
 * what you need to do. Every figure is read from the run; "not recorded" is printed where a value
 * is unavailable, never zero. Brick red is used for the masthead and section numbers only, never for status.
 */
const LEDGER_LIMIT = 8;

const ok = "text-[var(--b-ok)]";
const warn = "text-[var(--b-warn)]";
const bad = "text-[var(--b-bad)]";
const muted = "text-[var(--ink-3)]";

const WORD = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"];
const word = (n: number) => WORD[n] ?? String(n);

/** Deterministic executive headline from the outcome counts. */
export function briefHeadline(run: RunView): string {
  if (run.issues.length === 0) return run.status === "running" ? "Still running. No issue admitted yet." : "No issue was admitted.";
  if (run.issues.length === 1 && run.issues[0]!.excludedRecords.length) return "Evidence failed integrity checks. No outcome claimed.";
  const c = counts(run);
  const reproduced = c.fixed + c.reproducedOnly;
  const a = reproduced ? `${word(reproduced)} defect${reproduced === 1 ? "" : "s"} reproduced.` : c.notReproduced ? `${word(c.notReproduced)} defect${c.notReproduced === 1 ? "" : "s"} not reproduced.` : "No defect reproduced yet.";
  const b = c.fixed ? `${word(c.fixed)} verified fix${c.fixed === 1 ? "" : "es"}.` : "No verified fix.";
  return `${a} ${b}`;
}

/** Short explanation under the headline. */
export function briefExplanation(run: RunView): string {
  if (run.issues.length === 1) {
    const p = issuePlain(run.issues[0]!);
    return p.explanation;
  }
  const c = counts(run);
  if (!run.issues.length) return c.notEligible ? `Noxx found ${c.notEligible} item${c.notEligible === 1 ? "" : "s"}, none of which could be admitted.` : "Nothing was recorded for this run.";
  return `${c.processed} of ${run.issues.length} issues reached an outcome. ${c.attention ? `${word(c.attention)} item${c.attention === 1 ? " needs" : "s need"} you.` : "Nothing needs you."}`;
}

function proofCell(i: IssueView, key: string): { text: string; cls: string } {
  const p = i.proof.find((x) => x.key === key);
  if (p?.state === "failed" && i.excludedRecords.length && /integrity verification/.test(p.detail)) return { text: "Excluded", cls: bad };
  const s: ProofState = p?.state ?? "not_evaluated";
  return s === "verified" ? { text: "Pass", cls: ok } : s === "failed" ? { text: "Fail", cls: bad } : s === "incomplete" ? { text: "Incomplete", cls: warn } : { text: "Not run", cls: muted };
}

function repairCell(i: IssueView): { text: string; cls: string } {
  const last = i.attempts[i.attempts.length - 1];
  if (i.candidate) return { text: `Candidate ${i.candidate.slice(0, 7)}`, cls: "" };
  if (i.outcome === "REPAIR_BLOCKED" && !last) return { text: "Not attempted", cls: warn };
  if (last && last.status !== "completed") return { text: last.status ? `Attempt ${last.attempt} ${last.status.replace(/_/g, " ")}` : `Attempt ${last.attempt} unfinished`, cls: warn };
  return { text: "Not run", cls: muted };
}

function gateCell(i: IssueView): { text: string; cls: string } {
  if (i.excludedRecords.length) return { text: "Excluded", cls: bad };
  const g = i.sonar;
  if (!g || g.status === "NOT_EVALUATED") return { text: i.candidate ? "Not evaluated" : "Not run", cls: muted };
  if (g.status === "OK" && g.boundToCandidate) return { text: "OK", cls: ok };
  if (g.status === "FAILED" || g.status === "ERROR") return { text: g.status === "FAILED" ? "Failed" : "Error", cls: bad };
  return { text: "Incomplete", cls: warn };
}

function outcomeText(i: IssueView): { text: string; cls: string } {
  if (i.excludedRecords.length) return { text: "No claim", cls: bad };
  if (i.productOutcome === "reproduced and fixed") return { text: "Reproduced and fixed", cls: ok };
  if (i.productOutcome === "reproduced only") return { text: "Reproduced only", cls: warn };
  if (i.productOutcome === "couldn't reproduce") return { text: "Could not reproduce", cls: muted };
  return { text: "No outcome yet", cls: muted };
}

const Rule = ({ heavy = false }: { heavy?: boolean }) => <div className={heavy ? "h-[1.6px] bg-[var(--rule-strong)]" : "h-px bg-[var(--rule)]"} />;

function Section({ n, title, children, className = "", i }: { n: string; title: string; children: React.ReactNode; className?: string; i: number }) {
  return (
    <section className={`brief-sec avoid-break ${className}`} style={{ ["--i" as string]: i }}>
      <h2 className="mb-1.5 flex items-baseline gap-2">
        <span className="font-[family-name:var(--font-geist-serif)] text-[10pt] italic text-[var(--brick)]">{n}</span>
        <span className="mono text-[7.4pt] font-semibold uppercase tracking-[0.16em]">{title}</span>
      </h2>
      {children}
    </section>
  );
}

/** A compact, to-scale strip of what the driver recorded: starts, restarts, checkpoints, interruptions, finish. */
function ExecutionStrip({ run }: { run: RunView }) {
  const t0 = run.window.first;
  const t1 = run.window.last;
  if (t0 == null || t1 == null || t1 <= t0) return null;
  const x = (t: number) => `${(((t - t0) / (t1 - t0)) * 100).toFixed(2)}%`;
  const marks = run.timeline.filter((e) => ["driver_started", "driver_finished", "replay_authorized", "attempt_finished"].includes(e.kind) || e.kind.startsWith("checkpoint:"));
  const has = {
    checkpoint: marks.some((m) => m.kind.startsWith("checkpoint:")),
    interrupted: marks.some((m) => m.kind === "attempt_finished" && m.severity !== "success"),
    restart: marks.some((m) => m.kind === "driver_started" && /resumed/.test(m.detail ?? "")),
    retry: marks.some((m) => m.kind === "replay_authorized"),
  };
  return (
    <figure className="mt-2" aria-label="Execution timeline">
      <div className="relative h-[16px]">
        <div className="absolute inset-x-0 top-1/2 h-px bg-[var(--ink-3)]" />
        {marks.map((m) => {
          const restart = m.kind === "driver_started" && /resumed/.test(m.detail ?? "");
          const interrupted = m.kind === "attempt_finished" && m.severity !== "success";
          const cls = m.kind.startsWith("checkpoint:")
            ? "size-[6px] rotate-45 bg-[var(--ink)]"
            : m.kind === "driver_finished"
              ? "h-[10px] w-[2px] bg-[var(--ink)]"
              : restart
                ? "size-[8px] rounded-full border-[1.5px] border-[var(--b-halt)] bg-[var(--paper)]"
                : interrupted
                  ? "h-[10px] w-[5px] border-x-[1.5px] border-[var(--b-halt)]"
                  : m.kind === "replay_authorized"
                    ? "size-[7px] rounded-full bg-[var(--b-warn)]"
                    : "h-[10px] w-[2px] bg-[var(--ink-2)]";
          return <span key={m.id} title={`${clock(m.t)} ${m.title}`} className={`absolute top-1/2 -translate-x-1/2 -translate-y-1/2 ${cls}`} style={{ left: x(m.t) }} />;
        })}
      </div>
      <figcaption className="mono mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[6.4pt] text-[var(--ink-3)]">
        <span>{clock(t0, false)}</span>
        <span className="inline-flex items-center gap-1"><span className="inline-block h-[8px] w-[1.5px] bg-[var(--ink-2)]" /> start</span>
        {has.checkpoint && <span className="inline-flex items-center gap-1"><span className="inline-block size-[5px] rotate-45 bg-[var(--ink)]" /> checkpoint</span>}
        {has.interrupted && <span className="inline-flex items-center gap-1"><span className="inline-block h-[8px] w-[4px] border-x border-[var(--b-halt)]" /> interrupted</span>}
        {has.restart && <span className="inline-flex items-center gap-1"><span className="inline-block size-[6px] rounded-full border border-[var(--b-halt)]" /> restart</span>}
        {has.retry && <span className="inline-flex items-center gap-1"><span className="inline-block size-[5px] rounded-full bg-[var(--b-warn)]" /> retry approved</span>}
        <span className="inline-flex items-center gap-1"><span className="inline-block h-[8px] w-[1.5px] bg-[var(--ink)]" /> finish</span>
        <span className="ml-auto">{clock(t1, false)} UTC · to scale</span>
      </figcaption>
    </figure>
  );
}

export function MorningBrief({ run }: { run: RunView }) {
  const c = counts(run);
  const sealed = run.issues.reduce((a, i) => a + i.stages.filter((s) => s.checkpoint).length, 0);
  const shown = run.issues.slice(0, LEDGER_LIMIT);
  const omitted = run.issues.length - shown.length;
  const attention = run.attention.filter((a) => a.actionable).map((a) => ({ a, p: attentionPlain(a) }));
  const info = run.attention.filter((a) => !a.actionable).map((a) => ({ a, p: attentionPlain(a) }));
  const unresolved = run.issues.filter((i) => i.productOutcome !== "reproduced and fixed");
  const restarts = run.driver.crashRecoveries + run.driver.operatorRestarts;
  const recoveryEvents = run.timeline.filter((t) => t.category === "recovery").length;
  const classification =
    run.inference === "real" ? "Real model inference" : run.inference === "fixture" ? "Fixture-driven · no model inference" : run.inference === "none" ? "No inference performed" : "Inference not recorded";
  const statusText = run.status === "completed" ? (run.mode === "watch" ? "Watch session finished" : "Run finished") : run.status === "running" ? "Still running" : run.status === "interrupted" ? "Stopped unexpectedly" : run.status === "unterminated" ? "Ended without a finish record" : run.status === "stale" ? "No recent activity" : "No activity";
  const date = run.window.first ? new Date(run.window.first * 1000).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" }) : "Date not recorded";

  const meta: [string, string, boolean?][] = [
    ["Repository", run.repo.label],
    ["Run", run.id, true],
    ["Date", day(run.window.first)],
    ["Window", `${clock(run.window.first, false)}–${clock(run.window.last, false)} UTC`, true],
    ["Elapsed", dur(run.durations.elapsedS), true],
    ["Active", dur(run.durations.activeS), true],
    ["Idle", run.durations.idleS == null ? "n/a (queue)" : dur(run.durations.idleS), true],
    ["Run state", statusText],
  ];

  const simulated = run.inference === "fixture";
  const reliability: [string, string][] = [
    ["Checkpoints saved", String(sealed)],
    ["Records intact", `${run.integrity.verified} of ${run.integrity.checked}${run.integrity.redacted.length ? ` · ${run.integrity.redacted.length} redacted in export` : ""}${run.integrity.problems.length ? ` · ${run.integrity.problems.length} failed` : ""}`],
    ["Interruptions", String(run.driver.crashRecoveries + (run.status === "interrupted" ? 1 : 0))],
    ["Driver restarts", restarts ? `${restarts} (${run.driver.crashRecoveries} crash, ${run.driver.operatorRestarts} operator)` : "0"],
    ["Recovery events", String(recoveryEvents)],
    [simulated ? "Provider requests (simulated)" : "Provider requests", run.providerRequests == null ? "not recorded" : `${run.providerRequests}${run.budget ? ` of ${run.budget.max}` : ""}`],
    ["Inference cost (provider-reported)", run.reportedCostUsd == null ? "not reported" : `$${run.reportedCostUsd.toFixed(2)}`],
    ["VM cleanup at finish", run.vmCleanupClean == null ? "not recorded" : run.vmCleanupClean ? "Clean · no VMs left" : "VMs remained"],
  ];

  return (
    <article className="brief brief-reveal mx-auto box-border w-[210mm] min-h-[297mm] px-[13mm] pb-[10mm] pt-[11mm] text-[8.6pt] leading-[1.42]" aria-label="The Morning Brief">
      {/* ── Masthead ───────────────────────────────────── */}
      <header className="brief-sec" style={{ ["--i" as string]: 0 }}>
        <div className="mono flex items-center justify-between text-[6.8pt] uppercase tracking-[0.18em] text-[var(--ink-2)]">
          <span className="flex items-center gap-1.5">
            <svg width="11" height="11" viewBox="0 0 24 24" aria-hidden><rect x="1" y="1" width="22" height="22" rx="5" fill="var(--ink)" /><path d="M7 17V7l10 10V7" stroke="var(--paper)" strokeWidth="2.6" fill="none" strokeLinecap="square" /></svg>
            <span className="font-bold tracking-[0.34em] text-[var(--ink)]">NOXX</span>
          </span>
          <span>{date}</span>
        </div>
        <div className="mt-2 h-[2.4px] bg-[var(--brick)]" />
        <div className="flex items-end justify-between gap-4 pb-1.5 pt-2">
          <h1 className="font-[family-name:var(--font-geist-serif)] text-[30pt] leading-[0.95] tracking-[-0.02em]">
            <span className="text-[17pt] italic">The</span> Morning Brief
          </h1>
          <div className="pb-1 text-right">
            <p className={`mono inline-block border px-1.5 py-[2px] text-[6.8pt] font-semibold uppercase tracking-[0.1em] ${run.inference === "real" ? "border-[var(--ink)]" : "border-[var(--b-halt)] text-[var(--b-halt)]"}`}>{classification}</p>
            {run.source === "demo" && <p className="mono mt-1 text-[6.6pt] uppercase tracking-[0.1em] text-[var(--ink-2)]">Recorded run · exported evidence</p>}
          </div>
        </div>
        <Rule heavy />
        <dl className="grid grid-cols-4 gap-x-5 gap-y-1 py-2">
          {meta.map(([k, v, mono]) => (
            <div key={k} className="min-w-0">
              <dt className="mono text-[6.3pt] uppercase tracking-[0.13em] text-[var(--ink-3)]">{k}</dt>
              <dd className={`text-[8.4pt] font-medium leading-tight ${mono ? "mono" : ""} break-words`}>{v}</dd>
            </div>
          ))}
        </dl>
        <Rule />
      </header>

      {/* ── 01 What happened ───────────────────────────── */}
      <Section n="01" title="What happened" i={1} className="pb-2.5 pt-2.5">
        <p className="font-[family-name:var(--font-geist-serif)] text-[18pt] leading-[1.12] tracking-[-0.012em]">{briefHeadline(run)}</p>
        <p className="mt-1.5 max-w-[150mm] text-[9.2pt] leading-[1.45] text-[var(--ink-2)]">{briefExplanation(run)}</p>
        <div className="mt-2.5 grid grid-cols-5 border-t border-[var(--rule)] pt-2" aria-label="Outcome summary">
          {[
            ["Processed", c.processed, ""],
            ["Reproduced and fixed", c.fixed, c.fixed ? ok : ""],
            ["Reproduced only", c.reproducedOnly, c.reproducedOnly ? warn : ""],
            ["Could not reproduce", c.notReproduced, ""],
            ["Need you", c.attention, c.attention ? bad : ""],
          ].map(([label, n, cls], k) => (
            <div key={String(label)} className={k ? "border-l border-[var(--rule)] pl-3" : ""}>
              <p className={`mono text-[17pt] font-semibold leading-none tabular-nums ${cls}`}>{String(n)}</p>
              <p className="mt-1 text-[7.4pt] text-[var(--ink-2)]">{String(label)}</p>
            </div>
          ))}
        </div>
      </Section>
      <Rule />

      {/* ── 02 What was verified ───────────────────────── */}
      <Section n="02" title="What was verified" i={2} className="py-2.5">
        {c.notEligible > 0 && <p className="mb-1 text-[7.4pt] text-[var(--ink-3)]">{c.notEligible} further item{c.notEligible === 1 ? "" : "s"} found but not admitted; see section 03.</p>}
        {shown.length === 0 ? (
          <p className="text-[8.4pt] text-[var(--ink-2)]">No issue was admitted, so nothing was verified.</p>
        ) : (
          <table className="w-full border-collapse text-[8pt]">
            <thead>
              <tr className="border-b border-[var(--rule-strong)] text-left">
                {["Issue", "Reproduction", "Repair", "Regression", "Quality gate", "Outcome"].map((h, k) => (
                  <th key={h} className={`mono whitespace-nowrap pb-1 pr-2 text-[6.3pt] font-semibold uppercase tracking-[0.1em] text-[var(--ink-3)] ${k === 0 ? "w-[33%]" : ""}`}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map((i) => {
                const rep = proofCell(i, "reproduced");
                const fix = repairCell(i);
                const reg = proofCell(i, "regression");
                const gate = gateCell(i);
                const out = outcomeText(i);
                return (
                  <tr key={i.id} className="border-b border-[var(--rule)] align-top">
                    <td className="py-1.5 pr-3">
                      <span className="mono text-[var(--ink-3)]">#{i.id}</span> <span className="font-medium">{i.title ?? "Untitled"}</span>
                    </td>
                    <td className={`py-1.5 pr-2 ${rep.cls}`}>{rep.text === "Pass" ? "Reproduced" : rep.text === "Fail" ? "Not reproduced" : rep.text}</td>
                    <td className={`mono py-1.5 pr-2 text-[7.4pt] ${fix.cls}`}>{fix.text}</td>
                    <td className={`py-1.5 pr-2 ${reg.cls}`}>{reg.text}</td>
                    <td className={`py-1.5 pr-2 ${gate.cls}`}>{gate.text}</td>
                    <td className={`py-1.5 font-semibold ${out.cls}`}>{out.text}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        {omitted > 0 && <p className="mt-1 text-[7.4pt] text-[var(--ink-2)]">{omitted} more issue{omitted === 1 ? " is" : "s are"} not listed on this page; the counts above include all {run.issues.length}. The complete ledger is in the Issue Queue for run {run.id}.</p>}
        {shown.length > 0 && (
          <div className="mt-2 grid grid-cols-2 gap-x-6 gap-y-2">
            {shown.slice(0, 4).map((i) =>
              i.excludedRecords.length ? (
                <p key={i.id} className="text-[7.6pt]"><span className="font-medium">#{i.id}</span> <span className={bad}>verification excluded</span>: {i.excludedRecords.join(", ")} failed integrity checks.</p>
              ) : (
                <dl key={i.id} className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-px text-[7.4pt]">
                  <dt className="col-span-2 mb-0.5 font-medium text-[var(--ink)]">#{i.id} <span className="mono font-normal text-[var(--ink-2)]">{i.baseline?.slice(0, 7) ?? "—"} → {i.candidate?.slice(0, 7) ?? "no candidate"}</span></dt>
                  <dt className="text-[var(--ink-3)]">Reproducer</dt>
                  <dd className="mono break-words"><span className="break-all">{i.reproducerPath ?? "—"}</span> · {i.reproducerSha256?.slice(0, 12) ?? "—"}{i.proof.find((p) => p.key === "integrity")?.state === "verified" ? <span className={`${ok} whitespace-nowrap`}> · unchanged</span> : null}</dd>
                  <dt className="text-[var(--ink-3)]">Original test</dt>
                  <dd className="mono">exit {i.baselineOutput?.rc ?? "—"} before → {i.candidateOutput?.reproRc != null ? `exit ${i.candidateOutput.reproRc} after` : "not run on a change"}</dd>
                  <dt className="text-[var(--ink-3)]">Existing tests</dt>
                  <dd className="mono">{i.candidateOutput?.testsRc != null ? `exit ${i.candidateOutput.testsRc}` : "not run"}</dd>
                  <dt className="text-[var(--ink-3)]">SonarQube</dt>
                  <dd className="mono break-all">{i.sonar ? `${i.sonar.status}${i.sonar.analysisId ? ` · ${i.sonar.analysisId}` : ""}` : "not recorded"}</dd>
                </dl>
              ),
            )}
          </div>
        )}
        {shown.length > 4 && <p className="mt-1 text-[7.4pt] text-[var(--ink-2)]">Verification detail for {shown.length - 4} more issue{shown.length - 4 === 1 ? "" : "s"} is in the Proof Engine.</p>}
      </Section>
      <Rule />

      {/* ── 03 What remains unresolved ─────────────────── */}
      <Section n="03" title="What remains unresolved" i={3} className="py-2.5">
        {unresolved.length === 0 && info.length === 0 ? (
          <p className="text-[8.4pt]">Nothing. Every admitted issue was reproduced and verified fixed.</p>
        ) : (
          <ul className="space-y-[3px] text-[8pt]">
            {unresolved.map((i) => {
              const p = issuePlain(i);
              return (
                <li key={i.id} className="grid grid-cols-[34px_1fr] gap-1">
                  <span className="mono text-[var(--ink-3)]">#{i.id}</span>
                  <span><span className="font-semibold">{p.headline}</span> <span className="text-[var(--ink-2)]">{p.explanation}</span>{(i.failedGates[0] ?? i.reason) && <span className="mono text-[6.8pt] text-[var(--ink-3)]"> [{i.failedGates[0] ?? i.reason}]</span>}</span>
                </li>
              );
            })}
            {info.map(({ a, p }) => (
              <li key={a.id} className="grid grid-cols-[34px_1fr] gap-1 text-[var(--ink-2)]">
                <span className="mono text-[var(--ink-3)]">{a.issue != null ? `#${a.issue}` : "·"}</span>
                <span><span className="font-medium text-[var(--ink)]">{cap(p.title.replace(/^#\d+\s*/, ""))}</span> <span className="text-[var(--ink-3)]">(no action needed)</span> <span className="mono text-[6.8pt] text-[var(--ink-3)]">[{p.technical}]</span></span>
              </li>
            ))}
          </ul>
        )}
      </Section>
      <Rule />

      {/* ── 04 How execution behaved ───────────────────── */}
      <Section n="04" title="How execution behaved" i={4} className="py-2.5">
        <dl className="grid grid-cols-2 gap-x-6 text-[7.8pt]">
          {reliability.map(([k, v]) => (
            <div key={k} className="flex justify-between gap-3 border-b border-[var(--rule)] py-[2.5px]">
              <dt className="text-[var(--ink-2)]">{k}</dt>
              <dd className={`mono text-right ${v.startsWith("not ") ? muted : ""}`}>{v}</dd>
            </div>
          ))}
        </dl>
        <ExecutionStrip run={run} />
      </Section>
      <Rule />

      {/* ── 05 What you need to do ─────────────────────── */}
      <Section n="05" title="What you need to do" i={5} className="pb-3 pt-2.5">
        {attention.length === 0 ? (
          <p className="text-[8.6pt]">Nothing is waiting on you.</p>
        ) : (
          <ol className="space-y-1.5">
            {attention.map(({ a, p }, k) => (
              <li key={a.id} className="grid grid-cols-[18px_1fr] gap-1.5 border-l-[2.4px] border-[var(--brick)] pl-2.5">
                <span className="font-[family-name:var(--font-geist-serif)] text-[11pt] italic leading-none text-[var(--brick)]">{k + 1}</span>
                <div>
                  <p className="text-[8.8pt] font-semibold leading-snug">{p.title}</p>
                  <p className="text-[8pt] leading-snug text-[var(--ink-2)]">{p.body}</p>
                  {a.command && <p className="mono mt-0.5 break-all text-[6.8pt] text-[var(--ink-2)]">$ {a.command}</p>}
                </div>
              </li>
            ))}
          </ol>
        )}
      </Section>

      {/* ── Provenance ─────────────────────────────────── */}
      <footer className="brief-sec avoid-break" style={{ ["--i" as string]: 6 }}>
        <Rule heavy />
        <dl className="mono grid grid-cols-[auto_1fr_auto_1fr] gap-x-3 gap-y-[2px] pt-1.5 text-[6.4pt] leading-snug text-[var(--ink-2)]">
          <dt className="text-[var(--ink-3)]">GENERATED</dt>
          <dd>{run.window.generatedAt ?? "no backend report; composed from records"}</dd>
          <dt className="text-[var(--ink-3)]">RUN</dt>
          <dd className="break-all">{run.id}{run.queueId ? ` · queue ${run.queueId}` : ""}</dd>
          <dt className="text-[var(--ink-3)]">EVIDENCE</dt>
          <dd>{run.source === "demo" ? "Exported state directory, local paths removed" : "Noxx state directory"}: events.jsonl and hashed stage records</dd>
          <dt className="text-[var(--ink-3)]">INFERENCE</dt>
          <dd>{classification}</dd>
          <dt className="text-[var(--ink-3)]">FULL EVIDENCE</dt>
          <dd className="col-span-3">Noxx › {run.id} › Proof Engine and Execution Replay. Identifiers here are shortened where marked; full values are in the evidence views.</dd>
        </dl>
      </footer>
    </article>
  );
}
