"use client";

import { AnimatePresence, motion, useInView, useScroll, useTransform } from "motion/react";
import { Film, Pause, Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { PreviewData } from "@/lib/domain/preview";
import type { StageName } from "@/lib/domain/model";
import { StageGlyph } from "@/components/ui/glyphs";
import { useReducedMotionSafe } from "@/lib/motion";
import { dur } from "@/lib/format";

const NAME: Record<StageName, string> = { triage: "Triage", reproduce: "Reproduce", repair: "Repair", verify: "Verify" };
const WHAT: Record<StageName, string> = {
  triage: "Read the issue, lock the failing test",
  reproduce: "Run that test on the original code",
  repair: "Propose a change in a disposable VM",
  verify: "Re-run the same test on the change",
};
const STEP_MS = 2800;
const hhmmss = (t: number | null) => (t == null ? "--:--:--" : new Date(t * 1000).toISOString().slice(11, 19));

/**
 * The home page hero visual: one recorded run, replayed. It is labelled as a recording everywhere it
 * appears and never shows a live indicator. Autoplay runs only while visible; with reduced motion it
 * shows the final recorded state.
 */
export function ProductPreview({ data }: { data: PreviewData }) {
  const reduce = useReducedMotionSafe();
  const frame = useRef<HTMLDivElement>(null);
  const inView = useInView(frame, { amount: 0.35 });
  const [step, setStep] = useState(0);
  const [paused, setPaused] = useState(false);
  const [picked, setPicked] = useState(false);
  const last = data.stages.length - 1;
  // With reduced motion nothing animates: show the final stage until the person picks one.
  const shown = reduce && !picked ? last : step;
  const playing = !reduce && !paused && inView;

  useEffect(() => {
    if (!playing) return;
    const t = setTimeout(() => setStep((s) => (s >= last ? 0 : s + 1)), step >= last ? STEP_MS * 1.8 : STEP_MS);
    return () => clearTimeout(t);
  }, [playing, step, last]);

  const { scrollYProgress } = useScroll({ target: frame, offset: ["start end", "start 0.25"] });
  const rotateX = useTransform(scrollYProgress, [0, 1], [reduce ? 0 : 16, 0]);
  const scale = useTransform(scrollYProgress, [0, 1], [reduce ? 1 : 0.92, 1]);
  const y = useTransform(scrollYProgress, [0, 1], [reduce ? 0 : 40, 0]);

  const cur = data.stages[shown]!;
  return (
    <div className="[perspective:1600px]">
      <motion.div ref={frame} style={{ rotateX, scale, y, transformOrigin: "50% 0%" }} className="relative overflow-hidden rounded-xl border border-line bg-s1 shadow-[0_50px_120px_-40px_rgb(0_0_0/0.75),0_0_0_1px_rgb(255_255_255/0.02)]">
        {/* window bar */}
        <div className="flex h-11 items-center gap-3 border-b border-line px-4">
          <span aria-hidden className="flex gap-1.5">
            <span className="size-2.5 rounded-full bg-s3" />
            <span className="size-2.5 rounded-full bg-s3" />
            <span className="size-2.5 rounded-full bg-s3" />
          </span>
          <span className="hidden min-w-0 truncate text-[12.5px] text-fg-3 sm:block">
            {data.repo} <span className="px-1 text-line-strong">/</span> <span className="font-mono">{data.runId}</span> <span className="px-1 text-line-strong">/</span> <span className="text-fg-2">Mission Control</span>
          </span>
          <span className="ml-auto inline-flex shrink-0 items-center gap-1.5 rounded-md border border-line px-2 py-1 text-[11.5px] text-fg-2">
            <Film size={12} aria-hidden /> Recorded run · replay
          </span>
        </div>

        <div className="grid min-h-[380px] grid-cols-1 md:grid-cols-[minmax(0,0.95fr)_minmax(0,1.05fr)]">
          {/* stage timeline */}
          <div className="border-b border-line p-5 md:border-b-0 md:border-r">
            <p className="font-mono text-[12px] text-fg-3">#{data.issueId}</p>
            <p className="mt-1 text-[15px] font-medium leading-snug text-fg">{data.title}</p>
            <ol className="mt-5 space-y-1" aria-label="Recorded stages">
              {data.stages.map((s, k) => {
                const reached = k <= shown;
                const active = k === shown;
                return (
                  <li key={s.name}>
                    <button
                      type="button"
                      onClick={() => { setStep(k); setPaused(true); setPicked(true); }}
                      aria-current={active ? "step" : undefined}
                      className={`group relative flex w-full items-start gap-3 rounded-lg px-3 py-2.5 text-left transition-colors ${active ? "bg-s2" : "hover:bg-s2/60"}`}
                    >
                      {active && <motion.span layoutId="pv-rail" aria-hidden className="absolute inset-y-2 left-0 w-[2px] rounded-full bg-accent" transition={{ type: "spring", stiffness: 500, damping: 40 }} />}
                      <span className={`mt-0.5 transition-opacity duration-300 ${reached ? "opacity-100" : "opacity-35"}`}>
                        <StageGlyph status={reached ? s.status : "pending"} size={16} />
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="flex items-baseline gap-2">
                          <span className={`text-[13.5px] font-medium ${reached ? "text-fg" : "text-fg-3"}`}>{NAME[s.name]}</span>
                          <span className="ml-auto font-mono text-[11px] tabular text-fg-3">{reached ? hhmmss(s.at) : ""}</span>
                        </span>
                        <span className="mt-0.5 block truncate text-[12.5px] text-fg-3">{WHAT[s.name]}</span>
                        {reached && s.hash && (
                          <span className="mt-1 block font-mono text-[11px] text-fg-3">
                            checkpoint {s.hash}{s.durationS != null ? ` · ${dur(s.durationS)}` : ""}
                          </span>
                        )}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ol>
          </div>

          {/* evidence for the current stage */}
          <div className="relative min-w-0 bg-canvas/60 p-5" aria-live="polite">
            <AnimatePresence mode="wait" initial={false}>
              <motion.div key={cur.name} initial={reduce ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={reduce ? undefined : { opacity: 0, y: -6 }} transition={{ duration: 0.28, ease: [0.25, 1, 0.5, 1] }}>
                <Evidence data={data} stage={cur.name} />
              </motion.div>
            </AnimatePresence>
          </div>
        </div>

        {/* replay control: a real control, it pauses and resumes this preview */}
        <div className="flex items-center gap-3 border-t border-line px-4 py-2.5">
          {!reduce && (
            <button type="button" onClick={() => setPaused((p) => !p)} aria-label={paused ? "Play the replay" : "Pause the replay"} className="flex size-7 items-center justify-center rounded-md text-fg-2 hover:bg-s2 hover:text-fg">
              {paused ? <Play size={14} /> : <Pause size={14} />}
            </button>
          )}
          <div className="flex flex-1 gap-1" aria-hidden>
            {data.stages.map((s, k) => (
              <span key={s.name} className="h-[3px] flex-1 overflow-hidden rounded-full bg-s3">
                <motion.span className="block h-full bg-accent" initial={false} animate={{ width: k <= shown ? "100%" : "0%" }} transition={{ duration: k === shown && playing ? STEP_MS / 1000 : 0.2, ease: "linear" }} />
              </span>
            ))}
          </div>
          <span className="shrink-0 font-mono text-[11px] text-fg-3">
            {data.inference === "fixture" ? "fixture repair · not AI-generated" : data.inference === "real" ? "real model inference" : "no inference"}
          </span>
        </div>
      </motion.div>
    </div>
  );
}

export function Term({ label, rc, text, good }: { label: string; rc: number | null; text: string | null; good: boolean }) {
  return (
    <div className="overflow-hidden rounded-lg border border-line bg-canvas">
      <div className="flex items-center justify-between border-b border-line px-3 py-1.5">
        <span className="font-mono text-[11px] text-fg-3">{label}</span>
        <span className={`font-mono text-[12px] font-medium ${rc == null ? "text-fg-3" : rc === 0 && good ? "text-ok" : good ? "text-fg" : "text-bad"}`}>{rc == null ? "not recorded" : rc !== 0 && good ? `exit ${rc} · failed as expected` : `exit ${rc}`}</span>
      </div>
      <pre className="max-h-[170px] overflow-hidden px-3 py-2 font-mono text-[11.5px] leading-relaxed text-fg-2">{text ?? "No output recorded."}</pre>
    </div>
  );
}

function Evidence({ data, stage }: { data: PreviewData; stage: StageName }) {
  if (stage === "triage")
    return (
      <div>
        <p className="text-[13px] text-fg-2">The failing test is locked before anything else happens.</p>
        <dl className="mt-4 space-y-2 font-mono text-[12px]">
          <div className="flex justify-between gap-4 rounded-md border border-line bg-canvas px-3 py-2"><dt className="text-fg-3">reproducer</dt><dd className="truncate text-fg">{data.reproducer ?? "not recorded"}</dd></div>
          <div className="flex justify-between gap-4 rounded-md border border-line bg-canvas px-3 py-2"><dt className="text-fg-3">baseline</dt><dd className="text-fg">{data.baseline ?? "not recorded"}</dd></div>
          <div className="flex justify-between gap-4 rounded-md border border-line bg-canvas px-3 py-2"><dt className="text-fg-3">checkpoint</dt><dd className="text-fg">{data.stages[0]?.hash ?? "none"}</dd></div>
        </dl>
      </div>
    );
  if (stage === "reproduce")
    return (
      <div>
        <p className="mb-3 text-[13px] text-fg-2">The test fails on the original code, so the bug is real.</p>
        <Term label={`baseline ${data.baseline ?? ""}`} rc={data.before.rc} text={data.before.tail} good={data.before.rc != null && data.before.rc !== 0} />
      </div>
    );
  if (stage === "repair")
    return (
      <div>
        <p className="mb-3 text-[13px] text-fg-2">A candidate change. On its own, it proves nothing.</p>
        <DiffBlock diff={data.diff} />
      </div>
    );
  return (
    <div>
      <p className="mb-3 text-[13px] text-fg-2">The same test, re-run on the change in a fresh machine.</p>
      <Term label={`candidate ${data.candidate ?? ""}`} rc={data.after.rc} text={data.after.tail} good={data.after.rc === 0} />
      <div className="mt-3 grid grid-cols-2 gap-2 font-mono text-[12px]">
        <div className="rounded-md border border-line bg-canvas px-3 py-2">
          <p className="text-[11px] text-fg-3">existing tests</p>
          <p className={data.after.testsRc === 0 ? "text-ok" : data.after.testsRc == null ? "text-fg-3" : "text-bad"}>{data.after.testsRc == null ? "not run" : `exit ${data.after.testsRc}`}</p>
        </div>
        <div className="rounded-md border border-line bg-canvas px-3 py-2">
          <p className="text-[11px] text-fg-3">quality gate</p>
          <p className={data.gate?.status === "OK" && data.gate.bound ? "text-ok" : "text-fg-2"}>{data.gate ? `${data.gate.status}${data.gate.bound ? "" : " · not bound"}` : "not recorded"}</p>
        </div>
      </div>
    </div>
  );
}

export function DiffBlock({ diff, max = 230 }: { diff: PreviewData["diff"]; max?: number }) {
  if (!diff) return <p className="rounded-lg border border-dashed border-line px-3 py-6 text-center text-[12.5px] text-fg-3">No candidate diff was recorded for this run.</p>;
  return (
    <div className="overflow-hidden rounded-lg border border-line bg-canvas">
      <div className="flex items-center justify-between border-b border-line px-3 py-1.5 font-mono text-[11px]">
        <span className="truncate text-fg-2">{diff.path}</span>
        <span className="shrink-0"><span className="text-ok">+{diff.added}</span> <span className="text-bad">−{diff.removed}</span></span>
      </div>
      <pre className="overflow-hidden py-1.5 font-mono text-[11.5px] leading-[1.6]" style={{ maxHeight: max }}>
        {diff.lines.map((l, k) => (
          <div key={k} className={`px-3 ${l.kind === "add" ? "bg-ok/10 text-fg" : l.kind === "del" ? "bg-bad/10 text-fg-2" : "text-fg-3"}`}>
            <span aria-hidden className="mr-2 select-none text-fg-3">{l.kind === "add" ? "+" : l.kind === "del" ? "−" : " "}</span>
            {l.text || " "}
          </div>
        ))}
      </pre>
    </div>
  );
}
