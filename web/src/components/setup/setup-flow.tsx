"use client";

import { ArrowRight, Check, Loader2, RotateCw, SkipForward } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMemo, useState, useSyncExternalStore, useTransition } from "react";
import { CopyButton } from "@/components/ui/copy";
import type { SetupStep } from "@/lib/server/setup";

const SKIP_KEY = "noxx-setup-skipped";

const SKIP_EVENT = "noxx-setup-skip";
function subscribe(cb: () => void) {
  window.addEventListener("storage", cb);
  window.addEventListener(SKIP_EVENT, cb);
  return () => {
    window.removeEventListener("storage", cb);
    window.removeEventListener(SKIP_EVENT, cb);
  };
}
const readSkipped = () => {
  try {
    return localStorage.getItem(SKIP_KEY) ?? "[]";
  } catch {
    return "[]";
  }
};

/** The first step that still needs doing; optional steps the user skipped count as done. */
export function currentStep(steps: SetupStep[], skipped: string[]): number {
  const k = steps.findIndex((s) => !s.done && !(s.optional && skipped.includes(s.id)));
  return k;
}

/**
 * Setup as a sequence: one step in focus at a time, each with why it matters, the exact command, how to tell it
 * worked, and a re-check that asks this server again. Progress is read from the machine on every visit, so leaving and
 * coming back resumes where things stand.
 */
