import { FolderGit2 } from "lucide-react";
import { notFound } from "next/navigation";
import { PlainTopBar } from "@/components/shell/topbar";
import { RepoList, type Repo } from "@/components/repos/repo-list";
import { EmptyState } from "@/components/ui/kit";
import { runPlain } from "@/lib/domain/plain";
import type { RunView } from "@/lib/domain/model";
import { day } from "@/lib/format";
import { href } from "@/lib/nav";
import { listRuns, loadRun, parseSource } from "@/lib/server/runs";

export default async function Repositories({ params }: { params: Promise<{ source: string }> }) {
  const src = parseSource((await params).source);
  if (!src) notFound();
  const runs = (await Promise.all((await listRuns(src)).map((r) => loadRun(src, r.id)))).filter((r): r is RunView => !!r);
  const repos = new Map<string, RunView[]>();
  for (const r of runs) repos.set(r.repo.label, [...(repos.get(r.repo.label) ?? []), r]);
  return (
    <>
      <PlainTopBar title="Repositories" source={src} />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[1200px] p-6">
          <h2 className="text-[24px] font-semibold tracking-[-0.02em]">Repositories</h2>
          <p className="mt-1 max-w-[760px] text-[13.5px] text-fg-2">Repositories that appear in runs. They are named in each night-shift plan, not connected here; this view is read-only.</p>
          {repos.size === 0 ? (
            <EmptyState icon={<FolderGit2 size={22} />} title="No repository has been worked on yet">Start a night shift with a plan that names a repository and baseline revision.</EmptyState>
          ) : (
            <RepoList
              repos={[...repos.entries()].map(([label, rs]): Repo => {
                const issues = rs.flatMap((r) => r.issues);
                return {
                  label,
                  kind: rs[0]!.repo.kind,
                  url: rs[0]!.repo.url,
                  admitted: issues.length,
                  fixed: issues.filter((i) => i.productOutcome === "reproduced and fixed").length,
                  reproducedOnly: issues.filter((i) => i.productOutcome === "reproduced only").length,
                  runs: rs.map((r) => {
                    const p = runPlain(r);
                    return { id: r.id, href: href(src, "mission", r.id), label: r.label ?? `${r.mode} mode`, headline: p.headline, kind: p.kind, status: r.status, inference: r.inference, date: day(r.window.first) };
                  }),
                };
              })}
            />
          )}
        </div>
      </main>
    </>
  );
}
