# Noxx morning report: ns-watch-fixture

Generated 2026-12-21T13:37:49Z. The log runs from 2026-12-21T13:33:49Z to 2026-12-21T13:37:49Z, with 1 resumed start(s) of the driver.

## Watch

- Watched `‹local path›` for open issues labelled `noxx`, from 2026-12-21T13:33:49Z until 2026-12-21T13:37:49Z (240 s planned). Finished: duration_reached.
- 45 poll(s): 0 failed, 0 rate-limit pause(s). 1 issue(s) queued.
- Idle (nothing eligible to run): 217.6 s logged.

- #90 not run: pull request, not an issue
- #91 not run: needs a reproducer harness (none supplied at harness_dir)

## #7: Items exactly at the restock threshold are not reported
fixture:issue/7

- **Outcome: reproduced only** (REPAIR_BLOCKED). repair attempt 1 ended 'interrupted'; the run resumes only after a recorded replay authorization
- Inference: provider `fixture`, real model inference **NO**
- Requests used: 2/10; repair attempts: #1 interrupted

## Needs you

- #91: labelled, but has no operator reproducer harness; Noxx did not run it
- #7: a repair attempt ended without a result. Replaying it needs `noxx night-shift authorize-replay --issue 7 ...`
