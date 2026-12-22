import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { Tour, type TourData } from "@/components/tour/tour";
import { buildHandover } from "@/lib/domain/handover";
import { dur } from "@/lib/format";
import { href } from "@/lib/nav";
import { GETTING_STARTED_URL, isPublicDeployment } from "@/lib/public";
import { FEATURED_RUN } from "@/lib/server/featured";
import { loadCandidateFiles, loadRun } from "@/lib/server/runs";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "A real repair, step by step · Noxx" };

/**
 * The guided tour reads one recorded run and nothing else, so it is the same on the public site and on a Mac.
 * It is only offered for a run with a verified, real-model repair; otherwise it opens the recorded runs list.
 */
export default async function TourPage({ searchParams }: { searchParams: Promise<{ c?: string }> }) {
  const run = await loadRun("demo", FEATURED_RUN);
  const issue = run?.issues.find((i) => i.candidate && i.productOutcome === "reproduced and fixed" && !i.excludedRecords.length);
  if (!run || !issue || run.inference !== "real") redirect("/demo");
  const h = buildHandover(run);
  const hi = h.issues.find((x) => x.id === issue.id)!;
  const pub = isPublicDeployment();
  const d: TourData = {
    runId: run.id,
    repo: run.repo.label,
    window: h.window,
    stats: [
      { label: "Watched for", value: dur(run.durations.elapsedS) },
      { label: "Issues worked on", value: String(run.issues.length) },
      { label: "Verified repairs", value: String(run.issues.filter((i) => i.productOutcome === "reproduced and fixed").length) },
      { label: "Model requests", value: run.providerRequests == null ? "Not recorded" : String(run.providerRequests) },
      { label: "Reported cost", value: run.reportedCostUsd == null ? "Not reported" : `$${run.reportedCostUsd.toFixed(2)}` },
      { label: "Pushed to GitHub", value: "Nothing" },
    ],
    split: run.durations,
    issue: hi,
    files: await loadCandidateFiles("demo", run.id, issue.id),
    links: {
      report: href("demo", "brief", run.id),
      mission: href("demo", "mission", run.id),
      proof: href("demo", "proof", run.id, issue.id),
      setup: pub ? { label: "Run Noxx on your own repositories", href: GETTING_STARTED_URL, external: true } : { label: "Set up Noxx on this Mac", href: "/live/setup", external: false },
    },
  };
  const c = Number((await searchParams).c ?? 0);
  return <Tour d={d} initial={Number.isInteger(c) ? c : 0} />;
}
