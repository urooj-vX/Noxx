"use client";

import { AnimatePresence, motion } from "motion/react";
import { useRef, useState } from "react";
import type { PreviewData } from "@/lib/domain/preview";
import { DiffBlock, Term } from "@/components/home/product-preview";
import { StatusGlyph, type StatusKind } from "@/components/ui/status";
import { useReducedMotionSafe } from "@/lib/motion";

type Step = { key: string; title: string; claim: string; kind: StatusKind };

/** "A patch is not proof": the four checks a candidate must pass, each shown with its recorded evidence. */
export function ProofExplorer({ data }: { data: PreviewData }) {
  const reduce = useReducedMotionSafe();
  const gateOk = data.gate?.status === "OK" && data.gate.bound;
  const steps: Step[] = [
    { key: "fail", title: "Original failing test", claim: "Fails on the original code", kind: data.before.rc != null && data.before.rc !== 0 ? "verified" : "pending" },
    { key: "patch", title: "Candidate patch", claim: "A change, not yet trusted", kind: data.diff ? "finished" : "pending" },
    { key: "verify", title: "Independent verification", claim: "Same test passes on the change", kind: data.after.rc === 0 && data.after.testsRc === 0 ? "verified" : data.after.rc == null ? "pending" : "failed" },
    { key: "gate", title: "Quality gate", claim: "Analysed on that exact commit", kind: gateOk ? "verified" : data.gate ? "attention" : "pending" },
  ];
  const [sel, setSel] = useState(0);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);
  const onKey = (e: React.KeyboardEvent, k: number) => {
    const n = e.key === "ArrowDown" || e.key === "ArrowRight" ? (k + 1) % 4 : e.key === "ArrowUp" || e.key === "ArrowLeft" ? (k + 3) % 4 : e.key === "Home" ? 0 : e.key === "End" ? 3 : -1;
    if (n < 0) return;
    e.preventDefault();
    setSel(n);
    tabs.current[n]?.focus();
  };

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,0.8fr)_minmax(0,1.2fr)] lg:gap-10">
      <div role="tablist" aria-orientation="vertical" aria-label="Verification steps" className="relative">
        <span aria-hidden className="absolute bottom-6 left-[19px] top-6 w-px bg-line" />
        <motion.span aria-hidden className="absolute left-[19px] top-6 w-px origin-top bg-accent" initial={false} animate={{ height: `calc(${(sel / 3) * 100}% - ${(sel / 3) * 48}px)` }} transition={{ duration: reduce ? 0 : 0.45, ease: [0.25, 1, 0.5, 1] }} />
        {steps.map((s, k) => {
          const on = k === sel;
          return (
            <button
              key={s.key}
              ref={(el) => { tabs.current[k] = el; }}
              role="tab"
              id={`pe-tab-${s.key}`}
              aria-selected={on}
              aria-controls="pe-panel"
              tabIndex={on ? 0 : -1}
              onClick={() => setSel(k)}
              onKeyDown={(e) => onKey(e, k)}
              className={`relative flex w-full items-center gap-4 rounded-xl px-2 py-3.5 text-left transition-colors ${on ? "bg-s1" : "hover:bg-s1/60"}`}
            >
              <span className={`relative z-10 flex size-[26px] shrink-0 items-center justify-center rounded-full border bg-canvas font-mono text-[11px] transition-colors ${k <= sel ? "border-accent text-accent" : "border-line-strong text-fg-3"}`}>{k + 1}</span>
              <span className="min-w-0 flex-1">
                <span className={`block text-[15px] font-medium ${on ? "text-fg" : "text-fg-2"}`}>{s.title}</span>
                <span className="block text-[13px] text-fg-3">{s.claim}</span>
              </span>
              <StatusGlyph kind={s.kind} size={16} />
            </button>
          );
        })}
      </div>
      <div id="pe-panel" role="tabpanel" aria-labelledby={`pe-tab-${steps[sel]!.key}`} className="min-w-0">
        <AnimatePresence mode="wait" initial={false}>
          <motion.div key={sel} initial={reduce ? false : { opacity: 0, x: 10 }} animate={{ opacity: 1, x: 0 }} exit={reduce ? undefined : { opacity: 0, x: -10 }} transition={{ duration: 0.25, ease: [0.25, 1, 0.5, 1] }}>
            {sel === 0 && <Term label={`baseline ${data.baseline ?? ""} · ${data.reproducer ?? "reproducer"}`} rc={data.before.rc} text={data.before.tail} good={data.before.rc != null && data.before.rc !== 0} />}
            {sel === 1 && <DiffBlock diff={data.diff} max={300} />}
            {sel === 2 && (
              <div className="space-y-3">
                <Term label={`candidate ${data.candidate ?? ""} · same reproducer`} rc={data.after.rc} text={data.after.tail} good={data.after.rc === 0} />
                <p className="font-mono text-[12px] text-fg-2">existing tests <span className={data.after.testsRc === 0 ? "text-ok" : "text-fg-3"}>{data.after.testsRc == null ? "not run" : `exit ${data.after.testsRc}`}</span></p>
              </div>
            )}
            {sel === 3 &&
              (data.gate ? (
                <div className="overflow-hidden rounded-lg border border-line bg-canvas">
                  <div className="flex items-center justify-between border-b border-line px-3 py-1.5 font-mono text-[11px]">
                    <span className="text-fg-3">SonarQube · analysis {data.gate.analysis?.slice(0, 12) ?? "not recorded"}</span>
                    <span className={gateOk ? "text-ok" : "text-fg-2"}>{data.gate.status}{data.gate.bound ? " · bound to candidate" : " · not bound"}</span>
                  </div>
                  <ul className="divide-y divide-line/60 font-mono text-[12px]">
                    {data.gate.conditions.map((c) => (
                      <li key={c.metric} className="flex justify-between px-3 py-2"><span className="text-fg-2">{c.metric}</span><span className={c.ok ? "text-ok" : "text-bad"}>{c.actual ?? "—"}</span></li>
                    ))}
                  </ul>
                </div>
              ) : (
                <p className="rounded-lg border border-dashed border-line px-3 py-6 text-center text-[12.5px] text-fg-3">No quality gate result was recorded for this run.</p>
              ))}
            <p className="mt-3 font-mono text-[11px] text-fg-3">Recorded evidence · run {data.runId} · issue #{data.issueId}</p>
          </motion.div>
        </AnimatePresence>
      </div>
    </div>
  );
}
