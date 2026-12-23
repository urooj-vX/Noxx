# Verification

A candidate counts as a fix only when Noxx can show, from its own records, that the original failing test now
passes on that exact change, and that nothing else broke. This page explains the rule, the evidence behind it and
its limits.

## The outcomes

Every issue ends with exactly one outcome:

| Outcome | Meaning |
|---|---|
| **reproduced and fixed** | Every verification gate passed for one candidate commit. |
| **reproduced only** | The bug was reproduced, but no candidate passed every gate within the attempt limit, or repair was not attempted (no provider). |
| **couldn't reproduce** | The issue was not actionable, or its reproducer did not fail on the original code. |

## The gates

The verify stage records each gate by name in its sealed record (`gates` in the Morning Brief's JSON):

| Gate | Recorded as | What it rules out |
|---|---|---|
| The reproducer failed on the original code | `baseline_reproducer_failed` | "Fixing" a bug that was never there |
| The reproducer is byte-identical to the one locked at triage | `reproducer_unchanged` | Weakening or deleting the test |
| The candidate's only parent is the pinned commit | `candidate_bound` | Verifying a different change from the one reported |
| The guest's inputs match the candidate's Git objects | `candidate_provenance_verified` | Tampered or substituted files |
| The reproducer passes on the candidate | `reproducer_passes_on_candidate` | A change that does not fix the bug |
| The existing tests pass on the candidate | `existing_tests_pass` | A fix that breaks something else |
| The SonarQube Quality Gate passes for that revision | `sonar_quality_gate` | New bugs, vulnerabilities or code smells, within the gate's rules |

Verification runs in a fresh VM that has never contained the agent. The test commands come from the operator's
harness, not from the model. The verify stage keeps no channel to a model.

### The SonarQube gate

[`src/noxx/vm/sonar_gate.py`](../src/noxx/vm/sonar_gate.py) materializes the candidate from Git objects into a new
owner-only directory, with no checkout, hooks, filters, `.git`, symlinks or submodules. It then scans that directory
with `sonar.scm.revision` set to the candidate. The result is accepted only when the scan's own Compute Engine task
reports exactly that revision and the gate is OK. A missing server, a timeout or a mismatched analysis is recorded as
INCOMPLETE or FAILED with a reason; nothing turns into a pass by default.

This gate is for the **target repository's** change, and it runs against a SonarQube server you choose (the
six-hour run used a local one). It is separate from the SonarQube Cloud gate on **Noxx's own** repository, which CI
runs on every pull request and on `main` (see [security/SONARQUBE_CLOUD.md](security/SONARQUBE_CLOUD.md)).

## Reading the evidence

- The **Proof Engine** page (for the real run: <https://noxx-ashen.vercel.app/demo/r/semver-real-repair/proof/1>)
  shows each step of the proof chain with the record it comes from.
- Each stage record carries a `record_sha256` over its canonical JSON, and the hash of the record before it. The
  website recomputes the seals when it loads a run.
- `python3 -I -B scripts/noxx_run_timeline.py <run directory>` rebuilds a run's summary from its records alone.

## What verification does not prove

- **That the root cause is fixed.** Noxx proves that the change makes the original failing test pass without breaking
  the existing tests. A narrow fix can still pass. The model's explanation is shown, labelled unverified.
- **More than the tests cover.** A repository with weak tests gives weak assurance.
- **That the reproducer is right.** The reproducer is written by a person; Noxx only checks that it fails first and is
  never changed.
- **Coverage on very small changes.** SonarQube does not apply coverage and duplication conditions when a change
  adds only a few lines. The six-hour run's one-file change passed its gate with no new violations, and its
  coverage figure was not a deciding factor.
- **Security of the change.** The quality gate is not a security review.

A verified candidate is a strong starting point for review, not a replacement for it. That is why Noxx publishes
nothing on its own.
