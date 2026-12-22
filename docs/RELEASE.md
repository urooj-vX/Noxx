# Release preparation

This covers what has to be true before the feature branch is merged and the project submitted:
- a checklist;
- the project's known limitations;
- an index of the recorded evidence;
- a short demo video script.

It is a working document. An item is ticked only when the evidence for it exists. Nothing in this document
claims hackathon compliance: the official rules have not been confirmed by the organizers.

## Release checklist

**Code and review**
- [x] The feature branch is a fast-forward of `main`, with no history rewritten.
- [x] No new commit carries an AI attribution trailer. Earlier commits do: the existing `main` history and the
  seven Phase 6 to 8 commits at the start of the feature branch, all published before this rule. They are kept
  as they are, and the README's "AI tools used" section discloses this.
- [x] CI is green on macOS: Omega build, backend suite, workspace type check, lint, tests and build.
- [x] The 18 SonarQube Cloud findings are resolved: one fixed in code, 16 marked False positive and one accepted, each
  with its evidence, as approved by the maintainer (`docs/security/SONAR_FINDINGS_REVIEW.md`).
- [x] The maintainer approved the merge. PR #1 was merged on 2026-12-22 as a fast-forward of `main` to `b634292`.
- [x] The quality gate passes on `main` (analysis of `b634292`: new-code coverage 81.5%, every rating A), with the
  gate unchanged.
- [x] The repository has an open-source licence: MIT (`LICENSE`), chosen by the maintainer.

**Real execution**
- [x] One real-model repair is made and verified. On 2026-12-22, in the six-hour run, `gemini-helium` (Gemini free
  tier, $0) repaired the fork's mirror of upstream #161 in 12 requests (9 HTTP 200 and 2 HTTP 503 recorded). It
  changed exactly the three `\d` patterns the issue names to `[0-9]`. The unchanged reproducer and the existing
  tests passed in a fresh VM, and the local SonarQube gate was OK for candidate `4542d0b`. Before that, all 23
  OpenRouter requests returned HTTP 429.
- [x] The six-hour watch run is completed on the canonical runtime. It ran from 2026-12-22T04:06:35Z to 10:06:36Z,
  with 72 polls, 1 issue fixed and verified, and a clean stop (`docs/SIX_HOUR_RUN.md`). The log is in `runs/`.

**Installation**
- [x] A fresh clone of the pushed branch passes `scripts/noxx-setup --vm`: launcher and guest images match their
  pins, and a clean rebuild reproduces them bit for bit.
- [x] A first-time workspace journey on a fresh clone passes against a real GitHub issue. Its run state survives
  a restart of the workspace.

**Public site**
- [x] Public read-only mode has been checked locally on the production build of the release candidate. Live and
  control routes return 404, other hosts get 421, recorded runs are labelled, and pages contain no `/live` links
  and no local paths.
- [x] Deployed on Vercel Hobby at <https://noxx-ashen.vercel.app> (from `main` at `b634292`, on 2026-12-22) and checked over HTTPS. Every
  page returns 200, while `/live*`, `/api/live/*`, `/api/control/*` (GET and POST), path traversal, `/.env` and
  `/.vercel/*` return 404. No page contains a local path or credential. HSTS and the security headers are present. The
  tour, report copy and download, and fixture labels work, with no layout overflow or console errors at 1440, 820 and
  390 px.

**Security**
- [ ] Independent security review (`docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md`).
- [ ] `_noxxvm` service account installed on a disposable machine.
- [ ] Open intermittent findings F1d, F2 and F3 are resolved (`docs/security/OPEN_FINDINGS.md`).

## Known limitations

- **One real-model repair so far.** Gemini Helium has made a single verified repair, in the six-hour run. The
  repairs in the other bundled recorded demos come from a deterministic fixture, and the site labels them that way. The bundled real-GitHub run
  (`semver-161-real-issue`) reproduced the bug in a VM but attempted no repair, because no provider was configured.
