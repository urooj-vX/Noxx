"use client";

import { ArrowLeft, ArrowRight, ArrowUpRight, CircleCheck, FileText, GitPullRequestClosed, X } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { DiffViewer } from "@/components/proof/diff-viewer";
import { Monogram } from "@/components/ui/brand";
import { SafeText } from "@/components/ui/kit";
import type { CandidateFiles } from "@/lib/evidence/git-blobs";
import type { HandoverIssue } from "@/lib/domain/handover";

export type TourData = {
  runId: string;
  repo: string;
  window: { start: string; end: string };
  stats: { label: string; value: string }[];
  split: { activeS: number | null; idleS: number | null; elapsedS: number | null };
  issue: HandoverIssue;
  files: CandidateFiles | null;
  links: { report: string; mission: string; proof: string; setup: { label: string; href: string; external: boolean } };
};

export const CHAPTERS = ["Overnight", "The issue", "Reproduce", "Repair", "Verify", "Handover"] as const;

const TONE = { ok: "text-ok", warn: "text-warn", bad: "text-bad", muted: "text-fg-3", neutral: "text-fg" } as const;

function Pane({ title, children, label }: { title: string; children: ReactNode; label?: string }) {
  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-line bg-s1">
      <p className="flex items-center gap-2 border-b border-line px-4 py-2.5 text-[12px] text-fg-3">
        <span className="font-medium text-fg-2">{title}</span>
        {label && <span className="ml-auto font-mono text-[11px]">{label}</span>}
      </p>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

function Narrative({ kicker, title, children }: { kicker: string; title: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <p className="font-mono text-[12px] uppercase tracking-[0.14em] text-accent">{kicker}</p>
      <h1 className="mt-2 text-balance text-[clamp(26px,3.2vw,38px)] font-semibold leading-[1.08] tracking-[-0.025em]">{title}</h1>
      <div className="mt-4 space-y-3 text-[15px] leading-relaxed text-fg-2">{children}</div>
    </div>
  );
}

function Chapter({ n, d }: { n: number; d: TourData }) {
  const i = d.issue;
  switch (n) {
    case 0: {
      const { activeS, idleS, elapsedS } = d.split;
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)] lg:gap-12">
          <Narrative kicker="A real night shift" title={`Noxx watched a real repository for ${elapsedS ? `${Math.round(elapsedS / 3600)} hours` : "a night"}.`}>
            <p>It picked up an issue it could work on, reproduced the bug, had an AI model propose a fix in a disposable machine, and proved the fix with the original failing test.</p>
            <p>This tour walks through that run. Everything you see is recorded evidence from it, not a mock-up. Nothing is running now.</p>
          </Narrative>
          <Pane title="The run in numbers" label={d.runId}>
            <dl className="grid grid-cols-2 sm:grid-cols-3">
              {d.stats.map((s) => (
                <div key={s.label} className="border-b border-r border-line/60 px-4 py-4">
                  <dt className="text-[12px] text-fg-3">{s.label}</dt>
                  <dd className="mt-1 font-mono text-[19px] font-medium text-fg">{s.value}</dd>
                </div>
              ))}
            </dl>
            {elapsedS && activeS != null && (
              <div className="px-4 py-4">
                <div className="flex h-2 overflow-hidden rounded-full bg-s3" aria-hidden>
                  <span className="bg-accent" style={{ width: `${Math.max(1.2, (activeS / elapsedS) * 100)}%` }} />
                </div>
                <p className="mt-2 text-[12.5px] text-fg-3">Working for {Math.round(activeS / 60)} minutes; watching quietly for the other {idleS != null ? `${(idleS / 3600).toFixed(1)} hours` : "hours"}. {d.window.start} → {d.window.end}</p>
              </div>
            )}
          </Pane>
        </div>
      );
    }
    case 1:
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)] lg:gap-12">
          <Narrative kicker="1 · The issue" title="It starts with a GitHub issue and a failing test.">
            <p>A maintainer labelled this issue for Noxx. It came with a <em className="not-italic text-fg">reproducer</em>: a test that fails because of the bug.</p>
            <p>Noxx only works on issues that have one. The test is how a fix is judged later, so Noxx never writes it itself.</p>
          </Narrative>
          <Pane title={`${i.repo ?? "GitHub"} #${i.id}`} label={i.author ? `opened by ${i.author}` : undefined}>
            <div className="px-4 py-4">
              <p className="text-[15px] font-medium leading-snug text-fg">{i.title}</p>
              {i.problem && <SafeText text={i.problem.excerpt} className="mt-3 max-h-[300px] overflow-auto text-[13px] leading-relaxed text-fg-2" />}
              <p className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-line pt-3 text-[12.5px] text-fg-3">
                <span>Reproducer: <span className="font-mono text-fg-2">{i.reproduction.reproducer}</span></span>
                {i.url && <a href={i.url} target="_blank" rel="noreferrer noopener" className="ml-auto inline-flex items-center gap-1 hover:text-fg">Open on GitHub <ArrowUpRight size={12} aria-hidden /></a>}
              </p>
            </div>
          </Pane>
        </div>
      );
    case 2:
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)] lg:gap-12">
          <Narrative kicker="2 · Reproduce" title="First, prove the bug is real.">
            <p>Before changing anything, Noxx runs the test on the original code, in a fresh virtual machine. If the test does not fail, there is nothing to fix and Noxx stops.</p>
            <p className={`flex items-start gap-2 ${TONE[i.reproduction.tone]}`}><CircleCheck size={17} className="mt-1 shrink-0" aria-hidden /> {i.reproduction.result}</p>
          </Narrative>
          <Pane title="Test output on the original code" label={i.reproduction.command ?? undefined}>
            <pre tabIndex={0} role="region" aria-label="Test output on the original code" className="max-h-[380px] overflow-auto p-4 font-mono text-[11.5px] leading-relaxed text-fg-2">{i.reproduction.outputTail ?? "Not recorded."}</pre>
          </Pane>
        </div>
      );
    case 3:
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,4fr)_minmax(0,7fr)] lg:gap-10">
          <Narrative kicker="3 · Repair" title="An AI model proposes a fix, in a machine that is thrown away.">
            <p>The model ({i.repair?.model ?? "not recorded"}{i.repair?.provider ? `, ${i.repair.provider.charAt(0).toUpperCase()}${i.repair.provider.slice(1)} free tier` : ""}) worked inside a disposable virtual machine, reaching the model only through Noxx&apos;s restricted gateway. It changed {i.repair?.files.length === 1 ? "one file" : `${i.repair?.files.length ?? 0} files`}.</p>
            {i.repair?.explanation && (
              <blockquote className="border-l-2 border-line-strong pl-3.5">
                <p className="mb-1 text-[11.5px] font-medium uppercase tracking-[0.08em] text-fg-3">In the model&apos;s words · unverified</p>
                <SafeText text={i.repair.explanation.split(/(?<=\.)\s/)[0]!} className="text-[13.5px] text-fg-2" />
              </blockquote>
            )}
            <p className="text-[13.5px] text-fg-3">Noxx keeps what the model says, but does not rely on it. The next step is why.</p>
          </Narrative>
          <Pane title="The proposed change" label={i.repair ? `candidate ${i.repair.candidate.slice(0, 7)}` : undefined}>
            <DiffViewer files={d.files} />
          </Pane>
        </div>
      );
    case 4:
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)] lg:gap-12">
          <Narrative kicker="4 · Verify" title="Then Noxx checks the fix itself.">
            <p>In another fresh machine, Noxx runs the same, unchanged test against the exact commit the model produced, then the project&apos;s own test suite, then a code-quality gate.</p>
            <p>A fix counts only if every check passes.{i.checks.every((c) => c.tone === "ok") ? " Here, all of them did." : " Here, not all of them did."}</p>
            <p><Link href={d.links.proof} className="text-fg underline decoration-line-strong underline-offset-4 hover:decoration-fg">See every hash and record</Link></p>
          </Narrative>
          <Pane title="Independent verification" label={`${i.checks.filter((c) => c.tone === "ok").length} of ${i.checks.length} passed`}>
            <ul className="divide-y divide-line/60">
              {i.checks.map((c) => (
                <li key={c.title} className="flex items-start gap-3 px-4 py-2.5">
                  <CircleCheck size={15} className={`mt-0.5 shrink-0 ${TONE[c.tone]}`} aria-hidden />
                  <span className="min-w-0 flex-1 text-[13.5px] text-fg">{c.title}<span className="block text-[12px] text-fg-3">{c.detail}</span></span>
                  <span className={`text-[12.5px] font-medium ${TONE[c.tone]}`}>{c.result}</span>
                </li>
              ))}
            </ul>
          </Pane>
        </div>
      );
    default:
      return (
        <div className="grid grid-cols-1 gap-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)] lg:gap-12">
          <Narrative kicker="5 · Handover" title="In the morning, you decide.">
            <p>Noxx writes an engineering report: what it found, what it changed, how it proved it and what is still uncertain. The candidate fix waits for you.</p>
            <p className="flex items-start gap-2 text-fg"><GitPullRequestClosed size={17} className="mt-1 shrink-0 text-accent" aria-hidden /> Nothing was pushed. No pull request was opened. No comment was posted.</p>
          </Narrative>
          <div className="flex flex-col gap-3">
            <Link href={d.links.report} className="group flex items-center gap-4 rounded-xl border border-accent/50 bg-accent/[0.07] px-5 py-4 transition-colors hover:bg-accent/[0.12]">
              <FileText size={20} className="shrink-0 text-accent" aria-hidden />
              <span className="min-w-0 flex-1"><span className="block text-[15px] font-medium text-fg">Read this run&apos;s full report</span><span className="block text-[13px] text-fg-3">The handover a reviewer would get, with the diff and every check.</span></span>
              <ArrowRight size={16} className="shrink-0 text-fg-2 transition-transform group-hover:translate-x-0.5" aria-hidden />
            </Link>
            <Link href={d.links.mission} className="group flex items-center gap-4 rounded-xl border border-line bg-s1 px-5 py-4 transition-colors hover:bg-s2">
              <span className="min-w-0 flex-1"><span className="block text-[15px] font-medium text-fg">Explore the run in the workspace</span><span className="block text-[13px] text-fg-3">Mission Control, the timeline and the full evidence, read-only.</span></span>
              <ArrowRight size={16} className="shrink-0 text-fg-2 transition-transform group-hover:translate-x-0.5" aria-hidden />
            </Link>
            {d.links.setup.external ? (
              <a href={d.links.setup.href} target="_blank" rel="noreferrer noopener" className="group flex items-center gap-4 rounded-xl border border-line bg-s1 px-5 py-4 transition-colors hover:bg-s2">
                <span className="min-w-0 flex-1"><span className="block text-[15px] font-medium text-fg">{d.links.setup.label}</span><span className="block text-[13px] text-fg-3">Noxx runs on your own Apple silicon Mac.</span></span>
                <ArrowUpRight size={16} className="shrink-0 text-fg-2" aria-hidden />
              </a>
            ) : (
              <Link href={d.links.setup.href} className="group flex items-center gap-4 rounded-xl border border-line bg-s1 px-5 py-4 transition-colors hover:bg-s2">
                <span className="min-w-0 flex-1"><span className="block text-[15px] font-medium text-fg">{d.links.setup.label}</span><span className="block text-[13px] text-fg-3">Noxx runs on your own Apple silicon Mac.</span></span>
                <ArrowRight size={16} className="shrink-0 text-fg-2 transition-transform group-hover:translate-x-0.5" aria-hidden />
              </Link>
            )}
          </div>
        </div>
      );
  }
}

