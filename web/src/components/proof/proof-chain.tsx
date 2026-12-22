"use client";

import { motion } from "motion/react";
import { useReducedMotionSafe } from "@/lib/motion";
import { ChevronRight } from "lucide-react";
import { useState } from "react";
import type { ProofItem } from "@/lib/domain/model";
import { PROOF_LABEL, ProofGlyph } from "@/components/ui/glyphs";
import { PROOF_WHY } from "@/lib/domain/plain";

const STATE_TEXT = { verified: "text-fg-2", failed: "text-fg", incomplete: "text-fg", not_evaluated: "text-fg-3" } as const;

/** The eight-step chain from defect to gate. Each link states where its claim is read from. */
export function ProofChain({ items }: { items: ProofItem[] }) {
  const reduce = useReducedMotionSafe();
  const firstGap = items.findIndex((p) => p.state !== "verified");
  const [open, setOpen] = useState<string | null>(items[firstGap]?.key ?? null);
  return (
    <ol className="relative">
      {items.map((p, i) => {
        const isOpen = open === p.key;
        const brokenAfter = i === firstGap;
        return (
          <motion.li
            key={p.key}
            initial={reduce ? false : { opacity: 0, x: -6 }}
            animate={{ opacity: 1, x: 0 }}
            transition={{ delay: reduce ? 0 : i * 0.045, duration: 0.22, ease: [0.25, 1, 0.5, 1] }}
            className="relative grid grid-cols-[28px_1fr] gap-x-3"
          >
            <div className="relative flex justify-center">
              {i < items.length - 1 && (
                <span aria-hidden className={`absolute top-7 bottom-0 w-px ${p.state === "verified" && !brokenAfter ? "bg-ok/45" : "border-l border-dashed border-line-strong"}`} />
              )}
              <span className="relative z-10 mt-2.5 bg-s1"><ProofGlyph state={p.state} size={18} /></span>
            </div>
            <div className="pb-2">
              <button type="button" onClick={() => setOpen(isOpen ? null : p.key)} aria-expanded={isOpen} className="flex w-full items-start gap-2 rounded-md px-2 py-2 text-left hover:bg-s2">
                <span className="mt-px font-mono text-[11px] text-fg-3">{String(i + 1).padStart(2, "0")}</span>
                <span className="min-w-0 flex-1">
                  <span className="block text-[13.5px] font-medium text-fg">{p.title}</span>
                  <span className="mt-0.5 block text-[12.5px] leading-snug text-fg-2">{p.detail}</span>
                </span>
                <span className={`shrink-0 text-[12px] font-medium ${STATE_TEXT[p.state]}`}>{PROOF_LABEL[p.state]}</span>
                <ChevronRight size={14} className={`mt-0.5 shrink-0 text-fg-3 transition-transform ${isOpen ? "rotate-90" : ""}`} />
              </button>
              {isOpen && (
                <motion.div initial={reduce ? false : { opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} transition={{ duration: 0.18 }} className="overflow-hidden">
                  {PROOF_WHY[p.key] && <p className="mx-2 mb-2 mt-1 text-[12.5px] leading-relaxed text-fg-3"><span className="text-fg-2">Why it matters: </span>{PROOF_WHY[p.key]}</p>}
                  <p className="label mx-2 mb-1">Technical evidence</p>
                  <dl className="mx-2 mb-2 space-y-1 rounded-md border border-line bg-canvas px-3 py-2">
                    {p.facts.length === 0 && <p className="text-[12px] text-fg-3">No values recorded for this step.</p>}
                    {p.facts.map((f) => (
                      <div key={f.label} className="flex items-baseline justify-between gap-3 text-[12px]">
                        <dt className="shrink-0 text-fg-3">{f.label}</dt>
                        <dd className={`min-w-0 truncate text-right text-fg-2 ${f.mono ? "font-mono text-[11.5px]" : ""}`} title={f.value}>{f.value}</dd>
                      </div>
                    ))}
                    <div className="border-t border-line/60 pt-1.5 font-mono text-[11px] leading-snug text-fg-3">{p.source}</div>
                  </dl>
                </motion.div>
              )}
            </div>
          </motion.li>
        );
      })}
    </ol>
  );
}
