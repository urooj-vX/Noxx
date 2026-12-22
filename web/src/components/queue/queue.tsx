"use client";

import { AnimatePresence, motion } from "motion/react";
import { ArrowDown, ArrowUp, ExternalLink, Search, ShieldCheck, X } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useMemo, useRef, useState } from "react";
import type { QueueRow } from "@/lib/domain/queue";
import type { SourceId } from "@/lib/domain/model";
import { clock, day } from "@/lib/format";
import { href, issueHref } from "@/lib/nav";
import { StageGlyph, STAGE_LABEL } from "@/components/ui/glyphs";
import { Hash } from "@/components/ui/copy";
import { Details, InferenceTag, Kbd, OutcomeTag, SafeText } from "@/components/ui/kit";
import { StatusMark } from "@/components/ui/status";
import { attentionPlain, eligibilityPlain } from "@/lib/domain/plain";

type Filter = "all" | "fixed" | "reproduced" | "not_reproduced" | "attention" | "not_eligible";
type SortKey = "id" | "activity" | "outcome" | "evidence";
const FILTERS: { id: Filter; label: string; test: (r: QueueRow) => boolean }[] = [
  { id: "all", label: "All", test: () => true },
  { id: "fixed", label: "Reproduced and fixed", test: (r) => r.outcome === "reproduced and fixed" },
  { id: "reproduced", label: "Reproduced only", test: (r) => r.outcome === "reproduced only" },
  { id: "not_reproduced", label: "Could not reproduce", test: (r) => r.outcome === "couldn't reproduce" },
  { id: "attention", label: "Needs you", test: (r) => r.attention.some((a) => a.actionable) },
  { id: "not_eligible", label: "Not admitted", test: (r) => !r.eligible },
];
const OUTCOME_RANK = (r: QueueRow) => (r.outcome === "reproduced and fixed" ? 0 : r.outcome === "reproduced only" ? 1 : r.outcome === "couldn't reproduce" ? 2 : r.eligible ? 3 : 4);

