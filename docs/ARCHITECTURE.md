# Architecture

Noxx is a local runtime. A night shift runs on one Apple-silicon Mac: the host runs only Noxx's own code, and
everything that executes repository code or the coding agent runs in a disposable Linux VM. This page describes
the pieces and their boundaries. For the four roles in detail see [AGENTS.md](AGENTS.md), and for what a "verified"
repair means see [VERIFICATION.md](VERIFICATION.md).

<p align="center"><img src="assets/readme/architecture.svg" alt="Noxx architecture: host, Omega, four stages, disposable VMs, provider broker and SonarQube gate" width="100%"></p>

## The night-shift path

1. **`noxx night-shift run`** reads a validated plan: a repository pinned to one commit, the issues (or a label to
   watch), the provider and its budgets. The workspace in `web/` only writes plans and calls this command.
2. **Omega** (`omega serve`, workflow `noxx-vm-issue-pipeline` in [`omega/src/workflow.ts`](../omega/src/workflow.ts))
   runs the four stages of each issue as durable, checkpointed steps. Each step calls
   `python -m noxx.vm.stage_cli --stage <name>`.
3. **The RunStore** ([`src/noxx/vm/run_store.py`](../src/noxx/vm/run_store.py)) pins the spec and writes one sealed,
   hash-chained record per stage. A re-executed stage returns its stored record instead of repeating the work, so
   a run killed at any point resumes without duplicating stages. A repair attempt whose outcome is uncertain is
   replayed only after an operator authorizes it.
4. **Disposable VMs** ([`src/noxx/vm/supervisor.py`](../src/noxx/vm/supervisor.py)) run reproduce, repair and
   verify. Each VM has no network card and no shared folder. It receives a read-only input disk and talks to the
   host only over listed vsock ports.
5. **The provider broker** ([`src/noxx/vm/provider_broker.py`](../src/noxx/vm/provider_broker.py)) is the repair VM's
   only path to a model. It accepts one request shape on one path to one HTTPS host, pins the model and enforces
   request, token and daily budgets. The key stays in an owner-only file on the host.
6. **The SonarQube gate** ([`src/noxx/vm/sonar_gate.py`](../src/noxx/vm/sonar_gate.py)) scans the exact candidate
   commit, materialized from Git objects, and accepts only the analysis of that revision.
7. **The Morning Brief** is written from the sealed records by deterministic code. Nothing is published.

## Implementation status

| Area | State |
|---|---|
| Orchestrator: triage, reproduce, repair and verify roles; durable SQLite state with crash recovery; Omega workflow; morning report | **Implemented and tested** (unit and integration tests with fakes; no live GitHub or Sonar in the test suite) |
| Host hardening: Seatbelt sandbox with single-process containment; credential isolation (owner-only token files); path policy and bounded artifact import; test-oracle integrity; immutable verification manifest bound to commit and push; PR provenance and lock-protected publication; bounded parsers for tool output | **Implemented and tested**, including adversarial regression suites |
| Tirion on the host | **Refused by design** (`TIRION_UNAVAILABLE_ON_HOST`). `[tirion] host_execution` defaults to `"refuse"`; `"test-double"` exists only for in-process tests and cannot be loaded from `noxx.toml` |
| Disposable VM backend (`src/noxx/vm/`, `vm/`): Virtualization.framework launcher, pinned Alpine guest, peer-checked result broker, ledger recovery, strict VM admission control | **Implemented and tested on real VMs** (Apple silicon, developer account). Boundary, broker, lifecycle and supply-chain attacks are scripted under `scripts/` |
| Real Tirion in the VM (Phase 6): signature-verified Tirion v0.5.0.983 in the pinned guest-v5 image; guest loopback relay; restricted host provider broker (one HTTPS host, one Chat Completions path, strict body allowlist, pinned `:free` model, request/token/daily budgets, owner-only key file); `TirionPipeline` (repair in guest-v5, verification in guest-v4) | **Implemented; one real-model repair verified.** On 2026-12-22 `gemini-helium` (Gemini free tier, $0) repaired a mirror of `rbarrois/python-semanticversion#161` in 12 requests. The unchanged reproducer and the existing tests passed in a fresh VM, and the local SonarQube gate was OK for the exact candidate. OpenRouter's free models answered every request with HTTP 429. Otherwise tested with a fake provider |
| Mock LLM broker, guest repair adapter, mock end-to-end pipeline | **Mock-only.** A deterministic model, no external service, no credentials. It demonstrates the protocol and the rule that verification stays authoritative; it is **not** autonomous repair |
| `noxx-vmd` service daemon and the `_noxxvm` launchd deployment (`deploy/macos/`) | **Implemented; deployment prepared but not installed.** Tested only in same-user development mode, which is not equivalent to the intended deployment |
| `noxx night-shift`: Omega-orchestrated queue and label-watch runs on GitHub issues, every stage in a disposable VM; cancel, replay authorization, crash resume, Morning Brief | **Implemented.** Runs executed on real VMs with no model, with the deterministic fixture provider, and with Gemini (one verified repair). A six-hour unattended watch run completed on 2026-12-22 (log in [`runs/`](../runs/README.md)). The legacy host pipeline commands are disabled |
| Local workspace (`web/`): overview, step-by-step setup checks, a four-step New shift wizard (repository, issues, model and limits, review and start), cancel, authorize a replay, resume, Mission Control and the engineering Morning Brief; plus a guided tour of a real recorded repair | **Implemented; tested end to end in a browser against real runs** (see [docs/CONTROL.md](CONTROL.md)). Local only; not independently reviewed |
| Recorded demo (`/demo`) | **Read-only** replays of exported runs, with their hashes |

