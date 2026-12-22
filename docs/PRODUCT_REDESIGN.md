# Noxx product redesign (Phase 15): critique, journey, information architecture

This document was written before the redesign was implemented, from a walk through the `feat/ux-onboarding`
build (Phase 13) on scratch state. Screens were captured on 22 December 2026, and the redesign was then built on
`feat/product-redesign`. The last section records what was built and how it was checked.

## 1. Candid critique of the Phase 13 experience

Phase 13 fixed the words: event labels, empty states, a setup page and its accessibility. The structure underneath
did not change, and the structure is what overwhelms people.

| Where | What a newcomer meets | Why it fails |
|---|---|---|
| Landing | A headline, then two buttons that look alike. One of them drops you into an engineering workspace with a sidebar of seven tools. | "Watch a recorded run" opens Mission Control, a dense dashboard of stage cards, tabs and checkpoints. Nothing walks you through what happened. You have to know what a checkpoint, proof chain and attempt are. |
| Recorded example | The featured run is a *fixture* repair, a deterministic test double, not a real AI repair. | The best evidence Noxx has (a real GitHub issue repaired by a real model and verified in a fresh VM) was not in the product at all. |
| Setup | One long page with five terminal commands, a developer `<details>` and a list of what to do afterwards. | It is documentation in a page. There is no sense of progress, no per-step check and no way to see that you have finished a step. |
| New shift | One page with two numbered "steps". Step 2 holds the issue list, model choice, four numeric limits and the review. A sidebar lists ten readiness checks. | Every decision is visible at once. 33 ineligible issues push the one eligible issue off-screen. The limits come without defaults or explanation. |
| Workspace | `/live` redirects straight into the latest run's Mission Control. | There is no home. "Is Noxx ready or working? What did it do? What needs me?" has no single place. |
| Morning Brief | A beautifully typeset A4 page at 125% zoom inside a dark app. | It is a summary, not a handover. It has no problem statement, no diff, no root-cause discussion, no verification detail, no operational breakdown and no "what to do next" beyond a single line. It cannot be copied as Markdown. |
| Navigation | Seven sidebar items of equal weight (Mission Control, Issue Queue, Execution Replay, Proof Engine, Morning Brief, Repositories, Settings). | It is organized by internal subsystem, not by user intent. The deliverable (the report) sits fifth. |

## 2. Principles applied

1. **One primary action per screen.** Everything else is secondary or behind disclosure.
2. **Experience before setup.** A real recorded repair must be explorable in under a minute with no setup.
3. **The report is the product.** The workspace exists to produce a handover a reviewer can act on.
4. **Progressive disclosure.** Terminal commands, raw logs, hashes and gate conditions are one click away, never
   the first thing seen.
5. **Honesty is unchanged.** Recorded is labelled recorded, fixture is labelled fixture, and a missing value reads
   "not recorded". No claim is invented to make a screen look complete.

## 3. Screen-by-screen journey

```
Landing ─┬─ A. "See a real repair" ──► Guided tour (6 chapters, real evidence) ──► Full report / workspace / set up
         └─ B. "Use it on your repos" ─► Setup (stepper, live checks) ──► New shift wizard (4 steps) ──► Overview
Returning user: Landing ─► "Open workspace" ─► Overview (state-aware) ─► Report / Mission Control
```

| # | Screen | Question it answers | Primary action | Decision points |
|---|---|---|---|---|
| 1 | Landing | What is this, why trust it, how do I try it? | Start the tour | Tour or set up; a returning user goes to the workspace |
| 2 | Tour (6 chapters) | What does a real overnight repair look like? | Next | Back and next, jump to a chapter, leave for the report or setup |
| 3 | Setup | What do I still need on this Mac? | The one current step's command, then "Check again" | Skip the optional model key, revisit a done step |
| 4 | New shift wizard 1: Repository | Which repository? | Choose or connect one | Use a suggested repository with a ready reproducer |
| 5 | Wizard 2: Issues | What should Noxx work on? | Select ready issues | Selected issues or watch a label; learn how to make an issue ready |
| 6 | Wizard 3: Model and budget | Which model, how long, how much? | Accept the defaults | Model choice, billing confirmation, advanced limits |
| 7 | Wizard 4: Review and start | Is this exactly what will run? | Start the night shift | Go back and change, or save for later |
| 8 | Overview (`/live`) | Is Noxx ready or working? What happened? What needs me? | Depends on state (below) | Open the report, watch the live run, resume |
| 9 | Mission Control | What is happening in this run right now? | Next step for this run | Drill into an issue or the evidence |
| 10 | Engineering report | What was done, is it proven, what do I do now? | Review the candidate | Expand the evidence; copy or download Markdown; print |

