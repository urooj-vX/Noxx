# First-time experience: audit and changes (Phase 13)

This document records what a newcomer met before this phase, what changed, how it was checked, and what remains.
All checks ran in an extension-free Chromium against the production build of `web/`.

## Audit (before)

**The dead end.** "Open workspace" on the home page went to `/live`. Without runs or execution control, `/live`
showed "No runtime configured. This frontend reads Noxx state directories from NOXX_RUNS_DIR. It is not set",
with the placeholder command `NOXX_RUNS_DIR=/path/to/noxx/runs npm run dev`.

The cause was a mix of configuration and an unexplained mode, not a routing bug:
- `npm run dev`, the obvious command, starts the site without the runtime. Only `scripts/noxx-start` sets
  `NOXX_CONTROL`, `NOXX_RUNS_DIR` and `NOXX_PLANS_DIR`.
- The page never said which mode it was in, or that `scripts/noxx-start` was the way in.
- Its copy was stale. It said "This frontend is read-only. It cannot start, cancel or authorize anything",
  which stopped being true when execution control arrived.
- `/live/launch` with control off said only "Execution control is off. Start the workspace with NOXX_CONTROL=1".

**Other findings**

| Finding | Who it hurts |
|---|---|
| The top bar showed a green **Live** badge, and the sidebar "LIVE · Live runtime", when nothing was connected | Everyone. It reads as a working runtime |
| Home said only "From GitHub issues to verified fixes". Nothing said it works unattended, runs isolated, verifies independently, or never publishes | A judge, a beginner |
| The primary call to action for a first-timer led to the dead end. The no-setup demo was secondary | A judge, a beginner |
| The footer said "Read-only interface. Runs are started from the CLI" (stale) | Everyone |
| Issue Queue and Morning Brief had no explanation of what the screen is for | A beginner |
| Events read "Driver started", "Workflow dispatched to Omega", "Queue sealed", "Blocked: needs operator", "restricted provider broker" | A beginner, a judge |
| No error page: a failed read showed Next's bare error screen | Everyone |
| axe-core (WCAG 2.1 AA): scrollable command output could not be reached by keyboard; one count at 4.44:1 contrast | Keyboard and low-vision users |

**Not a problem:** hydration. No hydration warning appeared on any page, at any of three widths, in a clean
browser. The one React warning, "Encountered a script tag", appears only under `next dev` on a not-found page.
It does not appear in the production build, so the theme script was left as is. Replacing it with
`next/script` stopped the saved theme from applying before first paint.

## Journey (after)

1. **Home**
   - What Noxx does, in one sentence.
   - Four promises: works while you're away, isolated, independently verified, you publish.
   - Two paths, all above the fold at 1440×900 and at 390×844:
     - **Watch a recorded run**: no setup, account or key.
     - **Set up on your Mac**: becomes **Start your first shift** when control is already on.
   - A returning user gets **Open workspace** and their latest run instead.
   - The public site offers the recording and the external setup guide, never the workspace.
2. **Recorded path:** the run opens with the recorded-evidence labels it already had. Each run screen now has an
   "About this screen" line: what it shows, why it matters, and a link to the next screen.
3. **Setup path:** `/live`, and `/live/launch` while control is off, show **Set up Noxx on your Mac**.
   - A status box says, in plain words, why the page is showing. It distinguishes: not installed; installed but
     started without the runtime; runs folder unreadable; watch-only; wrong host.
   - Five steps follow, each with why it's needed, a copyable command and how to check it worked.
   - The next step is highlighted from a local check of this checkout's own `.venv` and Omega build. That check
     reads two files and nothing else.
   - With control on, `/live/launch` is the existing guided New-shift flow, unchanged: repository, issues or a
     watched label, model, limits (duration, requests, attempts), then review and approve.
4. **Returning users:** `/live` still opens their latest run directly. Setup is never shown again once a run
   exists.

## Validation

- **Unit and behavioural tests.** 207 pass (187 before the phase), including:
  - the five workspace modes;
  - the home paths for first-time, returning and public visitors;
  - each setup status and its highlighted step;
  - that every step has a reason, a copy button and a check;
  - that the key-saving command never echoes the key and writes owner-only;
  - that the error page never shows the error message;
  - that the screen-guide copy stays short and free of internal names.
- **Coverage, type check and lint.** Line coverage is about 90%, up from 89.5%. `tsc` and `eslint` report no
  errors.
- **Browser, production build.** No console errors, hydration warnings or horizontal overflow on home, `/live`,
  `/live/launch`, `/demo`, or the five run screens, at 1440, 820 and 390 px.
  - Unknown runs return HTTP 404.
  - A loading boundary was tried and removed, because it turned that 404 into a 200.
- **Scripted first-time walkthrough.** Keyboard only: Tab to **Watch a recorded run**, then Enter, opens the
  recorded run, and its guide link leads to the Morning Brief. Clicking **Set up on your Mac** opens the setup
  page with step 1 highlighted; its copy button copies exactly the shown command. Every stop in the tab order
  has a visible focus ring.
- **Accessibility.** axe-core (WCAG 2.0/2.1 A and AA) finds no violations on home, `/live`, `/demo`, Mission
  Control, Morning Brief or the Proof Engine.
- **Public mode** (`NOXX_PUBLIC=1`): unchanged.
  - `/live`, `/live/launch`, `/api/control/*` and `/api/live/*` return 404.
  - A foreign host gets 421.
  - No page links to `/live`, and no local path appears.

## Limitations

- **Not tested with people.** No usability session with real newcomers was run. "Understood in 60 seconds" is a
  design target, checked only by the scripted walkthrough: what is above the fold, and how many steps lead to a
  valid action.
- **The real control flow wasn't driven in a browser in this phase.** Reading the live plans, repositories and
  harness directories would have touched the runtime state of a run in progress. The control-off and non-loopback
  cases were exercised in the browser. The control-on flow is covered by the existing mocked tests
  (`control-actions`, `shift-onboarding`), not in a browser.
- **Setup still needs a terminal.** There is no installer, and the time `scripts/noxx-setup --vm` takes was not
  measured here.
- **Not reviewed:** the Settings and Repositories pages. Internal names remain by design in the full event log
  and the technical details panels.
- **Two `h1` elements on workspace pages.** Each has the top-bar title and the page heading. This predates this
  phase.

## Preview locally

```bash
cd web
npm ci --ignore-scripts
npm run build
npx next start -H 127.0.0.1 -p 4410                       # first-time visitor: /, then "Set up on your Mac"
NOXX_PUBLIC=1 npx next start -H 127.0.0.1 -p 4411         # the public, read-only site
scripts/noxx-start                                         # from the repository root: the real workspace
```
