import { ArrowRight } from "lucide-react";
import Link from "next/link";
import { notFound, redirect } from "next/navigation";
import { PlainTopBar } from "@/components/shell/topbar";
import { WorkspaceSetup } from "@/components/shell/setup";
import { EmptyState } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import type { RunView } from "@/lib/domain/model";
import { runPlain } from "@/lib/domain/plain";
import { day } from "@/lib/format";
import { href } from "@/lib/nav";
import { controlConfig } from "@/lib/server/control";
import { featuredDemoHref } from "@/lib/server/featured";
import { isConnected, workspaceMode } from "@/lib/server/mode";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

/**
 * /live opens the newest run directly: that is the workspace. /demo lists the recorded runs, so a
 * first-time visitor can choose which recorded story to explore.
 */
export default async function SourceHome({ params }: { params: Promise<{ source: string }> }) {
  const src = parseSource((await params).source);
  if (!src) notFound();
  const runs = await listRuns(src);
  if (src === "live" && runs[0]) redirect(`/${src}/r/${encodeURIComponent(runs[0].id)}`);
  // A first-time workspace with execution control goes straight to the guided New shift flow.
  if (src === "live" && controlConfig().enabled) redirect("/live/launch");
  if (src === "demo" && runs.length) {
    const views = (await Promise.all(runs.map((r) => loadRun(src, r.id)))).filter((r): r is RunView => !!r);
    return (
      <>
        <PlainTopBar title="Recorded runs" source={src} />
        <main className="flex-1 overflow-y-auto">
          <div className="mx-auto max-w-[920px] px-5 py-8">
            <h1 className="text-[24px] font-semibold tracking-[-0.015em]">Recorded runs</h1>
            <p className="mt-1.5 max-w-[620px] text-[14px] text-fg-2">Exported evidence from Noxx runs, replayed read-only. Nothing here is executing.</p>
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
  // The local workspace with nothing to show: say why in plain words, and what to do next.
  const mode = await workspaceMode();
  return (
    <>
      <PlainTopBar title="Set up" source={src} connected={isConnected(mode)} />
      <main className="flex-1 overflow-y-auto">
        <WorkspaceSetup mode={mode} where="workspace" demoHref={await featuredDemoHref()} />
      </main>
    </>
  );
}
