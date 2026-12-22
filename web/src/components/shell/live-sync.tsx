"use client";

import { WifiOff } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import type { RunStatus, SourceId } from "@/lib/domain/model";

/**
 * Bounded live updates: while a live run has no recorded end, poll a cheap head endpoint
 * (size and mtime of events.jsonl) every 4 s while the tab is visible, and refresh server data only when
 * it changed. Stops when the run ends. Shows an explicit banner when the backend stops answering.
 */
export function LiveSync({ source, run, status }: { source: SourceId; run: string; status: RunStatus }) {
  const router = useRouter();
  const last = useRef<string | null>(null);
  const [lost, setLost] = useState<number | null>(null);
  const enabled = source === "live" && (status === "running" || status === "stale" || status === "empty");

  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let failures = 0;
    const tick = async () => {
      if (document.visibilityState !== "visible") return;
      try {
        const r = await fetch(`/api/live/runs/${encodeURIComponent(run)}/head`, { cache: "no-store" });
        if (!r.ok) throw new Error(String(r.status));
        const head = JSON.stringify(await r.json());
        failures = 0;
        setLost(null);
        if (last.current !== null && last.current !== head) router.refresh();
        last.current = head;
      } catch {
        failures++;
        if (failures >= 2 && !stopped) setLost((x) => x ?? Date.now());
      }
    };
    void tick();
    const id = setInterval(() => void tick(), 4000);
    return () => {
      stopped = true;
      clearInterval(id);
    };
  }, [enabled, run, router]);

  if (!lost) return null;
  return (
    <div role="status" className="app-chrome flex items-center gap-2 border-b border-warn/30 bg-warn-dim px-4 py-1.5 text-[12.5px] text-warn">
      <WifiOff size={14} />
      Connection to the Noxx runtime lost. Showing data as last read; retrying every 4 s.
    </div>
  );
}
