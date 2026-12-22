import { ArrowRight } from "lucide-react";
import Link from "next/link";
import { headers } from "next/headers";
import { notFound } from "next/navigation";
import { Overview, type OverviewState } from "@/components/overview/overview";
import { PlainTopBar } from "@/components/shell/topbar";
import { EmptyState } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import type { RunView } from "@/lib/domain/model";
import { runPlain } from "@/lib/domain/plain";
import { day } from "@/lib/format";
import { href } from "@/lib/nav";
import { isLoopbackHost } from "@/lib/server/control";
import { isConnected, workspaceMode } from "@/lib/server/mode";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";
import { modeNote, setupFacts, setupSteps } from "@/lib/server/setup";

/**
 * /live is the workspace overview: whether Noxx is set up, working or finished, and the one thing to do next.
 * /demo lists the recorded runs, so a visitor can choose which recorded story to explore.
 */
export default async function SourceHome({ params }: { params: Promise<{ source: string }> }) {
  const src = parseSource((await params).source);
  if (!src) notFound();
  const runs = await listRuns(src);
  if (src === "demo" && runs.length) {
    const views = (await Promise.all(runs.map((r) => loadRun(src, r.id)))).filter((r): r is RunView => !!r);
    return (
      <>
        <PlainTopBar title="Recorded runs" source={src} />
        <main className="flex-1 overflow-y-auto">
          <div className="mx-auto max-w-[920px] px-5 py-8">
            <h1 className="text-[24px] font-semibold tracking-[-0.015em]">Recorded runs</h1>
            <p className="mt-1.5 max-w-[620px] text-[14px] text-fg-2">Exported evidence from Noxx runs, replayed read-only. Nothing here is executing. Runs marked fixture used a deterministic test double instead of an AI model.</p>
            <Link href="/tour" className="group mt-5 flex items-center gap-4 rounded-xl border border-accent/45 bg-accent/[0.05] px-5 py-4 hover:bg-accent/[0.09]">
              <span className="min-w-0 flex-1"><span className="block text-[15px] font-medium text-fg">New here? Take the guided tour of a real repair</span><span className="block text-[13px] text-fg-3">Six short chapters, from the GitHub issue to the verified fix and the report.</span></span>
              <ArrowRight size={16} className="shrink-0 text-fg-2 transition-transform group-hover:translate-x-0.5" aria-hidden />
            </Link>
            <ul className="mt-6 divide-y divide-line overflow-hidden rounded-lg border border-line bg-s1">
              {views.map((r) => {
                const plain = runPlain(r);
                return (
                  <li key={r.id}>
                    <Link href={href(src, "mission", r.id)} className="group flex items-start gap-3 px-4 py-3.5 transition-colors hover:bg-s2">
                      <StatusGlyph kind={plain.kind} size={16} className="mt-0.5" />
                      <span className="min-w-0 flex-1">
                        <span className="block text-[14px] font-medium text-fg">{plain.headline}</span>
                        <span className="mt-0.5 block truncate text-[12.5px] text-fg-3">
                          <span className="font-mono">{r.id}</span> · {r.repo.label} · {r.issues.length} issue{r.issues.length === 1 ? "" : "s"} · {r.inference === "fixture" ? "fixture repair" : r.inference === "real" ? "real model inference" : "no inference"}
                          {r.window.last ? ` · ${day(r.window.last)}` : ""}
                        </span>
                      </span>
                      <ArrowRight size={15} className="mt-1 shrink-0 text-fg-3 transition-transform group-hover:translate-x-0.5 group-hover:text-fg" />
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        </main>
      </>
    );
  }
  if (src === "demo") {
    return (
      <>
        <PlainTopBar title="Recorded runs" source={src} />
        <main className="flex-1 overflow-y-auto">
          <EmptyState title="No recorded runs are bundled with this build">The recorded runs live in web/evidence. Export one with npm run evidence:export.</EmptyState>
        </main>
      </>
    );
  }
  // The local workspace: one overview whose first sentence and action follow from the workspace's real state.
  const mode = await workspaceMode();
  const loopback = isLoopbackHost((await headers()).get("host"));
  const canStart = mode.kind === "control" && loopback;
  let state: OverviewState;
  if (runs.length) state = { kind: "runs", runs: (await Promise.all(runs.slice(0, 8).map((r) => loadRun("live", r.id)))).filter((r): r is RunView => !!r), canStart };
  else if (canStart) state = { kind: "ready" };
  else state = { kind: "setup", steps: setupSteps(await setupFacts(loopback)), note: modeNote(mode, undefined) };
  return (
    <>
      <PlainTopBar title="Overview" source={src} connected={isConnected(mode)} />
      <main className="flex-1 overflow-y-auto">
        <Overview state={state} />
      </main>
    </>
  );
}
