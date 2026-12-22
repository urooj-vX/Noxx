"use client";

import { ExternalLink, FolderGit2, Search } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";
import type { InferenceClass, RunStatus } from "@/lib/domain/model";
import { InferenceTag, RunStatusTag } from "@/components/ui/kit";
import { StatusGlyph, type StatusKind } from "@/components/ui/status";

export type RepoRun = { id: string; href: string; label: string; headline: string; kind: StatusKind; status: RunStatus; inference: InferenceClass; date: string };
export type Repo = { label: string; kind: "github" | "fixture" | "unknown"; url: string | null; runs: RepoRun[]; admitted: number; fixed: number; reproducedOnly: number };

const KIND: Record<Repo["kind"], string> = { github: "GitHub repository", fixture: "Test fixture · synthetic repository for demos and tests", unknown: "Source not recorded" };

export function RepoList({ repos }: { repos: Repo[] }) {
  const [q, setQ] = useState("");
  const shown = useMemo(() => {
    const n = q.trim().toLowerCase();
    return n ? repos.filter((r) => `${r.label} ${KIND[r.kind]} ${r.runs.map((x) => x.id).join(" ")}`.toLowerCase().includes(n)) : repos;
  }, [q, repos]);
  return (
    <>
      <div className="mt-5 flex h-9 max-w-[360px] items-center gap-2 rounded-md border border-line bg-s1 px-2.5 focus-within:border-line-strong">
        <Search size={14} className="text-fg-3" />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search repositories and runs" aria-label="Search repositories and runs" className="min-w-0 flex-1 bg-transparent text-[13px] outline-none placeholder:text-fg-3" />
      </div>
      {shown.length === 0 && <p className="mt-8 text-[13px] text-fg-3">No repository matches “{q}”.</p>}
      <div className="mt-4 grid grid-cols-1 gap-3">
        {shown.map((r) => (
          <section key={r.label} aria-label={r.label} className="rounded-lg border border-line bg-s1">
            <header className="flex flex-wrap items-center gap-3 border-b border-line px-4 py-3">
              <span className="flex size-8 items-center justify-center rounded-md border border-line bg-canvas"><FolderGit2 size={15} className="text-fg-2" /></span>
              <div className="min-w-0">
                <h3 className="truncate text-[15px] font-medium">{r.label}</h3>
                <p className="text-[12px] text-fg-3">{KIND[r.kind]}</p>
              </div>
              {r.url && (
                <a href={r.url} target="_blank" rel="noopener noreferrer" className="ml-auto inline-flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[12px] text-fg-2 hover:bg-s2 hover:text-fg">
                  View on GitHub <ExternalLink size={12} />
                </a>
              )}
            </header>
            <dl className="grid grid-cols-2 gap-3 px-4 py-3 text-[12px] sm:grid-cols-4">
              <div><dt className="label">Runs</dt><dd className="mt-1 font-mono text-[18px]">{r.runs.length}</dd></div>
              <div><dt className="label">Issues admitted</dt><dd className="mt-1 font-mono text-[18px]">{r.admitted}</dd></div>
              <div><dt className="label">Reproduced and fixed</dt><dd className="mt-1 font-mono text-[18px]">{r.fixed}</dd></div>
              <div><dt className="label">Reproduced only</dt><dd className="mt-1 font-mono text-[18px]">{r.reproducedOnly}</dd></div>
            </dl>
            <h4 className="label border-t border-line px-4 pb-1 pt-3">Run history</h4>
            <ul className="divide-y divide-line/60">
              {r.runs.map((x) => (
                <li key={x.id}>
                  <Link href={x.href} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2.5 hover:bg-s2">
                    <StatusGlyph kind={x.kind} size={15} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[13px] text-fg">{x.headline}</span>
                      <span className="block truncate font-mono text-[11.5px] text-fg-3">{x.id} · {x.label}</span>
                    </span>
                    <InferenceTag value={x.inference} />
                    <RunStatusTag value={x.status} />
                    <span className="w-24 text-right font-mono text-[11.5px] text-fg-3">{x.date}</span>
                  </Link>
                </li>
              ))}
            </ul>
          </section>
        ))}
      </div>
    </>
  );
}
