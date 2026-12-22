/**
 * The home page's two entry paths. A first-time visitor is offered the recorded demo first (it needs nothing) and the
 * honest next step towards their own workspace second. A returning user goes straight back to their latest run.
 */
export type HomeAction = { label: string; href: string; external?: boolean };
export type HomeVisitor =
  | { kind: "public" }
  | { kind: "returning"; latestHref: string }
  | { kind: "first-time"; canStart: boolean };

export function homeActions(v: HomeVisitor, demoHref: string, guideUrl: string): { primary: HomeAction; secondary: HomeAction; header: HomeAction } {
  const watch: HomeAction = { label: "Watch a recorded run", href: demoHref };
  switch (v.kind) {
    case "returning": {
      const open = { label: "Open workspace", href: v.latestHref };
      return { primary: open, secondary: watch, header: open };
    }
    case "public": {
      const guide = { label: "Run it on your Mac", href: guideUrl, external: true };
      return { primary: watch, secondary: guide, header: guide };
    }
    case "first-time": {
      // With execution control on, the workspace is ready: the next step is the first shift, not setup.
      const next = v.canStart ? { label: "Start your first shift", href: "/live/launch" } : { label: "Set up on your Mac", href: "/live" };
      return { primary: watch, secondary: next, header: next };
    }
  }
}

/** The four promises a newcomer needs before trusting Noxx with a repository. Each is enforced by the runtime. */
export const PROMISES = [
  { title: "Works while you're away", body: "Choose the GitHub issues. It reproduces each bug, attempts a repair and re-tests it, unattended." },
  { title: "Isolated", body: "Code it writes or runs executes only inside a disposable virtual machine, never directly on your Mac." },
  { title: "Independently verified", body: "A fix counts only when the original failing test passes on that exact change, in a fresh machine." },
  { title: "You publish", body: "Noxx never pushes, comments or opens pull requests. Every change waits for your review." },
] as const;
