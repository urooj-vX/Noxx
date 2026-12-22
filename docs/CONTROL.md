# Workspace execution control

The workspace (`web/`) can start and control runs. This document describes what it may do, what it may not
do, and how that is enforced. It has not been independently reviewed.

## Architecture

The browser never runs anything. The browser posts a small JSON request to `/api/control/<action>` on the
workspace server. The server validates the request, then either reads GitHub through fixed `gh api` GET calls
or runs the runtime's own CLI (`noxx night-shift …`) with a fixed argument list. There is no shell, and no
browser-supplied path, command, model or key reaches it.

The runtime's durable records (`events.jsonl`, the Omega store, the morning report) are the only source of
truth. After every action, the page re-reads them. The browser never shows success that the runtime has not
recorded.

| Action | What the server does |
|---|---|
| `connect` | Validates `owner/name` and reads public metadata and the default-branch commit with `gh api` (GET). Stores the result in `~/.noxx-dev/workspace/workspace.json` (0600). |
| `compose` | Builds a plan from bounded fields and from a harness found on disk. Writes it to the plans directory (0600, never overwriting a file). Validates it with the runtime's `load_plan`. |
| `start` | Requires the plan's `queue_id` to be typed as confirmation, then runs `night-shift run` detached, so it outlives the workspace. Refuses if that plan's driver is already alive. |
| `resume` | Re-runs the same plan, whose SHA-256 must be unchanged, against the same state directory. Only for runs launched from this workspace. |
| `cancel` | `night-shift cancel` with an operator name and a reason. |
| `authorize` | `night-shift authorize-replay` for one issue and attempt, with a reason. |
| `report` | `night-shift report` (refused while the run is executing). |

## Boundaries

- **Execution control is opt-in.** It is enabled only when the workspace is started with `NOXX_CONTROL=1`
  (`scripts/noxx-start` does this). A deployed website has no control plane.
- **Local only.** The server binds to `127.0.0.1`.
  - `src/proxy.ts` refuses any request whose `Host` is not loopback (or listed in `NOXX_ALLOWED_HOSTS`),
    which defeats DNS rebinding.
  - Control routes are refused on any non-loopback host, even an allowed one.
- **Same-origin, token-bound requests.** Control requests must be POST, `application/json`, with
  `Origin` equal to the request's own host, no cross-site `Sec-Fetch-Site`, and a token that only pages
  served by this process carry. The token is an HMAC of a per-process random secret, compared in constant
  time.
  - Form posts, requests with no `Origin`, wrong tokens and GETs are all refused.
- **Validated input.**
  - Bodies are strict zod schemas, at most 4 KB, and unknown fields are rejected.
  - Repository names, labels, run ids, plan names, operator names and reasons each have their own patterns.
  - Limits are bounded: 1–12 hours, 1–20 requests per issue, 1–3 attempts, 5–60 minutes per attempt.
- **No credentials in the browser.**
  - Key-file paths and models come from the server's environment.
  - The server checks only whether a key file exists and is owner-only; it never reads one.
  - Choosing Gemini requires an explicit "no billing linked" confirmation, which the runtime also enforces.
- **Duplicate prevention.** Identical in-flight requests get 409. The runtime's own `driver.lock` refuses a
  second driver for the same state directory.
- **No publication.** `night-shift` never pushes, comments or opens a pull request. Candidate changes stay in
  the local Omega store, for a human to review.
- **Output is scrubbed.** Runtime messages shown in the browser have machine paths replaced by `$RUNS`,
  `$PLANS`, `$NOXX_HOME` and `~`.

VM isolation, the provider broker's restrictions, admission control and verification are unchanged. The
workspace reaches them only through the runtime's CLI.

## Tested

- **Unit tests** (`web/tests/control.test.ts`, `web/tests/shift.test.ts`): the request guard, the host proxy,
  the input patterns and limits, and output scrubbing.
- **Browser end-to-end tests against real runs**, on Apple silicon:
  - connecting `rbarrois/python-semanticversion`, listing its live issues with eligibility, composing a plan
    for #161, approving it, running it in real VMs, and opening its Morning Brief (no model);
  - with the deterministic fixture provider: cancelling during repair, authorizing a replay and resuming;
  - refreshing during execution;
  - stopping and restarting the workspace while a driver runs (the driver keeps running and the restarted
    workspace shows it);
  - recovering a driver that was killed.
- **Probes against the running server:** DNS rebinding, cross-origin requests, missing tokens, out-of-range
  limits, extra fields, a provider chosen by the browser, an issue without a harness, and shell-like labels.
  All were refused.
