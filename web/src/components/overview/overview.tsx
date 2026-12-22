import { ArrowRight, BookOpen, FolderGit2, PlayCircle, Settings2 } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { StatusGlyph, StatusMark, type StatusKind } from "@/components/ui/status";
import type { RunView } from "@/lib/domain/model";
import { counts } from "@/lib/domain/narrative";
import { attentionPlain, runLifecycle, runPlain } from "@/lib/domain/plain";
import { day, dur } from "@/lib/format";
import { href } from "@/lib/nav";
import type { SetupStep } from "@/lib/server/setup";

export type OverviewState =
  | { kind: "setup"; steps: SetupStep[]; note: string | null }
  | { kind: "ready" }
  | { kind: "runs"; runs: RunView[]; canStart: boolean };

type Hero = { tone: StatusKind; kicker: string; title: string; body: string; primary: { label: string; href: string }; secondary?: { label: string; href: string }; aside?: ReactNode };

/** The one sentence and the one action at the top of the workspace, chosen from the workspace's real state. */
export function heroFor(s: OverviewState): Hero {
  if (s.kind === "setup") {
    const done = s.steps.filter((x) => x.done).length;
    const next = s.steps.find((x) => !x.done && !x.optional) ?? s.steps.find((x) => !x.done);
    return {
      tone: "pending",
      kicker: `Setup · ${done} of ${s.steps.length} done`,
      title: "Finish setting up Noxx on this Mac",
      body: s.note ?? (next ? `Next step: ${next.title}. Each step tells you what to run and checks that it worked.` : "Every step is done."),
      primary: { label: "Continue setup", href: "/live/setup" },
      secondary: { label: "Take the tour meanwhile", href: "/tour" },
    };
  }
  if (s.kind === "ready") {
    return { tone: "finished", kicker: "Ready", title: "Ready for your first night shift", body: "Choose a repository and the issues to work on, set the limits and approve. Noxx works while you are away and leaves a report.", primary: { label: "Start a night shift", href: "/live/launch" }, secondary: { label: "See a real repair first", href: "/tour" } };
  }
  const r = s.runs[0]!;
  const plain = runPlain(r);
  const c = counts(r);
  const report = { label: "Read the report", href: href("live", "brief", r.id) };
  const mission = { label: "Open Mission Control", href: href("live", "mission", r.id) };
  if (r.status === "running")
    return { tone: "running", kicker: `Working now · ${dur(r.durations.elapsedS)} in${r.inference === "fixture" ? " · fixture run, no AI model" : ""}`, title: plain.headline, body: plain.explanation, primary: { label: "Watch it live", href: mission.href }, secondary: report };
  if (r.status === "interrupted" || r.status === "stale" || r.status === "unterminated")
    return { tone: r.status === "stale" ? "attention" : "interrupted", kicker: runLifecycle(r.status, r.mode).text, title: "Your last shift stopped before finishing", body: `${r.statusNote}. ${plain.headline} Mission Control shows what happened and, when the shift can be resumed, how to resume it.`, primary: { label: "See what happened", href: mission.href }, secondary: report };
  const actionable = r.attention.filter((a) => a.actionable);
  return {
    tone: plain.kind,
    kicker: `Last shift · ${day(r.window.last)} · ${r.repo.label}`,
    title: plain.headline,
    body: actionable.length ? `${actionable.length} item${actionable.length === 1 ? " needs" : "s need"} you. ${attentionPlain(actionable[0]!).title}` : c.fixed ? `${c.fixed} verified repair${c.fixed === 1 ? " is" : "s are"} waiting for your review. Nothing was pushed.` : plain.explanation,
    primary: report,
    secondary: mission,
  };
}

function Quick({ to, icon: Icon, label, hint }: { to: string; icon: typeof PlayCircle; label: string; hint: string }) {
  return (
    <Link href={to} className="group flex items-center gap-3 rounded-lg border border-line bg-s1 px-4 py-3 transition-colors hover:bg-s2">
      <Icon size={17} className="shrink-0 text-fg-3 group-hover:text-fg" aria-hidden />
      <span className="min-w-0"><span className="block text-[13.5px] text-fg">{label}</span><span className="block truncate text-[12px] text-fg-3">{hint}</span></span>
    </Link>
  );
}

