"use client";

import { ExternalLink, GitBranch, Loader2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";
import { PlanCard } from "@/components/control/plan-card";
import type { PlanResult } from "@/lib/server/control";

async function post<T>(token: string, action: string, body: unknown): Promise<T | { ok: false; error: string }> {
  try {
    const r = await fetch(`/api/control/${action}`, { method: "POST", headers: { "content-type": "application/json", "x-noxx-control": token }, body: JSON.stringify(body), cache: "no-store" });
    return ((await r.json().catch(() => null)) as T | null) ?? { ok: false, error: `The workspace answered ${r.status}.` };
  } catch {
    return { ok: false, error: "The workspace server did not answer." };
  }
}

const field = "h-9 rounded-md border border-line bg-canvas px-2.5 text-[13px] outline-none focus:border-line-strong";
const primary = "inline-flex h-9 items-center gap-2 rounded-md bg-accent px-4 text-[13.5px] font-medium text-accent-ink hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50";

/** Step: connect a public GitHub repository. GitHub is read by the workspace server through gh; nothing is written to GitHub. */
export function ConnectRepo({ token }: { token: string }) {
  const router = useRouter();
  const [v, setV] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const id = useId();
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={async (e) => {
        e.preventDefault();
        if (busy || v.trim().length < 3) return;
        setBusy(true);
        setErr(null);
        const r = await post<{ ok: true; repo: { repo: string } }>(token, "connect", { repo: v.trim() });
        setBusy(false);
        if (r.ok) router.push(`/live/launch?repo=${encodeURIComponent(r.repo.repo)}`);
        else setErr(r.error);
      }}
    >
      <label htmlFor={id} className="text-[13px] text-fg-2">Public GitHub repository</label>
      <div className="flex flex-wrap gap-2">
        <input id={id} value={v} onChange={(e) => setV(e.target.value)} placeholder="https://github.com/owner/name" spellCheck={false} autoComplete="off" className={`${field} min-w-0 flex-1 font-mono`} />
        <button type="submit" disabled={busy || v.trim().length < 3} className={primary}>{busy ? <Loader2 size={14} className="animate-spin" /> : <GitBranch size={14} />} Connect</button>
      </div>
      {err && <p role="alert" className="text-[12.5px] text-bad">{err}</p>}
    </form>
  );
}

export type IssueRowView = { number: number; title: string; labels: string[]; url: string; eligible: boolean; reason: string; harness: string | null };
type Keys = Record<"openrouter" | "gemini", { present: boolean; ownerOnly: boolean; path: string }>;

