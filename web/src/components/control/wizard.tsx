"use client";

import { ArrowLeft, ArrowRight, Check, ExternalLink, GitBranch, Loader2, RotateCw } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useId, useMemo, useState, useTransition } from "react";
import { PlanCard } from "@/components/control/plan-card";
import { CopyButton } from "@/components/ui/copy";
import type { Check as ReadinessCheck, PlanResult } from "@/lib/server/control";

export type WizardRepo = { repo: string; description: string | null; defaultBranch: string; head: string; url: string };
export type WizardIssue = { number: number; title: string; labels: string[]; url: string; eligible: boolean; reason: string; harness: string | null };
export type WizardKeys = Record<"openrouter" | "gemini", { present: boolean; ownerOnly: boolean; path: string }>;
type Provider = "disabled" | "openrouter" | "gemini";

export const WIZARD_STEPS = ["Repository", "Issues", "Model and limits", "Review and start"] as const;
export const SUGGESTED_REPO = "rbarrois/python-semanticversion";
const DRAFT_KEY = "noxx-shift-draft";
const HOURS = [1, 2, 4, 6, 8, 12];

type Draft = { repo: string; mode: "issues" | "watch"; sel: number[]; label: string; hours: number; provider: Provider; maxRequests: number; attempts: number; repairMinutes: number };

async function post<T>(token: string, action: string, body: unknown): Promise<T | { ok: false; error: string }> {
  try {
    const r = await fetch(`/api/control/${action}`, { method: "POST", headers: { "content-type": "application/json", "x-noxx-control": token }, body: JSON.stringify(body), cache: "no-store" });
    return ((await r.json().catch(() => null)) as T | null) ?? { ok: false, error: `The workspace answered ${r.status}.` };
  } catch {
    return { ok: false, error: "The workspace server did not answer." };
  }
}

const card = "rounded-xl border px-4 py-3.5 text-left transition-colors";
const primaryBtn = "inline-flex h-10 items-center gap-2 rounded-lg bg-accent px-5 text-[14px] font-medium text-accent-ink hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-45";
const field = "h-10 rounded-lg border border-line bg-canvas px-3 text-[14px] outline-none focus:border-line-strong";

/** What the shift may spend, in words, from the chosen limits. Free tiers only; the provider reports the cost. */
export function spendingSummary(provider: Provider, maxRequests: number, issues: number, mode: "issues" | "watch"): string {
  if (provider === "disabled") return "Nothing. No model is called, so no request can be sent and nothing can be spent.";
  const total = mode === "issues" ? `${maxRequests * Math.max(1, issues)} in total` : `${maxRequests} for each issue it picks up`;
  return `At most ${maxRequests} model requests per issue (${total}), on the ${provider === "gemini" ? "Gemini" : "OpenRouter"} free tier. Noxx stops at the limit and records the cost the provider reports.`;
}

/**
 * Starting a night shift, one decision per step. The server still validates everything: the plan is composed and
 * checked by the runtime's own plan loader before it can be started, and starting it needs the plan's name typed back.
 */
