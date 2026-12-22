/**
 * The landing page's two paths. Path A (see a real repair) needs nothing and is the same for everyone. Path B depends
 * on who is visiting: the public site points at the external guide, a Mac without a workspace at setup, a connected
 * workspace at the first shift, and a returning user straight back to their workspace.
 */
export type HomeAction = { label: string; href: string; external?: boolean };
export type HomeVisitor =
  | { kind: "public" }
  | { kind: "returning"; status: string }
  | { kind: "first-time"; canStart: boolean };

export type PathCard = { kicker: string; title: string; body: string; meta: string[]; cta: HomeAction };

export function homePaths(v: HomeVisitor, tourHref: string, guideUrl: string): { explore: PathCard; own: PathCard; header: HomeAction } {
  const explore: PathCard = {
    kicker: "A · Explore",
    title: "See a real repair, step by step",
    body: "A guided tour of one real night shift: the GitHub issue, the failing test, the AI-written fix and how Noxx proved it.",
    meta: ["Six short chapters", "No setup, account or key", "Recorded; nothing runs"],
    cta: { label: "Start the tour", href: tourHref },
  };
  switch (v.kind) {
    case "public": {
      const cta = { label: "Read the setup guide", href: guideUrl, external: true };
      return {
        explore,
        own: { kicker: "B · Use it", title: "Run Noxx on your repositories", body: "Noxx runs on your own Apple silicon Mac, against public GitHub repositories. This website only shows recorded runs.", meta: ["Apple silicon Mac", "One-time terminal setup", "Free model tiers only"], cta },
        header: { label: "Run it on your Mac", href: guideUrl, external: true },
      };
    }
    case "returning": {
      const cta = { label: "Open your workspace", href: "/live" };
      return { explore, own: { kicker: "B · Your workspace", title: "Welcome back", body: v.status, meta: [], cta }, header: { label: "Open workspace", href: "/live" } };
    }
    case "first-time": {
      // With execution control on, the workspace is ready: the next step is the first shift, not setup.
      if (v.canStart) {
        const cta = { label: "Start your first night shift", href: "/live/launch" };
        return { explore, own: { kicker: "B · Use it", title: "Your workspace is ready", body: "Choose a repository and the issues to work on, set the limits and approve. Noxx does the rest while you are away.", meta: ["Four short steps", "Nothing is pushed"], cta }, header: { label: "New shift", href: "/live/launch" } };
      }
      const cta = { label: "Set up Noxx on this Mac", href: "/live/setup" };
      return { explore, own: { kicker: "B · Use it", title: "Run Noxx on your repositories", body: "A guided setup checks this Mac step by step and tells you the one thing to do next.", meta: ["Apple silicon Mac", "One-time terminal setup", "Free model tiers only"], cta }, header: { label: "Set up", href: "/live/setup" } };
    }
  }
}

/** How a night shift works, with the promise each step keeps. Each promise is enforced by the runtime. */
export const SHIFT_STEPS = [
  { title: "You choose", body: "Pick the GitHub issues, each with a failing test. Noxx works through them while you are away." },
  { title: "Reproduce", body: "It runs the failing test on the original code first. No failure, no repair." },
  { title: "Repair, isolated", body: "An AI model proposes a fix inside a disposable virtual machine, never directly on your Mac." },
  { title: "Verify, independently", body: "The same test, the existing tests and a quality gate run again on that exact change." },
  { title: "You publish", body: "Noxx never pushes, comments or opens pull requests. You get a report and decide." },
] as const;