/** A guided, chapter-by-chapter walk through one real recorded repair. Arrow keys move between chapters. */
export function Tour({ d, initial = 0 }: { d: TourData; initial?: number }) {
  const router = useRouter();
  const [n, setN] = useState(Math.min(Math.max(0, initial), CHAPTERS.length - 1));
  const heading = useRef<HTMLDivElement>(null);
  const go = useCallback(
    (k: number) => {
      const next = Math.min(Math.max(0, k), CHAPTERS.length - 1);
      setN(next);
      router.replace(`/tour${next ? `?c=${next}` : ""}`, { scroll: false });
      heading.current?.focus({ preventScroll: true });
      window.scrollTo({ top: 0 });
    },
    [router],
  );
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (e.metaKey || e.ctrlKey || e.altKey || (t && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(t.tagName) && e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
      if (t?.closest("pre, [role=region]")) return;
      if (e.key === "ArrowRight") go(n + 1);
      if (e.key === "ArrowLeft") go(n - 1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [go, n]);

  const last = n === CHAPTERS.length - 1;
  return (
    <div className="flex min-h-dvh flex-col bg-canvas text-fg">
      <header className="border-b border-line">
        <div className="mx-auto flex h-14 max-w-[1200px] items-center gap-3 px-5 sm:px-6">
          <Link href="/" className="flex items-center gap-2.5" aria-label="Noxx home"><Monogram size={24} /><span className="text-[15px] font-semibold">Noxx</span></Link>
          <span className="hidden text-[13px] text-fg-3 sm:inline">A real repair, step by step · recorded</span>
          <Link href="/" className="ml-auto inline-flex h-8 items-center gap-1.5 rounded-md px-2.5 text-[13px] text-fg-2 hover:bg-s1 hover:text-fg"><X size={15} aria-hidden /> Exit tour</Link>
        </div>
        <nav aria-label="Tour chapters" className="mx-auto max-w-[1200px] px-5 pb-3 sm:px-6">
          <ol className="flex gap-1.5">
            {CHAPTERS.map((c, k) => (
              <li key={c} className="min-w-0 flex-1">
                <button type="button" onClick={() => go(k)} aria-current={k === n ? "step" : undefined} className="group block w-full text-left">
                  <span className={`block h-[3px] rounded-full transition-colors ${k <= n ? "bg-accent" : "bg-s3 group-hover:bg-line-strong"}`} />
                  <span className={`mt-1.5 block truncate text-[11.5px] ${k === n ? "text-fg" : "text-fg-3 group-hover:text-fg-2"}`}><span className="hidden sm:inline">{c}</span><span className="sm:hidden">{k + 1}</span></span>
                </button>
              </li>
            ))}
          </ol>
        </nav>
      </header>
      <main className="flex-1">
        <div ref={heading} tabIndex={-1} aria-live="polite" className="mx-auto max-w-[1200px] px-5 py-10 outline-none sm:px-6 lg:py-14">
          <p className="sr-only">Chapter {n + 1} of {CHAPTERS.length}: {CHAPTERS[n]}</p>
          <Chapter n={n} d={d} />
        </div>
      </main>
      <footer className="sticky bottom-0 border-t border-line bg-canvas/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-[1200px] items-center gap-3 px-5 py-3 sm:px-6">
          <button type="button" onClick={() => go(n - 1)} disabled={n === 0} className="inline-flex h-10 items-center gap-2 rounded-lg border border-line px-4 text-[14px] text-fg hover:bg-s1 disabled:invisible"><ArrowLeft size={15} aria-hidden /> Back</button>
          <span className="mx-auto font-mono text-[12px] text-fg-3">{n + 1} / {CHAPTERS.length}</span>
          {last ? (
            <Link href={d.links.report} className="inline-flex h-10 items-center gap-2 rounded-lg bg-accent px-5 text-[14px] font-medium text-accent-ink hover:brightness-110">Read the report <ArrowRight size={15} aria-hidden /></Link>
          ) : (
            <button type="button" onClick={() => go(n + 1)} className="inline-flex h-10 items-center gap-2 rounded-lg bg-accent px-5 text-[14px] font-medium text-accent-ink hover:brightness-110">Next: {CHAPTERS[n + 1]} <ArrowRight size={15} aria-hidden /></button>
          )}
        </div>
      </footer>
    </div>
  );
}
