"use client";

import { Info, SquareTerminal } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";
import type { AttentionItem, EventCategory, RunView, TimelineItem } from "@/lib/domain/model";
import { clock } from "@/lib/format";
import { issueHref } from "@/lib/nav";
import { CopyButton } from "@/components/ui/copy";
import { Details } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import { attentionPlain } from "@/lib/domain/plain";

const CATS: { id: EventCategory | "all"; label: string }[] = [
  { id: "all", label: "All" },
  { id: "agent", label: "Agent" },
  { id: "system", label: "System" },
  { id: "verification", label: "Verification" },
  { id: "recovery", label: "Recovery" },
  { id: "provider", label: "Provider" },
  { id: "watch", label: "Watch" },
];

const SEV: Record<TimelineItem["severity"], string> = { info: "bg-fg-3", success: "bg-ok", warning: "bg-warn", danger: "bg-bad" };

type Row = { kind: "item"; item: TimelineItem } | { kind: "group"; items: TimelineItem[] };

/** Collapses runs of identical routine events (e.g. 40 watch polls) into one readable row. */
function collapse(items: TimelineItem[]): Row[] {
  const rows: Row[] = [];
  for (const it of items) {
    const last = rows[rows.length - 1];
    const routine = it.kind === "watch_poll";
    if (routine && last?.kind === "group" && last.items[0]!.kind === it.kind) last.items.push(it);
    else if (routine && last?.kind === "item" && last.item.kind === it.kind) rows[rows.length - 1] = { kind: "group", items: [last.item, it] };
    else rows.push({ kind: "item", item: it });
  }
  return rows;
}

/** Routine bookkeeping events hidden from the key-events view. They stay one click away in the full log. */
const ROUTINE = new Set(["watch_poll", "omega_started", "omega_stopped", "queue_sealed", "acquire_repo"]);

