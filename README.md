# Noxx

**Noxx** is an overnight GitHub issue triage, reproduction, repair and verification runner, written in Python.
It started as a Night Shift hackathon project.

> **Status: development prototype, not production-ready.** Untrusted repository code is meant to run only
> inside disposable Linux VMs. The VM backend exists and is tested on a developer Mac. Since Phase 6 the
> signature-verified Linux Tirion runs inside the VM and reaches a model only through a restricted host
> broker. One real-model repair has been made and verified (Gemini free tier, 2026-12-22; see
> [docs/RELEASE.md](docs/RELEASE.md)). The dedicated service account is not installed and no independent
> security review has been done. See [Status](#status) and
> [docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md](docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md).

For each open issue in a target repository, Noxx runs a durable four-role workflow and records exactly one outcome:

- **`reproduced and fixed`**: only when every verification gate passes
- **`reproduced only`**: reproduced on the baseline, but repair or verification failed within the retry limit
- **`couldn't reproduce`**: not actionable, or did not fail on the baseline

Noxx never merges. The `night-shift` runner publishes nothing: no push, no comment, no pull request. Each
candidate change is listed in the Morning Brief for a human to review.

**Quick start** (Apple-silicon Mac): `scripts/noxx-setup`, then `scripts/noxx-start`, and open
<http://127.0.0.1:4400>. See [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md).

**Public site (read-only):** <https://noxx-ashen.vercel.app>. It has a guided tour of the real six-hour repair and its Morning Brief.

**Evidence:** the six-hour unattended run log is in [`runs/`](runs/README.md). Recorded runs, real and
fixture, are labelled in `web/evidence/` and on the public read-only site. See
[docs/RELEASE.md](docs/RELEASE.md) for the evidence index and known limitations.

---

## Status

| Area | State |
|---|---|
| Orchestrator: triage, reproduce, repair and verify roles; durable SQLite state with crash recovery; Omega workflow; morning report | **Implemented and tested** (unit and integration tests with fakes; no live GitHub or Sonar in the test suite) |
| Host hardening: Seatbelt sandbox with single-process containment; credential isolation (owner-only token files); path policy and bounded artifact import; test-oracle integrity; immutable verification manifest bound to commit and push; PR provenance and lock-protected publication; bounded parsers for tool output | **Implemented and tested**, including adversarial regression suites |
| Tirion on the host | **Refused by design** (`TIRION_UNAVAILABLE_ON_HOST`). `[tirion] host_execution` defaults to `"refuse"`; `"test-double"` exists only for in-process tests and cannot be loaded from `noxx.toml` |
| Disposable VM backend (`src/noxx/vm/`, `vm/`): Virtualization.framework launcher, pinned Alpine guest, peer-checked result broker, ledger recovery, strict VM admission control | **Implemented and tested on real VMs** (Apple silicon, developer account). Boundary, broker, lifecycle and supply-chain attacks are scripted under `scripts/` |
| Real Tirion in the VM (Phase 6): signature-verified Tirion v0.5.0.983 in the pinned guest-v5 image; guest loopback relay; restricted host provider broker (one HTTPS host, one Chat Completions path, strict body allowlist, pinned `:free` model, request/token/daily budgets, owner-only key file); `TirionPipeline` (repair in guest-v5, verification in guest-v4) | **Implemented; one real-model repair verified.** On 2026-12-22 `gemini-helium` (Gemini free tier, $0) repaired a mirror of `rbarrois/python-semanticversion#161` in 12 requests. The unchanged reproducer and the existing tests passed in a fresh VM, and the local SonarQube gate was OK for the exact candidate. OpenRouter's free models answered every request with HTTP 429. Otherwise tested with a fake provider |
| Mock LLM broker, guest repair adapter, mock end-to-end pipeline | **Mock-only.** A deterministic model, no external service, no credentials. It demonstrates the protocol and the rule that verification stays authoritative; it is **not** autonomous repair |
| `noxx-vmd` service daemon and the `_noxxvm` launchd deployment (`deploy/macos/`) | **Implemented; deployment prepared but not installed.** Tested only in same-user development mode, which is not equivalent to the intended deployment |
| `noxx night-shift`: Omega-orchestrated queue and label-watch runs on GitHub issues, every stage in a disposable VM; cancel, replay authorization, crash resume, Morning Brief | **Implemented.** Runs executed on real VMs with no model, with the deterministic fixture provider, and with Gemini (one verified repair). A six-hour unattended watch run completed on 2026-12-22 (log in [`runs/`](runs/README.md)). The legacy host pipeline commands are disabled |
| Local workspace (`web/`): overview, step-by-step setup checks, a four-step New shift wizard (repository, issues, model and limits, review and start), cancel, authorize a replay, resume, Mission Control and the engineering Morning Brief; plus a guided tour of a real recorded repair | **Implemented; tested end to end in a browser against real runs** (see [docs/CONTROL.md](docs/CONTROL.md)). Local only; not independently reviewed |
| Recorded demo (`/demo`) | **Read-only** replays of exported runs, with their hashes |

**Outstanding production security requirements:**
1. Install and verify the `_noxxvm` service account and LaunchDaemon on a disposable machine.
2. Get an independent security review (use the external review guide).
3. Repeat real-provider repairs beyond the first one. Free tiers allow about one repair a day.
4. Route `night-shift`'s VMs through the `noxx-vmd` service instead of same-user development mode.
5. Make the launcher build reproducible, or decide on a binary pinning policy.

---

## Architecture

1. **Triage (`noxx.roles.triage`).** Checks actionability, finds suspected files and reproduction hints.
2. **Reproduction (`noxx.roles.reproduce`).** Writes a standalone reproducer outside the writable worktree, locks it, records its SHA-256, and requires it to **fail on the baseline**. Inputs are taken from Git blobs, and test integrity is checked.
3. **Repair (`noxx.roles.repair`).** Runs the repair agent up to `max_repair_attempts`, gated by path policy and isolated verification. While Tirion is refused on the host, repair cannot succeed on a live run.
4. **Verification (`noxx.roles.verify`, `noxx.roles.isolated_gates`).** Re-checks every gate from Git blobs: the reproducer failed on the baseline and is byte-identical; it passes after the patch; the existing tests pass; the SonarQube Quality Gate passes, scoped to the analysis, with no project-level fallback. Only then does the publisher commit, push and open a draft PR, under an immutable verification manifest.

**Orchestration and durability.** `noxx.omega_runtime`, `noxx.state` and `omega/` (Omega workflow and manifest). Per-issue checkpoints, an idempotent side-effect journal and bounded publication leases live in SQLite (WAL). Interrupted runs resume without repeating stages or duplicating PRs.

**Disposable VM backend.** `noxx-vmctl` is ad-hoc signed and carries only the virtualization entitlement. The guest gets:
- a read-only input disk;
- entropy;
- an output-only console;
- guest-to-host vsock on listed single-use ports.

There is **no NIC, no shared folder, no USB and no GPU**. `VmSupervisor` checks the launcher and image hashes against `src/noxx/vm/pins.json`, binds results to the job's step order, and accepts only the launcher process as the broker peer. It reclaims orphaned VMs safely, and `Admission` holds a strict cross-process limit (default 1 VM). `noxx-vmd` exposes the supervisor over one Unix socket, with a peer-UID allow-list, for the dedicated service account.

---

## Project layout

```text
Noxx/
├── pyproject.toml, noxx.toml.example, .env.example
├── omega/                         # Omega workflow (TypeScript) and manifest; build with npm ci + npm run build
├── src/noxx/
│   ├── cli.py, pipeline.py, stage_cli.py, omega_runtime.py, state.py, report.py, models.py, config.py
│   ├── sandbox.py, containment.py, credentials.py      # host isolation and credential sourcing
│   ├── git_ops.py, path_policy.py, artifact_reader.py  # Git operations, path policy, bounded import
│   ├── test_integrity.py, oracle_integrity.py, oracle_harness.py, reproducer_guard.py
│   ├── publication.py, publisher.py, publication_errors.py, github_client.py
│   ├── bounded_parsers.py, sonarqube.py, tirion_runner.py, logging_utils.py
│   ├── roles/                     # triage, reproduce, repair, verify, isolated_gates
│   └── vm/                        # supervisor, admission, llm_broker (mock), mock_pipeline, service, backend, pins.json
├── vm/
│   ├── vmctl.swift, vmctl.entitlements   # VM launcher source
│   ├── guest/                     # init, agent.py, probe.py, llm_adapter.py (mock adapter)
│   └── service/noxx-vmd           # production launcher for the service (root-owned install only)
├── deploy/macos/                  # _noxxvm launchd deployment kit (prepared, not installed)
├── scripts/                       # image fetch/build, acceptance harnesses, attack scripts, regression runner
├── docs/security/                 # external security review guide
└── tests/                         # [U] unit/mocked and [B] real-VM tests
```

---

## Setup

### 1. Prerequisites

- Python 3.11+ (developed and tested on 3.12)
- Node.js `>= 22.18.0` and npm. These are **required for the test suite**, because the Omega integration tests run the compiled workflow.
- `git`
- For live runs only: an authenticated GitHub CLI (`gh auth login`), plus `sonar-scanner` and a Sonar token
- For the VM backend only: an Apple-silicon Mac and the Xcode Command Line Tools (`swiftc`, `codesign`)

### 2. Install Noxx

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 3. Build the Omega workflow (required before running the tests)

The build is reproducible from the committed `omega/package-lock.json`. No install scripts run, and
`omega/dist/` and `omega/node_modules/` are never committed.

```bash
cd omega
npm ci --ignore-scripts
npm run typecheck
npm run build        # writes omega/dist/workflow.js
cd ..
```

### 4. Configure

```bash
cp noxx.toml.example noxx.toml     # local only: noxx.toml is gitignored and must never be committed
cp .env.example .env               # likewise gitignored
```

Prefer owner-only token files (`chmod 600`), referenced with `token_file` in `noxx.toml`, over
environment variables. Tokens are read at the moment of use and handed only to the trusted child process
that needs them.

### 5. (Optional) Build the disposable-VM backend

`scripts/noxx-setup --vm` runs all of these steps (guest-v4 and the Tirion guest-v5) and checks every hash against the
pins; it verifies, and never replaces, a launcher or image that already exists. The individual commands are below
(the same as the review guide §3.1). Use the project's interpreter (`.venv/bin/python`, Python 3.11+): the
macOS system `python3` is 3.9 and cannot run `vm_fetch_tirion.py`. Artifacts go to `$NOXX_VM_DIR`, default
`~/.noxx-dev/vm`, mode 0700, and are never committed. The image hashes must match `src/noxx/vm/pins.json`.

```bash
export NOXX_VM_DIR=$HOME/.noxx-dev/vm; mkdir -p -m 700 $NOXX_VM_DIR/bin $NOXX_VM_DIR/images
xcrun swiftc -O -swift-version 5 vm/vmctl.swift -o $NOXX_VM_DIR/bin/noxx-vmctl
codesign -f -s - --entitlements vm/vmctl.entitlements $NOXX_VM_DIR/bin/noxx-vmctl
.venv/bin/python -I scripts/vm_fetch_alpine.py $NOXX_VM_DIR/images/alpine-3.25          # signed Alpine packages
.venv/bin/python -I scripts/vm_build_image.py $NOXX_VM_DIR/images/alpine-3.25 $NOXX_VM_DIR/images/guest-v4
```

The pinned launcher reproduces bit for bit with Apple Swift 6.1.2, and the guest images reproduce from the
signed Alpine packages (checked 2026-12-22). A Swift build is not bit-reproducible across toolchains. If your launcher hash differs from `pins.json`,
the supervisor refuses it. Review the source and decide deliberately whether to pin your own build.

### 6. (Optional) Start a local Omega server

`omega serve` requires `OMEGA_SERVE_TOKEN` (or `--token-file`). Noxx reads `OMEGA_TOKEN` (`[omega].token_env`).
Use the same ephemeral local token for both. `workflow.ts` detects the repository root and `.venv/bin/python`
unless `NOXX_ROOT` / `NOXX_PYTHON` are set.

```bash
cd omega
export OMEGA_SERVE_TOKEN="replace-with-local-bearer-token"
export OMEGA_TOKEN="$OMEGA_SERVE_TOKEN"
npm run serve
```

Then set `enabled = true` under `[omega]` in `noxx.toml`.

---

## Local workspace

`scripts/noxx-start` serves the workspace on `127.0.0.1:4400` with execution control on. It opens on an overview that
leads to setup, a new shift or the latest report. It is a front end to
the commands below: it composes and validates plans, and calls `noxx night-shift`. It has no orchestrator of
its own. The public website and the recorded demo (`scripts/noxx-start --demo`, or a static deployment of
`web/`) cannot execute anything. See [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) and
[docs/CONTROL.md](docs/CONTROL.md).

## Run commands

There is one execution path: **`noxx night-shift`**. Real Omega (`omega serve`, the `noxx-vm-issue-pipeline`
workflow) orchestrates triage, reproduce, repair and verify. Every stage that runs repository code or Tirion
runs in a disposable VM.

```bash
noxx night-shift run    --plan PLAN.json --state-dir DIR   # start; re-run the same command after any crash
noxx night-shift status --state-dir DIR
noxx night-shift authorize-replay --state-dir DIR --issue N --attempt K --by NAME --reason TEXT
noxx night-shift report --state-dir DIR                    # DIR/morning-report.md and .json
```

`run` is idempotent. It re-attaches to the same Omega store and continues interrupted runs. It never repeats
finished stages. It never replays a repair attempt whose outcome is uncertain unless that replay has been
authorized. The timestamped log is `DIR/night-shift.log` (also `DIR/events.jsonl`).

For a worked plan, see `examples/night-shift/semver-161/plan.example.json`: a real GitHub issue with an
operator-written reproducer and `provider.mode = "disabled"`. Inference is never mocked silently: a plan must
name `disabled`, `fixture` (a deterministic test fixture, only in plans marked `"fixture": true` or for tests)
or `openrouter`.

The legacy host pipeline commands (`run-one`, `run-queue`, `resume`) are **disabled**. They exit 2 and point
here. `noxx report --config noxx.toml` and `approve-exec` remain.

---

## Running tests

After step 3 (Omega build):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

- Tests marked `[B]` boot real disposable VMs. They are **skipped, with the reason**, when the VM backend (step 5) is not provisioned.
- Tests marked `[U]` use mocked peers or no VM at all.

Security acceptance harnesses, which need the VM backend:

```bash
python3 -I -B scripts/phase2_vm_acceptance.py "$TMPDIR/noxx-p2"    # guest boundary, broker, lifecycle, provenance
python3 -I -B scripts/phase4_acceptance.py "$TMPDIR/noxx-p4"        # mock broker, end-to-end issues, admission
/bin/sh scripts/phase5_daemon_smoke.sh                               # service daemon and production launcher
NOXX_HOSTILE_VM_DIR=<hostile scratch VM dir> /bin/sh scripts/phase5_regression.sh   # everything, plus the full suite
```

The hostile image used by the Phase 3 attack scripts is described in `scripts/phase3_attacks/README.md`.

### Real Tirion in the VM (Phase 6)

Build the Tirion guest image. The fetcher verifies the release with GnuPG **and** a stdlib OpenPGP verifier
against `src/noxx/vm/tirion_pins.json`; nothing is executed on the host:

```bash
.venv/bin/python -I scripts/vm_fetch_alpine.py $NOXX_VM_DIR/images/alpine-3.25-v5 --with git
.venv/bin/python -I scripts/vm_fetch_tirion.py $NOXX_VM_DIR/tirion-v0.5.0.983          # needs gpg (brew install gnupg)
.venv/bin/python -I scripts/vm_build_image.py $NOXX_VM_DIR/images/alpine-3.25-v5 $NOXX_VM_DIR/images/guest-v5 \
    --tirion $NOXX_VM_DIR/tirion-v0.5.0.983                                    # must match src/noxx/vm/pins-tirion.json
```

The free model key never enters the repository, the environment, the command line or the guest. Create a key
at https://openrouter.ai/keys (set a credit limit of 0), then store it in an owner-only file **outside** the repository:

```bash
mkdir -p -m 700 ~/.noxx-secrets
( umask 077; read -rs -p "OpenRouter key: " K; printf '%s\n' "$K" > ~/.noxx-secrets/openrouter.key; unset K ); echo
python3 -I -B scripts/phase6_real_repair.py --key-file ~/.noxx-secrets/openrouter.key \
    --model z-ai/glm-5.3:free --out "$TMPDIR/noxx-p6-real"                     # dry run: checks only, sends nothing
```

Add `--i-understand-this-sends-real-requests` for the one real attempt. Each run is capped at 20 requests by
default, and a host-wide quota allows 45 of OpenRouter's 50 free requests per day.

## AI tools used

- **Building Noxx:** much of the code, tests and documentation in this repository was written with **Claude Code**
  (Anthropic). A human directed and reviewed the work, approved every publication step, and owns the decisions.
  Some older commits carry a `Co-Authored-By: Claude` trailer; newer commits disclose this here instead.
- **Inside Noxx at run time:** repairs are attempted by the **Tirion** coding agent, running in a disposable VM.
  It uses a free-tier model through a restricted provider broker: Google Gemini's free tier (`gemini-helium`),
  or OpenRouter `:free` models. Every run records the model and whether real inference took place
  (`real_inference` in the morning report). Tests and demos use a deterministic provider fixture and say so.

## Licence

Noxx is released under the [MIT License](LICENSE). Third-party components keep their own licences. The Tirion
executable fetched by `scripts/vm_fetch_tirion.py` is not part of this repository and ships with its own `LICENSE`.
