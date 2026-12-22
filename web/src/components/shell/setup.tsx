import { ArrowRight, CircleAlert, PlayCircle } from "lucide-react";
import Link from "next/link";
import { CopyButton } from "@/components/ui/copy";
import { Details } from "@/components/ui/kit";
import type { WorkspaceMode } from "@/lib/server/mode";

export const WORKSPACE_URL = "http://127.0.0.1:4400/live/launch";

function Cmd({ children }: { children: string }) {
  return (
    <div className="mt-2 flex items-center gap-2 rounded-md border border-line bg-canvas py-1.5 pl-3 pr-1.5">
      <code tabIndex={0} className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap rounded-sm font-mono text-[12px] text-fg-2">{children}</code>
      <CopyButton value={children} label="Copy command" />
    </div>
  );
}

function Verify({ children }: { children: React.ReactNode }) {
  return (
    <p className="mt-2 text-[12.5px] text-fg-3">
      <span className="font-medium text-fg-2">Check: </span>
      {children}
    </p>
  );
}

export type SetupStatus = { title: string; body: React.ReactNode; next: number };

/** Why this page is showing, in the words of someone who has never seen Noxx, and which step to do next. */
export function statusFor(mode: WorkspaceMode, where: "workspace" | "launch", loopback: boolean): SetupStatus {
  switch (mode.kind) {
    case "disconnected":
      return mode.installed
        ? {
            title: "Noxx is installed, but this workspace isn't connected to it",
            body: (
              <>
                This server was started without the runtime (for example with <code className="font-mono">npm run dev</code>), so it can show recorded runs but none of your own. Stop it and start the workspace with <code className="font-mono">scripts/noxx-start</code> instead.
              </>
            ),
            next: 3,
          }
        : {
            title: "Noxx isn't installed in this folder yet",
            body: <>This page can show recorded runs, but there&apos;s no Noxx runtime next to it to run your own. The steps below take you from here to your first night shift.</>,
            next: 1,
          };
    case "unavailable":
      return {
        title: "Noxx can't open your runs folder",
        body: (
          <>
            <code className="break-all font-mono">{mode.rootLabel}</code> could not be opened ({mode.error}). Make sure it exists and belongs to you, then start the workspace again with <code className="font-mono">scripts/noxx-start</code>.
          </>
        ),
        next: 3,
      };
    case "viewer":
      return where === "launch"
        ? { title: "This workspace can watch runs, but not start them", body: <>It reads <code className="break-all font-mono">{mode.rootLabel}</code>, but Start and Cancel are off. Restart it with <code className="font-mono">scripts/noxx-start</code> to turn them on.</>, next: 3 }
        : { title: "Connected. No runs yet", body: <>Noxx is reading <code className="break-all font-mono">{mode.rootLabel}</code>, which has no runs yet. A run appears here as soon as it starts.</>, next: 3 };
    case "control":
      return loopback
        ? { title: "Your workspace is ready", body: <>Start your first night shift.</>, next: 6 }
        : { title: "Open the workspace on this Mac", body: <>Start and Cancel answer only at <code className="font-mono">127.0.0.1</code> or <code className="font-mono">localhost</code>, so no other website or device can drive them. Open <a className="underline underline-offset-4" href={WORKSPACE_URL}>{WORKSPACE_URL}</a>.</>, next: 3 };
    case "public":
      return { title: "This is the public, read-only site", body: <>It shows recorded runs only. Noxx itself runs on your own Mac.</>, next: 1 };
  }
}

export const SETUP_STEPS: { title: string; why: string; body: React.ReactNode }[] = [
  {
    title: "Check your Mac",
    why: "Noxx repairs code inside disposable virtual machines, which need an Apple-silicon Mac.",
    body: (
      <>
        <p className="mt-1 text-[13px] text-fg-2">You need Python 3.11 or later, Node.js 22.18 or later, git, and Apple&apos;s command-line tools.</p>
        <Cmd>uname -m; python3 --version; node --version; xcode-select -p</Cmd>
        <Verify>the first line says <code className="font-mono">arm64</code>, and the others print a version or a folder, not &ldquo;command not found&rdquo;. If the last one fails, run <code className="font-mono">xcode-select --install</code>.</Verify>
      </>
    ),
  },
  {
    title: "Install Noxx, once",
    why: "This installs the runtime into the Noxx folder and builds the disposable machine it works in. It needs no administrator password, and every download is checked against a pinned hash.",
    body: (
      <>
        <p className="mt-1 text-[13px] text-fg-2">From the Noxx folder (the one containing <code className="font-mono">web/</code>):</p>
        <Cmd>brew install gnupg && scripts/noxx-setup --vm</Cmd>
        <Verify>
          it ends with <code className="font-mono">Done. Start the workspace with: scripts/noxx-start</code>. It is safe to run again.
        </Verify>
      </>
    ),
  },
  {
    title: "Start your workspace",
    why: "This connects the workspace to your runs and turns on Start and Cancel. It listens on this Mac only.",
    body: (
      <>
        <Cmd>scripts/noxx-start</Cmd>
        <Verify>
          it prints <code className="font-mono">Noxx workspace: {WORKSPACE_URL}</code>. Open that address; it replaces this page.
        </Verify>
      </>
    ),
  },
  {
    title: "Let Noxx read your GitHub issues",
    why: "Noxx reads issues through the GitHub CLI. It never pushes, comments or opens pull requests.",
    body: (
      <>
        <Cmd>gh auth login</Cmd>
        <Verify>
          <code className="font-mono">gh auth status</code> says you are logged in.
        </Verify>
      </>
    ),
  },
  {
    title: "Optional: add a free model",
    why: "Without one, Noxx still reproduces and verifies each bug but doesn't attempt a repair. Use a Google Gemini free-tier key from a project with no billing account, so nothing can be charged.",
    body: (
      <>
        <p className="mt-1 text-[13px] text-fg-2">Run this, then paste the key and press Return. The key isn&apos;t shown on screen or saved in your shell history.</p>
        <Cmd>{"mkdir -p -m 700 ~/.noxx-secrets && (umask 077; read -rs K; printf '%s\\n' \"$K\" > ~/.noxx-secrets/gemini.key) && chmod 600 ~/.noxx-secrets/gemini.key"}</Cmd>
        <Verify>Google Gemini becomes selectable under Model when you start a shift.</Verify>
      </>
    ),
  },
];