export function Overview({ state }: { state: OverviewState }) {
  const h = heroFor(state);
  const runs = state.kind === "runs" ? state.runs : [];
  const attention = runs.flatMap((r) => r.attention.filter((a) => a.actionable).map((a) => ({ r, a, p: attentionPlain(a) }))).slice(0, 6);
  // Verified repairs are never published by Noxx: each one waits for a person to review the change and decide.
  const reviews = runs
    .filter((r) => r.status !== "running")
    .flatMap((r) => r.issues.filter((i) => i.productOutcome === "reproduced and fixed" && i.candidate).map((i) => ({ r, i })))
    .slice(0, 4);
  const canStart = state.kind === "ready" || (state.kind === "runs" && state.canStart);
  return (
    <div className="mx-auto max-w-[1080px] px-5 py-8 sm:py-10">
      <section aria-labelledby="overview-title" className={`rounded-2xl border px-6 py-6 sm:px-8 sm:py-7 ${h.tone === "verified" || h.tone === "running" ? "border-accent/40 bg-accent/[0.05]" : h.tone === "interrupted" || h.tone === "attention" ? "border-warn/40 bg-warn/[0.05]" : "border-line bg-s1"}`}>
        <StatusMark kind={h.tone} className="!whitespace-normal !items-start leading-snug">{h.kicker}</StatusMark>
        <h1 id="overview-title" className="mt-3 text-balance text-[clamp(24px,3vw,32px)] font-semibold leading-[1.12] tracking-[-0.02em]">{h.title}</h1>
        <p className="mt-2 max-w-[680px] text-[15px] leading-snug text-fg-2">{h.body}</p>
        {state.kind === "setup" && (
          <ol className="mt-5 flex flex-wrap gap-x-5 gap-y-2" aria-label="Setup progress">
            {state.steps.map((s) => (
              <li key={s.id} className={`flex items-center gap-1.5 text-[12.5px] ${s.done ? "text-fg-2" : "text-fg-3"}`}><StatusGlyph kind={s.done ? "verified" : "pending"} size={13} />{s.title}{s.optional ? " (optional)" : ""}</li>
            ))}
          </ol>
        )}
        <div className="mt-6 flex flex-wrap gap-3">
          <Link href={h.primary.href} className="group inline-flex h-10 items-center gap-2 rounded-lg bg-accent px-5 text-[14px] font-medium text-accent-ink hover:brightness-110">{h.primary.label} <ArrowRight size={15} className="transition-transform group-hover:translate-x-0.5" aria-hidden /></Link>
          {h.secondary && <Link href={h.secondary.href} className="inline-flex h-10 items-center rounded-lg border border-line-strong px-4 text-[14px] text-fg hover:bg-s2">{h.secondary.label}</Link>}
        </div>
      </section>

      {runs.length > 0 && (
        <div className="mt-10 grid grid-cols-1 gap-10 lg:grid-cols-[minmax(0,1fr)_320px]">
          <section aria-labelledby="recent">
            <h2 id="recent" className="text-[15px] font-medium">Recent shifts</h2>
            <ul className="mt-3 divide-y divide-line overflow-hidden rounded-xl border border-line bg-s1">
              {runs.map((r) => {
                const p = runPlain(r);
                const c = counts(r);
                return (
                  <li key={r.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3.5">
                    <StatusGlyph kind={r.status === "running" ? "running" : p.kind} size={16} />
                    <Link href={href("live", "mission", r.id)} className="min-w-0 flex-1 hover:text-fg">
                      <span className="block truncate text-[14px] text-fg">{p.headline}</span>
                      <span className="block truncate text-[12.5px] text-fg-3">{r.repo.label} · {day(r.window.first)} · {r.issues.length} issue{r.issues.length === 1 ? "" : "s"}, {c.fixed} fixed{r.inference === "fixture" ? " · fixture, no AI model" : ""} · <span className="font-mono">{r.id}</span></span>
                    </Link>
                    <Link href={href("live", "brief", r.id)} className="text-[12.5px] text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Report</Link>
                  </li>
                );
              })}
            </ul>
          </section>
          <section aria-labelledby="needs">
            <h2 id="needs" className="text-[15px] font-medium">Needs you</h2>
            {attention.length === 0 && reviews.length === 0 ? (
              <p className="mt-3 rounded-xl border border-line bg-s1 px-4 py-4 text-[13.5px] text-fg-3">Nothing is waiting on you.</p>
            ) : (
              <ul className="mt-3 space-y-2">
                {reviews.map(({ r, i }) => (
                  <li key={`${r.id}-review-${i.id}`}>
                    <Link href={href("live", "proof", r.id, i.id)} className="block rounded-xl border border-accent/35 bg-accent/[0.05] px-4 py-3 hover:bg-accent/[0.09]">
                      <span className="block text-[13.5px] font-medium text-fg">Review the verified fix for #{i.id}</span>
                      <span className="mt-0.5 block text-[12.5px] text-fg-2">Noxx proved it but did not publish it. Read the change and decide.{r.inference === "fixture" ? " Fixture run: the fix was not written by an AI model." : ""}</span>
                      <span className="mt-1 block font-mono text-[11px] text-fg-3">{r.id} · {i.candidate!.slice(0, 7)}</span>
                    </Link>
                  </li>
                ))}
                {attention.map(({ r, a, p }) => (
                  <li key={`${r.id}-${a.id}`}>
                    <Link href={href("live", "mission", r.id)} className="block rounded-xl border border-warn/35 bg-warn/[0.05] px-4 py-3 hover:bg-warn/[0.09]">
                      <span className="block text-[13.5px] font-medium text-fg">{p.title}</span>
                      <span className="mt-0.5 block text-[12.5px] text-fg-2">{p.body}</span>
                      <span className="mt-1 block font-mono text-[11px] text-fg-3">{r.id}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}

      <section aria-label="Shortcuts" className="mt-10 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {canStart && <Quick to="/live/launch" icon={PlayCircle} label="New night shift" hint="Repository, issues, limits" />}
        {state.kind === "setup" && <Quick to="/live/setup" icon={PlayCircle} label="Setup" hint="Checks and next steps" />}
        <Quick to="/live/repositories" icon={FolderGit2} label="Repositories" hint="What Noxx can work on" />
        <Quick to="/live/settings" icon={Settings2} label="Settings" hint="Runtime, limits, safety" />
        <Quick to="/tour" icon={BookOpen} label="Tour a real repair" hint="Recorded, no setup" />
      </section>
    </div>
  );
}