/** Step: choose what Noxx works on tonight, and within which limits; then review the plan the backend validated. */
export function ShiftForm({ token, repo, head, issues, keys, harnessDir, blocking }: { token: string; repo: string; head: string; issues: IssueRowView[]; keys: Keys; harnessDir: string; blocking: string | null }) {
  const eligible = issues.filter((i) => i.eligible);
  const [mode, setMode] = useState<"issues" | "watch">("issues");
  const [sel, setSel] = useState<number[]>(eligible.length === 1 ? [eligible[0]!.number] : []);
  const [label, setLabel] = useState("noxx");
  const [hours, setHours] = useState(6);
  const [provider, setProvider] = useState<"disabled" | "openrouter" | "gemini">("disabled");
  const [noBilling, setNoBilling] = useState(false);
  const [maxRequests, setMaxRequests] = useState(20);
  const [attempts, setAttempts] = useState(1);
  const [repairMinutes, setRepairMinutes] = useState(20);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [plan, setPlan] = useState<PlanResult | null>(null);
  const providerOk = provider === "disabled" || (keys[provider].present && keys[provider].ownerOnly && (provider !== "gemini" || noBilling));
  const canReview = !busy && providerOk && (mode === "issues" ? sel.length > 0 : /^[A-Za-z0-9 ._:/-]{1,50}$/.test(label));

  if (plan)
    return (
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-[15px] font-medium">Review and approve</h3>
          <button type="button" onClick={() => setPlan(null)} className="text-[12.5px] text-fg-2 underline underline-offset-4 hover:text-fg">Change settings</button>
        </div>
        <p className="text-[13px] text-fg-3">This is the plan exactly as Noxx’s runtime read and validated it. It is saved in the plans directory, so it can be started again or resumed later.</p>
        <PlanCard p={plan} token={token} disabledReason={blocking} />
      </div>
    );

  const num = (v: string, set: (n: number) => void, lo: number, hi: number) => {
    const n = Math.round(Number(v));
    if (Number.isFinite(n)) set(Math.min(hi, Math.max(lo, n)));
  };
  return (
    <form
      className="space-y-6"
      onSubmit={async (e) => {
        e.preventDefault();
        if (!canReview) return;
        setBusy(true);
        setErr(null);
        const r = await post<{ ok: true; plan: PlanResult }>(token, "compose", { repo, mode, issues: mode === "issues" ? sel : [], ...(mode === "watch" ? { label } : {}), hours, provider, ...(provider === "gemini" ? { geminiNoBilling: noBilling } : {}), maxRequests, attempts, repairMinutes });
        setBusy(false);
        if (r.ok) setPlan(r.plan);
        else setErr(r.error);
      }}
    >
      <fieldset className="min-w-0">
        <legend className="text-[15px] font-medium">What should Noxx work on?</legend>
        <div role="radiogroup" aria-label="Execution mode" className="mt-2 flex flex-wrap gap-2">
          {([["issues", "Selected issues"], ["watch", "Watch a label"]] as const).map(([v, l]) => (
            <button key={v} type="button" role="radio" aria-checked={mode === v} onClick={() => setMode(v)} className={`h-8 rounded-md border px-3 text-[13px] ${mode === v ? "border-accent/60 bg-accent/10 text-fg" : "border-line text-fg-2 hover:bg-s2"}`}>{l}</button>
          ))}
        </div>
        {mode === "issues" ? (
          <div className="mt-3">
            <p className="text-[12.5px] text-fg-3">{eligible.length} of {issues.length} open issues are eligible. An issue is eligible when a reproducer harness (a failing test for it) has been supplied.</p>
            <ul className="mt-2 divide-y divide-line/60 overflow-hidden rounded-lg border border-line">
              {issues.length === 0 && <li className="px-3 py-6 text-center text-[13px] text-fg-3">No open issues.</li>}
              {issues.map((i) => (
                <li key={i.number} className={`flex items-start gap-3 px-3 py-2.5 ${i.eligible ? "" : "opacity-80"}`}>
                  <input type="checkbox" aria-label={`Select issue #${i.number}`} disabled={!i.eligible} checked={sel.includes(i.number)} onChange={(e) => setSel((s) => (e.target.checked ? [...s, i.number] : s.filter((x) => x !== i.number)))} className="mt-1 size-4 accent-[var(--accent)] disabled:cursor-not-allowed" />
                  <span className="min-w-0 flex-1">
                    <span className="flex min-w-0 items-baseline gap-2">
                      <span className="shrink-0 font-mono text-[12px] text-fg-3">#{i.number}</span>
                      <span className="min-w-0 truncate text-[13.5px] text-fg" title={i.title}>{i.title}</span>
                      <a href={i.url} target="_blank" rel="noreferrer noopener" aria-label={`Open issue #${i.number} on GitHub`} className="ml-auto shrink-0 text-fg-3 hover:text-fg"><ExternalLink size={13} /></a>
                    </span>
                    <span className={`mt-0.5 block text-[12px] ${i.eligible ? "text-fg-2" : "text-fg-3"}`}>{i.eligible ? "Eligible. " : "Not eligible. "}{i.reason}</span>
                  </span>
                </li>
              ))}
            </ul>
            {issues.some((i) => !i.eligible) && (
              <details className="mt-2 text-[12.5px] text-fg-3">
                <summary className="cursor-pointer text-fg-2">How to make an issue eligible</summary>
                <p className="mt-1.5">Write a test that fails because of the bug, then add <code className="font-mono">&lt;issue&gt;.json</code> describing it (reproducer path, test command, and the files to add) to <code className="break-all font-mono">{harnessDir}</code>. See <code className="font-mono">examples/harness/README.md</code>. Noxx runs that test on the original code first; if it does not fail, nothing is repaired.</p>
              </details>
            )}
          </div>
        ) : (
          <div className="mt-3 flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 text-[12.5px] text-fg-2">Label
              <input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={50} className={`${field} w-48 font-mono`} />
            </label>
            <p className="max-w-[420px] text-[12.5px] text-fg-3">Noxx polls GitHub every 5 minutes for open issues with this label and works on those that have a harness in <code className="break-all font-mono">{harnessDir}</code>. Others are recorded as not eligible, with the reason.</p>
          </div>
        )}
      </fieldset>

      <fieldset className="min-w-0">
        <legend className="text-[15px] font-medium">Model</legend>
        <div className="mt-2 space-y-1.5">
          {([
            ["disabled", "No model", "Reproduce and verify only. No repair is attempted and no provider is called."],
            ["openrouter", "OpenRouter free model", keys.openrouter.present ? (keys.openrouter.ownerOnly ? "Key file present and owner-only. Real inference: requests are counted against the free daily quota." : `Key file ${keys.openrouter.path} must be owner-only (chmod 600).`) : `No key file at ${keys.openrouter.path}.`],
            ["gemini", "Google Gemini free tier", keys.gemini.present ? (keys.gemini.ownerOnly ? "Key file present. Free only while the key's project has no billing linked." : `Key file ${keys.gemini.path} must be owner-only.`) : `No key file at ${keys.gemini.path}.`],
          ] as const).map(([v, l, d]) => {
            const ready = v === "disabled" || (keys[v].present && keys[v].ownerOnly);
            return (
              <label key={v} className={`flex items-start gap-2.5 rounded-md border px-3 py-2 ${provider === v ? "border-accent/50 bg-accent/5" : "border-line"} ${ready ? "cursor-pointer" : "cursor-not-allowed opacity-70"}`}>
                <input type="radio" name="provider" value={v} disabled={!ready} checked={provider === v} onChange={() => setProvider(v)} className="mt-1 accent-[var(--accent)]" />
                <span><span className="block text-[13.5px] text-fg">{l}</span><span className="block text-[12px] text-fg-3">{d}</span></span>
              </label>
            );
          })}
          {provider === "gemini" && (
            <label className="flex items-center gap-2 pl-1 text-[12.5px] text-fg-2">
              <input type="checkbox" checked={noBilling} onChange={(e) => setNoBilling(e.target.checked)} className="accent-[var(--accent)]" />
              I confirm the key’s Google Cloud project has no billing account linked.
            </label>
          )}
        </div>
      </fieldset>

      <fieldset className="min-w-0">
        <legend className="text-[15px] font-medium">Limits</legend>
        <div className="mt-2 grid grid-cols-2 gap-3 sm:grid-cols-4">
          {([
            ["Run for at most (h)", hours, setHours, 1, 12],
            ["Requests per issue", maxRequests, setMaxRequests, 1, 20],
            ["Repair attempts", attempts, setAttempts, 1, 3],
            ["Minutes per attempt", repairMinutes, setRepairMinutes, 5, 60],
          ] as const).map(([l, v, set, lo, hi]) => (
            <label key={l} className="flex flex-col gap-1 text-[12.5px] text-fg-2">{l}
              <input type="number" min={lo} max={hi} value={v} onChange={(e) => num(e.target.value, set, lo, hi)} className={`${field} font-mono`} />
            </label>
          ))}
        </div>
        <p className="mt-2 text-[12px] text-fg-3">Pinned to <span className="font-mono">{head.slice(0, 10)}</span> on the default branch. Noxx never pushes, opens a pull request or comments on GitHub; candidate changes stay local until you choose to publish them.</p>
      </fieldset>

      {err && <p role="alert" className="text-[12.5px] text-bad">{err}</p>}
      <button type="submit" disabled={!canReview} className={primary}>{busy && <Loader2 size={14} className="animate-spin" />} Review plan</button>
    </form>
  );
}
