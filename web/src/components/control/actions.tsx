"use client";

import { Ban, Loader2, Play, RotateCcw, ShieldCheck } from "lucide-react";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

type Result = { ok: true; run: string; message: string } | { ok: false; error: string };

/** Posts one execution-control action. Success is reported only from the server's answer, never assumed. */
async function post(token: string, action: string, body: Record<string, unknown>): Promise<Result> {
  try {
    const r = await fetch(`/api/control/${action}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-noxx-control": token },
      body: JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
    });
    const j = (await r.json().catch(() => null)) as Result | null;
    return j ?? { ok: false, error: `The workspace answered ${r.status} with no details.` };
  } catch {
    return { ok: false, error: "The workspace server did not answer. Nothing is confirmed; check the run's events before retrying." };
  }
}

function useAction(token: string) {
  const router = useRouter();
  const [busy, setBusy] = useState<string | null>(null);
  const [res, setRes] = useState<Result | null>(null);
  const go = async (action: string, body: Record<string, unknown>, after?: (r: Extract<Result, { ok: true }>) => void) => {
    if (busy) return;
    setBusy(action);
    setRes(null);
    const r = await post(token, action, body);
    setBusy(null);
    setRes(r);
    if (r.ok) {
      after?.(r);
      router.refresh();
    }
  };
  return { busy, res, go };
}

function Feedback({ res }: { res: Result | null }) {
  if (!res) return null;
  return (
    <p role={res.ok ? "status" : "alert"} className={`text-[12.5px] ${res.ok ? "text-fg-2" : "text-bad"}`}>
      {res.ok ? res.message : res.error}
    </p>
  );
}

const btn = "inline-flex h-8 items-center gap-1.5 rounded-md border px-3 text-[13px] transition-colors disabled:cursor-not-allowed disabled:opacity-50";

/** A reason is recorded in the run's sealed records, so it is asked for explicitly. */
function ReasonForm({ label, cta, danger, busy, onSubmit, onCancel }: { label: string; cta: string; danger?: boolean; busy: boolean; onSubmit: (reason: string) => void; onCancel: () => void }) {
  const [reason, setReason] = useState("");
  const id = useId();
  const valid = reason.trim().length >= 3 && reason.length <= 200;
  return (
    <form
      className="flex w-full flex-col gap-2 rounded-lg border border-line bg-s1 p-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid) onSubmit(reason.trim());
      }}
    >
      <label htmlFor={id} className="text-[12.5px] text-fg-2">{label}</label>
      <input id={id} autoFocus value={reason} maxLength={200} onChange={(e) => setReason(e.target.value)} onKeyDown={(e) => e.key === "Escape" && onCancel()} placeholder="Recorded with your operator name" className="h-8 rounded-md border border-line bg-canvas px-2.5 text-[13px] outline-none focus:border-line-strong" />
      <div className="flex gap-2">
        <button type="submit" disabled={!valid || busy} className={`${btn} ${danger ? "border-bad/50 text-bad hover:bg-bad/10" : "border-accent/60 bg-accent text-accent-ink hover:brightness-110"}`}>
          {busy && <Loader2 size={13} className="animate-spin" />} {cta}
        </button>
        <button type="button" onClick={onCancel} className={`${btn} border-line text-fg-2 hover:bg-s2`}>Back</button>
      </div>
    </form>
  );
}

export type RunControlProps = { token: string; run: string; running: boolean; canResume: boolean; replay: { issue: number; attempt: number } | null };

/** Operator actions for one live run. Rendered only when execution control is enabled for a loopback workspace. */
export function RunControls({ token, run, running, canResume, replay }: RunControlProps) {
  const { busy, res, go } = useAction(token);
  const [open, setOpen] = useState<"cancel" | "authorize" | null>(null);
  if (open === "cancel")
    return (
      <div className="flex w-full flex-col gap-2 md:w-[360px]">
        <ReasonForm label="Why cancel this run? The driver stops at its next safe point; nothing is rolled back." cta="Cancel run" danger busy={busy === "cancel"} onCancel={() => setOpen(null)} onSubmit={(reason) => go("cancel", { run, reason }, () => setOpen(null))} />
        <Feedback res={res} />
      </div>
    );
  if (open === "authorize" && replay)
    return (
      <div className="flex w-full flex-col gap-2 md:w-[380px]">
        <ReasonForm label={`Authorize a replay of repair attempt ${replay.attempt} for #${replay.issue}? Its provider requests are uncertain; this is recorded in the sealed run store.`} cta="Authorize replay" busy={busy === "authorize"} onCancel={() => setOpen(null)} onSubmit={(reason) => go("authorize", { run, issue: replay.issue, attempt: replay.attempt, reason }, () => setOpen(null))} />
        <Feedback res={res} />
      </div>
    );
  return (
    <div className="flex flex-col items-start gap-2 md:items-end">
      <div className="flex flex-wrap gap-2">
        {replay && !running && (
          <button type="button" onClick={() => setOpen("authorize")} className={`${btn} border-accent/60 bg-accent text-accent-ink hover:brightness-110`}>
            <ShieldCheck size={14} /> Authorize replay
          </button>
        )}
        {canResume && !running && (
          <button type="button" disabled={!!busy} onClick={() => go("resume", { run })} className={`${btn} border-line-strong text-fg hover:bg-s2`}>
            {busy === "resume" ? <Loader2 size={13} className="animate-spin" /> : <RotateCcw size={14} />} Resume run
          </button>
        )}
        {running && (
          <button type="button" onClick={() => setOpen("cancel")} className={`${btn} border-bad/40 text-bad hover:bg-bad/10`}>
            <Ban size={14} /> Cancel run
          </button>
        )}
      </div>
      <Feedback res={res} />
    </div>
  );
}

/** Start a run from one reviewed plan. The operator types the plan's queue id to confirm the limits shown above. */
export function LaunchForm({ token, plan, queueId, disabledReason }: { token: string; plan: string; queueId: string; disabledReason: string | null }) {
  const router = useRouter();
  const { busy, res, go } = useAction(token);
  const [confirm, setConfirm] = useState("");
  const id = useId();
  const ready = !disabledReason && confirm === queueId;
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) void go("start", { plan, confirm }, (r) => router.push(`/live/r/${encodeURIComponent(r.run)}`));
      }}
    >
      <label htmlFor={id} className="text-[12.5px] text-fg-2">
        Type <code className="font-mono text-fg">{queueId}</code> to approve these limits and start the run
      </label>
      <div className="flex flex-wrap gap-2">
        <input id={id} value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="off" spellCheck={false} disabled={!!disabledReason} className="h-9 min-w-0 flex-1 rounded-md border border-line bg-canvas px-2.5 font-mono text-[13px] outline-none focus:border-line-strong disabled:opacity-50" />
        <button type="submit" disabled={!ready || !!busy} className={`${btn} h-9 border-accent/60 bg-accent px-4 font-medium text-accent-ink hover:brightness-110`}>
          {busy ? <Loader2 size={14} className="animate-spin" /> : <Play size={14} />} Start run
        </button>
      </div>
      {disabledReason && <p className="text-[12.5px] text-fg-3">{disabledReason}</p>}
      <Feedback res={res} />
    </form>
  );
}
