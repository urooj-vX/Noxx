import { ChevronRight } from "lucide-react";
import type { RunListItem, RunView } from "@/lib/domain/model";
import { dur } from "@/lib/format";
import { InferenceTag, Kbd, RunStatusTag, SourceTag } from "@/components/ui/kit";
import { RunSelector } from "./run-selector";

export function TopBar({ run, runs, title }: { run: RunView; runs: RunListItem[]; title: string }) {
  return (
    <header className="app-chrome flex h-12 shrink-0 items-center gap-3 border-b border-line bg-canvas px-4">
      <nav aria-label="Breadcrumb" className="flex min-w-0 items-center gap-1.5 text-[13px]">
        <span className="hidden md:contents">
        <SourceTag source={run.source} />
        <ChevronRight size={14} className="shrink-0 text-fg-3" aria-hidden />
        </span>
        <span className="hidden lg:contents">
        {run.repo.url ? (
          <a href={run.repo.url} target="_blank" rel="noopener noreferrer" className="truncate text-fg-2 hover:text-fg">
            {run.repo.label}
          </a>
        ) : (
          <span className="truncate text-fg-2">{run.repo.label}</span>
        )}
        <ChevronRight size={14} className="shrink-0 text-fg-3" aria-hidden />
        </span>
        <span className="hidden min-w-0 sm:contents">
        <RunSelector source={run.source} current={run.id} runs={runs} />
        <ChevronRight size={14} className="shrink-0 text-fg-3" aria-hidden />
        </span>
        <h1 className="truncate font-medium text-fg">{title}</h1>
      </nav>
      <div className="ml-auto flex shrink-0 items-center gap-2">
        <RunStatusTag value={run.status} />
        <span className="hidden items-center gap-1.5 text-[12px] text-fg-3 xl:flex">
          <span className="label !text-[10.5px]">{run.mode}</span>
          <span className="font-mono tabular text-fg-2">{dur(run.durations.elapsedS)}</span>
        </span>
        <span className="hidden lg:inline-flex">
          <InferenceTag value={run.inference} />
        </span>
        <span aria-label="Command palette: Command K" className="hidden items-center gap-1 text-[12px] text-fg-3 md:flex">
          <Kbd>⌘</Kbd>
          <Kbd>K</Kbd>
        </span>
      </div>
    </header>
  );
}

export function PlainTopBar({ title, source, connected = true, children }: { title: string; source: "live" | "demo"; connected?: boolean; children?: React.ReactNode }) {
  return (
    <header className="app-chrome flex h-12 shrink-0 items-center gap-3 border-b border-line bg-canvas px-4">
      <SourceTag source={source} connected={connected} />
      <ChevronRight size={14} className="text-fg-3" aria-hidden />
      <h1 className="text-[13px] font-medium">{title}</h1>
      <div className="ml-auto flex items-center gap-2">{children}</div>
    </header>
  );
}
