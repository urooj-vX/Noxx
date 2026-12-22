"use client";

import { Command } from "cmdk";
import {
  Activity,
  BookOpen,
  Home,
  LayoutDashboard,
  ListChecks,
  PanelLeftClose,
  PanelLeftOpen,
  ClipboardCopy,
  ExternalLink,
  FileText,
  FolderGit2,
  History,
  Moon,
  Rows3,
  Search,
  Settings2,
  ShieldCheck,
  SquareTerminal,
  Sun,
  PlayCircle,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { SourceId } from "@/lib/domain/model";
import type { PaletteRun } from "@/lib/server/palette";
import { DESTS, href, issueHref, parsePath, type Dest } from "@/lib/nav";
import { Monogram } from "@/components/ui/brand";
import { applyTheme } from "@/lib/theme";
import { setSidebar, useSidebar } from "@/lib/sidebar";
import { Kbd } from "@/components/ui/kit";

const ICON: Record<Dest, typeof Activity> = {
  mission: Activity,
  queue: Rows3,
  replay: History,
  proof: ShieldCheck,
  brief: FileText,
  repositories: FolderGit2,
  settings: Settings2,
};

export function Workspace({ source, runs, publicSite = false, connected = true, children }: { source: SourceId; runs: PaletteRun[]; publicSite?: boolean; connected?: boolean; children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { run: pathRun, dest } = parsePath(pathname);
  const run = pathRun ?? runs[0]?.id ?? null;
  const [open, setOpen] = useState(false);
  const chord = useRef<number>(0);

  const go = useCallback((d: Dest) => router.push(href(source, d, run)), [router, source, run]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      const typing = !!t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((o) => !o);
        return;
      }
      if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "[") {
        setSidebar(document.documentElement.dataset.sidebar === "collapsed" ? "expanded" : "collapsed");
        return;
      }
      if (e.key === "g") {
        chord.current = Date.now();
        return;
      }
      if (Date.now() - chord.current < 900) {
        const d = DESTS.find((x) => x.key === e.key.toLowerCase());
        chord.current = 0;
        if (e.key.toLowerCase() === "h") {
          e.preventDefault();
          router.push("/");
          return;
        }
        if (d) {
          e.preventDefault();
          go(d.id);
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [go, router]);

  return (
    <div className="print-root flex h-dvh min-h-0 overflow-hidden bg-canvas">
      <nav aria-label="Workspace" className="sidebar app-chrome flex shrink-0 flex-col border-r border-line bg-canvas px-[10px] py-3">
        <Link href="/" aria-label="Noxx home" className="mb-5 flex h-10 items-center gap-2.5 rounded-md px-[6px]">
          <Monogram size={28} />
          <span className="sb-label text-[15px] font-semibold tracking-[-0.01em] text-fg">Noxx</span>
        </Link>
        <ul className="flex flex-1 flex-col gap-0.5">
          <NavItem href="/" label="Home" icon={Home} active={false} shortcut="G H" />
          {source === "live" ? (
            <>
              <NavItem href="/live" label="Overview" icon={LayoutDashboard} active={pathname === "/live"} />
              <NavItem href="/live/launch" label="New shift" icon={PlayCircle} active={pathname === "/live/launch"} />
              {!connected && <NavItem href="/live/setup" label="Setup" icon={ListChecks} active={pathname === "/live/setup"} />}
            </>
          ) : (
            <>
              <NavItem href="/demo" label="Recorded runs" icon={LayoutDashboard} active={pathname === "/demo"} />
              <NavItem href="/tour" label="Guided tour" icon={BookOpen} active={false} />
            </>
          )}
          <Group label={pathRun ? "This run" : run ? "Latest run" : "Runs"} />
          {RUN_DESTS.map((id) => {
            const d = DESTS.find((x) => x.id === id)!;
            return <NavItem key={d.id} href={!run ? `/${source}` : href(source, d.id, run)} label={d.label} icon={ICON[d.id]} active={!!pathRun && dest === d.id} disabled={!run} shortcut={`G ${d.key.toUpperCase()}`} />;
          })}
          <Group label="Evidence" />
          {EVIDENCE_DESTS.map((id) => {
            const d = DESTS.find((x) => x.id === id)!;
            return <NavItem key={d.id} href={!run ? `/${source}` : href(source, d.id, run)} label={d.label} icon={ICON[d.id]} active={!!pathRun && dest === d.id} disabled={!run} shortcut={`G ${d.key.toUpperCase()}`} />;
          })}
          <Group label="Manage" />
          {DESTS.filter((d) => !d.runScoped).map((d) => (
            <NavItem key={d.id} href={href(source, d.id, run)} label={d.label} icon={ICON[d.id]} active={dest === d.id && !pathRun && pathname !== `/${source}`} shortcut={`G ${d.key.toUpperCase()}`} />
          ))}
        </ul>
        <div className="flex flex-col gap-0.5 border-t border-line pt-2">
          <button type="button" onClick={() => setOpen(true)} aria-label="Search and commands" className="group relative flex h-9 items-center gap-3 rounded-md px-[11px] text-fg-3 hover:bg-s1 hover:text-fg">
            <Search size={17} strokeWidth={1.6} className="shrink-0" />
            <span className="sb-label flex flex-1 items-center justify-between text-[13px]">Search <span className="flex gap-0.5"><Kbd>⌘</Kbd><Kbd>K</Kbd></span></span>
            <Tip label="Search and commands" shortcut="⌘ K" />
          </button>
          <SidebarToggle />
          {(() => {
            const live = source === "live" && connected;
            const [tag, text, title] = live ? ["LIVE", "Live runtime", "Reading your Noxx runs"] : source === "live" ? ["OFF", "Not connected", "This workspace is not connected to a Noxx runtime"] : ["REC", "Recorded evidence", "Recorded evidence (demo mode)"];
            return (
              <span className={`mt-1 flex h-7 items-center gap-2 px-[11px] font-mono text-[10px] font-semibold tracking-[0.14em] ${live ? "text-accent" : "text-fg-3"}`} title={title}>
                <span aria-hidden className={`size-1.5 shrink-0 rounded-full ${live ? "bg-accent" : "border border-fg-3"}`} />
                {tag}
                <span className="sb-label font-sans text-[11.5px] font-normal tracking-normal text-fg-3">{text}</span>
              </span>
            );
          })()}
        </div>
      </nav>
      <div className="flex min-w-0 flex-1 flex-col">{children}</div>
      <Palette open={open} setOpen={setOpen} source={source} runs={runs} run={run} publicSite={publicSite} />
    </div>
  );
}

/** The run screens, grouped by intent: what happened (and the report), then the evidence behind it. */
const RUN_DESTS: Dest[] = ["mission", "brief", "queue"];
const EVIDENCE_DESTS: Dest[] = ["proof", "replay"];

function Group({ label }: { label: string }) {
  return (
    <>
      <li aria-hidden className="sb-label mb-1 mt-4 px-2.5 text-[11.5px] font-medium text-fg-3">{label}</li>
      <li aria-hidden className="sb-tip my-2 border-t border-line" />
    </>
  );
}

function Tip({ label, shortcut }: { label: string; shortcut?: string }) {
  return (
    <span aria-hidden className="sb-tip pointer-events-none absolute left-[calc(100%+10px)] z-50 items-center gap-2 whitespace-nowrap rounded-md border border-line bg-s2 px-2 py-1 text-[12px] text-fg opacity-0 shadow-lg transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
      {label}
      {shortcut && <span className="font-mono text-[11px] text-fg-3">{shortcut}</span>}
    </span>
  );
}

function NavItem({ href: to, label, icon: Icon, active, disabled = false, shortcut }: { href: string; label: string; icon: typeof Activity; active: boolean; disabled?: boolean; shortcut?: string }) {
  return (
    <li>
      <Link
        href={to}
        aria-label={label}
        aria-current={active ? "page" : undefined}
        aria-disabled={disabled || undefined}
        className={`group relative flex h-9 items-center gap-3 rounded-md px-[11px] transition-colors ${active ? "bg-s2 text-fg" : "text-fg-3 hover:bg-s1 hover:text-fg"} ${disabled ? "pointer-events-none opacity-40" : ""}`}
      >
        {active && <span aria-hidden className={`absolute -left-[10px] h-5 w-[2px] rounded-full bg-accent`} />}
        <Icon size={17} strokeWidth={1.6} className="shrink-0" />
        <span className="sb-label flex-1 truncate text-[13px]">{label}</span>
        {shortcut && <span className="sb-label font-mono text-[10.5px] text-fg-3 opacity-0 transition-opacity group-hover:opacity-100">{shortcut}</span>}
        <Tip label={label} shortcut={shortcut} />
      </Link>
    </li>
  );
}

function SidebarToggle() {
  const state = useSidebar();
  const collapsed = state === "collapsed";
  const Icon = collapsed ? PanelLeftOpen : PanelLeftClose;
  return (
    <button type="button" onClick={() => setSidebar(collapsed ? "expanded" : "collapsed")} aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"} aria-expanded={!collapsed} className="sb-toggle group relative flex h-9 items-center gap-3 rounded-md px-[11px] text-fg-3 hover:bg-s1 hover:text-fg">
      <Icon size={17} strokeWidth={1.6} className="shrink-0" />
      <span className="sb-label text-[13px]">Collapse</span>
      <Tip label={collapsed ? "Expand sidebar" : "Collapse sidebar"} shortcut="[" />
    </button>
  );
}

function Palette({ open, setOpen, source, runs, run, publicSite }: { open: boolean; setOpen: (v: boolean) => void; source: SourceId; runs: PaletteRun[]; run: string | null; publicSite: boolean }) {
  const router = useRouter();
  const current = useMemo(() => runs.find((r) => r.id === run) ?? null, [runs, run]);
  const [copied, setCopied] = useState<string | null>(null);
  const exec = (fn: () => void) => () => {
    fn();
    setOpen(false);
  };
  const nav = (to: string) => exec(() => router.push(to));
  const copy = (text: string, what: string) => async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(what);
      setTimeout(() => setCopied(null), 1400);
    } catch {
      /* clipboard unavailable */
    }
  };
  const theme = () => applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
  const item = "flex h-9 cursor-pointer items-center gap-3 rounded-md px-2.5 text-[13px] text-fg-2 data-[selected=true]:bg-s3 data-[selected=true]:text-fg data-[disabled=true]:cursor-default data-[disabled=true]:opacity-50";
  const group = "[&_[cmdk-group-heading]]:px-2.5 [&_[cmdk-group-heading]]:pb-1.5 [&_[cmdk-group-heading]]:pt-3 [&_[cmdk-group-heading]]:font-mono [&_[cmdk-group-heading]]:text-[11px] [&_[cmdk-group-heading]]:uppercase [&_[cmdk-group-heading]]:tracking-[0.06em] [&_[cmdk-group-heading]]:text-fg-3";

  return (
    <Command.Dialog
      open={open}
      onOpenChange={setOpen}
      label="Command palette"
      loop
      overlayClassName="fixed inset-0 z-50 bg-black/50 backdrop-blur-[2px]"
      contentClassName="fixed left-1/2 top-[14vh] z-50 w-[min(640px,calc(100vw-32px))] -translate-x-1/2 overflow-hidden rounded-xl border border-line-strong bg-s1 shadow-[0_24px_80px_-20px_rgba(0,0,0,0.8)] outline-none"
    >
      <div className="flex items-center gap-3 border-b border-line px-4">
        <Search size={16} className="text-fg-3" />
        <Command.Input placeholder="Search issues, runs, evidence and commands…" className="h-12 flex-1 bg-transparent text-[14px] text-fg outline-none placeholder:text-fg-3 focus-visible:outline-none" />
        {copied ? <span className="text-[12px] text-ok">Copied {copied}</span> : <Kbd>esc</Kbd>}
      </div>
      <Command.List className="max-h-[min(460px,60vh)] overflow-y-auto p-2">
        <Command.Empty className="px-3 py-8 text-center text-[13px] text-fg-3">No matching issue, run or command.</Command.Empty>

        {current && (
          <Command.Group heading={`Issues in ${current.id}`} className={group}>
            {current.issues.map((i) => (
              <Command.Item key={`i${i.id}`} value={`issue ${i.id} ${i.title ?? ""} investigate`} onSelect={nav(issueHref(source, current.id, i.id))} className={item}>
                <span className="w-10 font-mono text-fg-3">#{i.id}</span>
                <span className="truncate">{i.title ?? "Untitled issue"}</span>
                <span className="ml-auto text-[12px] text-fg-3">Investigate</span>
              </Command.Item>
            ))}
            {current.issues.filter((i) => i.hasProof).map((i) => (
              <Command.Item key={`p${i.id}`} value={`proof evidence ${i.id} ${i.title ?? ""}`} onSelect={nav(href(source, "proof", current.id, i.id))} className={item}>
                <ShieldCheck size={15} className="text-fg-3" />
                <span className="truncate">View evidence for #{i.id}</span>
                <span className="ml-auto text-[12px] text-fg-3">Proof Engine</span>
              </Command.Item>
            ))}
            {current.issues.filter((i) => i.url).map((i) => (
              <Command.Item key={`g${i.id}`} value={`github open original ${i.id}`} onSelect={exec(() => window.open(i.url!, "_blank", "noopener,noreferrer"))} className={item}>
                <ExternalLink size={15} className="text-fg-3" />
                <span>Open original GitHub issue #{i.id}</span>
              </Command.Item>
            ))}
          </Command.Group>
        )}

        <Command.Group heading="Navigate" className={group}>
          {DESTS.map((d) => (
            <Command.Item key={d.id} value={`go ${d.label}`} disabled={d.runScoped && !run} onSelect={nav(href(source, d.id, run))} className={item}>
              <span className="w-10 font-mono text-[11px] text-fg-3">G {d.key.toUpperCase()}</span>
              <span>{d.label}</span>
            </Command.Item>
          ))}
          <Command.Item value="inspect stage checkpoint triage reproduce repair verify" disabled={!run} onSelect={nav(run ? `${href(source, "mission", run)}?stage=verify` : "/")} className={item}>
            <span className="w-10" />
            <span>Inspect execution stages</span>
          </Command.Item>
        </Command.Group>

        <Command.Group heading="Runs" className={group}>
          {runs.map((r) => (
            <Command.Item key={r.id} value={`run ${r.id} ${r.repoLabel} ${r.label ?? ""}`} onSelect={nav(href(source, "mission", r.id))} className={item}>
              <span className="w-10 font-mono text-[11px] text-fg-3">RUN</span>
              <span className="truncate font-mono text-[12.5px]">{r.id}</span>
              <span className="ml-auto truncate text-[12px] text-fg-3">{r.repoLabel}</span>
            </Command.Item>
          ))}
          {runs.flatMap((r) =>
            r.id === run ? [] : r.issues.map((i) => (
              <Command.Item key={`${r.id}-${i.id}`} value={`issue ${i.id} ${i.title ?? ""} ${r.id}`} onSelect={nav(issueHref(source, r.id, i.id))} className={item}>
                <span className="w-10 font-mono text-fg-3">#{i.id}</span>
                <span className="truncate">{i.title ?? "Untitled issue"}</span>
                <span className="ml-auto truncate font-mono text-[11px] text-fg-3">{r.id}</span>
              </Command.Item>
            )),
          )}
        </Command.Group>

        <Command.Group heading="Actions" className={group}>
          {run && (
            <Command.Item value="copy run identifier" onSelect={copy(run, "run id")} className={item}>
              <ClipboardCopy size={15} className="text-fg-3" />
              <span>Copy run identifier</span>
              <span className="ml-auto truncate font-mono text-[11px] text-fg-3">{run}</span>
            </Command.Item>
          )}
          {run && (
            <Command.Item value="open latest morning brief report" onSelect={nav(href(source, "brief", run))} className={item}>
              <FileText size={15} className="text-fg-3" />
              <span>Open the Morning Brief</span>
            </Command.Item>
          )}
          <Command.Item value="toggle theme light dark" onSelect={exec(theme)} className={item}>
            <Sun size={15} className="hidden text-fg-3 [[data-theme=dark]_&]:block" />
            <Moon size={15} className="hidden text-fg-3 [[data-theme=light]_&]:block" />
            <span>Toggle light / dark theme</span>
          </Command.Item>
          {!publicSite && (
            <Command.Item value={`switch source ${source === "live" ? "demo recorded evidence" : "live runtime"}`} onSelect={nav(source === "live" ? "/demo" : "/live")} className={item}>
            <span className={`size-2 rounded-full ${source === "live" ? "bg-halt" : "bg-accent"}`} />
            <span>{source === "live" ? "Open recorded evidence (demo mode)" : "Open live runtime"}</span>
          </Command.Item>
          )}
        </Command.Group>

        <Command.Group heading="Execution controls — run in your terminal" className={group}>
          {[
            ["Start a night shift", "noxx night-shift run --plan <plan.json> --state-dir <state>"],
            ["Cancel the running night shift", "noxx night-shift cancel --state-dir <state> --by <you> --reason \"<why>\""],
            ["Authorize a replay", "noxx night-shift authorize-replay --state-dir <state> --issue <n> --attempt <k> --by <you> --reason \"<why>\""],
          ].map(([label, cmd]) => (
            <Command.Item key={label} value={`cli ${label}`} onSelect={copy(cmd!, "command")} className={item}>
              <SquareTerminal size={15} className="text-fg-3" />
              <span>{label}</span>
              <span className="ml-auto text-[12px] text-fg-3">Copy CLI · not run from here</span>
            </Command.Item>
          ))}
        </Command.Group>
      </Command.List>
      <div className="flex items-center gap-3 border-t border-line px-4 py-2 text-[11.5px] text-fg-3">
        <span className="flex items-center gap-1"><Kbd>↑</Kbd><Kbd>↓</Kbd> move</span>
        <span className="flex items-center gap-1"><Kbd>↵</Kbd> open</span>
        <span className="ml-auto">Read-only. Nothing here changes a run.</span>
      </div>
    </Command.Dialog>
  );
}
