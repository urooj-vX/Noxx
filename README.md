# Noxx

**Noxx** is an overnight GitHub issue triage, reproduction, repair and verification runner, written in Python.
It started as a Night Shift hackathon project.

> **Status: development prototype, not production-ready.** Untrusted repository code is meant to run only
> inside disposable Linux VMs. The VM backend exists and is tested on a developer Mac, but the dedicated
> service account is not installed, real Tirion has never run in a VM, the LLM path is a mock, and no
> independent security review has been done. See [Status](#status) and
> [docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md](docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md).

For each open issue in a target repository, Noxx runs a durable four-role workflow and records exactly one outcome:

- **`reproduced and fixed`**: only when every verification gate passes
- **`reproduced only`**: reproduced on the baseline, but repair or verification failed within the retry limit
- **`couldn't reproduce`**: not actionable, or did not fail on the baseline

Noxx never merges. When an issue is verified, it opens a **draft PR** on your fork.

---

## Status

| Area | State |
|---|---|
| Orchestrator: triage, reproduce, repair and verify roles; durable SQLite state with crash recovery; Omega workflow; morning report | **Implemented and tested** (unit and integration tests with fakes; no live GitHub or Sonar in the test suite) |
| Host hardening: Seatbelt sandbox with single-process containment; credential isolation (owner-only token files); path policy and bounded artifact import; test-oracle integrity; immutable verification manifest bound to commit and push; PR provenance and lock-protected publication; bounded parsers for tool output | **Implemented and tested**, including adversarial regression suites |
| Tirion on the host | **Refused by design** (`TIRION_UNAVAILABLE_ON_HOST`). `[tirion] host_execution` defaults to `"refuse"`; `"test-double"` exists only for in-process tests and cannot be loaded from `noxx.toml` |
| Disposable VM backend (`src/noxx/vm/`, `vm/`): Virtualization.framework launcher, pinned Alpine guest, peer-checked result broker, ledger recovery, strict VM admission control | **Implemented and tested on real VMs** (Apple silicon, developer account). Boundary, broker, lifecycle and supply-chain attacks are scripted under `scripts/` |
| Mock LLM broker, guest repair adapter, mock end-to-end pipeline | **Mock-only.** A deterministic model, no external service, no credentials. It demonstrates the protocol and the rule that verification stays authoritative; it is **not** autonomous repair |
| `noxx-vmd` service daemon and the `_noxxvm` launchd deployment (`deploy/macos/`) | **Implemented; deployment prepared but not installed.** Tested only in same-user development mode, which is not equivalent to the intended deployment |
| Orchestrator routed through the VM backend for live runs | **Not done.** Live runs still use the host Seatbelt path, and repair is refused because Tirion cannot run on the host |

**Outstanding production security requirements:**
1. Install and verify the `_noxxvm` service account and LaunchDaemon on a disposable machine.
2. Get an independent security review (use the external review guide).
3. Download and verify the signed Linux ARM64 Tirion build, then pin and run it in the guest with a credential-free provider relay.
4. Route the orchestrator's reproduce, repair and verify stages through the VM service.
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

The commands below are the ones in the review guide §3.1. Artifacts go to `$NOXX_VM_DIR`, default
`~/.noxx-dev/vm`, mode 0700, and are never committed. The image hashes must match `src/noxx/vm/pins.json`.

```bash
export NOXX_VM_DIR=$HOME/.noxx-dev/vm; mkdir -p -m 700 $NOXX_VM_DIR/bin $NOXX_VM_DIR/images
xcrun swiftc -O -swift-version 5 vm/vmctl.swift -o $NOXX_VM_DIR/bin/noxx-vmctl
codesign -f -s - --entitlements vm/vmctl.entitlements $NOXX_VM_DIR/bin/noxx-vmctl
python3 -I scripts/vm_fetch_alpine.py $NOXX_VM_DIR/images/alpine-3.25          # signed Alpine packages
python3 -I scripts/vm_build_image.py $NOXX_VM_DIR/images/alpine-3.25 $NOXX_VM_DIR/images/guest-v4
```

A Swift build is not bit-reproducible across toolchains. If your launcher hash differs from `pins.json`,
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

## Run commands

```bash
noxx run-one   --config noxx.toml --issue 123
noxx run-queue --config noxx.toml
noxx resume    --config noxx.toml [--run-id 20261217T220000Z]
noxx report    --config noxx.toml
```

Until the orchestrator runs through the VM backend, a live run can reproduce issues but cannot repair them,
because Tirion is refused on the host.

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
