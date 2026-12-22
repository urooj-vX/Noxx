"use client";

import { Check, ChevronsUpDown } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import type { RunListItem, SourceId } from "@/lib/domain/model";
import { clock, day } from "@/lib/format";
import { href, parsePath } from "@/lib/nav";

export function RunSelector({ source, current, runs }: { source: SourceId; current: string; runs: RunListItem[] }) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const router = useRouter();
  const ref = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLUListElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);

  const choose = (id: string) => {
    setOpen(false);
    const { dest } = parsePath(window.location.pathname);
    router.push(href(source, dest === "repositories" || dest === "settings" ? "mission" : dest, id));
  };

  return (
    <div ref={ref} className="relative min-w-0 max-w-[15rem] shrink">
      <button
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => {
          setOpen((o) => !o);
          setActive(Math.max(0, runs.findIndex((r) => r.id === current)));
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" && !open) {
            e.preventDefault();
            setOpen(true);
          }
        }}
        className="flex h-7 min-w-0 max-w-full items-center gap-1.5 rounded-md px-1.5 font-mono text-[12.5px] text-fg-2 hover:bg-s2 hover:text-fg"
      >
        <span className="truncate">{current}</span>
        <ChevronsUpDown size={13} className="shrink-0 text-fg-3" />
      </button>
      {open && (
        <ul
          ref={listRef}
          role="listbox"
          aria-label="Runs"
          tabIndex={-1}
          autoFocus
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") setActive((a) => Math.min(runs.length - 1, a + 1));
            else if (e.key === "ArrowUp") setActive((a) => Math.max(0, a - 1));
            else if (e.key === "Enter" && runs[active]) choose(runs[active].id);
            else if (e.key === "Escape") setOpen(false);
            else return;
            e.preventDefault();
          }}
          className="absolute left-0 top-9 z-40 w-[420px] overflow-hidden rounded-lg border border-line-strong bg-s1 p-1 shadow-[0_16px_48px_-16px_rgba(0,0,0,0.7)] outline-none"
        >
          {runs.map((r, i) => (
            <li
              key={r.id}
              role="option"
              aria-selected={r.id === current}
              onMouseEnter={() => setActive(i)}
              onClick={() => choose(r.id)}
              className={`flex cursor-pointer items-center gap-3 rounded-md px-2.5 py-2 ${i === active ? "bg-s3" : ""}`}
            >
              <span className="w-4">{r.id === current && <Check size={14} className="text-accent" />}</span>
              <span className="min-w-0 flex-1">
                <span className="block truncate font-mono text-[12.5px] text-fg">{r.id}</span>
                <span className="block truncate text-[12px] text-fg-3">{r.label ?? r.repoLabel}</span>
              </span>
              <span className="shrink-0 text-right font-mono text-[11px] text-fg-3">
                {day(r.first)}
                <br />
                {clock(r.first, false)} UTC
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
