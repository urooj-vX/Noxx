<div align="center">

<img src="docs/assets/readme/logo.png" alt="Noxx logo" width="88" height="88" />

# NOXX

### Your code has a night shift.

Noxx turns reproducible GitHub issues into independently verified repair candidates while you're away.

[![CI](https://github.com/urooj-vX/Noxx/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/urooj-vX/Noxx/actions/workflows/ci.yml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=urooj-vX_Noxx&metric=alert_status)](https://sonarcloud.io/project/overview?id=urooj-vX_Noxx)
[![License: MIT](https://img.shields.io/badge/license-MIT-c4f879?style=flat)](LICENSE)
[![Platform: macOS on Apple silicon](https://img.shields.io/badge/platform-macOS%20%C2%B7%20Apple%20silicon-17171b?style=flat&logo=apple&logoColor=white)](docs/GETTING_STARTED.md#requirements)

[**Live demo**](https://noxx-ashen.vercel.app) &nbsp;·&nbsp;
[Guided tour](https://noxx-ashen.vercel.app/tour) &nbsp;·&nbsp;
[Installation](#quick-start) &nbsp;·&nbsp;
[Architecture](docs/ARCHITECTURE.md) &nbsp;·&nbsp;
[Evidence](docs/EVIDENCE.md) &nbsp;·&nbsp;
[Documentation](docs/README.md)

<br />

<a href="https://noxx-ashen.vercel.app/demo/r/semver-real-repair"><img src="docs/assets/readme/hero.png" alt="Noxx Mission Control for the real six-hour run: defect reproduced, fix verified, with the four stages (triage, reproduce, repair, verify) and the activity log" width="100%" /></a>

<sub>Mission Control for the real six-hour run of 22 December 2026, captured from the public site.</sub>

</div>

<br />

## Noxx in 60 seconds

- **What it is:** a local runtime that works through GitHub issues overnight, on your own Mac.
- **What it does:** for each issue that comes with a failing test, four roles run in order. **Triage** checks the
  issue is actionable. **Reproduce** confirms the bug on the original code. **Repair** lets the Tirion coding agent
  propose a fix inside a disposable VM. **Verify** proves the fix in a fresh VM.
- **Why you can trust the result:** the original failing test is locked by hash, must fail first, and must then
  pass unchanged on the candidate. The existing tests and a SonarQube Quality Gate must pass too. The model never
  judges its own work.
- **What you get:** a Morning Brief, an engineering handover listing each verified candidate for you to review.
  Noxx pushes nothing.
- **Proof it works:** a [six-hour unattended run](runs/README.md) on 22 December 2026, in which a free Gemini model
  repaired a real issue and Noxx verified the fix.
- **Try it:** take the [guided tour](https://noxx-ashen.vercel.app/tour) in a browser, or [install it](#quick-start)
  on an Apple-silicon Mac.

## Why Noxx exists

Every maintainer has a backlog of small, well-understood bugs that nobody has time for. Coding agents can attempt
them, but an agent's "fixed it" is a claim, not a result. Checking that claim means reproducing the bug, reading
the change and re-running the tests, which costs about as much as fixing it yourself. Running an agent unattended
on your own machine also hands it your shell, your files and your keys.

Noxx makes the claim checkable and the run safe. It only works on issues that come with a failing test. It runs the
agent in a VM that is destroyed afterwards, and accepts a change only when that same test, untouched, passes on it
in a second, fresh VM. You come back to a short list of verified candidates and the evidence for each, and decide
what ships.

## How Noxx works

| | Role | Runs in | What it decides |
|---|---|---|---|
| **1** | **Triage** | host, deterministic | Is the issue actionable? Its failing test is locked by SHA-256. |
| **2** | **Reproduce** | disposable VM | Does the test fail on the original code, for the expected reason? |
| **3** | **Repair** | disposable VM with **Tirion** | What change might fix it? The model is reached only through a restricted broker. |
| **4** | **Verify** | fresh disposable VM + **SonarQube** | Does the unchanged test pass on that exact change, with the existing tests and the quality gate? |

<p align="center"><img src="docs/assets/readme/architecture.svg" alt="Architecture: the workspace and noxx night-shift on the host; Omega runs four checkpointed stages; reproduce, repair and verify run in disposable VMs with no network; Tirion reaches a model only through the host's provider broker; the SonarQube gate checks the exact candidate; the Morning Brief goes to a human" width="100%" /></p>

**Omega** is the workflow engine. Its workflow, `noxx-vm-issue-pipeline`, runs each role as a durable,
checkpointed step. Every role also writes one sealed, hash-chained record to the run's store. If the Mac
restarts or the driver is killed, running the same command again resumes from the last checkpoint without
repeating finished work. A repair attempt that was cut off mid-flight is replayed only after you authorize it.

Each issue ends in exactly one outcome: **reproduced and fixed**, **reproduced only** or **couldn't reproduce**.
More: [the four roles](docs/AGENTS.md) · [verification](docs/VERIFICATION.md) · [architecture](docs/ARCHITECTURE.md).

## Features

### Overnight issue processing

Point Noxx at specific issues, or at a label to watch for the whole shift (1 to 12 hours). It polls GitHub
read-only, works on each issue that has a failing test, and stays within the request, attempt and time budgets you
set.

### Isolated execution

Repository code and the agent run only in disposable Linux VMs, on Apple's Virtualization framework. They have
no network card and no shared folders, receive a read-only input disk, and talk to the host over listed vsock ports.
The VM launcher, the guest images and the Tirion release are pinned by hash. Your model key never enters a VM.

### Evidence-backed verification

The Proof Engine shows each link of the chain: the test failed on the original code, was not modified, and passed
on the candidate in a fresh VM, while the existing tests and the quality gate passed. Every step cites the sealed
record it comes from.

<img src="docs/assets/readme/proof-engine.png" alt="Proof Engine: original defect reproduced (exit 1), the same locked reproducer, and exit 0 on the candidate, with 8 of 8 proof steps verified" width="100%" />

### Crash recovery and replay

Execution Replay plays back a run from its own event log, interruptions included. The capture below is the
pull-the-plug test. The driver was killed with SIGKILL mid-repair, an operator authorized a replay, and the run
finished from its checkpoints. *That run uses a deterministic fixture instead of a model, and is labelled as one.*

<img src="docs/assets/readme/execution-replay.png" alt="Execution Replay of the inventory-crash-recovery fixture run: interrupted once and recovered from saved checkpoints, with the timeline of driver, Omega, checkpoints, repair attempts and recovery" width="100%" />

### Mission Control

One screen for a run: each issue's four stages with their sealed checkpoints, the proof chain, the activity log,
and anything that needs you.

<img src="docs/assets/readme/mission-control.png" alt="Mission Control execution panel: triage, reproduce, repair and verify cards with checkpoint hashes and timings, the proof chain 8 of 8, and the key-events log" width="100%" />

### Morning Brief

An engineering handover, not a dashboard. It has an executive summary, an issue-by-issue analysis, the
verification evidence, operations data and a recommended next action. You can copy it as Markdown, download it,
print it, or open the runtime's own report.

<img src="docs/assets/readme/morning-brief.png" alt="The Morning Brief for the real run: 1 issue investigated, 1 verified repair, recommended next action to review candidate 4542d0b, and the executive summary" width="100%" />

## Quick start

> [!NOTE]
> The public website shows recorded runs only, and cannot execute anything. Runs happen on your own Mac.

### 1. Explore without installing

Take the [guided tour](https://noxx-ashen.vercel.app/tour): six short chapters through the real repair, from the
GitHub issue to the handover. No account, key or setup is needed.

<a href="https://noxx-ashen.vercel.app/tour"><img src="docs/assets/readme/demo.gif" alt="The guided tour stepping through its six chapters: overnight, the issue, reproduce, repair, verify and handover" width="100%" /></a>

### 2. Install on an Apple-silicon Mac

**Requirements:**
- an Apple-silicon Mac with macOS 12 or later (only macOS 15 has been tested), and about 2 GB of free disk;
- Python 3.11+, Node.js 22.18+, git and the Xcode Command Line Tools;
- the GitHub CLI, signed in;
- GnuPG, to verify the Tirion release.

```bash
git clone https://github.com/urooj-vX/Noxx.git
cd Noxx
scripts/noxx-setup          # .venv, Noxx, the Omega workflow and the workspace; safe to re-run
brew install gnupg
scripts/noxx-setup --vm     # disposable-VM backend: signed Alpine packages, Tirion, launcher, two guest images
gh auth login               # Noxx only reads public repositories and issues
```

Neither step needs administrator rights, and neither reads credentials. Every image and binary is checked against
the hashes pinned in `src/noxx/vm/`.

**Optional: a free model key.** Without one, Noxx still reproduces and verifies, and reports "repair not
attempted". For Gemini, use a key from a Google project with **no billing account**:

```bash
mkdir -p -m 700 ~/.noxx-secrets && (umask 077; read -rs K; printf '%s\n' "$K" > ~/.noxx-secrets/gemini.key) && chmod 600 ~/.noxx-secrets/gemini.key
```

OpenRouter's `:free` models use `~/.noxx-secrets/openrouter.key` in the same way.

### 3. Start the workspace

```bash
scripts/noxx-start          # then open http://127.0.0.1:4400
```

The workspace listens on loopback only. Its **Setup** page checks each step live on your Mac and shows what is
still missing.

### 4. Connect a repository, pick issues, set limits, start

**New shift** is a four-step wizard:
1. **Repository.** Pick a connected repository or paste a public GitHub URL. Noxx pins the default branch's
   current commit.
2. **Issues.** Issues that come with a failing test are listed as *ready*. Alternatively, watch a label for the
   whole shift. To make an issue ready, add a reproducer harness
   ([how](docs/GETTING_STARTED.md#making-an-issue-eligible)). `rbarrois/python-semanticversion` #161 works out of
   the box.
3. **Model and limits.** Choose No model, Gemini or OpenRouter (free tiers only), the run length, requests per
   issue, repair attempts and minutes per attempt. The page states the most the shift can spend.
4. **Review and start.** The runtime validates the plan. Type its name to confirm.

<img src="docs/assets/readme/onboarding.png" alt="The New shift wizard, step 2 of 4: python-semanticversion issue #161 is ready to work on, with its failing test" width="100%" />

### 5. Read the Morning Brief

Close the browser if you like; the run keeps going. When it ends, open the Morning Brief from the Overview, and
review each verified candidate with the `git show` command it gives you.

Everything the workspace does is also available from the command line (`.venv/bin/noxx night-shift run|status|cancel|report`).
See [Getting started](docs/GETTING_STARTED.md) and [Development](docs/DEVELOPMENT.md).

## Verified results

On **22 December 2026**, Noxx ran unattended for **six hours** (04:06:35Z to 10:06:36Z), watching a public
repository for labelled issues.

| | |
|---|---|
| Issue | [`urooj-vX/python-semanticversion#1`](https://github.com/urooj-vX/python-semanticversion/issues/1), a mirror of upstream [`rbarrois/python-semanticversion#161`](https://github.com/rbarrois/python-semanticversion/issues/161) (`Version()` accepts non-ASCII digits) |
| Model | `gemini-helium`, Google Gemini free tier; **real inference**; 12 of 18 budgeted requests |
| Outcome | **Reproduced and fixed.** Candidate `4542d0b` changes `semantic_version/base.py` |
| Verification | The unchanged reproducer and the existing tests passed in a fresh VM, and the local SonarQube Quality Gate was OK for that exact candidate |
| Activity | 72 GitHub polls with none failed; 6 min 28 s of active work |
| Reported cost | **$0.00**: free tier, no billing account |
| Published | Nothing. The candidate waits for human review. |

**Evidence:** [run log in `runs/`](runs/six-hour-watch-20261222/) ·
[the runtime's morning report](runs/six-hour-watch-20261222/morning-report.md) ·
[Morning Brief](https://noxx-ashen.vercel.app/demo/r/semver-real-repair/brief) ·
[proof chain](https://noxx-ashen.vercel.app/demo/r/semver-real-repair/proof/1) ·
[narrative](docs/SIX_HOUR_RUN.md). Rebuild the summary from the records yourself with
`python3 -I -B scripts/noxx_run_timeline.py runs/six-hour-watch-20261222`.

This is Noxx's **only** real-model repair so far. The other recorded runs on the public site use a deterministic
fixture instead of a model, and are labelled that way. [Every recorded run](docs/EVIDENCE.md#every-recorded-run).

## Built with Tirion, Omega and SonarQube

| Tool | Its job in Noxx |
|---|---|
| **Tirion** | The coding agent that attempts each repair. A signature-verified, hash-pinned release runs only inside the repair VM, and never on the host. |
| **Omega** | The durable workflow engine. `noxx-vm-issue-pipeline` runs the four roles as checkpointed steps, so runs survive crashes and restarts. |
| **SonarQube** | It gates every candidate change: an analysis of exactly that commit must pass. SonarQube Cloud also gates Noxx's own code in CI, and [its quality gate passes on `main`](https://sonarcloud.io/project/overview?id=urooj-vX_Noxx). |

## Status and limitations

Noxx is a **working prototype, not production-ready**. It runs on Apple-silicon Macs only.
- It has made one real-model repair. Free tiers allow about one a day.
- The VM tests run on a developer Mac, because hosted CI cannot start nested VMs.
- The dedicated service account is prepared but not installed.
- No independent security review has been done.

All of this is detailed in the [known limitations](docs/RELEASE.md#known-limitations) and the
[implementation status](docs/ARCHITECTURE.md#implementation-status).

## Documentation

| | |
|---|---|
| [Getting started](docs/GETTING_STARTED.md) | Install, first night shift, making an issue eligible, troubleshooting |
| [The four roles](docs/AGENTS.md) | What each role does, where it runs and where it is implemented |
| [Verification](docs/VERIFICATION.md) | The gates, and what they do and do not prove |
| [Architecture](docs/ARCHITECTURE.md) | Execution boundaries, components, status and repository layout |
| [Evidence](docs/EVIDENCE.md) | Every recorded run, real or fixture, and how to check it |
| [Development](docs/DEVELOPMENT.md) | Manual setup, commands, tests and security harnesses |
| [FAQ](docs/FAQ.md) | Short answers |
| [All documentation](docs/README.md) | Control API, deployment, security reviews, release notes and the hackathon submission |

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the checks to run and the boundaries a change
must keep. Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Security

Please report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md), and never in a public issue.

## AI tools used

- **Building Noxx:** much of the code, tests and documentation in this repository was written with **Claude Code**
  (Anthropic). A human directed and reviewed the work, approved every publication step, and owns the decisions.
  Some older commits carry a `Co-Authored-By: Claude` trailer; newer commits disclose this here instead.
- **Inside Noxx at run time:** repairs are attempted by the **Tirion** coding agent, running in a disposable VM.
  It uses a free-tier model through a restricted provider broker: Google Gemini's free tier (`gemini-helium`),
  or OpenRouter `:free` models. Every run records the model and whether real inference took place
  (`real_inference` in the morning report). Tests and demos use a deterministic provider fixture and say so.
- **Workflow and quality:** **Omega** orchestrates every run, and **SonarQube** gates both candidate changes and this
  repository's own code.

## Licence

Noxx is released under the [MIT License](LICENSE). Third-party components keep their own licences. The Tirion
executable fetched by `scripts/vm_fetch_tirion.py` is not part of this repository and ships with its own `LICENSE`.
