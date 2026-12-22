# Noxx web

The product interface for Noxx. It shows what a night shift did, and what is and is not proven: Mission Control, the Issue Queue, the issue investigation view, the Proof Engine, Execution Replay and the Morning Brief.

It is **read-only**. It reads the artifacts that `docs/FRONTEND_HANDOFF.md` defines from Noxx state directories. It cannot start, cancel or authorize anything; the pages that mention those actions show the exact CLI command to run.

## Run it

Requires Node 20.9 or newer for the app, and Node 22.18 or newer for the evidence exporter, which uses built-in TypeScript type stripping. Developed on Node 26. No network access is needed at runtime.

```sh
cd web
npm ci --ignore-scripts
npm run dev                                   # http://localhost:4400
```

Two sources of evidence, never mixed:

| Source | URL prefix | Where it reads | Labelled as |
|---|---|---|---|
| Live runtime | `/live` | `$NOXX_RUNS_DIR/<run-id>/` (or `<run-id>/state/`) | "Live runtime" |
| Recorded evidence | `/demo` | `web/evidence/<run-id>/`, exported from real runs | "Recorded evidence · demo", plus a banner on every page |

```sh
NOXX_RUNS_DIR=/path/to/runs npm run dev       # live
npm run build && NOXX_RUNS_DIR=/path/to/runs npm start   # production server, port 4400 (read-only)
../scripts/noxx-start                         # the local workspace with execution control (docs/CONTROL.md)
```

`/` is the product home: the headline, a replay of one recorded run built from its sealed evidence (labelled as a recording, never as live), an interactive "A patch is not proof" walk-through of the four verification checks, and a closing call to action. "Open workspace" goes to `/live` (the newest live run, or setup steps when no runtime is configured). `/demo` lists the recorded runs. The app never falls back to the recorded evidence on its own; `/demo` must be opened deliberately.

## Checks

```sh
npm run typecheck   # tsc --noEmit (strict, noUncheckedIndexedAccess)
npm run lint        # eslint, next core-web-vitals + typescript
npm test            # vitest: derivation, diff, adapter security, seal recomputation, tamper handling, plain-language rules
npm run build       # next build
```

## Recorded evidence

`web/evidence/` holds four runs exported from real executions (a fixture repository and one real GitHub issue). Every repair in them was produced by a deterministic fixture, or not attempted. **None contains model inference**, and the UI says so on every surface that shows a repair.

To export another run:

```sh
node scripts/export-evidence.ts --state <state-dir> --name <run-id> --label "<one-line description>"
```

The exporter copies only allow-listed artifacts. It replaces `spec.json` with a projection that has no repository path, VM directory or token file, and replaces local paths with `‹local path›`. It records each file's original and exported SHA-256 in `EVIDENCE.json`. Sealed records that had to be scrubbed are shown as "redacted in export", never as "verified".

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
