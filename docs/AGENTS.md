# The four roles

Every issue in a night shift passes through four roles, in order. Omega runs each role as one checkpointed step
(`python -m noxx.vm.stage_cli --stage <role>`), and each role ends by writing one sealed record to the run's
RunStore. A later role refuses to start unless the record before it exists and checks out.

Only one role uses an AI model: **Repair**. Triage, Reproduce and Verify are deterministic code, so that the
model never judges its own work.

| Role | Runs in | Uses a model | Decides |
|---|---|---|---|
| 1. Triage | the host, deterministic | no | Is this issue actionable, and which failing test belongs to it? |
| 2. Reproduce | a disposable VM (`guest-v4`) | no | Does that test fail on the original code, for the expected reason? |
| 3. Repair | a disposable VM (`guest-v5`, Tirion) | yes, through the provider broker | What change might fix it? |
| 4. Verify | a fresh disposable VM (`guest-v4`), plus the SonarQube gate | no | Does the change really fix it, without breaking anything? |

## 1. Triage

Triage reads the issue and the plan, and accepts the issue only if an operator has supplied a reproducer harness
for it: a test that is meant to fail because of the bug. Noxx never writes its own reproducer, because a test
written by the same system that writes the fix could be rigged to pass.

- **Records:** whether the issue is actionable, the reproducer's path and its SHA-256. From here on, the reproducer
  is locked: every later stage checks that it still has exactly these bytes.
- **Implementation:** `stage_triage` in [`src/noxx/vm/stage_cli.py`](../src/noxx/vm/stage_cli.py); the harness
  format is described in [GETTING_STARTED.md](GETTING_STARTED.md#making-an-issue-eligible), with a worked example
  in [`examples/harness/`](../examples/harness/).
- **Outcome if it stops here:** `couldn't reproduce` (not actionable).

## 2. Reproduce

A disposable VM receives the repository at the pinned commit, as a read-only disk built from Git blobs, together
with the reproducer. The guest re-hashes its inputs, runs the reproducer and reports the result.

- **Passes only if** the reproducer received is the triaged blob, and it fails on the original code for the
  expected reason: an assertion or behavioural failure, matching the harness's `expected_failure` text. A crash,
  a timeout or a missing dependency does not count as reproducing the bug.
- **The VM has** no agent binary and no channel to a model.
- **Implementation:** `stage_reproduce` and `baseline_failure_reason` in
  [`src/noxx/vm/stage_cli.py`](../src/noxx/vm/stage_cli.py); failure classification is shared with
  [`src/noxx/roles/reproduce.py`](../src/noxx/roles/reproduce.py).
- **Outcome if it stops here:** `couldn't reproduce`.

## 3. Repair

The repair VM (`guest-v5`) runs **Tirion**, a coding agent, from a release whose signature is checked twice at build
time (GnuPG and a separate OpenPGP verifier) and whose hash is pinned. Tirion works on a copy of the repository
inside the VM and can reach a model only through a loopback relay to the host's **provider broker**.

- **The broker** accepts one wire format (OpenAI Chat Completions) on one path to one HTTPS host. It validates the
  request body against an allowlist, pins the model and enforces per-issue request and token budgets, a daily
  quota and timeouts. The provider key stays on the host, in an owner-only file.
- **Tirion's edits** leave the VM as a bounded JSON report. The host imports only changes to existing regular files
  that pass the path policy. It builds the candidate as a commit whose only parent is the pinned commit. A change
  to the reproducer or to any protected path is refused.
- **What the model says is kept and labelled unverified.** Its explanation appears in the Morning Brief, but nothing
  depends on it.
- **Providers:** `disabled` (no repair is attempted, and the report says so); `gemini` or `openrouter` (free tiers
  only); `fixture` (a deterministic recording, used only in tests and in demo runs that are labelled as fixtures).
- **Attempts:** up to the plan's repair-attempt limit (1 to 3). An attempt interrupted mid-flight is not replayed
  until an operator authorizes it, because its requests may already have been spent.
- **Implementation:** [`src/noxx/vm/tirion_pipeline.py`](../src/noxx/vm/tirion_pipeline.py),
  [`src/noxx/vm/tirion_guest.py`](../src/noxx/vm/tirion_guest.py),
  [`src/noxx/vm/provider_broker.py`](../src/noxx/vm/provider_broker.py) and
  [`vm/guest/provider_relay.py`](../vm/guest/provider_relay.py).
- **Outcome if it stops here:** `reproduced only`.

## 4. Verify

Verification starts a **fresh** VM, one that has never seen the agent, and gives it the candidate commit.

- **The gates:**
  1. the reproducer failed on the original code (from Reproduce);
  2. the candidate is a direct child of the pinned commit and carries the triaged reproducer unchanged;
  3. the unchanged reproducer passes on the candidate;
  4. the repository's existing tests pass on the candidate;
  5. the inputs the guest received match the candidate's Git objects;
  6. the SonarQube Quality Gate passes for an analysis of exactly that candidate revision.
- **Only when every gate passes** is the outcome `reproduced and fixed`. A gate that could not be evaluated counts as
  a failure, never as a pass.
- **Implementation:** `stage_verify` and `sonar_gate` in [`src/noxx/vm/stage_cli.py`](../src/noxx/vm/stage_cli.py),
  and [`src/noxx/vm/sonar_gate.py`](../src/noxx/vm/sonar_gate.py).

See [VERIFICATION.md](VERIFICATION.md) for what these gates prove and what they do not.

## After the four roles

The Morning Brief is written from the sealed records by deterministic code, not by a model. Noxx pushes nothing,
opens no pull request and posts no comment. A verified candidate waits in the report for a person to review it.

## Omega's part

Omega is the workflow engine. The workflow `noxx-vm-issue-pipeline` ([`omega/src/workflow.ts`](../omega/src/workflow.ts))
defines the four roles as steps. `omega serve` keeps its own checkpoints in SQLite, and re-attaches to them when
`noxx night-shift run` is started again after a crash. Together with the RunStore, which refuses to redo a stage
that already has a sealed record, this means a run killed at any point resumes where it stopped. The
pull-the-plug test in [EVIDENCE.md](EVIDENCE.md) shows it.
