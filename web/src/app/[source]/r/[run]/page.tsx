import { notFound } from "next/navigation";
import { FileText, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { MissionRail } from "@/components/mission/rail";
import { RunControls } from "@/components/control/actions";
import { headers } from "next/headers";
import { controlConfig, controlToken, isLoopbackHost, runControls } from "@/lib/server/control";
import { MissionBoard } from "@/components/mission/board";
import { LiveSync } from "@/components/shell/live-sync";
import { RunNotices } from "@/components/shell/notices";
import { ScreenGuide } from "@/components/shell/screen-guide";
import { TopBar } from "@/components/shell/topbar";
import { executiveConclusion, counts } from "@/lib/domain/narrative";
import { attentionPlain, GLOSSARY, runLifecycle, runPlain } from "@/lib/domain/plain";
import { CopyButton } from "@/components/ui/copy";
import { Hint } from "@/components/ui/hint";
import { Details } from "@/components/ui/kit";
import { StatusGlyph, StatusMark } from "@/components/ui/status";
import { dur } from "@/lib/format";
import { href } from "@/lib/nav";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function MissionControl({ params }: { params: Promise<{ source: string; run: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const runs = await listRuns(src);
  const c = counts(run);
  const sealed = run.issues.reduce((a, i) => a + i.stages.filter((s) => s.checkpoint).length, 0);
  const figures: [string, string, string?, string?][] = [
    ["Elapsed", dur(run.durations.elapsedS), undefined, "Wall-clock time from the first to the last recorded event."],
    ["Active", dur(run.durations.activeS), run.durations.idleS != null ? `${dur(run.durations.idleS)} idle` : undefined, GLOSSARY.idle],
    ["Checkpoints", String(sealed), `${run.integrity.verified} records intact${run.integrity.redacted.length ? ` · ${run.integrity.redacted.length} redacted in export` : ""}${run.integrity.problems.length ? ` · ${run.integrity.problems.length} failed` : ""}`, `${GLOSSARY.checkpoint} ${GLOSSARY.sealed}`],
    ["Requests", run.providerRequests == null ? "—" : String(run.providerRequests), run.budget ? `of ${run.budget.max} budgeted${run.inference === "fixture" ? " · simulated" : ""}` : undefined, run.inference === "fixture" ? "Requests counted by the fixture provider. No real AI provider was called." : "Requests sent to the AI provider, counted by Noxx's broker."],
    ["Attention", String(c.attention), c.attention ? "need you" : "none open", "Items Noxx cannot resolve on its own, such as approving a retry."],
  ];
  const plain = runPlain(run);
  const life = runLifecycle(run.status, run.mode);
  const actionable = run.attention.filter((a) => a.actionable);
  const openCount = actionable.length;
  const nextItem = actionable[0] ?? null;
  const next = nextItem ? attentionPlain(nextItem) : null;
  // Runtime connectivity and run execution are different facts: a connected source can hold a run that finished hours ago.
  const conn = src === "demo" ? { text: "Recorded run · nothing is executing", kind: "none" as const } : { text: run.status === "running" ? "Live source · run in progress" : "Live source connected · this run is not executing", kind: run.status === "running" ? ("running" as const) : ("none" as const) };
  const issue0 = run.issues[0];
  // Execution control: only for live runs, only on a loopback host, only when enabled. The server re-checks every action.
  const cfg = controlConfig();
  const ctl = src === "live" && isLoopbackHost((await headers()).get("host")) ? await runControls(cfg, run.id) : null;
  const replayItem = run.attention.find((a) => a.action?.kind === "authorize-replay")?.action ?? null;
  const controls = ctl?.enabled
    ? { token: controlToken(), run: run.id, running: ctl.running, canResume: ctl.launchedHere && run.issues.some((i) => i.disposition !== "done" && i.disposition !== "not_eligible"), replay: replayItem }
    : null;
  const primary = next
    ? null
    : run.status === "running"
      ? null
      : run.report.json
        ? { to: href(src, "brief", run.id), label: "Read the Morning Brief", icon: FileText }
        : issue0
          ? { to: href(src, "proof", run.id, issue0.id), label: "Check the proof", icon: ShieldCheck }
          : null;
  return (
    <>
      <TopBar run={run} runs={runs} title="Mission Control" />
      <ScreenGuide screen="mission" source={run.source} run={run.id} />
      <RunNotices run={run} />
      <LiveSync source={src} run={run.id} status={run.status} />
      <main className="flex min-h-0 flex-1 flex-col overflow-y-auto lg:overflow-hidden">
        {/* Context: what this run is, whether it is executing, and the one thing to do next */}
        <header className="shrink-0 border-b border-line px-5 pb-4 pt-4">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[12.5px]">
            <StatusMark kind={life.kind}>{life.text}</StatusMark>
            <span className="flex items-center gap-1.5 text-fg-3"><StatusGlyph kind={conn.kind} size={12} />{conn.text}</span>
            <span className="text-fg-3">{run.mode === "watch" ? "Watch mode" : "Queue"} · {run.statusNote}</span>
          </div>
          <div className="mt-2.5 flex flex-col gap-3 xl:flex-row xl:items-start xl:gap-8">
            <div className="min-w-0 flex-1">
              <h2 className="flex items-start gap-2.5 text-balance text-[22px] font-semibold leading-[1.2] tracking-[-0.015em] text-fg">
                <StatusGlyph kind={plain.kind} size={20} className="mt-[4px]" />
                <span>{plain.headline}</span>
              </h2>
              <p className="mt-1 max-w-[820px] text-pretty pl-[30px] text-[14px] leading-relaxed text-fg-2">{plain.explanation}</p>
              <Details summary="Technical summary" className="mt-1.5 pl-[30px]">
                <p className="max-w-[860px] text-[13px] leading-relaxed text-fg-3">{executiveConclusion(run)}</p>
              </Details>
            </div>
            {controls && (controls.running || controls.canResume || controls.replay) && <RunControls {...controls} />}
            {primary && (
              <Link href={primary.to} className="inline-flex h-9 shrink-0 items-center gap-2 self-start rounded-md bg-accent px-3.5 text-[13.5px] font-medium text-accent-ink hover:brightness-110">
                <primary.icon size={15} /> {primary.label}
              </Link>
            )}
          </div>
          {next && (
            <section aria-label="Next action" className="mt-3 flex flex-col gap-3 rounded-lg border border-warn/35 bg-[color-mix(in_oklab,var(--warn)_6%,var(--surface-1))] px-4 py-3 md:flex-row md:items-center">
              <StatusGlyph kind="attention" size={18} className="hidden md:block" />
              <div className="min-w-0 flex-1">
                <p className="text-[14px] font-medium text-fg">{next.title}</p>
                <p className="mt-0.5 text-[13.5px] text-fg-2">{next.body}</p>
                <Details summary="Exact reason recorded by Noxx" className="mt-1.5">
                  <p className="font-mono text-[12px] text-fg-3">{next.technical}</p>
                  <p className="mt-1 font-mono text-[11.5px] text-fg-3">Source: {nextItem!.source}</p>
                </Details>
              </div>
              {nextItem!.command && (
                <div className="flex min-w-0 items-center gap-2 rounded-md border border-line bg-canvas py-1.5 pl-3 pr-1.5 md:max-w-[46%]">
                  <code className="min-w-0 flex-1 truncate font-mono text-[12px] text-fg-2" title={nextItem!.command}>{nextItem!.command}</code>
                  <CopyButton value={nextItem!.command} label="Copy command to run in your terminal" />
                </div>
              )}
              {openCount > 1 && <span className="shrink-0 text-[12.5px] text-fg-3">+{openCount - 1} more in Needs you</span>}
            </section>
          )}
          <dl className="mt-3 flex flex-wrap gap-x-7 gap-y-2">
            {figures.map(([label, value, sub, help]) => (
              <div key={label} className="flex items-baseline gap-2">
                <dt className="flex items-center gap-1 text-[12px] text-fg-3">{label}{help && <Hint label={`About ${label.toLowerCase()}`} side="bottom">{help}</Hint>}</dt>
                <dd className="font-mono text-[13.5px] font-medium tabular text-fg">{value}</dd>
                {sub && <dd className="hidden text-[11.5px] text-fg-3 2xl:block">{sub}</dd>}
              </div>
            ))}
          </dl>
        </header>
        {/* Workspace: execution on the left, run information on the right; each region scrolls on its own */}
        <div className="grid grid-cols-1 lg:min-h-0 lg:flex-1 lg:grid-cols-[minmax(0,1fr)_minmax(360px,420px)]">
          <div className="p-4 lg:min-h-0 lg:overflow-y-auto">
            <MissionBoard run={run} />
          </div>
          <MissionRail run={run} />
        </div>
      </main>
    </>
  );
}