export function ShiftWizard({ token, repos, selected, gh, issues, issuesError, keys, harnessDir, blockers }: { token: string; repos: WizardRepo[]; selected: string | null; gh: { ok: boolean; detail: string }; issues: WizardIssue[] | null; issuesError: string | null; keys: WizardKeys; harnessDir: string | null; blockers: ReadinessCheck[] }) {
  const router = useRouter();
  const [refreshing, refresh] = useTransition();
  const repo = repos.find((r) => r.repo === selected) ?? null;
  const eligible = useMemo(() => (issues ?? []).filter((i) => i.eligible), [issues]);
  const [step, setStep] = useState(repo ? 1 : 0);
  const [d, setD] = useState<Draft>({ repo: selected ?? "", mode: "issues", sel: eligible.length === 1 ? [eligible[0]!.number] : [], label: "noxx", hours: 6, provider: "disabled", maxRequests: 20, attempts: 1, repairMinutes: 20 });
  const [noBilling, setNoBilling] = useState(false);
  const [plan, setPlan] = useState<PlanResult | null>(null);
  const [composedFor, setComposedFor] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  // Resume an unfinished draft for this repository (choices only; never a key, never a plan).
  useEffect(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(DRAFT_KEY) ?? "null") as Draft | null;
      if (saved && saved.repo && saved.repo === selected) {
        const known = new Set((issues ?? []).filter((i) => i.eligible).map((i) => i.number));
        // Restoring from browser storage can only happen after hydration, so this one setState belongs in an effect.
        // eslint-disable-next-line react-hooks/set-state-in-effect
        setD((cur) => ({ ...cur, ...saved, sel: saved.sel.filter((n) => known.has(n)) }));
      }
    } catch {
      /* no draft */
    }
  }, [selected, issues]);
  useEffect(() => {
    if (!d.repo) return;
    try {
      localStorage.setItem(DRAFT_KEY, JSON.stringify(d));
    } catch {
      /* storage unavailable */
    }
  }, [d]);

  const set = <K extends keyof Draft>(k: K, v: Draft[K]) => setD((cur) => ({ ...cur, [k]: v }));
  const keyReady = (p: Provider) => p === "disabled" || (keys[p].present && keys[p].ownerOnly);
  const issuesOk = d.mode === "issues" ? d.sel.length > 0 && d.sel.length <= 10 : /^[A-Za-z0-9 ._:/-]{1,50}$/.test(d.label);
  const modelOk = keyReady(d.provider) && (d.provider !== "gemini" || noBilling);
  const canEnter = [true, !!repo, !!repo && issuesOk, !!repo && issuesOk && modelOk];
  const request = { repo: repo?.repo, mode: d.mode, issues: d.mode === "issues" ? d.sel : [], ...(d.mode === "watch" ? { label: d.label } : {}), hours: d.hours, provider: d.provider, ...(d.provider === "gemini" ? { geminiNoBilling: noBilling } : {}), maxRequests: d.maxRequests, attempts: d.attempts, repairMinutes: d.repairMinutes };
  const requestKey = JSON.stringify(request);

  const compose = async () => {
    if (composedFor === requestKey && plan?.ok) return;
    setBusy(true);
    setErr(null);
    const r = await post<{ ok: true; plan: PlanResult }>(token, "compose", request);
    setBusy(false);
    if (r.ok) {
      setPlan(r.plan);
      setComposedFor(requestKey);
    } else setErr(r.error);
  };
  const goTo = async (k: number) => {
    if (k < 0 || k >= WIZARD_STEPS.length || !canEnter[k]) return;
    setStep(k);
    if (k === 3) await compose();
  };
  const chooseRepo = (name: string) => {
    set("repo", name);
    if (name !== selected) router.push(`/live/launch?repo=${encodeURIComponent(name)}`);
    else setStep(1);
  };

  // A composed plan is never a fixture, so every failing readiness check blocks the start (the server re-checks too).
  const startBlock = blockers.length ? `Not ready to start: ${blockers.map((c) => c.label).join(", ")}. Finish these in Setup first.` : null;

  return (
    <div className="mx-auto max-w-[880px] px-5 py-8 sm:py-10">
      <h1 className="text-[26px] font-semibold tracking-[-0.02em]">Start a night shift</h1>
      <p className="mt-1.5 text-[14px] text-fg-2">Four short steps. Nothing runs until you approve the last one, and Noxx never pushes to GitHub.</p>

      <nav aria-label="Steps" className="mt-6">
        <ol className="grid grid-cols-4 gap-2">
          {WIZARD_STEPS.map((t, k) => (
            <li key={t}>
              <button type="button" onClick={() => goTo(k)} disabled={!canEnter[k]} aria-current={k === step ? "step" : undefined} className="group block w-full text-left disabled:cursor-not-allowed">
                <span className={`block h-[3px] rounded-full ${k < step ? "bg-accent" : k === step ? "bg-accent" : "bg-s3"}`} />
                <span className={`mt-2 flex items-center gap-1.5 text-[12.5px] ${k === step ? "text-fg" : canEnter[k] ? "text-fg-2 group-hover:text-fg" : "text-fg-3"}`}>
                  <span className="font-mono text-[11px]">{k < step ? <Check size={12} className="text-accent" aria-label="done" /> : k + 1}</span>
                  <span className="truncate">{t}</span>
                </span>
              </button>
            </li>
          ))}
        </ol>
      </nav>

      {blockers.length > 0 && step < 3 && (
        <p className="mt-6 rounded-lg border border-warn/40 bg-warn/[0.06] px-4 py-3 text-[13.5px] text-fg-2">
          You can plan a shift now, but {blockers.length === 1 ? "one setup check is" : `${blockers.length} setup checks are`} not passing yet ({blockers.map((c) => c.label).join(", ")}). <Link href="/live/setup" className="text-fg underline underline-offset-4">Open Setup</Link>
        </p>
      )}

      <section aria-labelledby="step-heading" className="mt-6 rounded-2xl border border-line bg-s1">
        <header className="border-b border-line px-6 py-5">
          <p className="font-mono text-[12px] text-fg-3">Step {step + 1} of {WIZARD_STEPS.length}</p>
          <h2 id="step-heading" className="mt-1 text-[20px] font-semibold tracking-[-0.015em]">
            {["Which repository should Noxx work on?", "What should Noxx work on tonight?", "Which model, and how far may it go?", "Review and start"][step]}
          </h2>
        </header>

        <div className="px-6 py-5">
          {step === 0 && (
            <div className="space-y-5">
              {!gh.ok ? (
                <div className="rounded-lg border border-warn/40 bg-warn/[0.06] px-4 py-3.5">
                  <p className="text-[14px] font-medium text-fg">Sign in to the GitHub CLI first</p>
                  <p className="mt-1 text-[13px] text-fg-2">Noxx reads repositories and issues through it, read-only. {gh.detail}</p>
                  <div className="mt-3 flex items-center gap-2 rounded-md border border-line bg-canvas px-3 py-2"><code className="flex-1 font-mono text-[13px]">gh auth login</code><CopyButton value="gh auth login" label="Copy command" /></div>
                  <button type="button" onClick={() => refresh(() => router.refresh())} className="mt-3 inline-flex h-8 items-center gap-2 rounded-md border border-line px-3 text-[13px] text-fg hover:bg-s2">{refreshing ? <Loader2 size={13} className="animate-spin" /> : <RotateCw size={13} />} Check again</button>
                </div>
              ) : (
                <>
                  {repos.length > 0 && (
                    <fieldset>
                      <legend className="text-[13px] text-fg-3">Connected repositories</legend>
                      <div role="radiogroup" aria-label="Connected repositories" className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                        {repos.map((r) => (
                          <button key={r.repo} type="button" role="radio" aria-checked={d.repo === r.repo} onClick={() => chooseRepo(r.repo)} className={`${card} ${d.repo === r.repo ? "border-accent/60 bg-accent/[0.07]" : "border-line hover:bg-s2"}`}>
                            <span className="block truncate font-mono text-[13.5px] text-fg">{r.repo}</span>
                            <span className="mt-0.5 block truncate text-[12.5px] text-fg-2">{r.description ?? "No description"}</span>
                            <span className="mt-1 block font-mono text-[11.5px] text-fg-3">{r.defaultBranch} @ {r.head.slice(0, 10)}</span>
                          </button>
                        ))}
                      </div>
                    </fieldset>
                  )}
                  <Connect token={token} first={repos.length === 0} onConnected={(name) => chooseRepo(name)} />
                </>
              )}
            </div>
          )}

          {step === 1 && repo && (
            <div className="space-y-5">
              <div role="radiogroup" aria-label="What to work on" className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {([["issues", "Chosen issues", "Work through specific issues now, then stop."], ["watch", "Watch a label", "Keep checking for new issues with a label, for the whole shift."]] as const).map(([v, t, b]) => (
                  <button key={v} type="button" role="radio" aria-checked={d.mode === v} onClick={() => set("mode", v)} className={`${card} ${d.mode === v ? "border-accent/60 bg-accent/[0.07]" : "border-line hover:bg-s2"}`}>
                    <span className="block text-[14px] font-medium text-fg">{t}</span>
                    <span className="mt-0.5 block text-[12.5px] text-fg-2">{b}</span>
                  </button>
                ))}
              </div>
              {d.mode === "issues" ? (
                issuesError ? (
                  <p role="alert" className="text-[13.5px] text-bad">{issuesError}</p>
                ) : (
                  <IssuePicker issues={issues ?? []} sel={d.sel} setSel={(v) => set("sel", v)} harnessDir={harnessDir} />
                )
              ) : (
                <div>
                  <label className="flex flex-col gap-1.5 text-[13px] text-fg-2">
                    Label to watch
                    <input value={d.label} onChange={(e) => set("label", e.target.value)} maxLength={50} className={`${field} w-60 font-mono`} />
                  </label>
                  <p className="mt-2 max-w-[600px] text-[13px] text-fg-3">Every 5 minutes, Noxx checks for open issues with this label. It works on those that come with a reproducer and records the others as not ready, with the reason.</p>
                </div>
              )}
            </div>
          )}

          {step === 2 && (
            <div className="space-y-6">
              <fieldset>
                <legend className="text-[14px] font-medium">Model</legend>
                <div className="mt-2 space-y-2">
                  {([
                    ["disabled", "No model", "Reproduce and verify only. Good for a first run: it proves each bug is real without attempting a fix."],
                    ["gemini", "Google Gemini, free tier", keys.gemini.present ? (keys.gemini.ownerOnly ? "Key in place. Free only while the key's project has no billing account linked." : `The key file ${keys.gemini.path} is readable by others. Run chmod 600 on it.`) : "No key yet. Add one in Setup (optional step)."],
                    ["openrouter", "OpenRouter, free models", keys.openrouter.present ? (keys.openrouter.ownerOnly ? "Key in place. Requests count against the free daily allowance." : `The key file ${keys.openrouter.path} is readable by others. Run chmod 600 on it.`) : "No key yet."],
                  ] as const).map(([v, t, b]) => {
                    const ready = keyReady(v);
                    return (
                      <label key={v} className={`flex items-start gap-3 ${card} ${d.provider === v ? "border-accent/60 bg-accent/[0.07]" : "border-line"} ${ready ? "cursor-pointer hover:bg-s2" : "cursor-not-allowed opacity-60"}`}>
                        <input type="radio" name="provider" value={v} disabled={!ready} checked={d.provider === v} onChange={() => set("provider", v)} className="mt-1 accent-[var(--accent)]" />
                        <span><span className="block text-[14px] text-fg">{t}</span><span className="block text-[12.5px] text-fg-2">{b}</span></span>
                      </label>
                    );
                  })}
                  {d.provider === "gemini" && (
                    <label className="flex items-start gap-2.5 rounded-lg border border-warn/40 bg-warn/[0.06] px-4 py-3 text-[13px] text-fg">
                      <input type="checkbox" checked={noBilling} onChange={(e) => setNoBilling(e.target.checked)} className="mt-0.5 accent-[var(--accent)]" />
                      I confirm the key&apos;s Google Cloud project has no billing account linked, so requests cannot be charged.
                    </label>
                  )}
                </div>
              </fieldset>

              <fieldset>
                <legend className="text-[14px] font-medium">How long may it run?</legend>
                <div role="radiogroup" aria-label="Maximum duration" className="mt-2 flex flex-wrap gap-2">
                  {HOURS.map((h) => (
                    <button key={h} type="button" role="radio" aria-checked={d.hours === h} onClick={() => set("hours", h)} className={`h-9 rounded-lg border px-3.5 text-[13.5px] ${d.hours === h ? "border-accent/60 bg-accent/[0.07] text-fg" : "border-line text-fg-2 hover:bg-s2"}`}>{h} h</button>
                  ))}
                </div>
              </fieldset>

              <div className="rounded-lg border border-line bg-canvas px-4 py-3">
                <p className="text-[12px] font-medium uppercase tracking-[0.08em] text-fg-3">The most this shift can spend</p>
                <p className="mt-1 text-[13.5px] text-fg">{spendingSummary(d.provider, d.maxRequests, d.sel.length, d.mode)}</p>
              </div>

              <details className="group/adv">
                <summary className="cursor-pointer text-[13px] text-fg-2 hover:text-fg">Advanced limits</summary>
                <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
                  {([
                    ["Model requests per issue", "maxRequests", 1, 20],
                    ["Repair attempts per issue", "attempts", 1, 3],
                    ["Minutes per attempt", "repairMinutes", 5, 60],
                  ] as const).map(([l, k, lo, hi]) => (
                    <label key={k} className="flex flex-col gap-1 text-[12.5px] text-fg-2">{l}
                      <input type="number" min={lo} max={hi} value={d[k]} onChange={(e) => { const n = Math.round(Number(e.target.value)); if (Number.isFinite(n)) set(k, Math.min(hi, Math.max(lo, n))); }} className={`${field} font-mono`} />
                      <span className="text-[11.5px] text-fg-3">{lo} to {hi}</span>
                    </label>
                  ))}
                </div>
              </details>
            </div>
          )}

          {step === 3 && (
            <div className="space-y-4">
              {busy && <p className="flex items-center gap-2 text-[13.5px] text-fg-2"><Loader2 size={14} className="animate-spin" /> Writing the plan and checking it with the runtime…</p>}
              {err && <p role="alert" className="text-[13.5px] text-bad">{err}</p>}
              {plan && !busy && (
                <>
                  <p className="text-[13.5px] text-fg-2">This is the plan exactly as Noxx&apos;s runtime read and validated it. It is saved, so it can be started later from New shift.</p>
                  <div className={`rounded-lg px-4 py-3 text-[13.5px] ${startBlock ? "border border-warn/40 bg-warn/[0.06] text-fg" : "border border-ok/30 bg-ok/[0.06] text-fg"}`}>
                    <p className="font-medium">{startBlock ? "Preflight: not ready" : "Preflight: every local check passed"}</p>
                    {startBlock && <p className="mt-0.5 text-fg-2">{startBlock} <Link href="/live/setup" className="text-fg underline underline-offset-4">Open Setup</Link></p>}
                  </div>
                  <PlanCard p={plan} token={token} disabledReason={startBlock} />
                </>
              )}
            </div>
          )}
        </div>

        <footer className="flex items-center gap-3 border-t border-line px-6 py-4">
          {step > 0 && <button type="button" onClick={() => goTo(step - 1)} className="inline-flex h-10 items-center gap-2 rounded-lg border border-line px-4 text-[14px] text-fg hover:bg-s2"><ArrowLeft size={15} aria-hidden /> Back</button>}
          <span className="ml-auto text-[12.5px] text-fg-3">{step === 0 && repo ? <span className="font-mono">{repo.repo}</span> : step === 1 && d.mode === "issues" ? `${d.sel.length} selected` : null}</span>
          {step < 3 && (
            <button type="button" onClick={() => goTo(step + 1)} disabled={!canEnter[step + 1]} className={primaryBtn}>
              {step === 2 ? "Review the plan" : "Continue"} <ArrowRight size={15} aria-hidden />
            </button>
          )}
        </footer>
      </section>
    </div>
  );
}

