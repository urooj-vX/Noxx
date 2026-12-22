import { notFound } from "next/navigation";
import { Replay } from "@/components/replay/replay";
import { LiveSync } from "@/components/shell/live-sync";
import { RunNotices } from "@/components/shell/notices";
import { ScreenGuide } from "@/components/shell/screen-guide";
import { TopBar } from "@/components/shell/topbar";
import { Details } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import { dur, plural } from "@/lib/format";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function ReplayPage({ params }: { params: Promise<{ source: string; run: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const runs = await listRuns(src);
  const restarts = run.driver.crashRecoveries + run.driver.operatorRestarts;
  const crashes = run.driver.crashRecoveries;
  const reused = run.issues.reduce((a, i) => a + i.stages.filter((s) => s.reusedAfterRestart).length, 0);
  return (
    <>
      <TopBar run={run} runs={runs} title="Execution Replay" />
      <ScreenGuide screen="replay" source={run.source} run={run.id} />
      <RunNotices run={run} />
      <LiveSync source={src} run={run.id} status={run.status} />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto flex max-w-[1680px] flex-col gap-3 p-4">
          <section className="px-1 pt-3">
            <p className="max-w-[760px] text-[13.5px] leading-relaxed text-fg-2">Replay what happened during this run, including interruptions, checkpoints and recovery.</p>
            <h2 className="mt-4 flex items-start gap-3 text-[24px] font-semibold leading-tight tracking-[-0.02em]">
              <StatusGlyph kind={crashes ? "interrupted" : run.status === "completed" ? "finished" : run.status === "running" ? "running" : "pending"} size={22} className="mt-1" />
              <span>{crashes ? `Interrupted ${crashes === 1 ? "once" : `${crashes} times`} and recovered from saved checkpoints.` : run.driver.operatorRestarts ? "Restarted by an operator and resumed from saved checkpoints." : run.status === "completed" ? "Ran start to finish without interruption." : run.status === "running" ? "Still running." : "Execution as recorded."}</span>
            </h2>
            {restarts > 0 && (
              <dl className="mt-4 grid max-w-[880px] grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
                <div className="border-l border-line pl-3"><dt className="label">Restarts</dt><dd className="mt-1 text-[13.5px]">{run.driver.crashRecoveries} after a crash · {run.driver.operatorRestarts} by an operator</dd></div>
                <div className="border-l border-line pl-3"><dt className="label">Downtime</dt><dd className="mt-1 font-mono text-[13.5px]">{dur(run.durations.downtimeS)}</dd></div>
                <div className="border-l border-line pl-3"><dt className="label">Resumed from</dt><dd className="mt-1 text-[13.5px]">{plural(reused, "saved checkpoint")}</dd></div>
                <div className="border-l border-line pl-3"><dt className="label">Repeated work</dt><dd className="mt-1 text-[13.5px]">{reused ? "None for checkpointed steps" : "Not recorded"}</dd></div>
              </dl>
            )}
            <Details summary="How to read this timeline" className="mt-3">
              <p className="max-w-[880px] text-[13px] leading-relaxed text-fg-2">
                Each row is a part of Noxx. Squares are log events; diamonds are hashed records (checkpoints and repair attempts). {run.durations.downtimeS ? `${dur(run.durations.downtimeS)} passed with no events before restarts; those spans are hatched.` : ""} Use ← → to step, space to play. State on the right is reconstructed only from what was recorded up to that moment, {plural(run.timeline.length, "recorded event")} in all.
              </p>
            </Details>
          </section>
          <Replay run={run} />
        </div>
      </main>
    </>
  );
}
