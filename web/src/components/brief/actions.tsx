"use client";

import { Check, ClipboardCopy, Download, Maximize2, Minus, Plus, Printer, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

const A4_PX = 793.7; // 210mm at 96dpi
const STEPS = [0.6, 0.75, 0.9, 1, 1.15, 1.3, 1.5];

/**
 * The report viewer: toolbar plus a zoomable paper stage. Zoom is CSS `zoom` on screen only;
 * print resets it (see .brief-zoom in globals.css), so the printed page is always true A4.
 */
export function BriefViewer({ summary, proofHref, mdHref, jsonHref, issueLinks, children }: { summary: string; proofHref: string | null; mdHref: string | null; jsonHref: string | null; issueLinks: { id: number; href: string }[]; children: ReactNode }) {
  const [copied, setCopied] = useState(false);
  const [zoom, setZoom] = useState<number | "fit">("fit");
  const [fit, setFit] = useState(1);
  const stage = useRef<HTMLDivElement>(null);

  const measure = useCallback(() => {
    const w = stage.current?.clientWidth ?? A4_PX;
    setFit(Math.max(0.4, Math.min(1.25, (w - 48) / A4_PX)));
  }, []);
  useEffect(() => {
    measure();
    const ro = new ResizeObserver(measure);
    if (stage.current) ro.observe(stage.current);
    return () => ro.disconnect();
  }, [measure]);

  const z = zoom === "fit" ? fit : zoom;
  const step = (dir: 1 | -1) => {
    const cur = z;
    const next = dir > 0 ? STEPS.find((s) => s > cur + 0.01) : [...STEPS].reverse().find((s) => s < cur - 0.01);
    if (next) setZoom(next);
  };
  const btn = "inline-flex h-8 items-center gap-2 rounded-md border border-line bg-s1 px-3 text-[13px] text-fg transition-colors hover:bg-s2 aria-disabled:pointer-events-none aria-disabled:opacity-45";
  const icon = "inline-flex size-8 items-center justify-center rounded-md text-fg-2 transition-colors hover:bg-s2 hover:text-fg disabled:opacity-40";

  return (
    <>
      <div className="no-print sticky top-0 z-20 border-b border-line bg-canvas/85 backdrop-blur-md">
        <div className="mx-auto flex max-w-[1100px] flex-wrap items-center gap-2 px-4 py-2.5">
          <button type="button" onClick={() => window.print()} className="inline-flex h-8 items-center gap-2 rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink hover:brightness-110">
            <Printer size={14} /> Print / Save as PDF
          </button>
          <button
            type="button"
            className={btn}
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(summary);
                setCopied(true);
                setTimeout(() => setCopied(false), 1400);
              } catch {
                /* clipboard unavailable */
              }
            }}
          >
            {copied ? <Check size={14} className="text-ok" /> : <ClipboardCopy size={14} />} {copied ? "Copied" : "Copy summary"}
          </button>
          {proofHref && (
            <Link href={proofHref} className={btn}>
              <ShieldCheck size={14} /> View complete evidence
            </Link>
          )}
          {issueLinks.length > 0 && (
            <span className="flex items-center gap-1">
              {issueLinks.map((l) => (
                <Link key={l.id} href={l.href} className="inline-flex h-8 items-center rounded-md px-2 font-mono text-[12.5px] text-fg-2 hover:bg-s2 hover:text-fg" aria-label={`Open issue ${l.id}`}>#{l.id}</Link>
              ))}
            </span>
          )}
          <span className="mx-1 h-5 w-px bg-line" aria-hidden />
          {mdHref ? (
            <a href={mdHref} className={btn} download title="The report file the backend wrote, with local paths removed">
              <Download size={14} /> morning-report.md
            </a>
          ) : (
            <span className={btn} aria-disabled title="The backend has not written a morning report for this run">
              <Download size={14} /> No backend report yet
            </span>
          )}
          {jsonHref && (
            <a href={jsonHref} className={btn} download>
              <Download size={14} /> .json
            </a>
          )}
          <div role="group" aria-label="Zoom" className="ml-auto flex items-center gap-0.5 rounded-md border border-line p-0.5">
            <button type="button" className={icon} onClick={() => step(-1)} disabled={z <= STEPS[0]! + 0.01} aria-label="Zoom out"><Minus size={14} /></button>
            <span className="w-12 text-center font-mono text-[12px] tabular text-fg-2" aria-live="polite">{Math.round(z * 100)}%</span>
            <button type="button" className={icon} onClick={() => step(1)} disabled={z >= STEPS[STEPS.length - 1]! - 0.01} aria-label="Zoom in"><Plus size={14} /></button>
            <button type="button" onClick={() => setZoom("fit")} aria-pressed={zoom === "fit"} className={`inline-flex h-8 items-center gap-1.5 rounded-[5px] px-2 text-[12px] ${zoom === "fit" ? "bg-s3 text-fg" : "text-fg-2 hover:bg-s2 hover:text-fg"}`}>
              <Maximize2 size={13} /> Fit
            </button>
            <button type="button" onClick={() => setZoom(1)} aria-pressed={zoom === 1} className={`inline-flex h-8 items-center rounded-[5px] px-2 text-[12px] ${zoom === 1 ? "bg-s3 text-fg" : "text-fg-2 hover:bg-s2 hover:text-fg"}`}>
              100%
            </button>
          </div>
        </div>
      </div>
      <div ref={stage} className="overflow-x-auto px-6 pb-20 pt-8 print:p-0">
        <div className="brief-zoom mx-auto w-fit" style={{ zoom: z }}>
          {children}
        </div>
      </div>
    </>
  );
}
