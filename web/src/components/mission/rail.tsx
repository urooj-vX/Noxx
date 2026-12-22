"use client";

import { useRef, useState } from "react";
import type { RunView } from "@/lib/domain/model";
import { AttentionQueue, EventStream } from "@/components/mission/activity";
import { RunContext } from "@/components/mission/board";

type Tab = "needs" | "activity" | "details";

/**
 * Secondary information for Mission Control, one region at a time: what needs you, what happened,
 * and the run's facts. Each panel scrolls on its own so the execution view never moves.
 */
export function MissionRail({ run }: { run: RunView }) {
  const open = run.attention.filter((a) => a.actionable).length;
  const [tab, setTab] = useState<Tab>(open ? "needs" : "activity");
  const refs = useRef<Record<Tab, HTMLButtonElement | null>>({ needs: null, activity: null, details: null });
  const tabs: [Tab, string, number | null][] = [
    ["needs", "Needs you", open],
    ["activity", "Activity", null],
    ["details", "Run details", null],
  ];
  const onKey = (e: React.KeyboardEvent, k: number) => {
    const n = e.key === "ArrowRight" ? (k + 1) % 3 : e.key === "ArrowLeft" ? (k + 2) % 3 : -1;
    if (n < 0) return;
    e.preventDefault();
    const t = tabs[n]![0];
    setTab(t);
    refs.current[t]?.focus();
  };
  return (
    <aside aria-label="Run information" className="flex min-h-0 flex-col border-t border-line bg-s1 lg:h-full lg:border-l lg:border-t-0">
      <div role="tablist" aria-label="Run information" className="flex h-11 shrink-0 items-end gap-4 border-b border-line px-4">
        {tabs.map(([id, label, n], k) => (
          <button
            key={id}
            ref={(el) => { refs.current[id] = el; }}
            role="tab"
            id={`rail-${id}`}
            aria-selected={tab === id}
            aria-controls={`rail-panel-${id}`}
            tabIndex={tab === id ? 0 : -1}
            onClick={() => setTab(id)}
            onKeyDown={(e) => onKey(e, k)}
            className={`relative -mb-px flex h-full items-center gap-1.5 border-b-2 text-[13px] transition-colors ${tab === id ? "border-accent text-fg" : "border-transparent text-fg-3 hover:text-fg-2"}`}
          >
            {label}
            {n ? <span className="rounded-full bg-warn/15 px-1.5 font-mono text-[11px] text-warn">{n}</span> : null}
          </button>
        ))}
      </div>
      <div id={`rail-panel-${tab}`} role="tabpanel" aria-labelledby={`rail-${tab}`} className="rail-panel min-h-0 flex-1 overflow-y-auto max-lg:max-h-[640px]">
        {tab === "needs" ? <AttentionQueue run={run} /> : tab === "activity" ? <EventStream run={run} /> : <RunContext run={run} />}
      </div>
    </aside>
  );
}
