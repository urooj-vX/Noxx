# Noxx frontend handoff

**The backend is frozen.** Changes are limited to critical bug fixes, real inference integration and submission blockers.
A frontend must **only read** what the backend actually wrote. It must never synthesize runs, stages, outcomes or gate
results, and it must never show a demo or fixture run as real. Every record carries what you need to label it
(`provider_mode`, `real_inference`, provenance `source`).

## 1. Entry points (CLI, canonical)

```
noxx night-shift run    --plan PLAN.json --state-dir DIR   # queue or watch mode; writes everything below
noxx night-shift status --state-dir DIR                     # one JSON line per issue (read-only)
noxx night-shift report --state-dir DIR                     # (re)writes morning-report.{md,json}
noxx night-shift cancel --state-dir DIR --by WHO --reason WHY
noxx night-shift authorize-replay --state-dir DIR --issue N --attempt K --by WHO --reason WHY
```
A UI may run `status`/`report` (both deterministic: no VM, no network). `run`, `cancel` and `authorize-replay` are
operator actions. They need an explicit human click, never an automatic one, and `authorize-replay` counts as touching
the run.

## 2. State directory (`DIR`, owner-only 0700). All files are JSON unless noted.

| Path | Content |
|---|---|
| `events.jsonl` | append-only event log, one object per line: `{"t": epoch, "ts": ISO-8601Z, "event": name, ...fields}`; paths redacted to `$STATE` / `~` |
| `night-shift.log` | the same events as human-readable text |
| `morning-report.json` / `.md` | consolidated report (§6) |
| `queue.json` | queue mode: sealed `{v, queue_id, plan_sha256, created_at, issues:[{issue, url, baseline, upstream}], record_sha256}` |
| `watch.json` | watch mode: sealed `{v, queue_id, repo, label, started_at, deadline_at, duration_seconds, upstream_commit, ...}` |
| `queue.d/<seq>.json` | watch mode: one sealed segment per queued issue `{v, seq, issue, url, discovered_at, fetched, entry}` |
| `dispatch/<n>.<k>.json` | Omega dispatch record k of issue n: `{omega_run_id, kind: initial\|redispatch\|rerun_after_authorization, idempotency_key, t}` |
| `cancel.request`, `cancel.consumed-<ts>.json` | operator cancel request / archived stale request |
| `omega/` | Omega's private store, token, serve logs. **Do not read the token into a browser.** |
| `issues/<n>/` | the per-issue run store (§3) |

## 3. Per-issue run store `issues/<n>/` (sealed, chained records)

- `spec.json`: the pinned run spec: `run_id`, `repo`, `baseline`, `issue {id,title,body,reproducer,tests,protected,expected_failure}`,
  `provenance {issue {source,url,state,body_sha256,fetched_at}, upstream_commit, harness_commit, ...}`, `provider {mode, model, ...}`, `budget`.
- `budget.json`: `{run_id, max_requests, used}`. This is the persistent request budget; `used` counts real provider requests.
- `stages/{triage,reproduce,repair,verify}.json`: `{v, stage, run_id, issue, baseline, spec_sha256, completed_at,
  outputs, provenance, prev_record_sha256, record_sha256}`. Each record chains to the previous stage, so a checkpoint
  exists exactly when its file exists.
- `attempts/<k>.started.json`, `<k>.finished.json` (`status`: completed | provider_rate_limited | request_budget_exhausted |
  interrupted | ...), `<k>.replay-authorized.json` (`authorized_by`, `reason`). A started attempt with no finished file
  is **uncertain**. The UI must show it as blocked and needing the operator.
- `report.json`: the final per-issue summary (`stage_cli.summarize`): `outcome` (FIXED_VERIFIED | NOT_REPRODUCED |
  REPAIR_REJECTED | REPAIR_FAILED | VERIFICATION_FAILED | REPAIR_BLOCKED | IN_PROGRESS), `product_outcome`
  ("reproduced and fixed" | "reproduced only" | "couldn't reproduce"), `reason`, `provider_mode`, `real_inference`,
  `candidate`, `gates`, `budget`, `repair_attempts[{attempt,status,requests_sent,replay_authorized}]`, `stages{...}`.
