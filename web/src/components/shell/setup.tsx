import { Database, FolderGit2, PlayCircle, ShieldCheck, SquareTerminal } from "lucide-react";
import Link from "next/link";
import type { SourceState } from "@/lib/server/runs";
import { Monogram } from "@/components/ui/brand";
import { CopyButton } from "@/components/ui/copy";

function Cmd({ children }: { children: string }) {
  return (
    <div className="mt-2 flex items-center gap-2 rounded-md border border-line bg-canvas py-1.5 pl-3 pr-1.5">
      <code className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap font-mono text-[12px] text-fg-2">{children}</code>
      <CopyButton value={children} label="Copy command" />
    </div>
  );
}

/** First launch, unconfigured, unavailable and empty states. Nothing here pretends to connect anything. */
export function RuntimeSetup({ state }: { state: SourceState }) {
  const status =
    !state.configured ? { tone: "text-fg-2", text: "No runtime configured", detail: "This frontend reads Noxx state directories from NOXX_RUNS_DIR. It is not set." }
    : !state.available ? { tone: "text-bad", text: "Runtime directory unavailable", detail: `${state.rootLabel} could not be opened (${state.error}).` }
    : { tone: "text-fg-2", text: "No runs yet", detail: `${state.rootLabel} has no state directory with an events.jsonl.` };
  return (
    <div className="mx-auto max-w-[880px] px-6 py-12">
      <div className="flex items-center gap-3">
        <Monogram size={36} />
        <div>
          <p className="label">First run</p>
          <h2 className="text-[22px] font-semibold tracking-[-0.01em]">Point Noxx at real execution evidence</h2>
        </div>
      </div>
      <div className="mt-6 rounded-lg border border-line bg-s1 p-4">
        <p className={`text-[14px] font-medium ${status.tone}`}>{status.text}</p>
        <p className="mt-0.5 text-[13px] text-fg-3">{status.detail}</p>
      </div>
      <ol className="mt-8 space-y-6">
        <li className="grid grid-cols-[32px_1fr] gap-3">
          <Database size={18} className="mt-0.5 text-fg-3" />
          <div>
            <h3 className="text-[14px] font-medium">1 · Locate the Noxx runtime</h3>
            <p className="mt-1 text-[13px] text-fg-2">Start the frontend with the directory that holds your night-shift state directories (one per run). Only that directory is read, and only the artifacts listed in docs/FRONTEND_HANDOFF.md.</p>
            <Cmd>NOXX_RUNS_DIR=/path/to/noxx/runs npm run dev</Cmd>
          </div>
        </li>
        <li className="grid grid-cols-[32px_1fr] gap-3">
          <FolderGit2 size={18} className="mt-0.5 text-fg-3" />
          <div>
            <h3 className="text-[14px] font-medium">2 · Choose a repository</h3>
            <p className="mt-1 text-[13px] text-fg-2">The repository, its baseline revision and the issues to work on come from the night-shift plan, not from this UI. There is no GitHub sign-in here; issue ingestion runs in the backend.</p>
          </div>
        </li>
        <li className="grid grid-cols-[32px_1fr] gap-3">
          <ShieldCheck size={18} className="mt-0.5 text-fg-3" />
          <div>
            <h3 className="text-[14px] font-medium">3 · Understand the execution policy</h3>
            <ul className="mt-1 list-disc space-y-1 pl-4 text-[13px] text-fg-2">
              <li>Tirion runs only inside disposable VMs. The host never executes agent output.</li>
              <li>A repair counts as fixed only when the locked reproducer and the existing tests pass on the exact candidate, and the Quality Gate is bound to it.</li>
              <li>An interrupted attempt is never replayed without a recorded human authorization.</li>
              <li>This frontend is read-only. It cannot start, cancel or authorize anything.</li>
            </ul>
          </div>
        </li>
        <li className="grid grid-cols-[32px_1fr] gap-3">
          <SquareTerminal size={18} className="mt-0.5 text-fg-3" />
          <div>
            <h3 className="text-[14px] font-medium">4 · Start a night shift, or view a recorded one</h3>
            <p className="mt-1 text-[13px] text-fg-2">Runs start from the CLI. They appear here as soon as their first event is written.</p>
            <Cmd>noxx night-shift run --plan plan.json --state-dir runs/2026-12-22-night</Cmd>
            <div className="mt-3 flex flex-wrap gap-2">
              <Link href="/demo" className="inline-flex h-8 items-center gap-2 rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink hover:brightness-110">
                <PlayCircle size={15} /> Open recorded evidence
              </Link>
              <span className="self-center text-[12px] text-fg-3">Four real recorded runs, clearly labelled as demo data.</span>
            </div>
          </div>
        </li>
      </ol>
    </div>
  );
}
