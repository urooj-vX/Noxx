# Development

How to build Noxx by hand, run its commands directly and run the test suites. For the guided path from a fresh
checkout to a first run, use [GETTING_STARTED.md](GETTING_STARTED.md). For contribution rules, see
[CONTRIBUTING.md](../CONTRIBUTING.md).

## Manual setup

`scripts/noxx-setup` (and `scripts/noxx-setup --vm`) performs these steps for you; see
[GETTING_STARTED.md](GETTING_STARTED.md). The manual steps are kept here for contributors and reviewers.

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
(the same as the [review guide](security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md) §3.1). Use the project's interpreter (`.venv/bin/python`, Python 3.11+): the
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

## Local workspace

`scripts/noxx-start` serves the workspace on `127.0.0.1:4400` with execution control on. It opens on an overview that
leads to setup, a new shift or the latest report. It is a front end to
the commands below: it composes and validates plans, and calls `noxx night-shift`. It has no orchestrator of
its own. The public website and the recorded demo (`scripts/noxx-start --demo`, or a static deployment of
`web/`) cannot execute anything. See [GETTING_STARTED.md](GETTING_STARTED.md) and
[CONTROL.md](CONTROL.md).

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
