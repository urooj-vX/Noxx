# A six-hour unattended night shift

This is the plan for a genuine six-hour run on the canonical runtime (`noxx night-shift`, Omega, disposable
VMs). It has **not been run yet**. Nothing here fabricates or pads activity. The run is judged entirely by
the records the driver writes.

## What "six hours" means here

Watch mode is the only mode that runs for a fixed duration. For `duration_seconds`, the driver polls GitHub for
open issues with a label, and works on each eligible one as it appears. It records an idle period whenever
it waits. The deadline is sealed in `watch.json` when the run starts and survives restarts. A queue of fixed
issues instead ends when its last issue ends, which is minutes, not hours.

Idle time is real and is reported as idle. A six-hour run with two issues is mostly polling and waiting, and
the records show exactly that.

## Choosing the run

| | Fixture run | Real run |
|---|---|---|
| Repository | a local fixture repository (`scripts/noxx_fixture_plan.py`) | a public repository you can label, e.g. your own fork |
| Issues | a fixture feed file you append to during the run | real GitHub issues you label `noxx` during the run |
| Model | deterministic fixture, labelled as such everywhere | `disabled` (reproduce and verify only), or a free OpenRouter model **with separate authorization** |
| Shows | autonomy, polling, idle periods, crash recovery, the Morning Brief | the same, on real GitHub, plus real reproduction and verification |

Every record declares `provider_mode` and `real_inference`, and the workspace and Morning Brief show them, so the
two kinds of run cannot be confused.

The free OpenRouter tier allows about 50 requests a day, and Noxx's host quota stops at 45. Upstream rate limits
are frequent (every real request on 2026-12-21 and 2026-12-22 got HTTP 429). A real-model six-hour run should
therefore expect few repairs, and must not be planned as if inference were plentiful.

## Prerequisites

- `scripts/noxx-setup --vm` passes, and the workspace readiness panel is all green.
- For a real run:
  - a repository with an issue label (default `noxx`);
  - a reproducer harness for each issue you intend to label (`~/.noxx-dev/workspace/harness/<owner>__<name>/`).
- The Mac stays awake and on power. Sleep pauses the VMs and the driver.

## Running it

**From the workspace:** New shift → connect the repository → **Watch a label** → run for 6 h → choose the model →
review → start.

**From the command line**, with an equivalent plan:

```json
{
  "v": 1,
  "queue_id": "six-hour-watch",
  "repo": { "github": "OWNER/NAME", "commit": "<40-hex commit of the default branch>" },
  "watch": { "label": "noxx", "poll_seconds": 300, "duration_seconds": 21600, "max_issues": 5,
             "rate_limit_reserve": 200, "harness_dir": "~/.noxx-dev/workspace/harness/OWNER__NAME" },
  "provider": { "mode": "disabled" },
  "budget": { "max_requests": 20 },
  "max_queue_seconds": 23400
}
```

```bash
caffeinate -i -s .venv/bin/noxx night-shift run --plan PLAN.json --state-dir ~/.noxx-dev/runs/six-hour-watch
```

`caffeinate -i -s` keeps the Mac from idle and system sleep for as long as the driver runs. It needs no
administrator rights. If you start from the workspace, keep the Mac awake for that driver instead. Its pid is in
the run's latest `driver_started` event:

```bash
RUN=~/.noxx-dev/runs/<run-id>
PID=$(python3 -c 'import json,sys; print([json.loads(l) for l in open(sys.argv[1]) if "\"driver_started\"" in l][-1]["pid"])' "$RUN/events.jsonl")
caffeinate -i -s -w "$PID"
```

## Rules for the run

- **No hidden intervention.** Every operator action is a recorded command with a name and a reason: cancel,
  replay authorization, resume. Labelling an issue on GitHub is the intended input, and the poll that picks it
  up is recorded.
- **Crashes are kept.** If the driver dies (a crash, a power loss or a deliberate test), resume with the same
  command. The interruption and the restart stay in `events.jsonl`. Never delete or edit state files.
- **No padding.** Nothing is added to the queue to fill time. Idle periods are reported as idle.

## Checking the result

```bash
python3 -I -B scripts/noxx_run_timeline.py ~/.noxx-dev/runs/six-hour-watch
.venv/bin/noxx night-shift report --state-dir ~/.noxx-dev/runs/six-hour-watch
```

The timeline reports, from the records only:
- the span and each driver session, with how it ended and any session that has no end record;
- polls, failed polls and rate limits;
- idle time;
- issues ingested, admitted and not eligible;
- Omega runs;
- cancels and replay authorizations, with who and why;
- the declared provider mode and real-inference flag;
- every silence longer than 15 minutes, and whether a driver was alive during it.

The Morning Brief gives each issue's outcome and the proof behind it.

A run counts as a six-hour autonomous run only if:
- the watch window is at least 21600 s;
- driver sessions cover the window, apart from recorded interruptions;
- there is no unrecorded operator action.

Whether it satisfies any hackathon requirement depends on the official rules, which have not been confirmed.