const NEXT_IN_APP = [
  "Connect a public GitHub repository",
  "Pick issues that have a reproducing test, or watch a label",
  "Choose a model and a request budget",
  "Set how long Noxx may work",
  "Review what Noxx will and won't do, then approve",
];

/**
 * The local workspace when it can't show or start runs yet. It says why, in plain words, and gives the exact commands
 * of the supported setup (scripts/noxx-setup and scripts/noxx-start), each with a way to check it worked. Nothing here
 * pretends to connect or detect anything.
 */
export function WorkspaceSetup({ mode, where, loopback = true, demoHref = "/demo" }: { mode: WorkspaceMode; where: "workspace" | "launch"; loopback?: boolean; demoHref?: string }) {
  const s = statusFor(mode, where, loopback);
  return (
    <div className="mx-auto max-w-[820px] px-5 py-10">
      <p className="label">Your workspace</p>
      <h1 className="mt-1 text-[26px] font-semibold tracking-[-0.02em]">Set up Noxx on your Mac</h1>
      <p className="mt-2 max-w-[640px] text-[14.5px] text-fg-2">Noxx works through your GitHub issues while you&apos;re away. It reproduces each bug, repairs it in a disposable machine and proves the fix, then leaves you a report. Nothing is published unless you publish it.</p>

      <div role="status" className="mt-6 flex gap-3 rounded-lg border border-line bg-s1 p-4">
        <CircleAlert size={17} className="mt-0.5 shrink-0 text-fg-3" aria-hidden />
        <div className="min-w-0">
          <p className="text-[14px] font-medium text-fg">{s.title}</p>
          <p className="mt-0.5 text-[13px] text-fg-2">{s.body}</p>
        </div>
      </div>

      <Link href={demoHref} className="group mt-3 flex items-center gap-3 rounded-lg border border-line px-4 py-3 transition-colors hover:bg-s1">
        <PlayCircle size={17} className="shrink-0 text-accent" aria-hidden />
        <span className="min-w-0 flex-1 text-[13.5px]">
          <span className="font-medium text-fg">Just looking? Watch a recorded run.</span> <span className="text-fg-3">No setup and no keys. Nothing runs.</span>
        </span>
        <ArrowRight size={15} className="shrink-0 text-fg-3 transition-transform group-hover:translate-x-0.5 group-hover:text-fg" aria-hidden />
      </Link>

      <h2 className="mt-10 text-[16px] font-semibold">Setup, once per Mac</h2>
      <ol className="mt-4 space-y-3">
        {SETUP_STEPS.map((step, i) => {
          const n = i + 1;
          const current = n === s.next;
          return (
            <li key={step.title} aria-current={current ? "step" : undefined} className={`grid grid-cols-[28px_1fr] gap-3 rounded-lg border p-4 ${current ? "border-accent/50 bg-accent/[0.04]" : "border-line"}`}>
              <span aria-hidden className={`flex size-6 items-center justify-center rounded-full border font-mono text-[11.5px] ${current ? "border-accent text-accent" : "border-line-strong text-fg-3"}`}>{n}</span>
              <div className="min-w-0">
                <h3 className="text-[14px] font-medium">
                  <span className="sr-only">Step {n}: </span>
                  {step.title}
                  {current && <span className="ml-2 align-middle text-[11px] font-medium uppercase tracking-[0.08em] text-accent">Do this next</span>}
                </h3>
                <p className="mt-0.5 text-[13px] text-fg-3">{step.why}</p>
                {step.body}
              </div>
            </li>
          );
        })}
      </ol>

      <h2 className="mt-10 text-[16px] font-semibold">Then, in the workspace</h2>
      <ol className="mt-3 list-decimal space-y-1 pl-5 text-[13.5px] text-fg-2">
        {NEXT_IN_APP.map((t) => <li key={t}>{t}</li>)}
      </ol>
      <p className="mt-3 text-[13px] text-fg-3">By morning, the Morning Brief says what was fixed and proven, what was only reproduced, and what needs you.</p>

      <Details summary="For developers: what scripts/noxx-start configures" className="mt-10 border-t border-line pt-4">
        <ul className="list-disc space-y-1 pl-4 text-[12.5px] text-fg-3">
          <li><code className="font-mono">NOXX_CONTROL=1</code> turns on Start, Cancel and replay approval. They answer only on a loopback host.</li>
          <li><code className="font-mono">NOXX_RUNS_DIR</code> is where run state lives (default <code className="font-mono">~/.noxx-dev/runs</code>, owner-only).</li>
          <li><code className="font-mono">NOXX_PLANS_DIR</code> holds reviewed plans the browser may start (default <code className="font-mono">~/.noxx-dev/plans</code>).</li>
          <li>To watch existing runs with no controls: <code className="font-mono">NOXX_RUNS_DIR=~/.noxx-dev/runs npm run dev</code> in <code className="font-mono">web/</code>.</li>
          <li>Full guide and troubleshooting: <code className="font-mono">docs/GETTING_STARTED.md</code>. Threat model: <code className="font-mono">docs/CONTROL.md</code>.</li>
        </ul>
      </Details>
    </div>
  );
}
