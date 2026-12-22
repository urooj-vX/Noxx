import type { Metadata } from "next";
import { headers } from "next/headers";
import Link from "next/link";
import { notFound } from "next/navigation";
import { PlanCard } from "@/components/control/plan-card";
import { ConnectRepo, ShiftForm } from "@/components/control/shift";
import { PlainTopBar } from "@/components/shell/topbar";
import { CopyButton } from "@/components/ui/copy";
import { Details } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import { controlConfig, controlToken, isLoopbackHost, listPlans, readiness, scrubText, type Check, type PlanResult } from "@/lib/server/control";
import { parseSource } from "@/lib/server/runs";
import { connectedRepos, GH_REPO, ghReady, listIssues, providerKeys } from "@/lib/server/shift";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "New shift" };

function Step({ n, title, done, children }: { n: number; title: string; done?: boolean; children: React.ReactNode }) {
  return (
    <section aria-labelledby={`step-${n}`} className="rounded-lg border border-line bg-s1">
      <h2 id={`step-${n}`} className="flex items-center gap-2.5 border-b border-line px-4 py-3 text-[14px] font-medium">
        <span className={`flex size-5 items-center justify-center rounded-full border font-mono text-[11px] ${done ? "border-accent text-accent" : "border-line-strong text-fg-3"}`}>{n}</span>
        {title}
      </h2>
      <div className="px-4 py-4">{children}</div>
    </section>
  );
}

const blockers = (checks: Check[], fixture: boolean) => checks.filter((c) => !c.ok && (c.requiredFor !== "real" || !fixture));

function disabledFor(p: PlanResult, checks: Check[]): string | null {
  if (!p.ok) return null;
  const b = blockers(checks, p.fixture);
  if (b.length) return `Not ready: ${b.map((c) => c.label).join(", ")}.`;
  if (p.issues.some((i) => !i.harness_ok)) return "A harness file named by this plan is missing.";
  if ((p.provider.mode === "openrouter" || p.provider.mode === "gemini") && !(p.provider.key?.present && p.provider.key.owner_only)) return "The provider key file is missing or not owner-only.";
  return null;
}

