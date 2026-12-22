import { ArrowUpRight, CircleAlert, CircleCheck, CircleDashed, CircleX, GitCommitHorizontal, Info } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { DiffViewer } from "@/components/proof/diff-viewer";
import { Details, SafeText } from "@/components/ui/kit";
import type { CandidateFiles } from "@/lib/evidence/git-blobs";
import type { Check, Fact, Handover, HandoverIssue, Tone } from "@/lib/domain/handover";
import { dur } from "@/lib/format";

/**
 * The engineering handover report, read on screen first. Five numbered sections, one reading column, and evidence
 * one click away. Text an issue author or a model wrote is rendered with SafeText (no HTML) and is always labelled
 * with who wrote it.
 */
export const TONE: Record<Tone, string> = { ok: "text-ok", warn: "text-warn", bad: "text-bad", muted: "text-fg-3", neutral: "text-fg" };

function ToneIcon({ tone, size = 15 }: { tone: Tone; size?: number }) {
  const cls = `${TONE[tone]} shrink-0`;
  if (tone === "ok") return <CircleCheck size={size} className={cls} aria-hidden />;
  if (tone === "bad") return <CircleX size={size} className={cls} aria-hidden />;
  if (tone === "warn") return <CircleAlert size={size} className={cls} aria-hidden />;
  return <CircleDashed size={size} className={cls} aria-hidden />;
}

function Section({ n, id, title, lead, children }: { n: number; id: string; title: string; lead?: string; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="handover-sec scroll-mt-20 border-t border-line pt-8">
      <h2 id={id} className="flex items-baseline gap-3 text-[20px] font-semibold tracking-[-0.015em] text-fg">
        <span className="font-mono text-[13px] font-medium text-accent">{String(n).padStart(2, "0")}</span>
        {title}
      </h2>
      {lead && <p className="mt-1 text-[13.5px] text-fg-3">{lead}</p>}
      <div className="mt-5">{children}</div>
    </section>
  );
}

