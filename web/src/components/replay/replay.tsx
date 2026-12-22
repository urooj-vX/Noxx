"use client";

import { ChevronLeft, ChevronRight, Pause, Play, SkipBack } from "lucide-react";
import { motion } from "motion/react";
import { useReducedMotionSafe } from "@/lib/motion";
import { useEffect, useMemo, useRef, useState } from "react";
import type { RunView, StageStatus, TimelineItem } from "@/lib/domain/model";
import { STAGES } from "@/lib/domain/model";
import { clock, dur } from "@/lib/format";
import { StageGlyph } from "@/components/ui/glyphs";
import { Kbd } from "@/components/ui/kit";
import { StatusMark } from "@/components/ui/status";
import { activityAt, type DriverState } from "@/lib/domain/replay-state";

type Lane = "driver" | "omega" | "stages" | "repair" | "watch" | "recovery";
const LANES: { id: Lane; label: string }[] = [
  { id: "driver", label: "Driver" },
  { id: "omega", label: "Omega" },
  { id: "stages", label: "Checkpoints" },
  { id: "repair", label: "Repair attempts" },
  { id: "recovery", label: "Recovery" },
  { id: "watch", label: "Watch" },
];

function laneOf(t: TimelineItem): Lane {
  if (t.kind.startsWith("checkpoint:")) return "stages";
  if (t.kind.startsWith("attempt_")) return "repair";
  if (t.category === "recovery" || t.kind === "issue_blocked_needs_operator") return "recovery";
  if (t.kind.startsWith("driver_") || t.kind === "acquire_repo" || t.kind === "queue_sealed" || t.kind === "issue_ingested") return "driver";
  if (t.kind.startsWith("omega_") || t.kind === "issue_admitted") return "omega";
  return "watch";
}

const DOT: Record<TimelineItem["severity"], string> = { info: "bg-fg-2", success: "bg-ok", warning: "bg-warn", danger: "bg-bad" };
const SPEEDS = [1, 10, 60] as const;