export default async function Launch({ params, searchParams }: { params: Promise<{ source: string }>; searchParams: Promise<{ repo?: string }> }) {
  const src = parseSource((await params).source);
  if (src !== "live") notFound();
  const cfg = controlConfig();
  const loopback = isLoopbackHost((await headers()).get("host"));

  if (!cfg.enabled || !loopback) {
    return (
      <>
        <PlainTopBar title="New shift" source="live" />
        <main className="flex-1 overflow-y-auto">
          <div className="mx-auto max-w-[760px] px-5 py-8">
            <h1 className="text-[24px] font-semibold tracking-[-0.015em]">Start a night shift</h1>
            <p className="mt-2 text-[14px] text-fg-2">{!loopback ? "Execution control is available only when the workspace is opened on this machine (127.0.0.1 or localhost)." : !cfg.enabled ? cfg.reason : ""}</p>
            <p className="mt-4 text-[14px] text-fg-2">From the Noxx checkout, start the local workspace:</p>
            <div className="mt-2 flex items-center gap-2 rounded-md border border-line bg-s1 py-2 pl-3 pr-2">
              <code className="min-w-0 flex-1 truncate font-mono text-[12.5px] text-fg-2">scripts/noxx-start</code>
              <CopyButton value="scripts/noxx-start" label="Copy command" />
            </div>
            <p className="mt-4 text-[13px] text-fg-3">First time? Run <code className="font-mono">scripts/noxx-setup</code> before it. See docs/GETTING_STARTED.md.</p>
          </div>
        </main>
      </>
    );
  }

  const wanted = (await searchParams).repo;
  const [checks, gh, repos, keys, plans] = await Promise.all([readiness(cfg), ghReady(), connectedRepos(), providerKeys(), listPlans(cfg)]);
  const allChecks: Check[] = [...checks.filter((c) => c.id !== "gh"), { id: "gh", label: "GitHub CLI signed in", ok: gh.ok, detail: gh.detail, requiredFor: "real" }];
  const repo = repos.find((r) => r.repo === wanted) ?? (wanted ? null : repos[0] ?? null);
  const issues = repo && gh.ok ? await listIssues(cfg, repo.repo) : null;
  const token = controlToken();
  const realBlock = blockers(allChecks, false);

  return (
    <>
      <PlainTopBar title="New shift" source="live" />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto grid max-w-[1160px] grid-cols-1 gap-6 px-5 py-8 lg:grid-cols-[minmax(0,1fr)_300px]">
          <div className="min-w-0 space-y-4">
            <div>
              <h1 className="text-[24px] font-semibold tracking-[-0.015em]">Start a night shift</h1>
              <p className="mt-1.5 max-w-[640px] text-[14px] text-fg-2">Pick a repository and the issues to work on, set the limits, approve. Noxx reproduces each bug, repairs it in a disposable VM and verifies the fix independently. It never pushes or opens a pull request.</p>
            </div>

            <Step n={1} title="Connect a repository" done={!!repo}>
              {repos.length > 0 && (
                <ul className="mb-4 flex flex-wrap gap-2" aria-label="Connected repositories">
                  {repos.map((r) => (
                    <li key={r.repo} className="min-w-0 max-w-full">
                      <Link href={`/live/launch?repo=${encodeURIComponent(r.repo)}`} aria-current={repo?.repo === r.repo ? "true" : undefined} title={r.repo} className={`block h-8 max-w-full truncate rounded-md border px-3 font-mono text-[12.5px] leading-[30px] ${repo?.repo === r.repo ? "border-accent/60 bg-accent/10 text-fg" : "border-line text-fg-2 hover:bg-s2"}`}>{r.repo}</Link>
                    </li>
                  ))}
                </ul>
              )}
              {!gh.ok ? <p className="text-[13px] text-fg-2">Sign in to the GitHub CLI first: <code className="font-mono">gh auth login</code>. Noxx reads issues through it and never writes to GitHub.</p> : <ConnectRepo token={token} />}
              {repo && (
                <p className="mt-3 text-[12.5px] text-fg-3">
                  <a href={repo.url} target="_blank" rel="noreferrer noopener" className="text-fg-2 underline underline-offset-4 hover:text-fg">{repo.repo}</a>
                  {repo.description ? ` · ${repo.description}` : ""} · default branch <span className="font-mono">{repo.defaultBranch}</span> at <span className="font-mono">{repo.head.slice(0, 10)}</span>
                </p>
              )}
              {wanted && !repo && GH_REPO.test(wanted) && <p className="mt-3 text-[12.5px] text-bad">{wanted} is not connected yet.</p>}
            </Step>

            <Step n={2} title="Choose issues, model and limits">
              {!repo ? (
                <p className="text-[13px] text-fg-3">Connect a repository to see its open issues. To try Noxx on a real public issue that already has a reproducer, connect <code className="font-mono">rbarrois/python-semanticversion</code>.</p>
              ) : !issues ? (
                <p className="text-[13px] text-fg-3">Sign in to the GitHub CLI to read issues.</p>
              ) : !issues.ok ? (
                <p role="alert" className="text-[13px] text-bad">{issues.error}</p>
              ) : (
                <ShiftForm token={token} repo={repo.repo} head={repo.head} issues={issues.issues} keys={keys} harnessDir={scrubText(issues.harnessDir, cfg)} blocking={realBlock.length ? `Not ready: ${realBlock.map((c) => c.label).join(", ")}.` : null} />
              )}
            </Step>

            {plans.length > 0 && (
              <Details summary={`Saved plans (${plans.length})`} className="rounded-lg border border-line bg-s1 px-4 py-3">
                <p className="mt-2 text-[12.5px] text-fg-3">Plans composed here, and any reviewed plan files placed in the plans directory, including the deterministic fixture plan.</p>
                <ul className="mt-3 space-y-3">
                  {plans.map((p) => (
                    <li key={p.file}><PlanCard p={p} token={token} disabledReason={disabledFor(p, allChecks)} /></li>
                  ))}
                </ul>
              </Details>
            )}
          </div>

          <aside aria-label="Readiness" className="h-fit rounded-lg border border-line bg-s1 lg:sticky lg:top-4">
            <h2 className="flex items-center gap-2 border-b border-line px-4 py-3 text-[13px] font-medium">
              <StatusGlyph kind={realBlock.length ? "attention" : "verified"} size={14} /> Readiness
            </h2>
            <ul className="divide-y divide-line/60">
              {allChecks.map((c) => (
                <li key={c.id} className="flex gap-2.5 px-4 py-2.5">
                  <StatusGlyph kind={c.ok ? "verified" : c.requiredFor === "real" ? "pending" : "failed"} size={14} className="mt-0.5" />
                  <span className="min-w-0">
                    <span className="block text-[13px] text-fg">{c.label}</span>
                    <span className="block break-words text-[11.5px] text-fg-3">{c.detail}</span>
                  </span>
                </li>
              ))}
            </ul>
            <p className="border-t border-line px-4 py-3 text-[11.5px] text-fg-3">Local checks, plus one read-only GitHub CLI status call. No credential is read and no VM is started. Operator: <span className="font-mono">{cfg.operator}</span></p>
          </aside>
        </div>
      </main>
    </>
  );
}