function Facts({ facts, cols = 2 }: { facts: Fact[]; cols?: 2 | 3 }) {
  return (
    <dl className={`grid grid-cols-1 gap-x-8 sm:grid-cols-2 ${cols === 3 ? "lg:grid-cols-3" : ""}`}>
      {facts.map((f) => (
        <div key={f.label} className="flex items-baseline justify-between gap-4 border-b border-line/70 py-2">
          <dt className="shrink-0 text-[13px] text-fg-3">{f.label}</dt>
          <dd className={`min-w-0 break-words text-right text-[13.5px] ${f.mono ? "font-mono text-[12.5px]" : ""} ${TONE[f.tone ?? "neutral"]}`}>{f.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function Sub({ title, children, aside }: { title: string; children: ReactNode; aside?: ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-x-6 gap-y-2 border-t border-line/60 py-5 md:grid-cols-[180px_minmax(0,1fr)]">
      <h4 className="text-[13px] font-medium text-fg-2">
        {title}
        {aside && <span className="mt-1 block text-[12px] font-normal text-fg-3">{aside}</span>}
      </h4>
      <div className="min-w-0 text-[14px] leading-relaxed text-fg">{children}</div>
    </div>
  );
}

function Checks({ checks }: { checks: Check[] }) {
  return (
    <ul className="divide-y divide-line/60 overflow-hidden rounded-lg border border-line">
      {checks.map((c) => (
        <li key={c.title} className="flex items-start gap-3 px-3.5 py-2.5">
          <ToneIcon tone={c.tone} />
          <span className="min-w-0 flex-1">
            <span className="flex flex-wrap items-baseline justify-between gap-x-3">
              <span className="text-[13.5px] text-fg">{c.title}</span>
              <span className={`text-[12.5px] font-medium ${TONE[c.tone]}`}>{c.result}</span>
            </span>
            {c.detail && <span className="mt-0.5 block text-[12.5px] leading-snug text-fg-3">{c.detail}</span>}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** The first paragraph, cut at a sentence boundary near 520 characters when longer. */
function firstPara(t: string): string {
  const p = t.split(/\n\s*\n/)[0]!.trim();
  if (p.length <= 600) return p === t.trim() ? t : p;
  const cut = p.slice(0, 560).lastIndexOf(". ");
  return cut > 200 ? p.slice(0, cut + 1) : p.slice(0, 560) + " …";
}

function Pre({ text, label }: { text: string; label: string }) {
  return (
    <pre tabIndex={0} role="region" aria-label={label} className="max-h-[320px] overflow-auto rounded-md border border-line bg-canvas p-3 font-mono text-[11.5px] leading-relaxed text-fg-2">
      {text}
    </pre>
  );
}

function IssueReport({ i, files, links }: { i: HandoverIssue; files: CandidateFiles | null; links: { proof: string; replay: string; issue: string } }) {
  return (
    <article aria-labelledby={`issue-${i.id}`} className="mt-2 rounded-xl border border-line bg-s1">
      <header className="border-b border-line px-5 py-4">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className={`inline-flex items-center gap-1.5 text-[13px] font-medium ${TONE[i.outcome.tone]}`}>
            <ToneIcon tone={i.outcome.tone} size={14} /> {i.outcome.text}
          </span>
          {i.url && (
            <a href={i.url} target="_blank" rel="noreferrer noopener" className="ml-auto inline-flex items-center gap-1 text-[12.5px] text-fg-3 hover:text-fg">
              {i.repo ? `${i.repo}#${i.id}` : `Issue #${i.id}`} on GitHub <ArrowUpRight size={12} aria-hidden />
            </a>
          )}
        </div>
        <h3 id={`issue-${i.id}`} className="mt-2 text-balance text-[18px] font-semibold leading-snug tracking-[-0.01em]">
          <span className="font-mono text-[14px] font-normal text-fg-3">#{i.id}</span> {i.title}
        </h3>
        <p className="mt-1.5 text-[13.5px] text-fg-2">{i.explanation}</p>
      </header>
      <div className="px-5">
        <Sub title="Problem statement" aside={i.author ? `Written by ${i.author} on GitHub${i.fetchedAt ? `, fetched ${i.fetchedAt.replace("T", " ").replace("Z", " UTC")}` : ""}` : "From the GitHub issue"}>
          {i.problem ? (
            <>
              <SafeText text={i.problem.excerpt} className="text-[13.5px] text-fg-2" />
              {i.problem.truncated && (
                <Details summary="Read the full issue text" className="mt-2">
                  <SafeText text={i.problem.full} className="max-h-[360px] overflow-auto rounded-md border border-line bg-canvas p-3 text-[12.5px] text-fg-2" />
                </Details>
              )}
            </>
          ) : (
            <span className="text-fg-3">Not recorded.</span>
          )}
        </Sub>
        <Sub title="Reproduction" aside="On the original code, in a fresh virtual machine">
          <p className={`flex items-start gap-2 ${TONE[i.reproduction.tone]}`}><ToneIcon tone={i.reproduction.tone} /> <span>{i.reproduction.result}</span></p>
          <dl className="mt-2 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-[12.5px]">
            <dt className="text-fg-3">Failing test</dt>
            <dd className="break-all font-mono text-fg-2">{i.reproduction.reproducer ?? "Not recorded"}</dd>
            <dt className="text-fg-3">Command</dt>
            <dd className="break-all font-mono text-fg-2">{i.reproduction.command ?? "Not recorded"}</dd>
            {i.reproduction.expectedFailure && (
              <>
                <dt className="text-fg-3">Expected failure</dt>
                <dd className="break-all font-mono text-fg-2">{i.reproduction.expectedFailure}</dd>
              </>
            )}
          </dl>
          {i.reproduction.outputTail && (
            <Details summary="Output on the original code" className="mt-2">
              <Pre text={i.reproduction.outputTail} label="Reproducer output on the original code" />
            </Details>
          )}
        </Sub>
        <Sub title="Root cause" aside="Where established by evidence">
          <p className="flex items-start gap-2 text-[13.5px] text-fg-2"><Info size={15} className="mt-0.5 shrink-0 text-fg-3" aria-hidden /> {i.rootCause.note}</p>
          {i.rootCause.modelAccount && (
            <blockquote className="mt-3 border-l-2 border-line-strong pl-3.5">
              <p className="mb-1 text-[11.5px] font-medium uppercase tracking-[0.08em] text-fg-3">The model&apos;s account · unverified</p>
              <SafeText text={firstPara(i.rootCause.modelAccount)} className="text-[13px] text-fg-2" />
              {firstPara(i.rootCause.modelAccount) !== i.rootCause.modelAccount && (
                <Details summary="Read the model's full account" className="mt-2">
                  <SafeText text={i.rootCause.modelAccount} className="text-[12.5px] text-fg-2" />
                </Details>
              )}
              <p className="mt-2 text-[12px] text-fg-3">Anything the model says about its own test runs happened inside its sandbox. Noxx&apos;s own verification is below and is separate.</p>
            </blockquote>
          )}
        </Sub>
        <Sub title="Proposed repair" aside={i.repair ? "Unpublished. Nothing was pushed." : undefined}>
          {i.repair ? (
            <>
              <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-[12.5px]">
                <dt className="text-fg-3">Candidate</dt>
                <dd className="flex items-center gap-1.5 break-all font-mono text-fg"><GitCommitHorizontal size={13} className="text-fg-3" aria-hidden />{i.repair.candidate}</dd>
                <dt className="text-fg-3">On top of</dt>
                <dd className="break-all font-mono text-fg-2">{i.repair.baseline ?? "Not recorded"}</dd>
                <dt className="text-fg-3">Changed files</dt>
                <dd className="break-all font-mono text-fg-2">{i.repair.files.join(", ") || "None recorded"}</dd>
                <dt className="text-fg-3">Written by</dt>
                <dd className="text-fg-2">{i.repair.inference === "fixture" ? "A test fixture (no AI model)" : `${i.repair.model ?? "Model not recorded"}${i.repair.provider ? ` via ${i.repair.provider}` : ""}`} · {i.repair.attempts}</dd>
              </dl>
              <div className="mt-4 overflow-hidden rounded-lg border border-line bg-canvas">
                <DiffViewer files={files} />
              </div>
            </>
          ) : (
            <p className="text-[13.5px] text-fg-2">{i.repairNote}</p>
          )}
        </Sub>
        <Sub title="Verification" aside="Each check re-run by Noxx, not taken from the model">
          <Checks checks={i.checks} />
          {i.gate && (
            <div className="mt-3 rounded-lg border border-line px-3.5 py-3">
              <p className="text-[13px] text-fg">SonarQube quality gate: <span className="font-medium">{i.gate.status}</span>{i.gate.analysis && <span className="font-mono text-[11.5px] text-fg-3"> · analysis {i.gate.analysis}</span>}</p>
              <ul className="mt-1.5 space-y-0.5 text-[12.5px]">
                {i.gate.conditions.map((c) => (
                  <li key={c.metric} className="flex items-center gap-2"><ToneIcon tone={c.tone} size={12} /><span className="text-fg-2">{c.metric}</span><span className="ml-auto font-mono text-fg-3">{c.result}</span></li>
                ))}
              </ul>
            </div>
          )}
          <p className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-[12.5px]">
            <Link href={links.proof} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Full proof and hashes</Link>
            <Link href={links.replay} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Replay the run</Link>
            <Link href={links.issue} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Issue detail</Link>
          </p>
        </Sub>
        <Sub title="Remaining risks" aside="And limitations of this evidence">
          {i.risks.length ? (
            <ul className="list-disc space-y-1 pl-5 text-[13.5px] text-fg-2 marker:text-fg-3">
              {i.risks.map((r) => <li key={r}>{r}</li>)}
            </ul>
          ) : (
            <p className="text-[13.5px] text-fg-3">None recorded.</p>
          )}
        </Sub>
      </div>
    </article>
  );
}

function TimeSplit({ split }: { split: Handover["operations"]["split"] }) {
  const { activeS, idleS, downtimeS, elapsedS } = split;
  if (!elapsedS || activeS == null) return null;
  const pct = (v: number | null) => `${Math.max(0, ((v ?? 0) / elapsedS) * 100).toFixed(2)}%`;
  return (
    <figure className="mb-5" aria-label="How the time was spent">
      <div className="flex h-2.5 overflow-hidden rounded-full bg-s3">
        <span className="bg-accent" style={{ width: pct(activeS) }} />
        <span className="bg-fg-3/40" style={{ width: pct(idleS) }} />
        <span className="bg-bad/60" style={{ width: pct(downtimeS) }} />
      </div>
      <figcaption className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-[12.5px] text-fg-3">
        <span className="flex items-center gap-1.5"><span className="size-2 rounded-full bg-accent" />Active work {dur(activeS)}</span>
        {idleS != null && <span className="flex items-center gap-1.5"><span className="size-2 rounded-full bg-fg-3/60" />Monitoring and idle {dur(idleS)}</span>}
        {!!downtimeS && <span className="flex items-center gap-1.5"><span className="size-2 rounded-full bg-bad/60" />Down {dur(downtimeS)}</span>}
        <span className="ml-auto font-mono">of {dur(elapsedS)}</span>
      </figcaption>
    </figure>
  );
}

function List({ items, empty, tone }: { items: string[]; empty: string; tone: Tone }) {
  if (!items.length) return <p className="text-[13.5px] text-fg-3">{empty}</p>;
  return (
    <ul className="space-y-1.5">
      {items.map((t) => (
        <li key={t} className="flex items-start gap-2 text-[13.5px] text-fg"><ToneIcon tone={tone} size={14} /><span className="min-w-0 break-words">{t}</span></li>
      ))}
    </ul>
  );
}

export function HandoverReport({ h, files, links }: { h: Handover; files: Record<number, CandidateFiles | null>; links: (issue: number) => { proof: string; replay: string; issue: string } }) {
  return (
    <article aria-label="Engineering handover report" className="handover mx-auto max-w-[920px] px-5 pb-24 pt-8 sm:px-8">
      <header>
        <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-fg-3">
          <span className="font-mono uppercase tracking-[0.14em] text-accent">The Morning Brief</span>
          <span>{h.inference}</span>
          {h.recorded && <span>Recorded run · nothing is executing</span>}
        </p>
        <h1 className="mt-3 text-balance text-[clamp(26px,3.4vw,36px)] font-semibold leading-[1.1] tracking-[-0.025em]">{h.summary.headline}</h1>
        <p className="mt-2 max-w-[680px] text-[15px] leading-snug text-fg-2">{h.summary.explanation}</p>
        <p className="mt-3 text-[13px] text-fg-3">
          {h.repoUrl ? <a href={h.repoUrl} target="_blank" rel="noreferrer noopener" className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">{h.repo}</a> : h.repo} · <span className="font-mono">{h.runId}</span> · {h.window.start} → {h.window.end}
        </p>
      </header>

      <div className="mt-6 rounded-xl border border-accent/40 bg-accent/[0.06] px-5 py-4">
        <p className="text-[12px] font-medium uppercase tracking-[0.1em] text-accent">Recommended next action</p>
        <p className="mt-1 text-[16px] font-medium text-fg">{h.summary.next.title}</p>
        <p className="mt-1 text-[13.5px] text-fg-2">{h.summary.next.body}</p>
      </div>

      <div className="mt-10 space-y-12">
        <Section n={1} id="summary" title="Executive summary">
          <Facts facts={h.summary.facts} />
        </Section>

        <Section n={2} id="issues" title="Issue-by-issue analysis" lead="From the issue as written, to the failing test, the proposed change and its verification.">
          {h.issues.length === 0 && <p className="text-[14px] text-fg-3">No issue was admitted, so there is nothing to analyse.</p>}
          <div className="space-y-6">
            {h.issues.map((i) => <IssueReport key={i.id} i={i} files={files[i.id] ?? null} links={links(i.id)} />)}
          </div>
          {h.notEligible.length > 0 && (
            <Details summary={`${h.notEligible.length} issue${h.notEligible.length === 1 ? " was" : "s were"} found but not admitted`} className="mt-4">
              <ul className="space-y-1 text-[13px] text-fg-2">{h.notEligible.map((n) => <li key={n.id}><span className="font-mono text-fg-3">#{n.id}</span> {n.reason}</li>)}</ul>
            </Details>
          )}
        </Section>

        <Section n={3} id="qa" title="Verification and quality assurance" lead="What was proven, on which exact code, and where the evidence is.">
          {h.issues.length === 0 ? (
            <p className="text-[14px] text-fg-3">Nothing was verified.</p>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-line">
              <table className="w-full min-w-[560px] text-left text-[13px]">
                <thead className="border-b border-line bg-s1 text-[12px] text-fg-3">
                  <tr>
                    <th scope="col" className="px-3 py-2 font-medium">Issue</th>
                    {["Original code", "Candidate", "Existing tests", "Quality gate", "Isolation and provenance"].map((t) => <th key={t} scope="col" className="px-3 py-2 font-medium">{t}</th>)}
                  </tr>
                </thead>
                <tbody className="divide-y divide-line/60">
                  {h.issues.map((i) => {
                    const c = (title: string) => i.checks.find((x) => x.title === title);
                    const cell = (x: Check | undefined, ok: string) => <td className={`px-3 py-2 ${TONE[x?.tone ?? "muted"]}`}>{x?.result === "Passed" ? ok : x?.result ?? "Not run"}</td>;
                    const prov = [c("Candidate revision established"), c("Reproducer integrity verified")];
                    const provTone: Tone = prov.every((x) => x?.tone === "ok") ? "ok" : prov.some((x) => x?.tone === "bad") ? "bad" : "muted";
                    return (
                      <tr key={i.id}>
                        <th scope="row" className="px-3 py-2 font-mono font-normal text-fg-2">#{i.id}</th>
                        {cell(c("Original defect reproduced"), "Test failed (bug confirmed)")}
                        {cell(c("Same reproducer executed against candidate"), "Same test passes")}
                        {cell(c("Existing regression tests evaluated"), "Pass")}
                        <td className={`px-3 py-2 ${TONE[i.gate ? (i.gate.status.startsWith("Passed, bound") ? "ok" : "warn") : "muted"]}`}>{i.gate ? i.gate.status.replace(", bound to this candidate", "") : "Not evaluated"}</td>
                        <td className={`px-3 py-2 ${TONE[provTone]}`}>{provTone === "ok" ? "Fresh VM · test unchanged · commit bound" : provTone === "bad" ? "Failed" : "Not established"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Section>

        <Section n={4} id="ops" title="Operational summary" lead="How the shift spent its time and its budget.">
          <TimeSplit split={h.operations.split} />
          <Facts facts={h.operations.facts} />
        </Section>

        <Section n={5} id="handover" title="Human handover">
          <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
            <div><h3 className="mb-2 text-[14px] font-medium">Ready for your review</h3><List items={h.handover.ready} empty="Nothing is ready for review." tone="ok" /></div>
            <div><h3 className="mb-2 text-[14px] font-medium">Needs your intervention</h3><List items={h.handover.intervention} empty="Nothing is waiting on you." tone="warn" /></div>
            <div><h3 className="mb-2 text-[14px] font-medium">Still unresolved</h3><List items={h.handover.unresolved} empty="Nothing is unresolved." tone="muted" /></div>
            <div>
              <h3 className="mb-2 text-[14px] font-medium">What to do next</h3>
              <ol className="list-decimal space-y-1.5 pl-5 text-[13.5px] text-fg marker:font-mono marker:text-fg-3">{h.handover.next.map((t) => <li key={t}>{t}</li>)}</ol>
            </div>
          </div>
        </Section>

        <footer className="border-t border-line pt-5 text-[12px] leading-relaxed text-fg-3">
          {h.provenance.map((p) => <p key={p}>{p}</p>)}
          <p>Noxx never pushes, opens pull requests or comments on GitHub.</p>
        </footer>
      </div>
    </article>
  );
}
