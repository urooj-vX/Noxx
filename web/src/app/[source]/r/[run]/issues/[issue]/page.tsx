import { ExternalLink, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { RunNotices } from "@/components/shell/notices";
import { LiveSync } from "@/components/shell/live-sync";
import { TopBar } from "@/components/shell/topbar";
import { Hash } from "@/components/ui/copy";
import { PROOF_LABEL, ProofGlyph, STAGE_LABEL, StageGlyph } from "@/components/ui/glyphs";
import { Details, Field, InferenceTag, OutcomeTag, Panel, SafeText } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import { issuePlain } from "@/lib/domain/plain";
import { issueSentence } from "@/lib/domain/narrative";
import { clock, day, dur } from "@/lib/format";
import { href } from "@/lib/nav";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function IssuePage({ params }: { params: Promise<{ source: string; run: string; issue: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  const issue = run?.issues.find((i) => String(i.id) === p.issue);
  if (!src || !run || !issue) notFound();
  const runs = await listRuns(src);
  const events = run.timeline.filter((t) => t.issue === issue.id);
  const attention = run.attention.filter((a) => a.issue === issue.id);
  const plain = issuePlain(issue);
  return (
    <>
      <TopBar run={run} runs={runs} title={`Issue #${issue.id}`} />
      <RunNotices run={run} />
      <LiveSync source={src} run={run.id} status={run.status} />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto flex max-w-[1480px] flex-col gap-3 p-4">
          <section className="flex flex-col gap-4 px-1 pt-3 lg:flex-row lg:items-start">
            <div className="min-w-0 flex-1">
              <p className="label mb-2">
                {issue.sourceLabel}
                {issue.githubRepo ? ` · ${issue.githubRepo}` : ""}
                {issue.author ? ` · opened by ${issue.author}` : ""}
                {issue.fetchedAt ? ` · fetched ${issue.fetchedAt}` : ""}
              </p>
              <h2 className="text-balance text-[26px] font-semibold leading-tight tracking-[-0.02em]">
                <span className="font-mono font-normal text-fg-3">#{issue.id}</span> {issue.title ?? "Untitled issue"}
              </h2>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <OutcomeTag value={issue.productOutcome} size="lg" excluded={issue.excludedRecords.length > 0} />
                <InferenceTag value={issue.inference} />
                {issue.outcome && <span className="font-mono text-[11.5px] text-fg-3">{issue.outcome}</span>}
              </div>
              <p className="mt-4 flex items-start gap-2.5 text-[17px] font-medium leading-snug"><StatusGlyph kind={plain.kind} size={18} className="mt-0.5" />{plain.headline}</p>
              <p className="mt-1 max-w-[860px] text-[14px] leading-relaxed text-fg-2">{plain.explanation}</p>
              <Details summary="Technical summary" className="mt-2"><p className="max-w-[860px] text-[13px] leading-relaxed text-fg-2">{issueSentence(issue)}</p></Details>
            </div>
            <div className="flex shrink-0 gap-2">
              {issue.isGithub && issue.url && (
                <a href={issue.url} target="_blank" rel="noopener noreferrer" className="inline-flex h-8 items-center gap-2 rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3">
                  <ExternalLink size={14} /> Original issue
                </a>
              )}
              <Link href={href(src, "proof", run.id, issue.id)} className="inline-flex h-8 items-center gap-2 rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink hover:brightness-110">
                <ShieldCheck size={14} /> Proof Engine
              </Link>
            </div>
          </section>

          <div className="grid grid-cols-1 items-start gap-3 lg:grid-cols-[minmax(0,1fr)_400px]">
            <div className="flex min-w-0 flex-col gap-3">
              <Panel title="Original description" meta="untrusted input, shown as text">
                <div className="max-h-[420px] overflow-y-auto p-4 text-[13.5px] leading-relaxed text-fg-2">
                  {issue.body ? <SafeText text={issue.body} /> : <span className="text-fg-3">No description recorded.</span>}
                </div>
              </Panel>
              <Panel title="Execution history" meta={`${events.length} recorded events`}>
                <ol className="divide-y divide-line/60">
                  {events.map((e) => (
                    <li key={e.id} className="flex items-start gap-3 px-4 py-2">
                      <span className="w-[62px] shrink-0 font-mono text-[11.5px] tabular text-fg-3">{clock(e.t)}</span>
                      <span className="min-w-0 flex-1">
                        <span className="text-[13px]">{e.title}</span>
                        {e.detail && <span className="block truncate text-[12px] text-fg-3">{e.detail}</span>}
                      </span>
                      <span className="shrink-0 font-mono text-[11px] text-fg-3">{e.source}</span>
                    </li>
                  ))}
                </ol>
              </Panel>
            </div>
            <div className="flex flex-col gap-3">
              <Panel title="Reproduction eligibility">
                <dl className="divide-y divide-line/60 px-4 py-1">
                  <Field label="Reproducer" mono>{issue.reproducerPath ?? "none supplied"}</Field>
                  <Field label="Reproducer SHA-256"><Hash value={issue.reproducerSha256} len={12} /></Field>
                  <Field label="Expected failure" mono>{issue.expectedFailure ?? "—"}</Field>
                  <Field label="Test command" mono>{issue.testsCommand?.join(" ") ?? "—"}</Field>
                  <Field label="Baseline"><Hash value={issue.baseline} /></Field>
                  <Field label="Upstream"><Hash value={issue.upstream} /></Field>
                  <Field label="Candidate"><Hash value={issue.candidate} /></Field>
                  <Field label="Request budget" mono>{issue.budget.used ?? "—"} / {issue.budget.max ?? "—"}</Field>
                </dl>
              </Panel>
              <Panel title="Stages">
                <ol className="divide-y divide-line/60">
                  {issue.stages.map((s) => (
                    <li key={s.name} className="flex items-center gap-3 px-4 py-2">
                      <StageGlyph status={s.status} />
                      <span className="w-20 text-[13px] capitalize">{s.name}</span>
                      <span className="min-w-0 flex-1 truncate text-[12px] text-fg-3" title={s.note}>{s.note}</span>
                      <span className="shrink-0 text-[11.5px] text-fg-2">{s.checkpoint ? dur(s.durationS) : STAGE_LABEL[s.status]}</span>
                    </li>
                  ))}
                </ol>
              </Panel>
              <Panel title="Verification">
                <ol className="space-y-1 p-3">
                  {issue.proof.map((pr) => (
                    <li key={pr.key} className="flex items-center gap-2 text-[12.5px]">
                      <ProofGlyph state={pr.state} size={14} />
                      <span className="min-w-0 flex-1 truncate">{pr.title}</span>
                      <span className="text-fg-3">{PROOF_LABEL[pr.state]}</span>
                    </li>
                  ))}
                </ol>
              </Panel>
              <Panel title="Human attention">
                <div className="p-3">
                  {attention.length ? (
                    <ul className="space-y-1.5">
                      {attention.map((a) => (
                        <li key={a.id} className={`rounded-md border px-3 py-2 text-[12.5px] ${a.actionable ? "border-warn/30 bg-warn-dim/50" : "border-line"}`}>
                          <p className="font-medium">{a.title}</p>
                          <p className="text-fg-2">{a.detail}</p>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-[12.5px] text-fg-3">Nothing requires a human for this issue.</p>
                  )}
                </div>
              </Panel>
              {issue.dispatches.length > 0 && (
                <Panel title="Omega dispatches">
                  <ul className="divide-y divide-line/60">
                    {issue.dispatches.map((d) => (
                      <li key={d.omegaRunId ?? d.t} className="px-4 py-2 text-[12px]">
                        <span className="text-fg-2">{d.kind.replace(/_/g, " ")}</span>
                        <span className="ml-2 font-mono text-fg-3">{d.t ? `${day(Date.parse(d.t) / 1000)} ${d.t.slice(11, 19)}` : ""}</span>
                        <div className="mt-0.5"><Hash value={d.omegaRunId} len={22} className="text-[11.5px] text-fg-3" /></div>
                      </li>
                    ))}
                  </ul>
                </Panel>
              )}
            </div>
          </div>
        </div>
      </main>
    </>
  );
}
