import { notFound } from "next/navigation";
import { IssueQueue } from "@/components/queue/queue";
import { LiveSync } from "@/components/shell/live-sync";
import { RunNotices } from "@/components/shell/notices";
import { ScreenGuide } from "@/components/shell/screen-guide";
import { TopBar } from "@/components/shell/topbar";
import { queueRows } from "@/lib/domain/queue";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function QueuePage({ params }: { params: Promise<{ source: string; run: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const runs = await listRuns(src);
  const all = (await Promise.all(runs.map((r) => loadRun(src, r.id)))).flatMap((r) => (r ? queueRows(r) : []));
  return (
    <>
      <TopBar run={run} runs={runs} title="Issue Queue" />
      <ScreenGuide screen="queue" source={run.source} run={run.id} />
      <RunNotices run={run} />
      <LiveSync source={src} run={run.id} status={run.status} />
      <IssueQueue source={src} run={run.id} rows={queueRows(run)} allRows={all} />
    </>
  );
}