- **Free-tier models are scarce.** OpenRouter's free tier answered every request with HTTP 429. Gemini Helium's free
  tier allows 20 requests a day and 5 a minute, which is enough for about one repair a day.
- **Apple silicon only.** The VM backend uses Virtualization.framework and aarch64 guests. Only macOS 15 has been
  tested.
- **The VM tests skip on CI.** GitHub's hosted runners cannot start nested VMs, so the real-VM tests run only on a
  developer Mac.
- **Development mode.** `night-shift` runs its VMs under the operator's own account. The dedicated `_noxxvm`
  service account is prepared but not installed.
- **No independent security review.** The hardening is tested by the project's own adversarial suites only.
- **Intermittent findings.** F1d, F2 and F3 are recorded with their observations; their causes are not established.
- **Local-first.** The workspace that starts and controls runs listens on loopback only. The public website shows
  recorded runs and cannot start anything.
- **Setup uses the Terminal.** The workspace checks each step live and shows the command, but you run it yourself.
  There is no installer, no GitHub sign-in in the browser and no cloud execution.
- **Root cause is not established by Noxx.** Noxx proves that a change makes the original failing test pass without
  breaking the existing tests. The model's own explanation is shown and labelled unverified.
- **Known accessibility gaps.** The dimmed line numbers in the diff viewer (shown open in tour chapter 4) are below WCAG AA
  contrast: about 3:1 instead of 4.5:1. The code lines themselves pass. On Mission Control, one small run-time figure
  measures 4.44:1. Both were found by axe on the production site after the release build, and were left unchanged under
  the release freeze.
- **No usability testing with real users.** The redesigned journey was checked in a browser by its author
  (`docs/PRODUCT_REDESIGN.md`), not with outside users.

## Evidence index

All bundles are in `web/evidence/`. Each holds the run's own `events.jsonl`, its morning report and a manifest of
SHA-256 hashes.

| Bundle | Repository and issue | Provider | Real inference | Recorded outcome | What it demonstrates |
|---|---|---|---|---|---|
| `semver-real-repair` (also `runs/six-hour-watch-20261222`) | public fork `urooj-vX/python-semanticversion`, issue #1, which mirrors upstream #161 | Gemini free tier (`gemini-helium`) | **yes** | reproduced and fixed: candidate `4542d0b`; unchanged reproducer, existing tests and local SonarQube gate pass in a fresh VM | six hours unattended; a real model's repair, verified independently; the featured tour and engineering Morning Brief |
| `semver-161-real-issue` | real public issue `rbarrois/python-semanticversion#161` | disabled | no | reproduced only: repair not attempted, no provider configured | real GitHub ingestion and reproduction in a disposable VM, with an honest outcome |
| `inventory-fixed-gate-ok` | local fixture repository, issue 7 | fixture | no | reproduced and fixed: unchanged reproducer and existing tests pass in a fresh guest, local SonarQube gate OK | the full pipeline and its verification gates, with a deterministic fixture repair |
| `inventory-crash-recovery` | local fixture repository, issue 7 | fixture | no | reproduced and fixed after a deliberate SIGKILL of the driver during repair, then resume and a recorded replay authorization | crash recovery from checkpoints; the killed driver has no end record |
| `inventory-watch-mode` | local fixture feed, issue 7 | fixture | no | reproduced only: the repair attempt was interrupted and is waiting for a replay authorization | label-watch mode, idle periods and an attempt that needs an operator decision |

To summarize any bundle from its own records: `python3 -I -B scripts/noxx_run_timeline.py web/evidence/<bundle>`.

## Demo video script

See [SUBMISSION.md](SUBMISSION.md) for the script, which runs under three minutes. It covers what the hackathon
rules ask the video to show: Tirion at work, the agents running on Omega, and the pull-the-plug test. Never show a
fixture repair as a model's work.