- Disposition (derive it the way `night_shift.issue_disposition` does): `done` if `report.json` exists; `blocked` if
  the last attempt is unfinished or failed with no repair record; `authorized_replay`; otherwise `pending`.

## 4. SonarQube verification (`stages/verify.json` → `outputs.gates.sonar_quality_gate`)

`{status: OK | FAILED | INCOMPLETE, candidate, analysis_id, ce_task_id, project_key | gate_project_key,
baseline_analysis, conditions[...], reason}`. Show **OK only when `status == "OK"` and `candidate` equals the
repair candidate**. `failed_gates` (also in `verify.json`) lists every reason the issue is not "reproduced and
fixed"; show it verbatim.

## 5. Agent execution and recovery timeline (from `events.jsonl`)

- Driver: `driver_started{resumed, mode, provider_mode, real_inference}`, `driver_interrupted{signal}`,
  `driver_finished{results, cancelled}`, `cancel_requested`, `cancel_request_archived_at_start`.
- Omega: `omega_started`, `omega_stopped`, `omega_stale_server_found/stopped`, `omega_run_started{omega_run_id,
  idempotency_key}`, `omega_continue`, `omega_reattach`, `omega_rerun_after_authorization`, `omega_rerun_failed`,
  `omega_run_finished{status, steps:[[node, status]]}`, `omega_cancel_requested`.
- Issues: `issue_ingested`, `issue_queued`, `issue_admitted`, `issue_not_eligible{reason}`, `issue_skipped_already_done`,
  `issue_blocked_needs_operator`, `issue_failed_before_outcome{reason}`, `issue_replay_authorized_during_watch`,
  `queue_budget_exhausted`, `queue_sealed`.
- Watch: `watch_started`, `watch_poll{status, ...}`, `watch_poll_failed`, `watch_rate_limited`,
  `watch_rate_limit_reserve`, `watch_max_issues_reached`, `idle_started`, `idle_ended`, `watch_finished{reason}`.
- **Recovery timeline:** a `driver_started` with `resumed: true` that follows a missing `driver_finished` marks a crash.
  `omega_continue` or `omega_reattach` then shows how the run resumed. An idle period with no `idle_ended` was cut by
  the crash.

## 6. Morning report (`morning-report.json`)

`{v, queue_id, generated_at, first_event, last_event, driver_restarts, issues:[{issue, url, title, summary
(= report.json shape), failed_gates, disposition, dispatches, provenance}], not_admitted:[...], watch?:{repo, label,
started_at, deadline_at, duration_seconds, finished_reason, polls, polls_failed, rate_limited, queued,
idle_seconds_logged, idle_periods_cut_by_crash, not_eligible{n: reason}}}`. It is path-free and publishable.

## 7. Omega (optional, live view)

REST under `http://127.0.0.1:<port>/studio/v1`, bearer token from `DIR/omega/` (local only). The workflow entry is
`noxx-vm-issue-pipeline`, with steps input → triage → reproduce → repair → verify. Read-only calls: `GET /entries`,
`GET /runs/{id}` (`status` is queued | running | succeeded | failed | cancelled | interrupted, plus `steps[]`).
Anything that POSTs is out of scope for the frontend.

## 8. Safe read-only integration options (no backend redesign)

1. **Recommended: a static/local viewer of the state directory.** A tiny local process (or the browser via a file
   picker) reads `morning-report.json`, `events.jsonl`, `issues/*/report.json` and `issues/*/stages/*.json` and nothing
   else, re-reading on change. No credentials, no writes.
2. Shell out to `noxx night-shift status|report --state-dir DIR` and parse the JSON.
3. Live progress: tail `events.jsonl`. Polling Omega `GET /runs/{id}` is optional and must stay on localhost; the token
   never leaves the server side.
4. For a public demo, publish the path-free `morning-report.{md,json}` and `events.jsonl` from `runs/<date>/`. Never
   publish `spec.json` (it contains the local repository path) or anything under `omega/`.

Never read `~/.noxx-secrets/*`, `DIR/omega/*.token`, VM images or `.noxx_runtime/`.
