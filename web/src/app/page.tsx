import { ArrowRight, ArrowUpRight } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { ProductPreview } from "@/components/home/product-preview";
import { ProofExplorer } from "@/components/home/proof-explorer";
import { Reveal } from "@/components/home/reveal";
import { Monogram } from "@/components/ui/brand";
import { previewFrom } from "@/lib/domain/preview";
import { runPlain } from "@/lib/domain/plain";
import { homePaths, SHIFT_STEPS, type HomeAction, type PathCard } from "@/lib/home";
import { href } from "@/lib/nav";
import { GETTING_STARTED_URL, isPublicDeployment } from "@/lib/public";
import { FEATURED_RUN } from "@/lib/server/featured";
import { workspaceMode } from "@/lib/server/mode";
import { listRuns, loadCandidateFiles, loadRun, sourceState } from "@/lib/server/runs";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Noxx" };

function Action({ a, primary, className = "" }: { a: HomeAction; primary: boolean; className?: string }) {
  const style = primary
    ? "group inline-flex h-11 items-center gap-2 rounded-lg bg-accent px-5 text-[15px] font-medium text-accent-ink transition-[filter] hover:brightness-110"
    : "group inline-flex h-11 items-center gap-2 rounded-lg border border-line-strong px-5 text-[15px] text-fg hover:bg-s2";
  const icon = a.external ? <ArrowUpRight size={15} aria-hidden /> : <ArrowRight size={16} aria-hidden className="transition-transform group-hover:translate-x-0.5" />;
  return a.external ? (
    <a href={a.href} target="_blank" rel="noreferrer noopener" className={`${style} ${className}`}>{a.label} {icon}</a>
  ) : (
    <Link href={a.href} className={`${style} ${className}`}>{a.label} {icon}</Link>
  );
}

function Path({ p, primary }: { p: PathCard; primary: boolean }) {
  return (
    <section aria-label={p.title} className={`flex flex-col rounded-2xl border p-6 sm:p-7 ${primary ? "border-accent/45 bg-accent/[0.05]" : "border-line bg-s1"}`}>
      <p className={`font-mono text-[12px] uppercase tracking-[0.14em] ${primary ? "text-accent" : "text-fg-3"}`}>{p.kicker}</p>
      <h2 className="mt-3 text-[22px] font-semibold leading-tight tracking-[-0.02em] text-fg">{p.title}</h2>
      <p className="mt-2 text-[14.5px] leading-snug text-fg-2">{p.body}</p>
      {p.meta.length > 0 && (
        <ul className="mt-4 flex flex-wrap gap-x-4 gap-y-1 text-[12.5px] text-fg-3">
          {p.meta.map((m) => <li key={m} className="flex items-center gap-1.5"><span aria-hidden className="size-1 rounded-full bg-fg-3" />{m}</li>)}
        </ul>
      )}
      <div className="mt-auto pt-6"><Action a={p.cta} primary={primary} /></div>
    </section>
  );
}