export function Replay({ run }: { run: RunView }) {
  const reduce = useReducedMotionSafe();
  const items = run.timeline;
  const [idx, setIdx] = useState(items.length - 1);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState<(typeof SPEEDS)[number]>(10);
  const [compress, setCompress] = useState(run.mode === "watch");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const t0 = items[0]?.t ?? 0;
  const t1 = items[items.length - 1]?.t ?? t0 + 1;

  // Idle intervals (watch mode) and unrecorded gaps before a resumed driver start.
  const idle = useMemo(() => {
    const out: [number, number][] = [];
    let start: number | null = null;
    for (const t of items) {
      if (t.kind === "idle_started") start = t.t;
      if (t.kind === "idle_ended" && start != null) {
        out.push([start, t.t]);
        start = null;
      }
    }
    if (start != null) out.push([start, t1]);
    return out;
  }, [items, t1]);
  const gaps = useMemo(() => {
    const out: [number, number][] = [];
    items.forEach((t, i) => {
      if (t.kind === "driver_started" && t.category === "recovery" && i > 0) out.push([items[i - 1]!.t, t.t]);
    });
    return out;
  }, [items]);

  // Piecewise time→x mapping; compressed idle spans get a fixed small width and are labelled.
  const scale = useMemo(() => {
    const spans = compress ? idle.filter(([a, b]) => b - a > (t1 - t0) * 0.08) : [];
    const COMPRESSED = (t1 - t0) * 0.04;
    const len = (a: number, b: number) => {
      let l = b - a;
      for (const [s, e] of spans) {
        const ov = Math.max(0, Math.min(b, e) - Math.max(a, s));
        if (ov > 0) l -= ov - COMPRESSED * (ov / (e - s));
      }
      return l;
    };
    const total = Math.max(1e-6, len(t0, t1));
    return { x: (t: number) => (len(t0, Math.max(t0, Math.min(t1, t))) / total) * 100, spans };
  }, [compress, idle, t0, t1]);

  useEffect(() => {
    if (!playing || idx >= items.length - 1) return;
    const gap = (items[idx + 1]!.t - items[idx]!.t) / speed;
    timer.current = setTimeout(() => {
      setIdx((i) => i + 1);
      if (idx + 1 >= items.length - 1) setPlaying(false);
    }, Math.min(1600, Math.max(140, gap * 1000)));
    return () => {
      if (timer.current) clearTimeout(timer.current);
    };
  }, [playing, idx, speed, items]);

  if (!items.length) return <p className="p-10 text-center text-[13px] text-fg-3">No events were recorded for this run, so there is nothing to replay.</p>;

  const cur = items[idx]!;
  const T = cur.t;
  const historical = idx < items.length - 1;

  // ── state reconstructed at T, from events and sealed records only ──
  const life = items.filter((t) => t.t <= T && (t.kind === "driver_started" || t.kind === "driver_finished" || t.kind === "driver_interrupted"));
  const lastLife = life[life.length - 1];
  const nextResume = gaps.find(([a, b]) => T >= a && T < b && cur.kind !== "driver_started");
  const driverState: DriverState = !lastLife ? "not started" : lastLife.kind === "driver_started" ? (nextResume && T > nextResume[0] ? "down (no events)" : "running") : lastLife.kind === "driver_finished" ? "finished" : "interrupted";
  const inIdle = idle.some(([a, b]) => T >= a && T < b);
  const stageAt = (issueId: number, st: (typeof STAGES)[number]): StageStatus => {
    const issue = run.issues.find((i) => i.id === issueId)!;
    const s = issue.stages.find((x) => x.name === st)!;
    if (s.checkpoint && s.checkpoint.completedAt <= T) return "completed";
    if (st === "repair") {
      const att = issue.attempts.filter((a) => a.startedAt != null && a.startedAt <= T);
      const a = att[att.length - 1];
      if (a && (a.finishedAt == null || a.finishedAt > T)) return driverState === "running" ? "running" : "interrupted";
      if (a && a.status && a.status !== "completed") return "interrupted";
    }
    return "pending";
  };
  const repairing = run.issues.find((is) => stageAt(is.id, "repair") === "running")?.id ?? null;
  const activity = activityAt(driverState, inIdle, repairing);
  const counted = idx + 1;

  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowRight") setIdx((i) => Math.min(items.length - 1, i + 1));
    else if (e.key === "ArrowLeft") setIdx((i) => Math.max(0, i - 1));
    else if (e.key === " ") setPlaying((p) => !p);
    else if (e.key === "Home") setIdx(0);
    else if (e.key === "End") setIdx(items.length - 1);
    else return;
    e.preventDefault();
  };

  return (
    <div className="flex flex-col gap-3" onKeyDown={onKey}>
      <section aria-label="Flight recorder" className="rounded-lg border border-line bg-s1">
        <header className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
          <button onClick={() => { setIdx(0); setPlaying(false); }} aria-label="Go to first event" className="flex size-8 items-center justify-center rounded-md text-fg-2 hover:bg-s3"><SkipBack size={15} /></button>
          <button onClick={() => setIdx((i) => Math.max(0, i - 1))} aria-label="Previous event" className="flex size-8 items-center justify-center rounded-md text-fg-2 hover:bg-s3"><ChevronLeft size={16} /></button>
          <button
            onClick={() => { if (idx >= items.length - 1) setIdx(0); setPlaying((p) => !p); }}
            aria-label={playing ? "Pause playback" : "Play recorded events"}
            className="flex h-8 items-center gap-1.5 rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink hover:brightness-110"
          >
            {playing ? <Pause size={14} /> : <Play size={14} />} {playing ? "Pause" : "Play"}
          </button>
          <button onClick={() => setIdx((i) => Math.min(items.length - 1, i + 1))} aria-label="Next event" className="flex size-8 items-center justify-center rounded-md text-fg-2 hover:bg-s3"><ChevronRight size={16} /></button>
          <div role="radiogroup" aria-label="Playback speed" className="ml-1 flex h-8 items-center rounded-md border border-line p-0.5">
            {SPEEDS.map((s) => (
              <button key={s} role="radio" aria-checked={speed === s} onClick={() => setSpeed(s)} className={`h-full rounded-[4px] px-2 font-mono text-[12px] ${speed === s ? "bg-s3 text-fg" : "text-fg-3"}`}>{s}×</button>
            ))}
          </div>
          {idle.length > 0 && (
            <label className="ml-2 flex items-center gap-2 text-[12.5px] text-fg-2">
              <input type="checkbox" checked={compress} onChange={(e) => setCompress(e.target.checked)} className="accent-[var(--accent)]" />
              Compress long idle periods
            </label>
          )}
          <div className="ml-auto flex items-center gap-3 text-[12px]">
            <span className="hidden items-center gap-1 text-fg-3 md:flex"><Kbd>←</Kbd><Kbd>→</Kbd> step <Kbd>space</Kbd> play</span>
            <span className={`rounded-[4px] px-1.5 py-0.5 font-mono text-[11px] ${historical ? "bg-halt-dim text-halt" : "bg-s3 text-fg-2"}`}>{historical ? "HISTORICAL" : "END OF RECORDING"}</span>
            <span className="font-mono tabular text-fg">{clock(T)} UTC</span>
            <span className="font-mono tabular text-fg-3">+{dur(T - t0)}</span>
          </div>
        </header>

        <div className="relative overflow-x-auto">
          <div className="relative min-w-[900px] py-2 pr-6">
            {/* time axis */}
            <div className="relative ml-[132px] h-6 border-b border-line">
              {Array.from({ length: 7 }, (_, k) => t0 + ((t1 - t0) * k) / 6).map((t) => (
                <span key={t} className="absolute top-1 -translate-x-1/2 font-mono text-[10.5px] text-fg-3" style={{ left: `${scale.x(t)}%` }}>{clock(t)}</span>
              ))}
            </div>
            {LANES.filter((l) => l.id !== "watch" || run.mode === "watch").map((lane) => {
              const laneItems = items.map((t, i) => [t, i] as const).filter(([t]) => laneOf(t) === lane.id);
              return (
                <div key={lane.id} className="flex h-9 items-center border-b border-line/50">
                  <span className="w-[132px] shrink-0 pl-4 text-[12px] text-fg-3">{lane.label}</span>
                  <div className="relative h-full flex-1">
                    {lane.id === "driver" && gaps.map(([a, b]) => (
                      <span key={a} title={`No events for ${dur(b - a)} before the driver resumed`} className="hatch-halt absolute top-2 bottom-2 rounded-[3px] border border-halt/40" style={{ left: `${scale.x(a)}%`, width: `${Math.max(0.4, scale.x(b) - scale.x(a))}%` }} />
                    ))}
                    {lane.id === "watch" && idle.map(([a, b]) => (
                      <span key={a} title={`Idle ${dur(b - a)}${scale.spans.some(([s]) => s === a) ? " (compressed)" : ""}`} className="absolute top-3 bottom-3 rounded-[3px] border border-dashed border-line-strong bg-s2" style={{ left: `${scale.x(a)}%`, width: `${Math.max(0.4, scale.x(b) - scale.x(a))}%` }}>
                        {scale.spans.some(([s]) => s === a) && <span className="absolute inset-0 flex items-center justify-center font-mono text-[9.5px] text-fg-3">≈</span>}
                      </span>
                    ))}
                    {lane.id === "repair" && run.issues.flatMap((is) => is.attempts.map((a) => {
                      if (a.startedAt == null) return null;
                      const end = a.finishedAt ?? gaps.find(([g]) => g >= a.startedAt!)?.[0] ?? t1;
                      return <span key={`${is.id}-${a.attempt}`} className={`absolute top-3 bottom-3 rounded-[3px] ${a.status === "completed" ? "bg-ok/30" : "hatch-halt border border-halt/40"}`} style={{ left: `${scale.x(a.startedAt)}%`, width: `${Math.max(0.4, scale.x(end) - scale.x(a.startedAt))}%` }} title={`Attempt ${a.attempt}: ${a.status ?? "unfinished"}`} />;
                    }))}
                    {laneItems.map(([t, i]) => (
                      <button
                        key={t.id}
                        onClick={() => { setIdx(i); setPlaying(false); }}
                        aria-label={`${clock(t.t)} ${t.title}`}
                        title={`${clock(t.t)} · ${t.title}`}
                        className={`absolute top-1/2 z-10 -translate-x-1/2 -translate-y-1/2 rounded-[2px] transition-transform hover:scale-150 ${t.kind === "watch_poll" ? "h-2 w-[2px] bg-fg-3/60" : `size-2 ${t.derived ? "rotate-45" : ""} ${DOT[t.severity]}`} ${i === idx ? "scale-150 ring-2 ring-fg" : ""} ${i > idx ? "opacity-35" : ""}`}
                        style={{ left: `${scale.x(t.t)}%` }}
                      />
                    ))}
                  </div>
                </div>
              );
            })}
            {/* playhead */}
            <div className="pointer-events-none absolute top-2 bottom-2 left-[132px] right-6">
              <motion.div aria-hidden className="absolute top-0 bottom-0 w-px bg-accent" animate={{ left: `${scale.x(T)}%` }} transition={reduce ? { duration: 0 } : { type: "spring", stiffness: 300, damping: 34 }} />
            </div>
          </div>
        </div>
        <div className="flex items-center gap-3 border-t border-line px-4 py-2">
          <label htmlFor="scrub" className="label shrink-0">Event</label>
          <input id="scrub" type="range" min={0} max={items.length - 1} value={idx} onChange={(e) => { setIdx(Number(e.target.value)); setPlaying(false); }} className="flex-1 accent-[var(--accent)]" aria-valuetext={`${cur.title} at ${clock(T)} UTC`} />
          <span className="shrink-0 font-mono text-[12px] tabular text-fg-2">{counted} / {items.length}</span>
          <span className="hidden shrink-0 items-center gap-3 text-[11.5px] text-fg-3 lg:flex">
            <span className="flex items-center gap-1"><span className="size-2 rounded-[2px] bg-fg-2" /> event</span>
            <span className="flex items-center gap-1"><span className="size-2 rotate-45 rounded-[2px] bg-fg-2" /> sealed record</span>
            <span className="flex items-center gap-1"><span className="hatch-halt h-2 w-4 rounded-[2px] border border-halt/40" /> interrupted / no events</span>
          </span>
        </div>
      </section>

      <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
        <section aria-label="Selected event" className="rounded-lg border border-line bg-s1">
          <header className="flex h-10 items-center gap-2 border-b border-line px-4">
            <h2 className="text-[13px] font-medium">Recorded event</h2>
            <span className="ml-auto font-mono text-[11.5px] text-fg-3">{cur.source}</span>
          </header>
          <div className="p-4">
            <p className="font-mono text-[12px] text-fg-3">{cur.ts}</p>
            <p className="mt-1 text-[17px] font-semibold tracking-[-0.01em]">{cur.title}</p>
            {cur.detail && <p className="mt-1.5 whitespace-pre-wrap break-words text-[13px] text-fg-2">{cur.detail}</p>}
            <dl className="mt-4 grid grid-cols-3 gap-3 text-[12px]">
              <div><dt className="label">Category</dt><dd className="mt-0.5 text-fg-2">{cur.category}</dd></div>
              <div><dt className="label">Issue</dt><dd className="mt-0.5 font-mono text-fg-2">{cur.issue != null ? `#${cur.issue}` : "—"}</dd></div>
              <div><dt className="label">Origin</dt><dd className="mt-0.5 text-fg-2">{cur.derived ? "Sealed record" : "Event log"}</dd></div>
            </dl>
            <p className="mt-4 font-mono text-[11px] text-fg-3">backend event: {cur.kind}</p>
          </div>
        </section>
        <section aria-label="State at this moment" className="rounded-lg border border-line bg-s1">
          <header className="flex h-10 items-center gap-2 border-b border-line px-4">
            <h2 className="text-[13px] font-medium">State at {clock(T)} UTC</h2>
            <span className={`ml-auto text-[11.5px] ${historical ? "text-halt" : "text-fg-3"}`}>{historical ? "Historical reconstruction" : "Final recorded state"}</span>
          </header>
          <div className="p-4">
            <dl className="grid grid-cols-3 gap-3 text-[12.5px]">
              <div><dt className="label">Driver</dt><dd className="mt-0.5"><StatusMark kind={driverState === "running" ? "running" : driverState === "finished" ? "finished" : driverState === "not started" ? "pending" : "interrupted"}>{driverState === "down (no events)" ? "Down, no events" : driverState[0]!.toUpperCase() + driverState.slice(1)}</StatusMark></dd></div>
              <div><dt className="label">Activity</dt><dd className={`mt-0.5 ${activity.active ? "text-fg" : "text-fg-2"}`}>{activity.label}</dd></div>
              <div><dt className="label">Restarts so far</dt><dd className="mt-0.5 font-mono text-fg-2">{items.filter((t) => t.t <= T && t.kind === "driver_started" && t.category === "recovery").length}</dd></div>
            </dl>
            {run.issues.map((is) => (
              <div key={is.id} className="mt-4">
                <p className="text-[12.5px] text-fg-2"><span className="font-mono text-fg-3">#{is.id}</span> {is.title}</p>
                <ol className="mt-2 grid grid-cols-4 gap-1.5">
                  {STAGES.map((st) => {
                    const s = stageAt(is.id, st);
                    return (
                      <li key={st} className="rounded-md border border-line bg-canvas px-2 py-1.5">
                        <StageGlyph status={s} size={12} />
                        <p className="mt-1 text-[11.5px] capitalize text-fg-2">{st}</p>
                        <p className="text-[11px] text-fg-3">{s === "completed" ? "sealed" : s}</p>
                      </li>
                    );
                  })}
                </ol>
              </div>
            ))}
            <p className="mt-4 text-[11.5px] leading-relaxed text-fg-3">
              Reconstructed from {counted} of {items.length} recorded events and the completion times of sealed checkpoints. Noxx does not record full state snapshots, so in-flight detail between events (for example the provider request count at this moment) is unavailable rather than estimated.
            </p>
          </div>
        </section>
      </div>
    </div>
  );
}
