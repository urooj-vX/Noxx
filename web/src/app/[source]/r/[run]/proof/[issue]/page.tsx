import { notFound } from "next/navigation";
import Link from "next/link";
import { BeforeAfter } from "@/components/proof/compare";
import { DiffViewer } from "@/components/proof/diff-viewer";
import { QualityGate } from "@/components/proof/gate";
import { ProofChain } from "@/components/proof/proof-chain";
import { RunNotices } from "@/components/shell/notices";
import { ScreenGuide } from "@/components/shell/screen-guide";
import { TopBar } from "@/components/shell/topbar";
import { Details, InferenceTag, OutcomeTag, Panel } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import { issuePlain, proofSummary } from "@/lib/domain/plain";
import { PROOF_LABEL } from "@/components/ui/glyphs";
import { issueSentence } from "@/lib/domain/narrative";
import { listRuns, loadCandidateFiles, loadRun, parseSource } from "@/lib/server/runs";
import { href } from "@/lib/nav";

export default async function ProofPage({ params }: { params: Promise<{ source: string; run: string; issue: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  const issue = run?.issues.find((i) => String(i.id) === p.issue);
  if (!src || !run || !issue) notFound();
  const [runs, files] = await Promise.all([listRuns(src), loadCandidateFiles(src, run.id, issue.id)]);
  const plain = issuePlain(issue);
  const tally = (["verified", "failed", "incomplete", "not_evaluated"] as const).map((s) => [s, issue.proof.filter((x) => x.state === s).length] as const);
  return (
    <>
      <TopBar run={run} runs={runs} title={`Proof Engine · #${issue.id}`} />
      <ScreenGuide screen="proof" source={run.source} run={run.id} />
      <RunNotices run={run} />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto flex max-w-[1680px] flex-col gap-3 p-4">
          <section className="flex flex-col gap-4 px-1 pb-1 pt-3 lg:flex-row lg:items-end">
            <div className="min-w-0 flex-1">
              <p className="max-w-[760px] text-[13.5px] leading-relaxed text-fg-2">Noxx verifies a repair by running the same original failing test against the candidate, then checking regressions and code quality.</p>
              <p className="label mb-2 mt-5">#{issue.id} · {issue.title ?? "Untitled"}</p>
              <h2 className="flex items-start gap-3 text-[24px] font-semibold leading-tight tracking-[-0.02em]">
                <StatusGlyph kind={plain.kind} size={22} className="mt-1" />
                <span>{plain.headline}</span>
              </h2>
              <p className="mt-2 max-w-[760px] text-[14px] leading-relaxed text-fg-2">{proofSummary(issue.proof)} {plain.explanation}</p>
              <div className="mt-3 flex flex-wrap items-center gap-3">
                <OutcomeTag value={issue.productOutcome} excluded={issue.excludedRecords.length > 0} />
                <InferenceTag value={issue.inference} />
              </div>
              <Details summary="Technical summary" className="mt-3">
                <p className="max-w-[900px] text-[13px] leading-relaxed text-fg-2">{issueSentence(issue)}</p>
              </Details>
            </div>
            <dl className="grid shrink-0 grid-cols-2 gap-x-6 gap-y-3 sm:flex sm:gap-6">
              {tally.map(([s, n]) => (
                <div key={s} className="border-l border-line pl-3">
                  <dt className="label">{PROOF_LABEL[s]}</dt>
                  <dd className={`mt-1 font-mono text-[22px] leading-none tabular ${n === 0 ? "text-fg-3" : "text-fg"}`}>{n}</dd>
                </div>
              ))}
            </dl>
          </section>
          {!issue.candidate && issue.excludedRecords.length === 0 && (
            <div className="flex items-start gap-3 rounded-md border border-line bg-s1 px-4 py-3">
              <StatusGlyph kind="pending" size={16} className="mt-0.5" />
              <div>
                <p className="text-[13.5px] font-medium">There is no candidate to verify yet.</p>
                <p className="mt-0.5 text-[13px] leading-relaxed text-fg-2">
                  {issue.productOutcome === "couldn't reproduce" ? "The original test did not fail, so Noxx did not attempt a repair." : "A repair has not produced a change. The steps that check a change are shown as not run, never as passed."}
                </p>
              </div>
            </div>
          )}
          {run.issues.length > 1 && (
            <nav aria-label="Issues in this run" className="flex flex-wrap gap-1 px-1">
              {run.issues.map((i) => (
                <Link key={i.id} href={href(src, "proof", run.id, i.id)} aria-current={i.id === issue.id ? "page" : undefined} className={`rounded-md px-2.5 py-1 font-mono text-[12px] ${i.id === issue.id ? "bg-s3 text-fg" : "text-fg-3 hover:text-fg"}`}>#{i.id}</Link>
              ))}
            </nav>
          )}
          <div className="grid grid-cols-1 items-start gap-3 xl:grid-cols-[420px_minmax(0,1fr)]">
            <Panel title="Proof sequence" meta="select a step for its evidence" bodyClass="p-2">
              <ProofChain items={issue.proof} />
            </Panel>
            <div className="flex min-w-0 flex-col gap-3">
              <Panel title="Before and after" meta="the same test, on the original code and on the change">
                <BeforeAfter issue={issue} />
              </Panel>
              <Panel title="Candidate diff" meta={files?.method ? "reconstructed from git, verified against the sealed repair record" : undefined}>
                <DiffViewer files={files} />
              </Panel>
              <Panel title="SonarQube Quality Gate">
                <QualityGate issue={issue} />
              </Panel>
            </div>
          </div>
        </div>
      </main>
    </>
  );
}