export function EventStream({ run }: { run: RunView }) {
  const [cat, setCat] = useState<EventCategory | "all">("all");
  const [full, setFull] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const counts = useMemo(() => {
    const c: Record<string, number> = { all: run.timeline.length };
    for (const t of run.timeline) c[t.category] = (c[t.category] ?? 0) + 1;
    return c;
  }, [run.timeline]);
  const hidden = useMemo(() => run.timeline.filter((t) => ROUTINE.has(t.kind)).length, [run.timeline]);
  const rows = useMemo(() => collapse(run.timeline.filter((t) => (cat === "all" || t.category === cat) && (full || !ROUTINE.has(t.kind)))), [run.timeline, cat, full]);

  return (
    <section aria-label="Operational activity" className="flex min-h-0 flex-col rounded-lg border border-line bg-s1">
      <header className="flex h-10 shrink-0 items-center gap-1 overflow-x-auto border-b border-line px-3">
        <h2 className="mr-2 shrink-0 pl-1 text-[13px] font-medium">Activity</h2>
        <div role="tablist" aria-label="Filter events" className="flex items-center gap-0.5">
          {CATS.filter((c) => c.id === "all" || counts[c.id]).map((c) => (
            <button
              key={c.id}
              role="tab"
              aria-selected={cat === c.id}
              onClick={() => setCat(c.id)}
              className={`h-7 shrink-0 rounded-md px-2 text-[12px] transition-colors ${cat === c.id ? "bg-s3 text-fg" : "text-fg-3 hover:text-fg"}`}
            >
              {c.label} <span className={`font-mono text-[11px] ${cat === c.id ? "text-fg-2" : "text-fg-3"}`}>{counts[c.id] ?? 0}</span>
            </button>
          ))}
        </div>
        <div role="radiogroup" aria-label="Event detail" className="ml-auto flex h-7 shrink-0 items-center rounded-md border border-line p-0.5">
          {([false, true] as const).map((v) => (
            <button key={String(v)} role="radio" aria-checked={full === v} onClick={() => setFull(v)} className={`h-full rounded-[4px] px-2 text-[11.5px] ${full === v ? "bg-s3 text-fg" : "text-fg-3 hover:text-fg"}`}>
              {v ? "Full log" : "Key events"}
            </button>
          ))}
        </div>
      </header>
      <ol className="min-h-0 flex-1 overflow-y-auto py-1">
        {!full && hidden > 0 && (
          <li className="px-4 pb-1 pt-1.5 text-[11.5px] text-fg-3">
            {hidden} routine event{hidden === 1 ? "" : "s"} hidden ·{" "}
            <button type="button" onClick={() => setFull(true)} className="text-fg-2 underline decoration-line-strong underline-offset-2 hover:text-fg">show full log</button>
          </li>
        )}
        {rows.map((r) => {
          if (r.kind === "group") {
            const a = r.items[0]!;
            const z = r.items[r.items.length - 1]!;
            return (
              <li key={a.id} className="flex items-center gap-3 px-4 py-1.5 text-[12.5px] text-fg-3">
                <span className="w-[62px] shrink-0 font-mono text-[11.5px] tabular">{clock(a.t)}</span>
                <span className="size-1.5 shrink-0 rounded-[1px] border border-fg-3" />
                <span>
                  {a.title} {r.items.length}× until {clock(z.t)}
                </span>
              </li>
            );
          }
          const t = r.item;
          const isOpen = open === t.id;
          return (
            <li key={t.id}>
              <button type="button" onClick={() => setOpen(isOpen ? null : t.id)} aria-expanded={isOpen} className="flex w-full items-start gap-3 px-4 py-1.5 text-left hover:bg-s2">
                <span className="w-[62px] shrink-0 pt-px font-mono text-[11.5px] tabular text-fg-3">{clock(t.t)}</span>
                <span className={`mt-[7px] size-1.5 shrink-0 rounded-[1px] ${SEV[t.severity]}`} aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className="text-[13px] text-fg">{t.title}</span>
                  {t.issue != null && <span className="ml-2 font-mono text-[11.5px] text-fg-3">#{t.issue}</span>}
                  {t.derived && <span className="ml-2 text-[11px] text-fg-3">sealed record</span>}
                  {t.detail && <span className={`block text-[12px] text-fg-3 ${isOpen ? "whitespace-pre-wrap break-words" : "truncate"}`}>{t.detail}</span>}
                  {isOpen && <span className="mt-1 block font-mono text-[11px] text-fg-3">{t.ts} · {t.source}</span>}
                </span>
                <span className="label hidden shrink-0 pt-px !text-[10px] sm:block">{t.category}</span>
              </button>
            </li>
          );
        })}
      </ol>
    </section>
  );
}

export function AttentionQueue({ run }: { run: RunView }) {
  const action = run.attention.filter((a) => a.actionable);
  const info = run.attention.filter((a) => !a.actionable);
  return (
    <section aria-label="Needs you" className="flex min-h-0 flex-col rounded-lg border border-line bg-s1">
      <header className="flex h-10 shrink-0 items-center gap-2 border-b border-line px-4">
        <h2 className="text-[13px] font-medium">Needs you</h2>
        {action.length > 0 && <span className="panel-count font-mono text-[12px] text-warn">{action.length}</span>}
        <span className="ml-auto text-[11.5px] text-fg-3">current blockers first</span>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto p-2">
        {run.attention.length === 0 ? (
          <div className="flex h-full min-h-[120px] flex-col items-center justify-center gap-2 text-center">
            <StatusGlyph kind="finished" size={20} />
            <p className="text-[13px] text-fg">Nothing is waiting on you</p>
            <p className="max-w-[260px] text-[12px] text-fg-3">No interrupted repair, missing provider, failed check or skipped item is recorded for this run.</p>
          </div>
        ) : (
          <>
            {action.length > 0 && (
              <ul className="space-y-1.5">
                {action.map((a) => (
                  <AttentionRow key={a.id} a={a} run={run} />
                ))}
              </ul>
            )}
            {info.length > 0 && (
              <>
                <p className="label px-2 pb-1.5 pt-3">For your information</p>
                <ul className="space-y-1.5">
                  {info.map((a) => (
                    <AttentionRow key={a.id} a={a} run={run} />
                  ))}
                </ul>
              </>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function AttentionRow({ a, run }: { a: AttentionItem; run: RunView }) {
  const p = attentionPlain(a);
  return (
    <li className={`rounded-md border p-3 ${a.actionable ? "border-warn/30 bg-[color-mix(in_oklab,var(--warn)_5%,transparent)]" : "border-line"}`}>
      <div className="flex items-start gap-2.5">
        {a.actionable ? <StatusGlyph kind="attention" size={15} className="mt-px" /> : <Info size={15} className="mt-px shrink-0 text-fg-3" aria-hidden />}
        <div className="min-w-0 flex-1">
          <p className="text-[13px] font-medium text-fg">
            <span className="sr-only">{a.actionable ? "Action needed: " : "Information: "}</span>
            {p.title}
          </p>
          <p className="mt-0.5 text-[12.5px] leading-relaxed text-fg-2">{p.body}</p>
          {a.command && (
            <div className="mt-2 flex items-center gap-1 rounded-[5px] border border-line bg-canvas py-1 pl-2 pr-1">
              <SquareTerminal size={12} className="shrink-0 text-fg-3" aria-hidden />
              <code className="min-w-0 flex-1 truncate font-mono text-[11px] text-fg-2" title={a.command}>{a.command}</code>
              <CopyButton value={a.command} label="Copy command to run in your terminal" />
            </div>
          )}
          <div className="mt-1.5 flex items-center gap-3">
            <Details summary="Exact reason">
              <p className="font-mono text-[11.5px] leading-relaxed text-fg-3">{p.technical}</p>
              <p className="mt-1 font-mono text-[11px] text-fg-3">Source: {a.source}</p>
            </Details>
            {a.issue != null && run.issues.some((i) => i.id === a.issue) && (
              <Link href={issueHref(run.source, run.id, a.issue)} className="ml-auto self-start text-[11.5px] text-fg-2 hover:text-fg">
                Open #{a.issue} →
              </Link>
            )}
          </div>
        </div>
      </div>
    </li>
  );
}