export default async function Home() {
  const pub = isPublicDeployment();
  const live = pub ? null : await sourceState("live");
  const liveRuns = live?.configured && live.available ? await listRuns("live") : [];
  const latest = liveRuns[0] ? await loadRun("live", liveRuns[0].id) : null;

  const demoIds = (await listRuns("demo")).map((r) => r.id);
  const previewId = demoIds.includes(FEATURED_RUN) ? FEATURED_RUN : demoIds[0];
  const previewRun = previewId ? await loadRun("demo", previewId) : null;
  const previewIssue = previewRun?.issues.find((i) => i.candidate) ?? previewRun?.issues[0];
  const preview = previewRun && previewIssue ? previewFrom(previewRun, await loadCandidateFiles("demo", previewRun.id, previewIssue.id)) : null;
  const tourHref = previewRun?.id === FEATURED_RUN ? "/tour" : previewRun ? href("demo", "mission", previewRun.id) : "/demo";

  const mode = pub ? null : await workspaceMode();
  const paths = homePaths(
    pub ? { kind: "public" } : latest ? { kind: "returning", status: `Latest shift: ${runPlain(latest).headline}` } : { kind: "first-time", canStart: mode?.kind === "control" },
    tourHref,
    GETTING_STARTED_URL,
  );

  return (
    <div className="min-h-dvh bg-canvas text-fg">
      <header className="sticky top-0 z-40 bg-canvas/80 backdrop-blur-md">
        <div className="mx-auto flex h-14 max-w-[1200px] items-center gap-2.5 px-6">
          <Link href="/" className="flex items-center gap-2.5" aria-label="Noxx home">
            <Monogram size={24} />
            <span className="text-[15px] font-semibold tracking-[-0.01em]">Noxx</span>
          </Link>
          <nav aria-label="Product" className="ml-auto flex items-center gap-1 text-[13.5px]">
            <Link href={tourHref} className="hidden rounded-md px-3 py-1.5 text-fg-2 hover:text-fg sm:block">Tour</Link>
            <Link href="/demo" className="hidden rounded-md px-3 py-1.5 text-fg-2 hover:text-fg sm:block">Recorded runs</Link>
            {paths.header.external ? (
              <a href={paths.header.href} target="_blank" rel="noreferrer noopener" className="ml-2 inline-flex h-8 items-center rounded-md bg-fg px-3 text-[13px] font-medium text-canvas hover:opacity-90">{paths.header.label}</a>
            ) : (
              <Link href={paths.header.href} className="ml-2 inline-flex h-8 items-center rounded-md bg-fg px-3 text-[13px] font-medium text-canvas hover:opacity-90">{paths.header.label}</Link>
            )}
          </nav>
        </div>
      </header>

      <main>
        {/* 1 · What it is, in one breath, and the two ways in */}
        <section className="mx-auto max-w-[1200px] px-6 pb-16 pt-10 sm:pt-16">
          <Reveal>
            <h1 className="text-[clamp(40px,7vw,84px)] font-semibold leading-[0.95] tracking-[-0.045em]">
              Clock out.
              <br />
              Let Noxx <span className="text-accent">clock in.</span>
            </h1>
          </Reveal>
          <Reveal delay={0.06}>
            <p className="mt-5 max-w-[640px] text-[clamp(17px,1.9vw,20px)] leading-snug text-fg-2">
              Noxx works through your GitHub issues overnight. It reproduces each bug, has an AI model fix it in a disposable machine, and proves the fix with the original failing test. In the morning you get a report, and you decide what gets published.
            </p>
          </Reveal>
          <Reveal delay={0.12}>
            <div className="mt-9 grid grid-cols-1 gap-4 md:grid-cols-2">
              <Path p={paths.explore} primary />
              <Path p={paths.own} primary={false} />
            </div>
          </Reveal>
        </section>

        {/* 2 · How a night shift works, and what it promises */}
        <section aria-labelledby="how" className="border-t border-line">
          <div className="mx-auto max-w-[1200px] px-6 py-16">
            <h2 id="how" className="text-[13px] font-medium uppercase tracking-[0.12em] text-fg-3">How a night shift works</h2>
            <ol className="mt-6 grid grid-cols-1 gap-x-6 gap-y-6 sm:grid-cols-2 lg:grid-cols-5">
              {SHIFT_STEPS.map((s, k) => (
                <li key={s.title} className="border-t border-line-strong pt-4">
                  <span className="font-mono text-[12px] text-accent">{String(k + 1).padStart(2, "0")}</span>
                  <h3 className="mt-1.5 text-[15.5px] font-medium text-fg">{s.title}</h3>
                  <p className="mt-1 text-[13.5px] leading-snug text-fg-3">{s.body}</p>
                </li>
              ))}
            </ol>
          </div>
        </section>

        {/* 3 · The product itself, replaying the real run */}
        {preview && (
          <section aria-label="Product preview: a recorded run, replayed" className="mx-auto max-w-[1200px] px-4 pb-24 sm:px-6">
            <ProductPreview data={preview} />
            <p className="mt-4 text-center text-[12.5px] text-fg-3">
              A recorded run, replayed from its evidence. Nothing here is running now.{" "}
              <Link href={tourHref} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Take the guided tour</Link>
            </p>
          </section>
        )}

        {/* 4 · Why the result can be trusted */}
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

        <section className="border-t border-line">
          <div className="mx-auto flex max-w-[1200px] flex-col items-start gap-6 px-6 py-20 sm:flex-row sm:items-end sm:justify-between">
            <h2 className="text-[clamp(28px,3.6vw,44px)] font-semibold leading-[1.05] tracking-[-0.03em]">
              Read the report
              <br />
              <span className="text-fg-3">with your morning coffee.</span>
            </h2>
            <div className="flex flex-wrap gap-3">
              <Action a={paths.explore.cta} primary />
              <Action a={paths.own.cta} primary={false} />
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-line">
        <div className="mx-auto flex max-w-[1200px] flex-wrap items-center gap-x-6 gap-y-2 px-6 py-6 text-[12.5px] text-fg-3">
          <span className="flex items-center gap-2"><Monogram size={16} /> Noxx</span>
          <span>{pub ? "Public, read-only site. Recorded runs only; nothing executes here." : "Runs on your Mac. Never pushes to GitHub."}</span>
          <nav aria-label="Footer" className="ml-auto flex gap-4">
            <Link href={tourHref} className="hover:text-fg-2">Tour</Link>
            <Link href="/demo" className="hover:text-fg-2">Recorded runs</Link>
            {!pub && <Link href="/live" className="hover:text-fg-2">Workspace</Link>}
          </nav>
        </div>
      </footer>
    </div>
  );
}
