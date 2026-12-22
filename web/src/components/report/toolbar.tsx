"use client";

import { Check, ClipboardCopy, Download, FileText, Printer } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

const btn = "inline-flex h-8 items-center gap-1.5 rounded-md border border-line bg-s1 px-2.5 text-[12.5px] text-fg transition-colors hover:bg-s2";

/** Report actions. The Markdown is composed on the server from the same handover the page shows. */
export function ReportToolbar({ markdown, fileName, backendMd, view, reportHref, paperHref }: { markdown: string; fileName: string; backendMd: string | null; view: "report" | "paper"; reportHref: string; paperHref: string }) {
  const [copied, setCopied] = useState<"ok" | "fail" | null>(null);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(markdown);
      setCopied("ok");
    } catch {
      setCopied("fail");
    }
    setTimeout(() => setCopied(null), 1600);
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([markdown], { type: "text/markdown;charset=utf-8" }));
    const a = Object.assign(document.createElement("a"), { href: url, download: fileName });
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const print = () => {
    // Expanded evidence prints; collapsed <details> would otherwise print as their summary line only.
    document.querySelectorAll<HTMLDetailsElement>(".handover details").forEach((d) => (d.open = true));
    window.print();
  };
  return (
    <div className="no-print sticky top-0 z-20 border-b border-line bg-canvas/90 backdrop-blur-md">
      <div className="mx-auto flex max-w-[920px] flex-wrap items-center gap-2 px-5 py-2 sm:px-8">
        <div role="tablist" aria-label="Report view" className="mr-auto flex rounded-md border border-line p-0.5">
          <Link role="tab" aria-selected={view === "report"} href={reportHref} className={`inline-flex h-7 items-center rounded-[5px] px-2.5 text-[12.5px] ${view === "report" ? "bg-s3 text-fg" : "text-fg-2 hover:text-fg"}`}>Full report</Link>
          <Link role="tab" aria-selected={view === "paper"} href={paperHref} className={`inline-flex h-7 items-center rounded-[5px] px-2.5 text-[12.5px] ${view === "paper" ? "bg-s3 text-fg" : "text-fg-2 hover:text-fg"}`}>One-page brief</Link>
        </div>
        {view === "report" && (
          <>
            <button type="button" onClick={copy} className={btn} aria-live="polite">
              {copied === "ok" ? <Check size={14} className="text-ok" /> : <ClipboardCopy size={14} />} {copied === "ok" ? "Copied" : copied === "fail" ? "Copy failed" : "Copy as Markdown"}
            </button>
            <button type="button" onClick={download} className={btn}><Download size={14} /> Download .md</button>
            <button type="button" onClick={print} className={btn}><Printer size={14} /> Print</button>
          </>
        )}
        {backendMd && (
          <a href={backendMd} download className={btn} title="The morning report the Noxx runtime wrote itself, with local paths removed">
            <FileText size={14} /> Runtime&apos;s own report
          </a>
        )}
      </div>
    </div>
  );
}
