import { notFound } from "next/navigation";
import { BriefViewer } from "@/components/brief/actions";
import { briefExplanation, briefHeadline, MorningBrief } from "@/components/brief/brief";
import { RunNotices } from "@/components/shell/notices";
import { ScreenGuide } from "@/components/shell/screen-guide";
import { TopBar } from "@/components/shell/topbar";
import { executiveConclusion } from "@/lib/domain/narrative";
import { href, issueHref } from "@/lib/nav";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function BriefPage({ params }: { params: Promise<{ source: string; run: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const runs = await listRuns(src);
  const api = `/api/${src}/runs/${encodeURIComponent(run.id)}/artifact`;
  const summary = `The Morning Brief — ${run.repo.label}, run ${run.id}\n\n${briefHeadline(run)}\n${briefExplanation(run)}\n\n${executiveConclusion(run)}`;
  const firstWithEvidence = run.issues.find((i) => i.stages.some((s) => s.checkpoint));
  return (
    <>
      <TopBar run={run} runs={runs} title="Morning Brief" />
      <ScreenGuide screen="brief" source={run.source} run={run.id} />
      <RunNotices run={run} />
      <main className="print-root flex-1 overflow-y-auto bg-[#0e0e10] [[data-theme=light]_&]:bg-s3">
        <BriefViewer
          summary={summary}
          proofHref={firstWithEvidence ? href(src, "proof", run.id, firstWithEvidence.id) : null}
          mdHref={run.report.md ? `${api}/morning-report.md` : null}
          jsonHref={run.report.json ? `${api}/morning-report.json` : null}
          issueLinks={run.issues.slice(0, 6).map((i) => ({ id: i.id, href: issueHref(src, run.id, i.id) }))}
        >
          {!run.report.json && (
            <p className="no-print mb-3 max-w-[210mm] text-[12.5px] text-warn">The backend has not written morning-report.json for this run yet. This brief is composed from the hashed records and the event log.</p>
          )}
          <MorningBrief run={run} />
        </BriefViewer>
      </main>
    </>
  );
}