**Outstanding production security requirements:**
1. Install and verify the `_noxxvm` service account and LaunchDaemon on a disposable machine.
2. Get an independent security review (use the external review guide).
3. Repeat real-provider repairs beyond the first one. Free tiers allow about one repair a day.
4. Route `night-shift`'s VMs through the `noxx-vmd` service instead of same-user development mode.
5. Make the launcher build reproducible, or decide on a binary pinning policy.

## Components in detail

1. **Triage (`noxx.roles.triage`).** Checks actionability, finds suspected files and reproduction hints.
2. **Reproduction (`noxx.roles.reproduce`).** Writes a standalone reproducer outside the writable worktree, locks it, records its SHA-256, and requires it to **fail on the baseline**. Inputs are taken from Git blobs, and test integrity is checked.
3. **Repair (`noxx.roles.repair`).** Runs the repair agent up to `max_repair_attempts`, gated by path policy and isolated verification. While Tirion is refused on the host, repair cannot succeed on a live run.
4. **Verification (`noxx.roles.verify`, `noxx.roles.isolated_gates`).** Re-checks every gate from Git blobs: the reproducer failed on the baseline and is byte-identical; it passes after the patch; the existing tests pass; the SonarQube Quality Gate passes, scoped to the analysis, with no project-level fallback. In the legacy host pipeline, only then did the publisher commit, push and open a draft PR, under an immutable verification manifest. That pipeline is disabled. `noxx night-shift`, the only execution path, publishes nothing: a verified candidate is listed in the Morning Brief for a human to review.

**Orchestration and durability.** `noxx.omega_runtime`, `noxx.state` and `omega/` (Omega workflow and manifest). Per-issue checkpoints, an idempotent side-effect journal and bounded publication leases live in SQLite (WAL). Interrupted runs resume without repeating stages or duplicating PRs.

**Disposable VM backend.** `noxx-vmctl` is ad-hoc signed and carries only the virtualization entitlement. The guest gets:
- a read-only input disk;
- entropy;
- an output-only console;
- guest-to-host vsock on listed single-use ports.

There is **no NIC, no shared folder, no USB and no GPU**. `VmSupervisor` checks the launcher and image hashes against `src/noxx/vm/pins.json`, binds results to the job's step order, and accepts only the launcher process as the broker peer. It reclaims orphaned VMs safely, and `Admission` holds a strict cross-process limit (default 1 VM). `noxx-vmd` exposes the supervisor over one Unix socket, with a peer-UID allow-list, for the dedicated service account.

## Project layout

```text
Noxx/
├── src/noxx/
│   ├── vm/                 # the night-shift runtime
│   │   ├── night_shift.py, night_watch.py   # `noxx night-shift`: queue and label-watch drivers
│   │   ├── stage_cli.py                     # the four stages, as Omega runs them
│   │   ├── run_store.py                     # sealed, hash-chained stage records; pinned spec; budgets
│   │   ├── supervisor.py, admission.py, backend.py, service.py   # disposable VM lifecycle and limits
│   │   ├── tirion_pipeline.py, tirion_guest.py                   # repair with Tirion in guest-v5
│   │   ├── provider_broker.py, provider_fixture.py               # the only path to a model; test fixture
│   │   ├── sonar_gate.py                    # SonarQube gate for the exact candidate commit
│   │   └── pins.json, pins-tirion.json, tirion_pins.json         # launcher, image and release pins
│   ├── roles/              # triage, reproduce, repair, verify, isolated_gates (shared rules)
│   ├── cli.py, config.py, models.py, report.py, state.py, omega_runtime.py
│   ├── sandbox.py, containment.py, credentials.py, path_policy.py, artifact_reader.py
│   ├── test_integrity.py, oracle_integrity.py, oracle_harness.py, reproducer_guard.py
│   ├── bounded_parsers.py, sonarqube.py, git_ops.py, github_client.py
│   └── publication.py, publisher.py, publication_errors.py, tirion_runner.py   # legacy host pipeline (disabled)
├── omega/                  # Omega workflow `noxx-vm-issue-pipeline` (TypeScript)
├── vm/                     # VM launcher source (Swift), guest init and agent, provider relay, service launcher
├── web/                    # workspace and public site (Next.js); web/evidence holds the recorded runs
├── runs/                   # the six-hour run log
├── examples/               # a worked plan and a reproducer harness for python-semanticversion #161
├── scripts/                # noxx-setup, noxx-start, image builds, acceptance harnesses, attack scripts
├── deploy/macos/           # _noxxvm launchd deployment kit (prepared, not installed)
├── docs/                   # product, architecture, security and release documentation
└── tests/                  # [U] unit and mocked tests, [B] real-VM tests
```
