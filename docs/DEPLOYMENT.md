# Deploying the public website

The public website is the home page and the recorded demo (`/demo`): read-only replays of exported runs, with
their hashes. It runs nothing. The workspace that executes runs stays on each developer's own Mac
(see [GETTING_STARTED.md](GETTING_STARTED.md)). Deploying the website does not deploy the runtime.

## Public mode

Build and serve `web/` with `NOXX_PUBLIC=1`. In this mode:

- `/live`, `/api/live/*` and `/api/control/*` answer **404** before any handler runs.
- Execution control is refused even if `NOXX_CONTROL=1` is also set.
- The home page's call to action links to the getting-started guide instead of a workspace.
- The command palette has no "switch to live runtime" item.
- Requests must name an allowed host (`NOXX_ALLOWED_HOSTS`); others get 421. This protects against DNS
  rebinding, and it means the deployment's own domain must be listed.

Do **not** set `NOXX_RUNS_DIR`, `NOXX_PLANS_DIR`, `NOXX_HOME`, `NOXX_CONTROL` or any key path on a public
deployment. The site needs no credentials, and has none to expose.

```bash
cd web
npm ci --ignore-scripts
NOXX_PUBLIC=1 npm run build
NOXX_PUBLIC=1 NOXX_ALLOWED_HOSTS=noxx.example.com npx next start -H 0.0.0.0 -p 3000
```

`NOXX_PUBLIC` and `NOXX_ALLOWED_HOSTS` are read at request time, so they must be set on the running server,
not only at build time.

## What it serves

Only what is committed under `web/`:
- the application;
- `web/evidence/`, the recorded runs.

Each evidence bundle's `EVIDENCE.json` lists the original and exported SHA-256 of every file. Runtime records
carry their own `record_sha256` seal: the site checks it on load, and marks a record whose only change is the
export's path scrubbing as "redacted". The export script copies only regular files (never symbolic links)
from the run's state directory. It replaces machine paths with `$RUNS` and `~`. Runs hold no credentials.

## Checks before publishing

1. `npm run build` with `NOXX_PUBLIC=1` succeeds.
2. With the server running:
   - `curl -s -o /dev/null -w '%{http_code}' -H 'Host: <domain>' http://127.0.0.1:3000/api/control/start` → `404`.
   - The same for `/live` → `404`, and `/demo` → `200`.
3. `grep -rE '/Users/|sk-or-|AIza' web/evidence` finds nothing.

Publishing the site is a public, outward-facing action. It needs the project owner's approval.

## Vercel (Hobby)

The repository includes `web/vercel.json`, which installs from the lockfile without install scripts and runs
`next build`. The recorded runs are read from `web/evidence` at request time. `next.config.ts` includes them in
the serverless bundle explicitly (`outputFileTracingIncludes`), and the build traces no file outside `web/`.

Project settings:

| Setting | Value |
|---|---|
| Root Directory | `web` |
| Framework | Next.js (from `vercel.json`) |
| Environment variable `NOXX_PUBLIC` | `1` (Production and Preview) |
| Environment variable `NOXX_ALLOWED_HOSTS` | the production domain, for example `noxx-urooj-vx.vercel.app` |

Do **not** set `NOXX_CONTROL` or `NOXX_RUNS_DIR` on Vercel. Without `NOXX_RUNS_DIR` there is no live source,
and without `NOXX_CONTROL` there is no execution control. Public mode also returns 404 for both, whatever else
is set.

Requests to any other host get HTTP 421, which includes Vercel's per-deployment preview URLs. To view a preview
deployment, add its host to `NOXX_ALLOWED_HOSTS` for Preview only.

After deploying, run the checks above against the production URL, over HTTPS and without the `Host` header:
`/`, `/demo` and the recorded briefs return 200, while `/live`, `/live/launch`, `/api/control/start` (GET and
POST) and `/api/live/runs/x/head` return 404.

Vercel's Hobby plan is for personal, non-commercial use. Noxx is an unmonetised open-source project; whether it
qualifies is the account owner's decision.

## Production deployment

| | |
|---|---|
| URL | <https://noxx-ashen.vercel.app> |
| Vercel project | `noxx`, on the Hobby plan, deployed with the Vercel CLI |
| Source | `web/` from `main` at `b634292`, exported with `git archive` so that no working-copy files were uploaded |
| Environment | `NOXX_PUBLIC=1` (Production and Preview) and `NOXX_ALLOWED_HOSTS=noxx-ashen.vercel.app` (Production). Nothing else is set. |

The checks under *After deploying* were run against the URL on 2026-12-22, and all passed. The project's second
generated domain and per-deployment URLs are not allowed hosts; Vercel's deployment protection redirects them.
