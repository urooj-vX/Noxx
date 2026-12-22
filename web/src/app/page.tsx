import { ArrowRight, ArrowUpRight } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { ProductPreview } from "@/components/home/product-preview";
import { ProofExplorer } from "@/components/home/proof-explorer";
import { Reveal } from "@/components/home/reveal";
import { Monogram } from "@/components/ui/brand";
import { StatusGlyph } from "@/components/ui/status";
import type { RunView } from "@/lib/domain/model";
import { previewFrom } from "@/lib/domain/preview";
import { runPlain } from "@/lib/domain/plain";
import { href } from "@/lib/nav";
import { GETTING_STARTED_URL, isPublicDeployment } from "@/lib/public";
import { listRuns, loadCandidateFiles, loadRun, sourceState } from "@/lib/server/runs";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Noxx" };

/** The recorded run the home page replays. Chosen because it exercises every stage; falls back to any demo run. */
const PREVIEW_RUN = "inventory-fixed-gate-ok";

export default async function Home() {
  const pub = isPublicDeployment();
  const live = await sourceState("live");
  const liveRuns = live.configured && live.available ? await listRuns("live") : [];
  const latest: RunView | null = liveRuns[0] ? await loadRun("live", liveRuns[0].id) : null;

  const demoIds = (await listRuns("demo")).map((r) => r.id);
  const previewId = demoIds.includes(PREVIEW_RUN) ? PREVIEW_RUN : demoIds[0];
  const previewRun = previewId ? await loadRun("demo", previewId) : null;
  const previewIssue = previewRun?.issues[0];
  const preview = previewRun && previewIssue ? previewFrom(previewRun, await loadCandidateFiles("demo", previewRun.id, previewIssue.id)) : null;

  // The public site has no workspace: its call to action leads to the guide for running Noxx locally.
  const workspace = pub ? GETTING_STARTED_URL : latest ? href("live", "mission", latest.id) : "/live";
  const workspaceLabel = pub ? "Run it locally" : "Open workspace";
  const explore = previewRun ? href("demo", "mission", previewRun.id) : "/demo";
  const status = latest ? runPlain(latest) : null;
  const statusLink = latest ? (latest.status !== "running" && latest.report.json ? href("live", "brief", latest.id) : href("live", "mission", latest.id)) : pub ? GETTING_STARTED_URL : "/live";
  const settings = `/${latest ? "live" : "demo"}/settings`;

  return (
    <div className="min-h-dvh bg-canvas text-fg">
      <header className="sticky top-0 z-40 bg-canvas/75 backdrop-blur-md">
        <div className="mx-auto flex h-14 max-w-[1200px] items-center gap-2.5 px-6">
          <Link href="/" className="flex items-center gap-2.5" aria-label="Noxx home">
            <Monogram size={24} />
            <span className="text-[15px] font-semibold tracking-[-0.01em]">Noxx</span>
          </Link>
          <nav aria-label="Product" className="ml-auto flex items-center gap-1 text-[13.5px]">
            <Link href="/demo" className="hidden rounded-md px-3 py-1.5 text-fg-2 hover:text-fg sm:block">Recorded runs</Link>
            <Link href={settings} className="hidden rounded-md px-3 py-1.5 text-fg-2 hover:text-fg sm:block">Settings</Link>
            <Link href={workspace} className="ml-2 inline-flex h-8 items-center rounded-md bg-fg px-3 text-[13px] font-medium text-canvas hover:opacity-90">{workspaceLabel}</Link>
          </nav>
        </div>
      </header>

      <main>
        {/* 1 · Hero */}
        <section className="mx-auto max-w-[1200px] px-6 pb-12 pt-12 sm:pt-20">
          <Reveal>
            <h1 className="text-[clamp(44px,8vw,96px)] font-semibold leading-[0.95] tracking-[-0.045em]">
              Clock out.
              <br />
              Let Noxx <span className="text-accent">clock in.</span>
            </h1>
          </Reveal>
          <Reveal delay={0.08}>
            <p className="mt-6 max-w-[520px] text-[clamp(17px,2vw,21px)] leading-snug text-fg-2">From GitHub issues to verified fixes.</p>
          </Reveal>
          <Reveal delay={0.14}>
            <div className="mt-9 flex flex-wrap items-center gap-3">
              <Link href={workspace} className="group inline-flex h-11 items-center gap-2 rounded-lg bg-accent px-5 text-[15px] font-medium text-accent-ink transition-[filter] hover:brightness-110">
                {workspaceLabel} <ArrowRight size={16} className="transition-transform group-hover:translate-x-0.5" />
              </Link>
              {previewRun && (
                <Link href={explore} className="inline-flex h-11 items-center rounded-lg border border-line-strong px-5 text-[15px] text-fg hover:bg-s1">
                  Explore a run
                </Link>
              )}
            </div>
            <Link href={statusLink} className="mt-6 inline-flex max-w-full items-center gap-2 text-[13px] text-fg-3 hover:text-fg-2">
              {status ? (
                <>
                  <StatusGlyph kind={status.kind} size={14} />
                  <span className="truncate">Latest run: {status.headline}</span>
                  <ArrowUpRight size={13} className="shrink-0" />
                </>
              ) : (
                <>
                  <StatusGlyph kind="pending" size={14} />
                  <span>{pub ? "Noxx runs on your own Mac. Read how to set it up" : "No runtime connected yet. Set it up in two steps"}</span>
                  <ArrowUpRight size={13} className="shrink-0" />
                </>
              )}
            </Link>
          </Reveal>
        </section>

        {/* 2 · Product demonstration: the product itself is the visual */}
        {preview && (
          <section aria-label="Product preview: a recorded run, replayed" className="mx-auto max-w-[1200px] px-4 pb-28 sm:px-6">
            <ProductPreview data={preview} />
            <p className="mt-4 text-center text-[12.5px] text-fg-3">
              A recorded run, replayed from its evidence. Nothing here is running now.{" "}
              <Link href={explore} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Open it in the workspace</Link>
            </p>
          </section>
        )}

        {/* 3 · Engineering trust */}
        {preview && (
          <section aria-labelledby="trust" className="border-t border-line">
            <div className="mx-auto max-w-[1200px] px-6 py-24">
              <Reveal>
                <h2 id="trust" className="text-[clamp(32px,4.4vw,56px)] font-semibold leading-[1] tracking-[-0.035em]">A patch is not proof.</h2>
                <p className="mt-4 max-w-[540px] text-[17px] leading-snug text-fg-2">A fix counts only when the original failing test passes on that exact change, in a fresh machine.</p>
              </Reveal>
              <Reveal delay={0.08} className="mt-12">
                <ProofExplorer data={preview} />
              </Reveal>
            </div>
          </section>
        )}

        {/* 4 · Call to action */}
        <section className="border-t border-line">
          <div className="mx-auto flex max-w-[1200px] flex-col items-start gap-6 px-6 py-24 sm:flex-row sm:items-end sm:justify-between">
            <h2 className="text-[clamp(28px,3.6vw,44px)] font-semibold leading-[1.05] tracking-[-0.03em]">
              Read the brief
              <br />
              <span className="text-fg-3">with your morning coffee.</span>
            </h2>
            <div className="flex flex-wrap gap-3">
              <Link href={workspace} className="inline-flex h-11 items-center gap-2 rounded-lg bg-accent px-5 text-[15px] font-medium text-accent-ink hover:brightness-110">
                {workspaceLabel} <ArrowRight size={16} />
              </Link>
              <Link href="/demo" className="inline-flex h-11 items-center rounded-lg border border-line-strong px-5 text-[15px] hover:bg-s1">Recorded runs</Link>
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-line">
        <div className="mx-auto flex max-w-[1200px] flex-wrap items-center gap-x-6 gap-y-2 px-6 py-6 text-[12.5px] text-fg-3">
          <span className="flex items-center gap-2"><Monogram size={16} /> Noxx</span>
          <span>Read-only interface. Runs are started from the CLI.</span>
          <nav aria-label="Footer" className="ml-auto flex gap-4">
            <Link href="/demo" className="hover:text-fg-2">Recorded runs</Link>
            <Link href={settings} className="hover:text-fg-2">Settings</Link>
          </nav>
        </div>
      </footer>
    </div>
  );
}