### The overview's states

| State | Hero says | Primary action |
|---|---|---|
| Not installed or not connected | "Finish setting up Noxx", with setup progress | Continue setup |
| Connected, no runs | "Ready for your first night shift" | Start a night shift |
| Watch-only (no control) | "This workspace can show runs but not start them" | How to connect |
| Active run | "Noxx is working on #n: <stage>" | Watch it live |
| Completed run | "Last shift: n verified repairs, m need you" | Read the report |
| Interrupted or stale | "Your last shift stopped before finishing" | See what happened (resume is in Mission Control) |
| Returning (any of the above, with history) | Recent runs table below the hero | — |

## 4. Information architecture

```
/                      Landing (public and local)
/tour                  Guided tour of a real recorded repair (public-safe: recorded evidence only)
/demo                  Recorded runs (library)            ┐
/demo/r/<run>/…        Read-only run views               │ same run views as /live
/live                  Overview (local only; 404 public) │
/live/setup            Setup stepper                     │
/live/launch           New shift wizard                  │
/live/r/<run>          Mission Control                   │
/live/r/<run>/brief    Engineering report (the Morning Brief) ┘
```

The sidebar is grouped by intent:

- **Workspace:** Overview, New shift.
- **This run:** Mission Control, Report (Morning Brief), Issues (Issue Queue).
- **Evidence:** Proof Engine, Execution Replay.
- **Manage:** Repositories, Settings.

Every screen stays reachable, and the keyboard shortcuts stay the same.

## 5. Low-fidelity layouts

```
LANDING                                         TOUR (chapter 3 of 6: Repair)
┌───────────────────────────────────────────┐   ┌───────────────────────────────────────────────┐
│ N Noxx                  Recorded runs  [B] │   │ N  Tour · a real repair       ✕ Exit tour      │
│ Clock out. Let Noxx clock in.              │   │ ●──●──◉──○──○──○  Issue Repro Repair Verify …  │
│ One sentence: what it does.                │   │ ┌ Narrative ─────────┐ ┌ Evidence ────────────┐│
│ ┌ A: See a real repair ┐┌ B: Your repos ──┐│   │ │ What happened      │ │ diff of base.py      ││
│ │ 2-min tour, no setup ││ Apple silicon,   ││   │ │ Model's claim      │ │ (real, from git)     ││
│ │ [Start the tour →]   ││ ~20 min [Set up] ││   │ │ (unverified)       │ │                      ││
│ └──────────────────────┘└──────────────────┘│   │ └────────────────────┘ └──────────────────────┘│
│ Issue → Reproduce → Repair → Verify → You    │   │ [← Back]                       [Next: Verify →]│
│ Product preview (recorded replay)           │   └───────────────────────────────────────────────┘
└───────────────────────────────────────────┘
SETUP                                          NEW SHIFT WIZARD
┌──────────────┬────────────────────────────┐   ┌───────────────────────────────────────────────┐
│ ✓ Your Mac   │ Step 3 · Prepare VMs       │   │ 1 Repository ─ 2 Issues ─ 3 Model ─ 4 Review   │
│ ✓ Install    │ Why: one sentence          │   │ ┌ Step content (one decision) ──────────────┐ │
│ ◉ VMs        │ $ scripts/noxx-setup --vm ⧉│   │ │                                           │ │
│ ○ Start      │ Done when: …               │   │ └───────────────────────────────────────────┘ │
│ ○ GitHub     │ [Check again] [I'll do later]│  │ [← Back]               [Continue →]            │
│ ○ Model key  │                            │   └───────────────────────────────────────────────┘
└──────────────┴────────────────────────────┘
OVERVIEW                                       REPORT
┌───────────────────────────────────────────┐   ┌───────────────────────────────────────────────┐
│ ◉ Last shift: 1 verified repair, 0 need you│   │ Engineering handover · repo · run   [Copy MD] │
│   [Read the report]  Mission Control        │   │ 1 Executive summary  (facts grid + next step) │
│ Needs you (0)    │ Recent shifts (table)    │   │ 2 Issue #1: problem/repro/cause/repair/diff…  │
│ Quick: New shift · Repos · Settings        │   │ 3 Verification & QA   4 Operations  5 Handover│
└───────────────────────────────────────────┘   └───────────────────────────────────────────────┘
```

## 6. What is real and what is not (constraints)

