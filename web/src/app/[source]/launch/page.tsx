import type { Metadata } from "next";
import { headers } from "next/headers";
import { notFound, redirect } from "next/navigation";
import { PlanCard } from "@/components/control/plan-card";
import { ShiftWizard } from "@/components/control/wizard";
import { PlainTopBar } from "@/components/shell/topbar";
import { Details } from "@/components/ui/kit";
import { controlConfig, controlToken, isLoopbackHost, listPlans, readiness, scrubText, type Check, type PlanResult } from "@/lib/server/control";
import { parseSource } from "@/lib/server/runs";
import { connectedRepos, ghReady, listIssues, providerKeys } from "@/lib/server/shift";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "New shift" };

const blockers = (checks: Check[], fixture: boolean) => checks.filter((c) => !c.ok && (c.requiredFor !== "real" || !fixture));

function disabledFor(p: PlanResult, checks: Check[]): string | null {
  if (!p.ok) return null;
  const b = blockers(checks, p.fixture);
  if (b.length) return `Not ready: ${b.map((c) => c.label).join(", ")}.`;
  if (p.issues.some((i) => !i.harness_ok)) return "A harness file named by this plan is missing.";
  if ((p.provider.mode === "openrouter" || p.provider.mode === "gemini") && !(p.provider.key?.present && p.provider.key.owner_only)) return "The provider key file is missing or not owner-only.";
  return null;
}

/**
 * New shift: a four-step wizard over the same server actions as before (connect, compose, start). A night shift can
 * only be started from the connected workspace on this Mac; anywhere else this page sends you to Setup, which says why.
 */
export default async function Launch({ params, searchParams }: { params: Promise<{ source: string }>; searchParams: Promise<{ repo?: string }> }) {
  const src = parseSource((await params).source);
  if (src !== "live") notFound();
  const cfg = controlConfig();
  const loopback = isLoopbackHost((await headers()).get("host"));
  if (!cfg.enabled || !loopback) redirect("/live/setup?from=launch");

  const wanted = (await searchParams).repo;
  const [checks, gh, repos, keys, plans] = await Promise.all([readiness(cfg), ghReady(), connectedRepos(), providerKeys(), listPlans(cfg)]);
  const allChecks: Check[] = [...checks.filter((c) => c.id !== "gh"), { id: "gh", label: "GitHub CLI signed in", ok: gh.ok, detail: gh.detail, requiredFor: "real" }];
  const repo = repos.find((r) => r.repo === wanted) ?? (wanted ? null : repos[0] ?? null);
  const issues = repo && gh.ok ? await listIssues(cfg, repo.repo) : null;
  const token = controlToken();

  return (
    <>
      <PlainTopBar title="New shift" source="live" />
      <main className="flex-1 overflow-y-auto">
        <ShiftWizard
          key={repo?.repo ?? "none"}
          token={token}
          repos={repos.map((r) => ({ repo: r.repo, description: r.description, defaultBranch: r.defaultBranch, head: r.head, url: r.url }))}
          selected={repo?.repo ?? null}
          gh={gh}
          issues={issues?.ok ? issues.issues : null}
          issuesError={issues && !issues.ok ? issues.error : null}
          keys={keys}
          harnessDir={issues?.ok ? scrubText(issues.harnessDir, cfg) : null}
          blockers={blockers(allChecks, false)}
        />
        {plans.length > 0 && (
          <div className="mx-auto max-w-[880px] px-5 pb-12">
            <Details summary={`Saved plans (${plans.length}): start one you composed earlier`} className="rounded-xl border border-line bg-s1 px-5 py-4">
              <p className="mt-2 text-[12.5px] text-fg-3">Plans composed here, and any reviewed plan files placed in the plans directory, including the deterministic fixture plan.</p>
              <ul className="mt-3 space-y-3">
                {plans.map((p) => (
                  <li key={p.file}><PlanCard p={p} token={token} disabledReason={disabledFor(p, allChecks)} /></li>
                ))}
              </ul>
            </Details>
          </div>
        )}
      </main>
    </>
  );
}
