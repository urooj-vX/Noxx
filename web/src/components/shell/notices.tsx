import { FileWarning, Film } from "lucide-react";
import type { RunView } from "@/lib/domain/model";

/** Demo mode is always labelled; integrity problems are never hidden. */
export function RunNotices({ run }: { run: RunView }) {
  return (
    <>
      {run.source === "demo" && (
        <div className="app-chrome flex items-center gap-2 border-b border-halt/25 bg-halt-dim/60 px-4 py-1.5 text-[12.5px] text-fg-2">
          <Film size={14} className="shrink-0 text-halt" />
          <span className="min-w-0 truncate">
            <span className="font-medium text-halt">Recorded evidence.</span> {(run.label ?? "A recorded Noxx run").replace(/\.?$/, ".")} Replayed from its exported artifacts, not running now.
          </span>
        </div>
      )}
      {run.integrity.problems.length > 0 && (
        <div role="alert" className="app-chrome border-b border-bad/30 bg-bad-dim px-4 py-2 text-[12.5px] text-bad">
          <div className="flex items-center gap-2 font-medium">
            <FileWarning size={14} /> {run.integrity.problems.length} evidence problem(s). Affected records are excluded from every claim.
          </div>
          <ul className="mt-1 space-y-0.5 font-mono text-[11.5px]">
            {run.integrity.problems.slice(0, 6).map((p) => (
              <li key={p.path + p.problem}>
                {p.path}: {p.problem}
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}