export function IssueQueue({ source, run, rows, allRows }: { source: SourceId; run: string; rows: QueueRow[]; allRows: QueueRow[] }) {
  const router = useRouter();
  const [scope, setScope] = useState<"run" | "all">("run");
  const [q, setQ] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [sort, setSort] = useState<{ key: SortKey; dir: 1 | -1 }>({ key: "activity", dir: -1 });
  const params = useSearchParams();
  const [selected, setSelected] = useState<string | null>(() => (params.get("issue") ? `${run}#${params.get("issue")}` : null));
  const [cursor, setCursor] = useState(0);
  const tableRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const base = scope === "run" ? rows : allRows;
  const visible = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const f = FILTERS.find((x) => x.id === filter)!;
    const out = base.filter((r) => f.test(r) && (!needle || `#${r.id} ${r.title ?? ""} ${r.repo} ${r.reason ?? ""} ${r.run}`.toLowerCase().includes(needle)));
    const val = (r: QueueRow): number => (sort.key === "id" ? r.id : sort.key === "activity" ? r.lastActivity ?? 0 : sort.key === "outcome" ? OUTCOME_RANK(r) : r.proofVerified);
    return out.sort((a, b) => (val(a) - val(b)) * sort.dir || a.id - b.id);
  }, [base, q, filter, sort]);

  const sel = visible.find((r) => r.key === selected) ?? base.find((r) => r.key === selected) ?? null;
  // With the inspector open, secondary columns step aside (below 2xl) so Outcome is never clipped.
  const compact = sel != null;
  const sec = compact ? "hidden 2xl:table-cell" : "";
  const open = (r: QueueRow | null) => {
    setSelected(r?.key ?? null);
    const u = new URL(window.location.href);
    if (r && r.run === run) u.searchParams.set("issue", String(r.id));
    else u.searchParams.delete("issue");
    window.history.replaceState(null, "", u);
  };

  const onKey = (e: React.KeyboardEvent) => {
    if (e.target === searchRef.current) {
      if (e.key === "ArrowDown" || e.key === "Enter") {
        e.preventDefault();
        tableRef.current?.focus();
      }
      return;
    }
    if (e.key === "j" || e.key === "ArrowDown") setCursor((c) => Math.min(visible.length - 1, c + 1));
    else if (e.key === "k" || e.key === "ArrowUp") setCursor((c) => Math.max(0, c - 1));
    else if (e.key === "Enter" && visible[cursor]) open(visible[cursor]);
    else if (e.key === "o" && visible[cursor]?.eligible) router.push(issueHref(source, visible[cursor].run, visible[cursor].id));
    else if (e.key === "Escape") open(null);
    else if (e.key === "/") searchRef.current?.focus();
    else return;
    e.preventDefault();
  };

  const th = (key: SortKey, label: string, cls = "") => (
    <th scope="col" className={`h-9 whitespace-nowrap px-3 text-left font-normal ${cls}`} aria-sort={sort.key === key ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
      <button type="button" onClick={() => setSort((s) => ({ key, dir: s.key === key ? (-s.dir as 1 | -1) : -1 }))} className="label inline-flex items-center gap-1 hover:!text-fg">
        {label}
        {sort.key === key && (sort.dir === 1 ? <ArrowUp size={11} /> : <ArrowDown size={11} />)}
      </button>
    </th>
  );

  return (
    <div className="flex min-h-0 flex-1" onKeyDown={onKey}>
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5">
          <div className="flex h-8 w-[300px] items-center gap-2 rounded-md border border-line bg-s1 px-2.5 focus-within:border-line-strong">
            <Search size={14} className="text-fg-3" />
            <input ref={searchRef} value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search issues" aria-label="Search issues" className="min-w-0 flex-1 bg-transparent text-[13px] outline-none placeholder:text-fg-3" />
            <Kbd>/</Kbd>
          </div>
          <div role="radiogroup" aria-label="Scope" className="flex h-8 items-center rounded-md border border-line bg-s1 p-0.5">
            {(["run", "all"] as const).map((s) => (
              <button key={s} role="radio" aria-checked={scope === s} onClick={() => { setScope(s); setCursor(0); }} className={`h-full rounded-[5px] px-2.5 text-[12.5px] ${scope === s ? "bg-s3 text-fg" : "text-fg-3 hover:text-fg"}`}>
                {s === "run" ? "This run" : "All runs"}
              </button>
            ))}
          </div>
          <span id="q-filter" className="label ml-1 hidden sm:inline">Show</span>
          <div className="flex flex-wrap items-center gap-1" role="radiogroup" aria-labelledby="q-filter">
            {FILTERS.map((f) => {
              const n = base.filter(f.test).length;
              return (
                <button key={f.id} role="radio" aria-checked={filter === f.id} onClick={() => { setFilter(f.id); setCursor(0); }} disabled={!n && f.id !== "all"} className={`h-8 rounded-md px-2.5 text-[12.5px] disabled:opacity-35 ${filter === f.id ? "bg-s2 text-fg ring-1 ring-line-strong" : "text-fg-3 hover:text-fg"}`}>
                  {f.label} <span className="font-mono text-[11px] text-fg-3">{n}</span>
                </button>
              );
            })}
          </div>
          <span className={`ml-auto hidden items-center gap-1.5 text-[11.5px] text-fg-3 ${compact ? "2xl:flex" : "xl:flex"}`}>
            <Kbd>J</Kbd><Kbd>K</Kbd> move <Kbd>↵</Kbd> inspect <Kbd>o</Kbd> open <Kbd>esc</Kbd> close
          </span>
        </div>
        <div ref={tableRef} tabIndex={0} aria-label="Issue queue. Use J and K to move, Enter to inspect." className="min-h-0 flex-1 overflow-auto outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-line-strong">
          <table className="w-full border-separate border-spacing-0 text-[13px]">
            <thead className="sticky top-0 z-10 bg-canvas">
              <tr className="[&>th]:border-b [&>th]:border-line">
                {th("id", "Issue", "w-full pl-4")}
                {scope === "all" && <th scope="col" className="label h-9 px-3 text-left font-normal">Run</th>}
                <th scope="col" className="label h-9 whitespace-nowrap px-3 text-left font-normal">Admission</th>
                <th scope="col" className="label h-9 whitespace-nowrap px-3 text-left font-normal">Execution</th>
                {th("outcome", "Outcome")}
                {th("evidence", "Evidence", sec)}
                {th("activity", "Last activity", `pr-4 text-right ${sec}`)}
              </tr>
            </thead>
            <tbody>
              {visible.length === 0 && (
                <tr>
                  <td colSpan={7} className="px-4 py-16 text-center text-[13px] text-fg-3">
                    {base.length === 0 ? (
                      <>
                        <p className="text-fg-2">No issues yet.</p>
                        <p className="mt-1">Noxx lists issues here once a run reads them from its queue or watched feed.</p>
                      </>
                    ) : (
                      <>
                        <p className="text-fg-2">No issue matches.</p>
                        <button type="button" onClick={() => { setQ(""); setFilter("all"); }} className="mt-2 rounded-md border border-line px-2.5 py-1 text-[12.5px] text-fg-2 hover:bg-s2 hover:text-fg">Clear search and filter</button>
                      </>
                    )}
                  </td>
                </tr>
              )}
              {visible.map((r, idx) => {
                const active = r.key === selected;
                return (
                  <tr
                    key={r.key}
                    onClick={() => { setCursor(idx); open(active ? null : r); }}
                    aria-selected={active}
                    className={`cursor-pointer [&>td]:border-b [&>td]:border-line/70 ${active ? "bg-s2" : idx === cursor ? "bg-s1" : "hover:bg-s1"}`}
                  >
                    <td className="relative h-12 max-w-0 py-2 pl-4 pr-3">
                      {idx === cursor && <span aria-hidden className="absolute left-0 top-2 bottom-2 w-[2px] rounded-full bg-accent" />}
                      <div className="flex min-w-0 items-baseline gap-2">
                        <span className="w-9 shrink-0 font-mono text-[12px] text-fg-3">#{r.id}</span>
                        <span className={`truncate ${r.title ? "text-fg" : "italic text-fg-3"}`}>{r.title ?? "Title not recorded"}</span>
                      </div>
                      <div className="ml-11 truncate text-[11.5px] text-fg-3">{r.sourceLabel} · {r.repo}</div>
                    </td>
                    {scope === "all" && <td className="px-3 font-mono text-[11.5px] text-fg-3">{r.run}</td>}
                    <td className="max-w-[200px] px-3">
                      <span className="block truncate text-[12.5px] text-fg-2" title={r.eligible ? undefined : r.eligibility}>{r.eligible ? "Admitted" : eligibilityPlain(r.eligibility).title}</span>
                    </td>
                    <td className="px-3">
                      {r.stages.length ? (
                        <span className="flex items-center gap-1" aria-label={r.stages.map((s, i) => `${["Triage", "Reproduce", "Repair", "Verify"][i]} ${STAGE_LABEL[s]}`).join(", ")}>
                          {r.stages.map((s, i) => <StageGlyph key={i} status={s} size={13} />)}
                        </span>
                      ) : (
                        <span className="whitespace-nowrap text-[12px] text-fg-3">Not run</span>
                      )}
                    </td>
                    <td className="whitespace-nowrap px-3">{r.eligible ? <OutcomeTag value={r.outcome} /> : <StatusMark kind="none">Not admitted</StatusMark>}</td>
                    <td className={`px-3 font-mono text-[12px] tabular ${sec}`}>
                      {r.proofTotal ? (
                        <span className={r.proofVerified === r.proofTotal ? "text-ok" : "text-fg-2"}>
                          {r.proofVerified}/{r.proofTotal} <span className="font-sans text-fg-3">verified</span>
                        </span>
                      ) : (
                        <span className="text-fg-3">—</span>
                      )}
                    </td>
                    <td className={`pr-4 text-right font-mono text-[11.5px] tabular text-fg-3 ${sec}`}>
                      {r.lastActivity ? <span className="whitespace-nowrap">{day(r.lastActivity).replace(/ 20\d\d$/, "")} {clock(r.lastActivity, false)}</span> : "—"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
      <AnimatePresence>
        {sel && (
          <motion.aside
            key="inspector"
            aria-label={`Issue #${sel.id}`}
            initial={{ width: 0, opacity: 0 }}
            animate={{ width: 420, opacity: 1 }}
            exit={{ width: 0, opacity: 0, transition: { duration: 0.15, ease: [0.25, 1, 0.5, 1] } }}
            transition={{ type: "spring", stiffness: 520, damping: 44 }}
            className="shrink-0 overflow-hidden border-l border-line bg-s1"
          >
            <Inspector source={source} row={sel} onClose={() => open(null)} />
          </motion.aside>
        )}
      </AnimatePresence>
    </div>
  );
}

function Inspector({ source, row, onClose }: { source: SourceId; row: QueueRow; onClose: () => void }) {
  return (
    <div className="flex h-full w-[420px] flex-col">
      <header className="flex h-11 shrink-0 items-center gap-2 border-b border-line px-4">
        <span className="font-mono text-[12.5px] text-fg-3">#{row.id}</span>
        <span className="truncate text-[12.5px] text-fg-3">{row.sourceLabel}</span>
        <button onClick={onClose} aria-label="Close inspector" className="ml-auto flex size-7 items-center justify-center rounded-md text-fg-3 hover:bg-s3 hover:text-fg"><X size={15} /></button>
      </header>
      <div className="flex-1 overflow-y-auto px-4 py-4">
        <h2 className="text-[17px] font-semibold leading-snug tracking-[-0.01em]">{row.title ?? "Title not recorded"}</h2>
        <div className="mt-3 flex flex-wrap gap-2">
          {row.eligible ? <OutcomeTag value={row.outcome} /> : <StatusMark kind="none">Not admitted</StatusMark>}
          {row.eligible && <InferenceTag value={row.inference} />}
        </div>
        {!row.eligible ? (
          <div className="mt-3">
            <p className="text-[13.5px] font-medium">{eligibilityPlain(row.eligibility).title}</p>
            <p className="mt-0.5 text-[13px] leading-relaxed text-fg-2">{eligibilityPlain(row.eligibility).body}</p>
            <Details summary="Exact reason recorded by Noxx" className="mt-2"><p className="font-mono text-[12px] text-fg-2">{row.eligibility}</p></Details>
          </div>
        ) : row.reason ? (
          <Details summary="Exact reason recorded by Noxx" className="mt-3"><p className="font-mono text-[12px] leading-relaxed text-fg-2">{row.reason}</p></Details>
        ) : null}
        {row.body && (
          <div className="mt-5">
            <h3 className="label mb-1.5">Original description · untrusted</h3>
            <div className="max-h-52 overflow-y-auto rounded-md border border-line bg-canvas p-3 text-[12.5px] leading-relaxed text-fg-2">
              <SafeText text={row.body} />
            </div>
          </div>
        )}
        <dl className="mt-5 divide-y divide-line/60 text-[13px]">
          <div className="flex justify-between py-1.5"><dt className="text-fg-3">Admission</dt><dd className="max-w-[240px] text-right">{row.eligible ? "Admitted" : eligibilityPlain(row.eligibility).title}</dd></div>
          <div className="flex justify-between py-1.5"><dt className="text-fg-3">Baseline</dt><dd><Hash value={row.baseline} /></dd></div>
          <div className="flex justify-between py-1.5"><dt className="text-fg-3">Candidate</dt><dd><Hash value={row.candidate} /></dd></div>
          <div className="flex justify-between py-1.5"><dt className="text-fg-3">Evidence</dt><dd className="font-mono">{row.proofTotal ? `${row.proofVerified}/${row.proofTotal} verified` : "—"}</dd></div>
          <div className="flex justify-between py-1.5"><dt className="text-fg-3">Run</dt><dd className="font-mono text-[12px]">{row.run}</dd></div>
        </dl>
        {row.stages.length > 0 && (
          <ol className="mt-4 grid grid-cols-4 gap-1.5">
            {row.stages.map((s, i) => (
              <li key={i} className="rounded-md border border-line bg-canvas px-2 py-1.5">
                <StageGlyph status={s} size={12} />
                <p className="mt-1 text-[11.5px] text-fg-2">{["Triage", "Reproduce", "Repair", "Verify"][i]}</p>
                <p className="text-[11px] text-fg-3">{STAGE_LABEL[s]}</p>
              </li>
            ))}
          </ol>
        )}
        {row.attention.length > 0 && (
          <div className="mt-5">
            <h3 className="label mb-1.5">Needs you</h3>
            <ul className="space-y-1.5">
              {row.attention.map((a) => (
                <li key={a.id} className={`rounded-md border px-3 py-2 text-[12.5px] ${a.actionable ? "border-warn/40 text-fg" : "border-line text-fg-2"}`}>
                  <p className="font-medium">{attentionPlain(a).title}</p>
                  <p className="mt-0.5 text-fg-2">{attentionPlain(a).body}</p>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
      <footer className="flex shrink-0 gap-2 border-t border-line p-3">
        {row.eligible && (
          <>
            <Link href={issueHref(source, row.run, row.id)} className="inline-flex h-8 flex-1 items-center justify-center rounded-md bg-accent text-[13px] font-medium text-accent-ink hover:brightness-110">Investigate</Link>
            <Link href={href(source, "proof", row.run, row.id)} className="inline-flex h-8 flex-1 items-center justify-center gap-1.5 rounded-md border border-line bg-s2 text-[13px] hover:bg-s3"><ShieldCheck size={14} /> Proof</Link>
          </>
        )}
        {row.url && (
          <a href={row.url} target="_blank" rel="noopener noreferrer" aria-label="Open the original GitHub issue" className="inline-flex h-8 items-center justify-center gap-1.5 rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3"><ExternalLink size={14} /> GitHub</a>
        )}
      </footer>
    </div>
  );
}
