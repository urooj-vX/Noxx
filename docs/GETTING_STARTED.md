# Getting started

This guide takes you from a fresh checkout to a real overnight run on a public GitHub issue, and then to its
Morning Brief. Everything runs on your own Mac. There is no Noxx cloud service and no account to create.

> Noxx is a development prototype. Read [Implementation status](ARCHITECTURE.md#implementation-status) and the
> [known limitations](RELEASE.md#known-limitations) before pointing it at a
> repository you care about.

## What you get

| Piece | Where it runs | What it does |
|---|---|---|
| **Runtime** (`noxx night-shift`, Omega, disposable VMs) | Your Mac | Reproduces, repairs and verifies issues. The only thing that executes code. |
| **Workspace** (`web/`, served on `127.0.0.1`) | Your Mac | Connects repositories, starts and controls runs, shows Mission Control and the Morning Brief. It calls the runtime's own CLI; it does not orchestrate anything itself. |
| **Recorded demo** (`/demo`) | Anywhere | Read-only replays of recorded runs, exported with their hashes. Nothing executes. |

Deploying the website (for example the recorded demo) does **not** deploy the runtime. Starting a run always
needs the runtime on the same machine as the workspace.

## Requirements

- A Mac with **Apple silicon** running macOS 12 or later (the oldest release with the Virtualization APIs Noxx uses; only macOS 15 has been tested). The guest images and Tirion are arm64 Linux. Disposable VMs use Apple's
  Virtualization framework, so Intel Macs, Linux and Windows can only view the recorded demo.
- About 2 GB free disk for the VM images, plus room for the repositories you run on.
- **Python 3.11+**, **Node.js 22.18+**, **git**, and the Xcode Command Line Tools (`xcode-select --install`).
- The **GitHub CLI** (`gh`), signed in with `gh auth login`. Noxx only reads public repositories and issues
  through it; it never pushes, comments or opens pull requests.
- Optional, only to let Noxx attempt repairs: a free model key (see [Models](#models)). Without one, Noxx
  still reproduces and verifies, and reports "repair not attempted".

## 1. Set up (once)

```bash
git clone https://github.com/urooj-vX/Noxx.git
cd Noxx
scripts/noxx-setup
```

`noxx-setup` creates `.venv`, installs Noxx into it, builds the Omega workflow and the workspace, and creates
owner-only directories under `~/.noxx-dev`. It is safe to re-run. It needs no administrator rights and
reads no credentials.

At the end it prints a short readiness list. The first time, also build the disposable-VM backend:

```bash
brew install gnupg            # verifies the Tirion release (a second, independent check)
scripts/noxx-setup --vm
```

`--vm` downloads signature-verified Alpine packages and the Tirion release, builds the VM launcher and two
guest images into `~/.noxx-dev/vm`, and checks each hash against the pins in `src/noxx/vm/`. It needs the
Xcode Command Line Tools and about 500 MB. A launcher or image that already exists is verified, never
replaced. If the launcher's hash differs (a different Swift toolchain), the runtime refuses it; see
[DEVELOPMENT.md](DEVELOPMENT.md#5-optional-build-the-disposable-vm-backend).

## 2. Start the workspace

```bash
scripts/noxx-start
```

Then open <http://127.0.0.1:4400>. To view only the recorded demo, with execution control off, run
`scripts/noxx-start --demo`.

The workspace listens on `127.0.0.1` only. Execution control works only when the page is opened through
`127.0.0.1` or `localhost`, from a page served by this same process. See [CONTROL.md](CONTROL.md).

## 3. Your first night shift

The workspace opens on the **Overview**. It says in one sentence whether Noxx is ready, working, finished or
stopped early, and offers the one action that fits.

- **Setup** (`/live/setup`) checks this Mac live: platform, install, VM images, the connected workspace, the GitHub
  CLI and an optional model key. Each step shows its command, how to tell it worked and what the Mac reports
  now. Press **Check again** after running a command. The model-key step is optional and can be skipped.
- **New shift** (`/live/launch`) is a four-step wizard. A step unlocks only when the one before it is valid, and
  **Back** keeps your choices. An unfinished draft is kept in the browser.
  1. **Repository.** Pick a connected repository or paste a public GitHub URL. Noxx reads the repository's
     metadata and pins the default branch's current commit. To try a real issue straight away, use
     `rbarrois/python-semanticversion`.
  2. **Issues.** Issues that come with a failing test are listed as **Ready to work on**; the rest are collapsed
     under **need a reproducer first**. Issue #161 of `python-semanticversion` ships with a reproducer, so it
     is ready out of the box. Alternatively, **watch a label**: for the whole shift, Noxx checks for open issues
     with that label and works on the ready ones.
  3. **Model and limits.** The default is **No model**: issues are reproduced and verified, and no repair is
     attempted, at $0. A free provider (Gemini or OpenRouter) appears only once its key file is in place and
     owner-only. Gemini also asks you to confirm that the key's project has no billing account. Choose the run
     length (1 to 12 hours). Under **Advanced limits**, set requests per issue (1 to 20), repair attempts (1 to 3)
     and minutes per attempt. The page states the most the shift can spend.
  4. **Review and start.** The workspace writes the plan to `~/.noxx-dev/plans/`, and the runtime's own
     validator reads it back. The plan card shows exactly what was validated, with a preflight of the local
     checks. Type the plan's name to confirm, then **Start run**.
- **Mission Control** opens on the new run. You can close the browser or stop the workspace: the run keeps
  going. When you come back, the Overview shows the state recorded by the runtime, and any verified fixes
  waiting for your review.
- **Morning Brief.** When the run ends, open the report from the Overview or Mission Control. It is an
  engineering handover in five sections: summary, issue-by-issue analysis, verification, operations and human
  handover. You can copy it as Markdown, download it, print it, or open the runtime's own `morning-report.md`.

To see the whole journey without setting anything up, take the guided tour of a real recorded repair at `/tour`.

## Making an issue eligible

Noxx never writes its own reproducer, because a test it wrote could be rigged to pass. An issue becomes
eligible when you supply a test that fails because of the bug.

1. Put the harness in `~/.noxx-dev/workspace/harness/<owner>__<name>/`. Name the description
   `<issue>.json`, and put the files it lists under `<issue>/`.
2. Use `examples/harness/rbarrois__python-semanticversion/161.json` as the template. Its fields are:
   - `reproducer`: the path, inside the repository, where the failing test is placed;
   - `tests`: the command (an argv list) that runs the test suite;
   - `expected_failure`: the text the failure must contain;
   - `protected`: paths a repair may not change;
   - `harness_files`: which harness files go where in the repository.

Before attempting any repair, Noxx runs the reproducer on the pinned commit. If it does not fail, nothing is
repaired.

## Models

"No model" makes no request to any provider. The other options appear only when their key file exists and is
owner-only (`chmod 600`):

| Provider | Key file | Notes |
|---|---|---|
| OpenRouter, free model | `~/.noxx-secrets/openrouter.key` | Only a `:free` model is allowed. Requests are counted against a daily quota file. |
| Google Gemini, free tier | `~/.noxx-secrets/gemini.key` | You must confirm that the key's project has no billing account linked. |

The browser never sees a key and cannot choose a key path or a model: both come from the workspace's
environment. Model requests go only through the runtime's restricted broker, from inside the VM.

## Running from the command line instead

The workspace is a front end to the same commands, which you can run directly:

```bash
.venv/bin/noxx night-shift run    --plan ~/.noxx-dev/plans/PLAN.json --state-dir ~/.noxx-dev/runs/RUN
.venv/bin/noxx night-shift status --state-dir ~/.noxx-dev/runs/RUN
.venv/bin/noxx night-shift cancel --state-dir ~/.noxx-dev/runs/RUN --by NAME --reason TEXT
.venv/bin/noxx night-shift report --state-dir ~/.noxx-dev/runs/RUN
```

Runs started this way also appear in the workspace, because it reads `~/.noxx-dev/runs`.

## A deterministic fixture run (for testing)

`scripts/noxx_fixture_plan.py` builds a small local repository and a plan whose "model" is a recorded
fixture. It exercises every stage in real VMs, but **no real model is involved**, and the workspace labels the
run as a fixture.

```bash
.venv/bin/python scripts/noxx_fixture_plan.py --delay-seconds 20
```

The plan appears under **Saved plans** at the bottom of the New shift page.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Execution control is off" | Start with `scripts/noxx-start`, not `npm run dev`, and open `http://127.0.0.1:4400`. |
| "Host not allowed" (421) | Open the workspace as `127.0.0.1` or `localhost`. Other host names are refused on purpose (DNS-rebinding protection). |
| "GitHub CLI signed in" is red | Run `gh auth login`. |
| An issue is "Not eligible" | Add a reproducer harness for it (see "Making an issue eligible"). |
| VM launcher or guest images are red | Run `scripts/noxx-setup --vm`. |
| Runs directory is not owner-only | `chmod 700 ~/.noxx-dev/runs` |
| "another driver holds this state dir" | That run is already executing. Open it in Mission Control instead of starting it again. |
| A run shows "stopped unexpectedly" | Its driver was killed (for example, the Mac restarted). Use **Resume run**. Finished stages are not repeated, and an uncertain repair attempt is replayed only after you authorize it. |
