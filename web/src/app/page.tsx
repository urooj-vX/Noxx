import { ArrowRight, ArrowUpRight, Box, MoonStar, ShieldCheck, UserCheck } from "lucide-react";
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
import { homeActions, PROMISES, type HomeAction } from "@/lib/home";
import { href } from "@/lib/nav";
import { GETTING_STARTED_URL, isPublicDeployment } from "@/lib/public";
import { FEATURED_RUN } from "@/lib/server/featured";
import { workspaceMode } from "@/lib/server/mode";
import { listRuns, loadCandidateFiles, loadRun, sourceState } from "@/lib/server/runs";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Noxx" };

const PROMISE_ICONS = [MoonStar, Box, ShieldCheck, UserCheck];

function ActionLink({ a, primary, className = "" }: { a: HomeAction; primary: boolean; className?: string }) {
  const style = primary
    ? "group inline-flex h-11 items-center gap-2 rounded-lg bg-accent px-5 text-[15px] font-medium text-accent-ink transition-[filter] hover:brightness-110"
    : "group inline-flex h-11 items-center gap-2 rounded-lg border border-line-strong px-5 text-[15px] text-fg hover:bg-s1";
  const icon = a.external ? <ArrowUpRight size={15} aria-hidden /> : primary ? <ArrowRight size={16} aria-hidden className="transition-transform group-hover:translate-x-0.5" /> : null;
  return a.external ? (
    <a href={a.href} target="_blank" rel="noreferrer noopener" className={`${style} ${className}`}>{a.label} {icon}</a>
  ) : (
    <Link href={a.href} className={`${style} ${className}`}>{a.label} {icon}</Link>
  );
}

export default async function Home() {
  const pub = isPublicDeployment();
  const live = await sourceState("live");
  const liveRuns = live.configured && live.available ? await listRuns("live") : [];
  const latest: RunView | null = liveRuns[0] ? await loadRun("live", liveRuns[0].id) : null;

  const demoIds = (await listRuns("demo")).map((r) => r.id);
  const previewId = demoIds.includes(FEATURED_RUN) ? FEATURED_RUN : demoIds[0];
  const previewRun = previewId ? await loadRun("demo", previewId) : null;
  const previewIssue = previewRun?.issues[0];
  const preview = previewRun && previewIssue ? previewFrom(previewRun, await loadCandidateFiles("demo", previewRun.id, previewIssue.id)) : null;

  const explore = previewRun ? href("demo", "mission", previewRun.id) : "/demo";
  // First-time visitors start with the recorded demo; returning users go straight back to their latest run.
  const mode = pub ? null : await workspaceMode();
  const actions = homeActions(
    pub ? { kind: "public" } : latest ? { kind: "returning", latestHref: href("live", "mission", latest.id) } : { kind: "first-time", canStart: mode?.kind === "control" },
    explore,
    GETTING_STARTED_URL,
  );
  const status = latest ? runPlain(latest) : null;
  const statusLink = latest ? (latest.status !== "running" && latest.report.json ? href("live", "brief", latest.id) : href("live", "mission", latest.id)) : "/live";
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
            {actions.header.external ? (
              <a href={actions.header.href} target="_blank" rel="noreferrer noopener" className="ml-2 inline-flex h-8 items-center rounded-md bg-fg px-3 text-[13px] font-medium text-canvas hover:opacity-90">{actions.header.label}</a>
            ) : (
              <Link href={actions.header.href} className="ml-2 inline-flex h-8 items-center rounded-md bg-fg px-3 text-[13px] font-medium text-canvas hover:opacity-90">{actions.header.label}</Link>
            )}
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
            <p className="mt-6 max-w-[600px] text-[clamp(17px,2vw,21px)] leading-snug text-fg-2">Noxx works through your GitHub issues while you&apos;re away. It reproduces each bug, repairs it in an isolated machine and proves the fix. You decide what gets published.</p>
          </Reveal>
          <Reveal delay={0.14}>
            <div className="mt-9 flex flex-wrap items-center gap-3">
              <ActionLink a={actions.primary} primary />
              <ActionLink a={actions.secondary} primary={false} />
            </div>
            {!latest && <p className="mt-3 text-[12.5px] text-fg-3">The recorded run needs no setup, account or key. Nothing executes.</p>}
            {status && (
              <Link href={statusLink} className="mt-6 inline-flex max-w-full items-center gap-2 text-[13px] text-fg-3 hover:text-fg-2">
                <StatusGlyph kind={status.kind} size={14} />
                <span className="truncate">Latest run: {status.headline}</span>
                <ArrowUpRight size={13} className="shrink-0" />
              </Link>
            )}
          </Reveal>
        </section>

        {/* 1b · The four promises, before any product detail */}
        <section aria-labelledby="promises" className="mx-auto max-w-[1200px] px-6 pb-16">
          <h2 id="promises" className="sr-only">What Noxx promises</h2>
          <ul className="grid grid-cols-1 gap-x-8 gap-y-6 border-t border-line pt-8 sm:grid-cols-2 lg:grid-cols-4">
            {PROMISES.map((p, i) => {
              const Icon = PROMISE_ICONS[i]!;
              return (
                <li key={p.title}>
                  <Icon size={18} strokeWidth={1.7} className="text-accent" aria-hidden />
                  <h3 className="mt-3 text-[15px] font-medium text-fg">{p.title}</h3>
                  <p className="mt-1 text-[13.5px] leading-snug text-fg-3">{p.body}</p>
                </li>
              );
            })}
          </ul>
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
              <ActionLink a={actions.primary} primary />
              <ActionLink a={actions.secondary} primary={false} />
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-line">
        <div className="mx-auto flex max-w-[1200px] flex-wrap items-center gap-x-6 gap-y-2 px-6 py-6 text-[12.5px] text-fg-3">
          <span className="flex items-center gap-2"><Monogram size={16} /> Noxx</span>
          <span>{pub ? "Public, read-only site. Recorded runs only; nothing executes here." : "Runs on your Mac. Never pushes to GitHub."}</span>
          <nav aria-label="Footer" className="ml-auto flex gap-4">
            <Link href="/demo" className="hover:text-fg-2">Recorded runs</Link>
            <Link href={settings} className="hover:text-fg-2">Settings</Link>
          </nav>
        </div>
      </footer>
    </div>
  );
}