function IssuePicker({ issues, sel, setSel, harnessDir }: { issues: WizardIssue[]; sel: number[]; setSel: (v: number[]) => void; harnessDir: string | null }) {
  const ready = issues.filter((i) => i.eligible);
  const notReady = issues.filter((i) => !i.eligible);
  const toggle = (n: number, on: boolean) => setSel(on ? [...new Set([...sel, n])] : sel.filter((x) => x !== n));
  return (
    <div className="space-y-4">
      <div>
        <p className="text-[13px] text-fg-2"><span className="font-medium text-fg">Ready to work on ({ready.length})</span> · each comes with a failing test, so a fix can be proven.</p>
        {ready.length === 0 ? (
          <p className="mt-2 rounded-lg border border-line bg-canvas px-4 py-4 text-[13.5px] text-fg-3">None of the {issues.length} open issues has a reproducer yet. See below for how to add one, or choose another repository.</p>
        ) : (
          <ul className="mt-2 space-y-2">
            {ready.map((i) => (
              <li key={i.number}>
                <label className={`flex cursor-pointer items-start gap-3 ${card} ${sel.includes(i.number) ? "border-accent/60 bg-accent/[0.07]" : "border-line hover:bg-s2"}`}>
                  <input type="checkbox" checked={sel.includes(i.number)} onChange={(e) => toggle(i.number, e.target.checked)} aria-label={`Select issue #${i.number}`} className="mt-1 size-4 accent-[var(--accent)]" />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-baseline gap-2"><span className="font-mono text-[12px] text-fg-3">#{i.number}</span><span className="min-w-0 text-[14px] text-fg">{i.title}</span></span>
                    <span className="mt-0.5 block text-[12.5px] text-fg-2">Failing test: <span className="font-mono">{i.harness}</span></span>
                  </span>
                  <a href={i.url} target="_blank" rel="noreferrer noopener" aria-label={`Open issue #${i.number} on GitHub`} className="shrink-0 text-fg-3 hover:text-fg" onClick={(e) => e.stopPropagation()}><ExternalLink size={14} /></a>
                </label>
              </li>
            ))}
          </ul>
        )}
      </div>
      {notReady.length > 0 && (
        <details className="rounded-lg border border-line bg-canvas px-4 py-3">
          <summary className="cursor-pointer text-[13px] text-fg-2">{notReady.length} other open issue{notReady.length === 1 ? "" : "s"} need a reproducer first</summary>
          <p className="mt-2 text-[12.5px] text-fg-3">Noxx never writes the test that judges its own fix. To make an issue ready, write a test that fails because of the bug and describe it in <code className="font-mono">&lt;issue&gt;.json</code>{harnessDir ? <> in <code className="break-all font-mono">{harnessDir}</code></> : null}. See examples/harness/README.md.</p>
          <ul className="mt-2 max-h-[260px] divide-y divide-line/60 overflow-auto">
            {notReady.map((i) => (
              <li key={i.number} className="flex items-baseline gap-2 py-1.5 text-[13px]"><span className="font-mono text-[12px] text-fg-3">#{i.number}</span><span className="min-w-0 truncate text-fg-2">{i.title}</span></li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function Connect({ token, first, onConnected }: { token: string; first: boolean; onConnected: (repo: string) => void }) {
  const [v, setV] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const id = useId();
  return (
    <form
      onSubmit={async (e) => {
        e.preventDefault();
        if (busy || v.trim().length < 3) return;
        setBusy(true);
        setErr(null);
        const r = await post<{ ok: true; repo: { repo: string } }>(token, "connect", { repo: v.trim() });
        setBusy(false);
        if (r.ok) onConnected(r.repo.repo);
        else setErr(r.error);
      }}
    >
      <label htmlFor={id} className="text-[13px] text-fg-3">{first ? "Connect a public GitHub repository" : "Or connect another public repository"}</label>
      <div className="mt-2 flex flex-wrap gap-2">
        <input id={id} value={v} onChange={(e) => setV(e.target.value)} placeholder="owner/name or https://github.com/owner/name" spellCheck={false} autoComplete="off" className={`${field} min-w-0 flex-1 font-mono text-[13px]`} />
        <button type="submit" disabled={busy || v.trim().length < 3} className="inline-flex h-10 items-center gap-2 rounded-lg border border-line-strong px-4 text-[14px] text-fg hover:bg-s2 disabled:opacity-45">{busy ? <Loader2 size={14} className="animate-spin" /> : <GitBranch size={14} />} Connect</button>
      </div>
      {err && <p role="alert" className="mt-2 text-[13px] text-bad">{err}</p>}
      {first && (
        <p className="mt-3 text-[12.5px] text-fg-3">
          Trying Noxx for the first time?{" "}
          <button type="button" onClick={() => setV(SUGGESTED_REPO)} className="text-fg-2 underline decoration-line-strong underline-offset-4 hover:text-fg">Use {SUGGESTED_REPO}</button>: Noxx ships a ready failing test for its issue #161. Noxx only reads the repository.
        </p>
      )}
    </form>
  );
}
