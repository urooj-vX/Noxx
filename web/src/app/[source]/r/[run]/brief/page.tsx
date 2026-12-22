import { notFound } from "next/navigation";
import { BriefViewer } from "@/components/brief/actions";
import { briefExplanation, briefHeadline, MorningBrief } from "@/components/brief/brief";
import { HandoverReport } from "@/components/report/report";
import { ReportToolbar } from "@/components/report/toolbar";
import { LiveSync } from "@/components/shell/live-sync";
import { RunNotices } from "@/components/shell/notices";
import { TopBar } from "@/components/shell/topbar";
import { buildHandover, handoverMarkdown } from "@/lib/domain/handover";
import { executiveConclusion } from "@/lib/domain/narrative";
import { href, issueHref } from "@/lib/nav";
import { listRuns, loadCandidateFiles, loadRun, parseSource } from "@/lib/server/runs";

/**
 * The Morning Brief: the run's engineering handover report. The full report is the default; the one-page A4 brief
 * is kept as a second view for printing a single sheet.
 */
export default async function BriefPage({ params, searchParams }: { params: Promise<{ source: string; run: string }>; searchParams: Promise<{ view?: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const view = (await searchParams).view === "paper" ? "paper" : "report";
  const runs = await listRuns(src);
  const api = `/api/${src}/runs/${encodeURIComponent(run.id)}/artifact`;
  const base = href(src, "brief", run.id);
  const backendMd = run.report.md ? `${api}/morning-report.md` : null;
  const toolbarProps = { fileName: `noxx-handover-${run.id}.md`, backendMd, view, reportHref: base, paperHref: `${base}?view=paper` } as const;

  if (view === "paper") {
    const summary = `The Morning Brief — ${run.repo.label}, run ${run.id}\n\n${briefHeadline(run)}\n${briefExplanation(run)}\n\n${executiveConclusion(run)}`;
    const firstWithEvidence = run.issues.find((i) => i.stages.some((s) => s.checkpoint));
    return (
      <>
        <TopBar run={run} runs={runs} title="Morning Brief" />
        <RunNotices run={run} />
        <main className="print-root flex-1 overflow-y-auto bg-[#0e0e10] [[data-theme=light]_&]:bg-s3">
          <ReportToolbar markdown="" {...toolbarProps} />
          <BriefViewer summary={summary} proofHref={firstWithEvidence ? href(src, "proof", run.id, firstWithEvidence.id) : null} mdHref={backendMd} jsonHref={run.report.json ? `${api}/morning-report.json` : null} issueLinks={run.issues.slice(0, 6).map((i) => ({ id: i.id, href: issueHref(src, run.id, i.id) }))}>
            <MorningBrief run={run} />
          </BriefViewer>
        </main>
      </>
    );
  }

  const h = buildHandover(run);
  const files = Object.fromEntries(await Promise.all(run.issues.filter((i) => i.candidate).map(async (i) => [i.id, await loadCandidateFiles(src, run.id, i.id)] as const)));
  const links = (issue: number) => ({ proof: href(src, "proof", run.id, issue), replay: href(src, "replay", run.id), issue: issueHref(src, run.id, issue) });
  return (
    <>
      <TopBar run={run} runs={runs} title="Morning Brief" />
      <RunNotices run={run} />
      <LiveSync source={src} run={run.id} status={run.status} />
      <main className="print-root flex-1 overflow-y-auto">
        <ReportToolbar markdown={handoverMarkdown(h)} {...toolbarProps} />
        <HandoverReport h={h} files={files} links={links} />
      </main>
    </>
  );
}
