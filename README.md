# Noxx

**Noxx** is an autonomous overnight GitHub issue triage, reproduction, repair, and verification runner built in Python for the Night Shift hackathon.

For each open issue in a target repository, Noxx executes a durable four-role workflow and records exactly one outcome:

- **`reproduced and fixed`** — verified only when all 5 mandatory checks pass
- **`reproduced only`** — reproduced on baseline, but repair or verification failed within the retry limit
- **`couldn't reproduce`** — non-actionable or did not fail on baseline

---

## Architecture

Noxx keeps its own code isolated from the target repository fork and enforces strict boundaries between roles:

1. **Triage (`noxx.roles.triage`)** — Checks actionability, extracts suspected files in the target worktree, and extracts reproduction hints.
2. **Investigation / Reproduction (`noxx.roles.reproduce`)** — Writes a standalone reproducer test **outside** Tirion's writable git worktree (`<runtime_dir>/reproducers/issue-<N>/`), locks it read-only (`0444`), records its SHA-256 hash, and runs it in a secret-free sandbox to prove it **fails on baseline**.
3. **Repair (`noxx.roles.repair`)** — Runs **Tirion** (`tirion --prompt ... --format result-json`) inside an isolated git worktree (`<runtime_dir>/worktrees/issue-<N>/`) up to `max_repair_attempts`. Failing reproducer output, existing test failures, and SonarQube Quality Gate issues are fed back to Tirion on each retry. Reproducer hashes are verified before and after every attempt.
4. **Verification (`noxx.roles.verify`)** — Re-checks all 5 gates unconditionally:
   - Original reproducer failed on baseline
   - Reproducer SHA-256 hash is unchanged before and after execution
   - Reproducer test passes after the patch (in secret-free sandbox)
   - Relevant existing tests pass after the patch (in secret-free sandbox)
   - SonarQube Quality Gate passes (`status == "OK"`)
   Only if all 5 pass does Noxx commit/push the branch on your fork and open a **draft PR** (`gh pr create --draft`). Noxx never auto-merges.

**Orchestration & Durability (`noxx.omega_runtime`, `noxx.state`, `omega/`)**
- Uses **Omega** (`omega-client` + `omega/omega.studio.json` + `omega/src/workflow.ts`) for agent/workflow orchestration and thread tracking.
- Persists per-issue stage checkpoints and an idempotent side-effect journal in SQLite (`<runtime_dir>/state.db`, WAL mode) so interrupted runs resume cleanly after process restart without repeating completed stages or duplicating draft PRs.

**Sandbox & Credential Isolation (`noxx.sandbox`)**
- Target repository tests run with an allowlisted environment, an isolated temporary `HOME`, and disabled global git config (`GIT_CONFIG_GLOBAL=/dev/null`).
- `GH_TOKEN`, `GITHUB_TOKEN`, `SONAR_TOKEN`, `OMEGA_TOKEN`, and LLM API keys are stripped from the sandbox.

**Reporting & Logs (`noxx.report`, `noxx.logging_utils`)**
- Writes timestamped JSONL logs to `<runtime_dir>/logs/run-<run_id>.jsonl`.
- Generates a plain-code one-page Markdown summary at `<runtime_dir>/morning_report.md` (no extra agent).

---

## Project Layout

```text
Noxx/
├── pyproject.toml
├── noxx.toml.example
├── .env.example
├── omega/                    # Pin-locked Omega Studio TypeScript workflow & manifest
│   ├── package.json
│   ├── package-lock.json
│   ├── tsconfig.json
│   ├── omega.studio.json
│   └── src/workflow.ts
├── src/noxx/
│   ├── cli.py                # CLI: run-one, run-queue, resume, report
│   ├── config.py
│   ├── models.py
│   ├── state.py              # SQLite durable checkpoints & side-effect journal
│   ├── omega_runtime.py      # omega-client integration & retry driver
│   ├── sandbox.py            # Secret-free isolated test runner
│   ├── reproducer_guard.py   # External reproducer storage + SHA-256 verification
│   ├── git_ops.py            # Target fork & per-issue git worktrees
│   ├── github_client.py      # Host-only gh CLI wrapper (draft PRs only)
│   ├── tirion_runner.py      # Headless Tirion CLI runner
│   ├── sonarqube.py          # sonar-scanner + Quality Gate API check
│   ├── roles/
│   │   ├── triage.py
│   │   ├── reproduce.py
│   │   ├── repair.py
│   │   └── verify.py
│   ├── pipeline.py           # End-to-end issue & queue orchestration
│   ├── stage_cli.py          # Stage entrypoint invoked by Omega workflow
│   └── report.py             # Regular-code morning report generator
└── tests/
```

