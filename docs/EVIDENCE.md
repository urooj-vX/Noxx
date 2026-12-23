# Evidence

What Noxx has actually done, where the records are, and how to check them yourself. Each recorded run is labelled
as **real** (a real model and real inference) or **fixture** (a deterministic recording used to exercise the
pipeline). No fixture is presented as real inference.

## The six-hour run (real)

On 2026-12-22, Noxx ran unattended for six hours, from 04:06:35Z to 10:06:36Z. It watched a public GitHub
repository for labelled issues, found one, and repaired it with a real model. The fix was then verified in a
fresh VM.

| | |
|---|---|
| Repository | `urooj-vX/python-semanticversion`, a public fork, so the upstream project was never touched |
| Issue | #1, a mirror of upstream [`rbarrois/python-semanticversion#161`](https://github.com/rbarrois/python-semanticversion/issues/161): `Version()` accepts non-ASCII digits |
| Model | `gemini-helium` on the Google Gemini free tier; real inference; 12 of 18 budgeted requests |
| Outcome | **Reproduced and fixed.** Candidate `4542d0b` changes `semantic_version/base.py`. The unchanged reproducer, the existing tests and the local SonarQube gate passed in a fresh VM. |
| Time | 6 min 28 s of active work; the rest was watching. 72 GitHub polls, none failed. |
| Cost | $0.00 reported. It was a free tier with no billing account, and the provider returned no pricing (`pricing_unavailable` in the records). |
| Published | Nothing. The candidate waits in the Morning Brief for review. |

Where to look:

- **Run log:** [`runs/six-hour-watch-20261222/`](../runs/six-hour-watch-20261222/), with its own
  [README](../runs/README.md) and a narrative in [SIX_HOUR_RUN.md](SIX_HOUR_RUN.md).
- **Morning Brief:** [`morning-report.md`](../runs/six-hour-watch-20261222/morning-report.md) as the runtime wrote it,
  and the engineering handover at <https://noxx-ashen.vercel.app/demo/r/semver-real-repair/brief>.
- **Proof chain:** <https://noxx-ashen.vercel.app/demo/r/semver-real-repair/proof/1>.
- **Guided tour:** <https://noxx-ashen.vercel.app/tour>, six chapters from the issue to the handover.

This is Noxx's **only** real-model repair so far. Free tiers allow about one repair a day, and OpenRouter's free
models answered every request with HTTP 429.

## Check it yourself

```sh
python3 -I -B scripts/noxx_run_timeline.py runs/six-hour-watch-20261222
```

This rebuilds the run's summary from its records alone. Every stage record carries a `record_sha256` seal over
its canonical JSON. `EVIDENCE.json` lists each file's SHA-256 before and after export. Only `queue.d/1.json`
differs from the original, because a local path was scrubbed from it, and it is marked `scrubbed: true`.

## Every recorded run

All bundles are in [`web/evidence/`](../web/evidence/). Each holds the run's own `events.jsonl`, its morning report and
a manifest of SHA-256 hashes. The public site shows them read-only, with their labels.

| Bundle | Repository and issue | Provider | Real inference | Recorded outcome | What it demonstrates |
|---|---|---|---|---|---|
| `semver-real-repair` (also `runs/six-hour-watch-20261222`) | public fork `urooj-vX/python-semanticversion`, issue #1, which mirrors upstream #161 | Gemini free tier (`gemini-helium`) | **yes** | reproduced and fixed: candidate `4542d0b`; unchanged reproducer, existing tests and local SonarQube gate pass in a fresh VM | six hours unattended; a real model's repair, verified independently; the featured tour and engineering Morning Brief |
| `semver-161-real-issue` | real public issue `rbarrois/python-semanticversion#161` | disabled | no | reproduced only: repair not attempted, no provider configured | real GitHub ingestion and reproduction in a disposable VM, with an honest outcome |
| `inventory-fixed-gate-ok` | local fixture repository, issue 7 | fixture | no | reproduced and fixed: unchanged reproducer and existing tests pass in a fresh guest, local SonarQube gate OK | the full pipeline and its verification gates, with a deterministic fixture repair |
| `inventory-crash-recovery` | local fixture repository, issue 7 | fixture | no | reproduced and fixed after a deliberate SIGKILL of the driver during repair, then resume and a recorded replay authorization | crash recovery from checkpoints; the killed driver has no end record |
| `inventory-watch-mode` | local fixture feed, issue 7 | fixture | no | reproduced only: the repair attempt was interrupted and is waiting for a replay authorization | label-watch mode, idle periods and an attempt that needs an operator decision |

### The pull-the-plug test (fixture)

`inventory-crash-recovery` was made by [`scripts/phase8_pull_the_plug.py`](../scripts/phase8_pull_the_plug.py). It
killed the driver with SIGKILL during a repair, restarted it, and recorded an operator's authorization to replay the
interrupted attempt. The run then finished from its checkpoints without repeating completed stages. The repair
itself is a deterministic fixture, not a model. Replay: <https://noxx-ashen.vercel.app/demo/r/inventory-crash-recovery/replay>.

## Noxx's own quality checks

- **CI:** [GitHub Actions](https://github.com/urooj-vX/Noxx/actions/workflows/ci.yml) builds Omega, then runs the
  workspace tests, coverage, type check, lint and build, the Python suite with coverage, and the SonarQube Cloud
  analysis. Hosted runners cannot start nested VMs, so the real-VM tests skip there and run on a developer Mac.
- **SonarQube Cloud:** [project `urooj-vX_Noxx`](https://sonarcloud.io/project/overview?id=urooj-vX_Noxx). The
  quality gate passes on `main`. How the 18 security findings raised during development were resolved, one by one,
  is in [security/SONAR_FINDINGS_REVIEW.md](security/SONAR_FINDINGS_REVIEW.md).

## What is not evidence

- The repairs in `inventory-*` come from a fixture. They show the pipeline, the gates and recovery, not a model's
  ability.
- `semver-161-real-issue` reproduced a real upstream issue but attempted no repair, because no provider was configured.
- No independent security review has been done, and the redesigned interface has not been tested with outside users.
  See the [known limitations](RELEASE.md#known-limitations).
