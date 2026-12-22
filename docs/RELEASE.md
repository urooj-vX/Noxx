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
- [ ] The SonarQube Cloud quality gate passes on the pull request. Still needed:
  - the maintainer's decision on the 18 individually reviewed findings (`docs/security/SONAR_FINDINGS_REVIEW.md`);
  - the coverage figure from the next CI analysis.
- [ ] The maintainer approves the merge of PR #1.

**Real execution**
- [x] One real-model repair is made and verified. On 2026-12-22, in the six-hour run, `gemini-helium` (Gemini free
  tier, $0) repaired the fork's mirror of upstream #161 in 12 requests (9 HTTP 200 and 2 HTTP 503 recorded). It
  changed exactly the three `\d` patterns the issue names to `[0-9]`. The unchanged reproducer and the existing
  tests passed in a fresh VM, and the local SonarQube gate was OK for candidate `4542d0b`. Before that, all 23
  OpenRouter requests returned HTTP 429.
- [ ] The six-hour watch run is completed on the canonical runtime (`docs/SIX_HOUR_RUN.md`). It is **in
  progress**: it started at 2026-12-22T04:06:35Z, and its watch deadline is 10:06:35Z.

**Installation**
- [x] A fresh clone of the pushed branch passes `scripts/noxx-setup --vm`: launcher and guest images match their
  pins, and a clean rebuild reproduces them bit for bit.
- [x] A first-time workspace journey on a fresh clone passes against a real GitHub issue. Its run state survives
  a restart of the workspace.

**Public site**
- [x] Public read-only mode has been checked locally. Live and control routes return 404, other hosts get 421, and
  recorded runs are labelled.
- [ ] Deployed on Vercel Hobby and checked over HTTPS at the production URL.

**Security**
- [ ] Independent security review (`docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md`).
- [ ] `_noxxvm` service account installed on a disposable machine.
- [ ] Open intermittent findings F1d, F2 and F3 are resolved (`docs/security/OPEN_FINDINGS.md`).

## Known limitations

- **One real-model repair so far.** Gemini Helium has made a single verified repair. The repairs in the bundled
  recorded demos come from a deterministic fixture, and the demos label them that way. The bundled real-GitHub run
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

## Evidence index

All bundles are in `web/evidence/`. Each holds the run's own `events.jsonl`, its morning report and a manifest of
SHA-256 hashes.

| Bundle | Repository and issue | Provider | Real inference | Recorded outcome | What it demonstrates |
|---|---|---|---|---|---|
| `semver-161-real-issue` | real public issue `rbarrois/python-semanticversion#161` | disabled | no | reproduced only: repair not attempted, no provider configured | real GitHub ingestion and reproduction in a disposable VM, with an honest outcome |
| `inventory-fixed-gate-ok` | local fixture repository, issue 7 | fixture | no | reproduced and fixed: unchanged reproducer and existing tests pass in a fresh guest, local SonarQube gate OK | the full pipeline and its verification gates, with a deterministic fixture repair |
| `inventory-crash-recovery` | local fixture repository, issue 7 | fixture | no | reproduced and fixed after a deliberate SIGKILL of the driver during repair, then resume and a recorded replay authorization | crash recovery from checkpoints; the killed driver has no end record |
| `inventory-watch-mode` | local fixture feed, issue 7 | fixture | no | reproduced only: the repair attempt was interrupted and is waiting for a replay authorization | label-watch mode, idle periods and an attempt that needs an operator decision |

To summarize any bundle from its own records: `python3 -I -B scripts/noxx_run_timeline.py web/evidence/<bundle>`.

## Demo video script (about 3 minutes)

1. **The problem (15 s).** "Issues pile up overnight. Noxx works on them while you sleep. It verifies everything,
   publishes nothing, and tells you in the morning exactly what happened."
2. **Safety first (25 s).** Show the README's architecture section. Untrusted repository code runs only inside
   disposable Linux VMs, which have no network interface and no shared folders. The coding agent reaches a model
   only through a broker that accepts free models and Chat Completions requests, and nothing else.
3. **A real issue (45 s).** In the workspace, connect `rbarrois/python-semanticversion`. The issue list shows
   eligibility: only issues with a reproducer harness qualify. Compose a plan, type the queue id to approve it,
   and start. Mission Control shows each stage in its own VM.
4. **The honest outcome (30 s).** Open the Morning Brief for `semver-161-real-issue`. It says "reproduced only",
   that no inference was performed, and why the repair was not attempted. Point out that Noxx does not dress this
   up.
5. **Verification and recovery (40 s).** Open `inventory-crash-recovery`'s replay. The driver was killed mid-repair;
   the record shows the gap, the resume from checkpoints and the operator's recorded replay authorization. Open
   the proof page: the reproducer is unchanged, the existing tests pass, and the quality gate is bound to the exact
   candidate. Say clearly that this repair came from a deterministic fixture, not a model.
6. **A real model's repair (30 s).** Open the six-hour run's Morning Brief. Gemini Helium (free tier) fixed the
   mirror of #161 by changing exactly the three patterns the issue names. The unchanged reproducer, the existing
   tests and the SonarQube gate all passed in fresh VMs. Then show the public read-only site and the GitHub link.

Before recording, update step 6 with the latest real-inference result, if any. Never show a fixture repair as a
model's work.