---

## Setup

### 1. Prerequisites
- Python 3.11+
- `git` and authenticated GitHub CLI (`gh auth login`)
- [Tirion](https://www.tirioncode.com) CLI installed and configured (`tirion`)
- Optional for live Omega server orchestration: Node.js `>= 22.18.0` and pinned `@future-agi/omega` / `@future-agi/omega-core` (`1.5.0`)
- Required for verified fixes (`reproduced and fixed`): SonarQube scanner (`sonar-scanner`) and `SONAR_TOKEN`

### 2. Install Noxx

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 3. Prepare Target Fork & Config

Clone your target repository fork **outside** the Noxx directory:

```bash
git clone https://github.com/<your-org>/<target-repo-fork>.git ../target-repo-fork
```

Copy the config templates and fill in your values:

```bash
cp noxx.toml.example noxx.toml
cp .env.example .env
```

Set host-only environment variables when running live against GitHub and SonarQube:

```bash
export GH_TOKEN="..."
export SONAR_TOKEN="..."
```

Provision Tirion's dedicated isolated ChatGPT OAuth authentication once (kept strictly under `<runtime_dir>/tirion_home/.tirion`, separate from `sandbox_home` and never reading host `~/.tirion`):

```bash
TIRION_HOME="$(pwd)/.noxx_runtime/tirion_home/.tirion" tirion auth login --setup
```

When prompted, select the `chatgpt-2` (`openai_codex`) profile (or update `[tirion].provider_profile` in `noxx.toml` to match your profile name) and `gpt-6-luna` so OAuth tokens are saved only inside Noxx's dedicated `TIRION_HOME`.

### 4. (Optional) Build and Start the Omega Server

Requirements: Node.js `>= 22.18.0` (`omega/package.json` pins `@future-agi/omega` `1.5.0`, `@future-agi/omega-core` `1.5.0`, `typescript`, and `@types/node`).

Install, type-check, and compile the workflow cleanly:

```bash
cd omega
npm ci
npm run typecheck
npm run build
```

To start a local `omega serve` instance on port `4100` (defaults to `8080` otherwise):
- `omega serve` requires **`OMEGA_SERVE_TOKEN`** (or `--token-file`).
- Noxx (`omega_client`) reads **`OMEGA_TOKEN`** (`[omega].token_env` in `noxx.toml`). Export both with the same ephemeral local bearer token.
- `workflow.ts` automatically detects the repo root and `.venv/bin/python` when `NOXX_ROOT` / `NOXX_PYTHON` are omitted, or you may set them explicitly:

```bash
cd omega
export OMEGA_SERVE_TOKEN="replace-with-local-bearer-token"
export OMEGA_TOKEN="$OMEGA_SERVE_TOKEN"
export NOXX_ROOT="/path/to/Noxx"
export NOXX_PYTHON="/path/to/Noxx/.venv/bin/python"
npm run serve
```

Then set `enabled = true` under `[omega]` in `noxx.toml` and export `OMEGA_TOKEN` in the shell where you run `noxx`.

---

## Run Commands

Run one end-to-end issue workflow first:

```bash
noxx run-one --config noxx.toml --issue 123
```

Run a queue of open issues from the configured repository:

```bash
noxx run-queue --config noxx.toml
```

Resume an interrupted run after a crash or process restart:

```bash
noxx resume --config noxx.toml
# or specify an explicit run ID:
noxx resume --config noxx.toml --run-id 20261217T220000Z
```

Regenerate the one-page morning report from durable state:

```bash
noxx report --config noxx.toml
```

---

## Running Tests

Run the full test suite (uses standard library `unittest` and temporary git repositories):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