export function SetupFlow({ steps, workspaceUrl, connected, note }: { steps: SetupStep[]; workspaceUrl: string; connected: boolean; note: string | null }) {
  const router = useRouter();
  // Which optional steps the user chose to skip, remembered on this browser. The server render assumes none.
  const raw = useSyncExternalStore(subscribe, readSkipped, () => "[]");
  const skipped = useMemo<string[]>(() => {
    try {
      const v = JSON.parse(raw) as unknown;
      return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
    } catch {
      return [];
    }
  }, [raw]);
  const [pending, start] = useTransition();
  const [checkedAt, setCheckedAt] = useState<number | null>(null);
  const next = currentStep(steps, skipped);
  const [view, setView] = useState<number | null>(null);
  const shown = view ?? (next === -1 ? steps.length - 1 : next);
  const s = steps[shown]!;
  const doneCount = steps.filter((x) => x.done || (x.optional && skipped.includes(x.id))).length;
  const finished = next === -1;

  const recheck = () =>
    start(() => {
      router.refresh();
      setCheckedAt(Date.now());
      setView(null);
    });
  const skip = () => {
    try {
      localStorage.setItem(SKIP_KEY, JSON.stringify([...new Set([...skipped, s.id])]));
    } catch {
      /* storage unavailable */
    }
    window.dispatchEvent(new Event(SKIP_EVENT));
    setView(null);
  };

  return (
    <div className="mx-auto grid max-w-[1080px] grid-cols-1 gap-6 px-5 py-8 md:grid-cols-[260px_minmax(0,1fr)] md:gap-10 md:py-12">
      {/* On narrow screens the step to do comes right after the progress bar; the full list follows it. */}
      <div className="contents md:block">
        <div className="order-1">
        <h1 className="text-[24px] font-semibold tracking-[-0.02em]">Set up Noxx</h1>
        <p className="mt-1.5 text-[13.5px] text-fg-3">{doneCount} of {steps.length} done. Checked live on this Mac.</p>
        <div className="mt-3 h-1 overflow-hidden rounded-full bg-s3" aria-hidden><div className="h-full bg-accent transition-[width]" style={{ width: `${(doneCount / steps.length) * 100}%` }} /></div>
        </div>
        <div className="order-3">
        <ol className="space-y-1 md:mt-6" aria-label="Setup steps">
          {steps.map((x, k) => {
            const skippedStep = x.optional && skipped.includes(x.id) && !x.done;
            const state = x.done ? "done" : k === next ? "next" : skippedStep ? "skipped" : "todo";
            return (
              <li key={x.id}>
                <button type="button" onClick={() => setView(k)} aria-current={k === shown ? "step" : undefined} className={`flex w-full items-center gap-3 rounded-md px-2.5 py-2 text-left transition-colors ${k === shown ? "bg-s2" : "hover:bg-s1"}`}>
                  <span aria-hidden className={`flex size-6 shrink-0 items-center justify-center rounded-full border text-[11px] font-mono ${state === "done" ? "border-ok bg-ok/15 text-ok" : state === "next" ? "border-accent text-accent" : "border-line-strong text-fg-3"}`}>
                    {state === "done" ? <Check size={13} strokeWidth={2.4} /> : k + 1}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className={`block truncate text-[13.5px] ${k === shown ? "text-fg" : "text-fg-2"}`}>{x.title}</span>
                    <span className="block text-[11.5px] text-fg-3">{state === "done" ? "Done" : state === "next" ? "Do this next" : state === "skipped" ? "Skipped for now" : x.optional ? "Optional" : "Not done yet"}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
        <p className="mt-6 text-[12.5px] text-fg-3">Just looking? <Link href="/tour" className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Take the tour of a real repair</Link> instead. It needs none of this.</p>
        </div>
      </div>

      <div className="order-2 min-w-0 md:order-none">
        {note && <p role="status" className="mb-5 rounded-lg border border-warn/40 bg-warn/[0.07] px-4 py-3 text-[13.5px] text-fg">{note}</p>}
        {finished && (
          <section aria-label="Setup complete" className="mb-6 rounded-xl border border-accent/45 bg-accent/[0.06] px-6 py-5">
            <p className="text-[18px] font-semibold text-fg">You&apos;re ready for your first night shift.</p>
            <p className="mt-1 text-[13.5px] text-fg-2">Choose a repository, pick the issues, set the limits and approve. Noxx does the rest.</p>
            <Link href="/live/launch" className="mt-4 inline-flex h-10 items-center gap-2 rounded-lg bg-accent px-5 text-[14px] font-medium text-accent-ink hover:brightness-110">Start a night shift <ArrowRight size={15} aria-hidden /></Link>
          </section>
        )}
        <section aria-labelledby="step-title" className="rounded-xl border border-line bg-s1">
          <header className="border-b border-line px-6 py-5">
            <p className="font-mono text-[12px] text-fg-3">Step {shown + 1} of {steps.length}{s.optional ? " · optional" : ""}</p>
            <h2 id="step-title" className="mt-1 flex items-center gap-2.5 text-[21px] font-semibold tracking-[-0.015em]">
              {s.title}
              {s.done && <span className="inline-flex items-center gap-1 rounded-full bg-ok/15 px-2 py-0.5 text-[12px] font-medium text-ok"><Check size={12} strokeWidth={2.6} aria-hidden /> Done</span>}
            </h2>
            <p className="mt-2 text-[14px] leading-relaxed text-fg-2">{s.why}</p>
          </header>
          <div className="space-y-5 px-6 py-5">
            {s.command && (
              <div>
                <p className="mb-1.5 text-[12.5px] text-fg-3">{s.id === "mac" ? "To check by hand, run in Terminal:" : "Run in Terminal, from the Noxx folder:"}</p>
                <div className="flex items-start gap-2 rounded-lg border border-line bg-canvas px-3.5 py-3">
                  <code tabIndex={0} className="min-w-0 flex-1 overflow-x-auto whitespace-pre font-mono text-[13px] leading-relaxed text-fg"><span className="select-none text-fg-3">$ </span>{s.command}</code>
                  <CopyButton value={s.command} label="Copy command" />
                </div>
                <p className="mt-2 text-[12.5px] text-fg-3"><span className="text-fg-2">It worked when:</span> {s.doneWhen}</p>
              </div>
            )}
            <div className={`flex items-start gap-2.5 rounded-lg px-3.5 py-3 text-[13.5px] ${s.done ? "bg-ok/[0.08] text-fg" : "bg-s2 text-fg-2"}`}>
              {s.done ? <Check size={16} className="mt-0.5 shrink-0 text-ok" aria-hidden /> : <span aria-hidden className="mt-1.5 size-2 shrink-0 rounded-full border border-fg-3" />}
              <span><span className="font-medium text-fg">What this Mac reports:</span> {s.found}</span>
            </div>
            {s.id === "start" && !s.done && !connected && (
              <p className="text-[13.5px] text-fg-2">Once it is running, continue in the connected workspace: <a href={workspaceUrl + "/setup"} className="font-mono text-[13px] text-fg underline decoration-line-strong underline-offset-4 hover:decoration-fg">{workspaceUrl}/setup</a></p>
            )}
          </div>
          <footer className="flex flex-wrap items-center gap-2 border-t border-line px-6 py-4">
            <button type="button" onClick={recheck} disabled={pending} className="inline-flex h-9 items-center gap-2 rounded-md bg-accent px-4 text-[13.5px] font-medium text-accent-ink hover:brightness-110 disabled:opacity-60">
              {pending ? <Loader2 size={14} className="animate-spin" aria-hidden /> : <RotateCw size={14} aria-hidden />} Check again
            </button>
            {s.optional && !s.done && (
              <button type="button" onClick={skip} className="inline-flex h-9 items-center gap-2 rounded-md border border-line px-3.5 text-[13.5px] text-fg-2 hover:bg-s2 hover:text-fg"><SkipForward size={14} aria-hidden /> Skip for now</button>
            )}
            {s.done && shown < steps.length - 1 && (
              <button type="button" onClick={() => setView(shown + 1)} className="inline-flex h-9 items-center gap-2 rounded-md border border-line px-3.5 text-[13.5px] text-fg hover:bg-s2">Next step <ArrowRight size={14} aria-hidden /></button>
            )}
            <span className="ml-auto text-[12px] text-fg-3" aria-live="polite">{pending ? "Checking…" : checkedAt ? "Checked just now." : ""}</span>
          </footer>
        </section>
      </div>
    </div>
  );
}