- The tour, the recorded runs and the public site read **recorded evidence only**. The featured example is the real
  six-hour run (`web/evidence/semver-real-repair`), exported with local paths removed. The scrubbed queue record is
  marked "redacted in export". The original state directory is unchanged: its SHA-256 manifest was identical
  before and after the export.
- Setup checks are local and read-only: file existence, `gh auth status` and process platform. They never read a
  key's contents, contact a model or start a VM. `/live*` stays 404 on the public site.
- Nothing new is invented: there is no OAuth, no cloud execution, no automatic discovery of issues without a
  reproducer, and no installer. Terminal steps remain terminal steps, and each sits inside its own wizard step with
  a check.
- Root cause is **not** established independently by Noxx. The report says so, and shows the model's own account
  labelled as an unverified claim.

## 7. What was built, and how it was checked

| Area | Before | After |
| --- | --- | --- |
| Landing | Product claims, then a fixture replay | What Noxx does in one paragraph, then two paths: **A** a guided tour of the real recorded repair, **B** guided setup on this Mac. The product preview replays the real run. |
| Tour (`/tour`, new) | none | Six chapters (Overnight → Issue → Reproduce → Repair → Verify → Handover), every figure read from the recorded evidence, with Back/Next, chapter tabs, arrow keys and deep links (`?c=n`). Works on the public site. |
| Setup (`/live/setup`, new) | One page with five commands | A six-step checklist read live from this Mac. Each step has one objective, why it matters, the command with copy, "it worked when", what the Mac reports, **Check again**, and Skip for the one optional step (remembered). On phones the current step comes first. |
| New shift (`/live/launch`) | One long form | A four-step wizard: Repository → Issues → Model and limits → Review and start. Steps are locked until their inputs are valid. Back keeps choices, a draft survives a reload, "No model" ($0) is the default, the spending ceiling is stated in words, and Review shows the plan as the runtime validated it, with a preflight. Start still needs the plan name typed. Without execution control it redirects to Setup with the reason. |
| Workspace (`/live`) | Redirected into the latest run | An overview that answers "ready? / working? / what happened? / what needs me?" for: setup unfinished, ready with no runs, running, stopped early, finished. "Needs you" lists verified fixes awaiting review. Fixture runs are labelled. |
| Morning Brief | One-page A4 brief | A five-section engineering handover (executive summary, issue-by-issue, verification and QA, operations, human handover) with expandable evidence, Copy as Markdown, Download .md and Print. Missing data is stated as unavailable. The A4 brief stays available as "One-page brief". |
| Navigation | Flat run list | Sidebar grouped as Workspace (Home, Overview, New shift, Setup) / This run / Evidence / Manage. |

Checks run on the production build, against isolated scratch state (scratch runs, plans and workspace directories; a scratch `HOME` for the first-time Mac):

- `vitest`: 227 tests pass (new: handover, setup steps, overview states, wizard, tour and page tests). `tsc` is clean, and `eslint` reports 0 errors.
- 46 browser interaction checks passed in headless Chromium without extensions. They covered both paths from the landing page, tour navigation (buttons, tabs, keys), setup copy, skip and resume, recheck, and the launch → setup redirect. In the wizard: refusal of a non-GitHub repository, locked steps, Back, draft resume, compose and preflight. In the report: copy, download, print and the view toggle. They also covered overview review links and the public site (no `/live` links, `/live*` returns 404).
- axe (WCAG 2.1 AA) found no violations on the landing page, the tour's last chapter, setup, overview, every wizard step
  or the report. *Correction (2026-12-22):* the production site was then checked on every tour chapter. Chapters 1–3, 5
  and 6 pass. Chapter 4 shows the diff open, and the diff viewer's dimmed line numbers fail colour contrast (about 3:1).
  On Mission Control, one small run-time figure measures 4.44:1 against the 4.5:1 required. Both are recorded as known
  limitations in `docs/RELEASE.md`.
- No horizontal overflow and no console errors at 1440, 820 and 390 px on the ten required screens.

Not done or not claimed:

- **No testing with real users.** The 60-second target is a design goal, not a measured result.
- **Start run was never clicked**, because it would launch a real VM run. Everything up to it was exercised.
- The "active execution" screen uses a **fixture** run (relabelled, with no model), and it is labelled as such.
- Setup still needs the Terminal. Noxx has no installer, no OAuth and no cloud execution, and none was added.
- Root cause is still not established by Noxx. The report shows the model's account as unverified.
- In a scrubbed copy of a run, such as the public export used as live data for preview, the report cannot show the diff. It says so instead of guessing. The recorded (demo) report shows the full diff.
