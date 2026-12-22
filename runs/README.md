# Run logs

## `six-hour-watch-20261222/`: the six-hour unattended run

Noxx's agents ran on their own for six hours on 2026-12-22, from 04:06:35Z to 10:06:36Z (span 6 h 00 min 01 s).
Nobody intervened between start and stop. The driver watched a public GitHub repository for issues carrying a label.
When it found one with a reproducer, it ran the issue through the Omega workflow in disposable VMs.

What the run's own records show:

| | |
|---|---|
| Repository | `urooj-vX/python-semanticversion` (a public fork, so the upstream project was never touched) |
| Issue | #1, a mirror of upstream `rbarrois/python-semanticversion#161` |
| GitHub polls | 72, with 0 failed and 0 rate-limited |
| Omega runs | 1 started, 1 finished |
| Model | `gemini-helium` on the Google Gemini free tier, with real inference; 12 of 18 budgeted requests (9 × HTTP 200, 2 × HTTP 503 recorded) |
| Outcome | **Reproduced and fixed.** Candidate `4542d0b` changes `semantic_version/base.py`. The unchanged reproducer, the existing tests and the local SonarQube gate all passed in a fresh VM. |
| Time split | 6 min 28 s active work; 5 h 53 min watching quietly |
| Reported cost | $0.00 |
| Published | Nothing. Noxx never pushes, comments or opens pull requests. |
| Shutdown | Clean; the watch window ended and no VMs were left running |

Rebuild this summary from the records yourself:

```sh
python3 -I -B scripts/noxx_run_timeline.py runs/six-hour-watch-20261222
```

### What the files are

- `events.jsonl`: the driver's append-only event log (polls, admissions, dispatches, results, shutdown).
- `watch.json`: the watch configuration and its deadline.
- `dispatch/`, `issues/`: sealed per-issue records: triage, reproduction, repair and verification checkpoints, each with a
  SHA-256 seal (`record_sha256`) over its canonical JSON.
- `morning-report.json`, `morning-report.md`: the report the runtime wrote at the end of the run.
- `EVIDENCE.json`: the export manifest, giving each file's SHA-256 before and after export.

This is an export of the original state directory. Every file is byte-identical to the original except
`queue.d/1.json`, which recorded a local path and was scrubbed; `EVIDENCE.json` marks it `scrubbed: true`. The
original state directory was not modified: its SHA-256 manifest was identical before and after the export.

The same bundle is served by the public site as the featured recorded run (`web/evidence/semver-real-repair`), with
its guided tour and engineering Morning Brief.

## Other recorded runs

`web/evidence/` holds four more runs. All four repairs come from a **deterministic fixture, not a model**, and the
site labels them that way.

- `inventory-crash-recovery` is the **pull-the-plug test**. The driver was killed with SIGKILL during a repair. It
  then resumed from its checkpoints, and the replay was authorised and recorded.
- `inventory-watch-mode` covers label-watch mode, with an interrupted attempt that needs an operator decision.
- `inventory-fixed-gate-ok` shows the full pipeline and its gates.
- `semver-161-real-issue` is real GitHub ingestion and reproduction in a VM. No provider was configured, so no
  repair was attempted.
