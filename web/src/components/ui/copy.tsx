"use client";
import { Check, Copy } from "lucide-react";
import { useState } from "react";

export function CopyButton({ value, label = "Copy", className = "" }: { value: string; label?: string; className?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      aria-label={`${label}: ${value.length > 60 ? value.slice(0, 60) + "…" : value}`}
      title={done ? "Copied" : label}
      onClick={async (e) => {
        e.stopPropagation();
        try {
          await navigator.clipboard.writeText(value);
          setDone(true);
          setTimeout(() => setDone(false), 1200);
        } catch {
          /* clipboard unavailable: nothing to fake */
        }
      }}
      className={`inline-flex size-6 items-center justify-center rounded-[5px] text-fg-3 transition-colors hover:bg-s3 hover:text-fg ${className}`}
    >
      {done ? <Check size={13} className="text-ok" /> : <Copy size={13} />}
    </button>
  );
}

/** An abbreviated identifier with the complete value available on hover and copy. */
export function Hash({ value, len = 7, copy = true, className = "" }: { value: string | null | undefined; len?: number; copy?: boolean; className?: string }) {
  if (!value) return <span className="font-mono text-fg-3">—</span>;
  return (
    <span className={`group inline-flex items-center gap-0.5 font-mono ${className}`}>
      <span title={value} className="tabular">
        {value.length > len ? value.slice(0, len) : value}
      </span>
      {copy && <CopyButton value={value} label="Copy full value" className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100" />}
    </span>
  );
}
