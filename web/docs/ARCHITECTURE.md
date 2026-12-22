# Architecture

```
state dir (backend, frozen)          web/src/lib/server/runs.ts          web/src/lib/domain/*           app/ + components/
events.jsonl, issues/N/...   ──read──▶  allow-listed, size-capped,  ──▶  zod parse ─▶ derive.ts ──▶  server components render
morning-report.{json,md}                symlink-refusing, scrubbed        (pure)       RunView        client islands: palette,
                                        seal recomputation                                            queue keys, replay, diff
```

## Layers

- **Adapter (`lib/server/runs.ts`)**: the only code that touches the filesystem.
  - Run ids come from a directory listing and are matched against a strict pattern. A URL never becomes a path.
  - Symlinks and dot-names are ignored. Files over 4 MB (events 32 MB) are refused.
  - Only the artifacts named in the handoff are opened; Omega's private store, tokens and VM images never are.
  - Every value it returns passes through `scrubDeep`, which removes local paths.
- **Seals (`lib/evidence/canonical.ts`)**: recomputes `record_sha256` exactly as the backend does: Python `json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=True)`. It uses a lossless parser so that `0.0` stays `0.0`.
  - Stage chains are checked through `prev_record_sha256`.
- **Integrity rule**: a record that fails its seal, or cannot be read, is removed before anything is derived (`untrustedRecords` in `derive.ts`).
  - Its stage shows as failed and its proof steps as "cannot be claimed".
  - `report.json` and the morning-report summary for that issue are ignored too, because they restate the excluded verdict.
  - The issue claims no outcome, and a blocking attention item is raised. `tests/adapter.test.ts` covers this.
- **Derivation (`lib/domain/derive.ts`, `narrative.ts`, `queue.ts`)**: pure functions from raw artifacts to view models.
  - Every sentence on screen (headline, conclusion, attention) is built here from evidence, and every proof step carries its source path.
  - Nothing is simulated. When the evidence has no value, the UI says "not recorded", which is distinct from 0.
- **Candidate diff (`lib/evidence/git-blobs.ts`)**: reconstructs before and after file contents with `git cat-file blob <rev>:<path>`.
  - It runs `execFile` with no shell, a minimal environment and a timeout, and accepts only validated 40-hex revisions and safe paths.
  - Each blob's SHA-256 is compared with the hash sealed in the repair record, and the viewer shows whether they matched.
  - Demo bundles carry these files pre-extracted.
- **UI**: App Router server components render from the view model.
  - Client components are limited to the interactive parts: command palette (cmdk), queue keyboard and inspector, Mission Control selection, the replay scrubber, the diff viewer, theme, and live polling.

## Plain language and progressive disclosure

`lib/domain/plain.ts` turns the derived model into beginner-readable text, and every screen leads with it. The exact technical wording stays one click away (`Details`, "Exact reason recorded by Noxx").
- **`issuePlain` and `runPlain`:** an outcome headline ("Defect reproduced. Repair interrupted."), one explanation and a status kind. Only an issue whose productOutcome is "reproduced and fixed" reads "Fix verified". A fixture repair always says it was not produced by an AI model.
- **`runLifecycle`:** the run's lifecycle ("Run finished", "Watch session finished"), shown apart from the outcome, so a finished run is never read as a fixed issue.
- **`attentionPlain`:** what the person needs to do, keeping the backend's exact text as `technical`. Informational items (pull requests skipped, for example) are separated from actionable ones.
- **`eligibilityPlain`:** one sentence for each reason `night_watch.py` can record; unknown reasons are shown verbatim.
- **`GLOSSARY`, `PROOF_WHY`:** inline help (`Hint`). The hash entry says explicitly that a SHA-256 self-hash detects changes and is not a signature.
- **`replay-state.ts` (`activityAt`):** a finished, stopped or down driver is never described as working.

`tests/plain.test.ts` pins these rules.

## Design system

- **Brand:** obsidian `#0B0B0D`, lime `#C4F879` for primary actions, active execution and focus, ivory `#F4F1E9`, graphite and silver. One sans family (Geist) everywhere in the product, with Geist Mono only for code, hashes, logs and metadata. Labels are sentence case. Brick `#A84332` and the serif belong only to the printed Morning Brief document; they appear nowhere else and are never status colours.
- **Status system (`components/ui/status.tsx`):** each status is a glyph plus neutral text, never a tinted pill. The kinds are finished (check-circle, neutral), verified (shield-check), partial (half-filled circle), interrupted (pause), running, attention (warning), failed (x-circle), pending (dotted circle) and none. "Run finished" and "Reproduced and fixed" use different glyphs on purpose.
- **Contrast:** every text token measures at least 4.6:1 on every surface in both themes and on the brief paper. The focus ring is 16:1 (dark) and 5.6:1 (light). `line-strong` (about 1.7:1) is used only for decorative borders.
- **Motion:** `MotionConfig reducedMotion="user"` applies globally. `useReducedMotionSafe` (`lib/motion.ts`) reads the preference through `useSyncExternalStore` with a server snapshot, so server and client HTML match. On the home page, the recorded-run preview does not autoplay for reduced-motion users (it shows the final recorded state), scroll perspective is flattened, and `Reveal` entrances are CSS gated by `prefers-reduced-motion`. The Morning Brief reveal is CSS and plays once on mount; print disables it.
- **Mission Control layout:** from 1024 px the page fills the viewport: a compact context header (run lifecycle, runtime connectivity stated separately, one primary action), then the execution column and a tabbed rail (Needs you, Activity, Run details), each scrolling on its own. Below 1024 px it is one scrolling column. The stage grid uses container queries, so it adapts to the column width rather than the window.
- **Sidebar:** labelled; it collapses to a 60 px rail with tooltips (`[` toggles it) and is always compact below 1024 px. The preference is stored locally and applied before paint.
- **Morning Brief:** one A4 page on ivory paper.
  - Sections: 01 What happened, 02 What was verified, 03 What remains unresolved, 04 How execution behaved, 05 What you need to do.
  - The headline is deterministic (`briefHeadline`).
  - The viewer zooms with CSS `zoom` on screen; print resets it and uses `@page { margin: 0 }`, with the paper carrying its own margins.

## Live updates

`LiveSync` polls `/api/<source>/runs/<id>/head` (the size and mtime of `events.jsonl`) every 4 s. It does so only for live runs without `driver_finished`, and only while the tab is visible.
- It calls `router.refresh()` only when the head changes.
- After two failed polls it shows "connection lost". Nothing else polls.

## Labelling rules enforced in code

- Inference class is shown wherever a repair is shown: *Real model inference*, *Fixture repair · not AI-generated*, *No inference performed*, *Inference class unknown*.
- Agent output is always labelled untrusted and rendered as text. `SafeText` supports inline code spans only, with no HTML or Markdown execution.
- Replay shows recorded events only. "State at T" is reconstructed from them and says so, because snapshots are not recorded.
- The Morning Brief is rendered from evidence and printed by the browser. The downloads are the backend's own `morning-report.md` and `.json`, scrubbed; no server PDF exists.

## Security headers

`next.config.ts` sets:
- CSP `default-src 'self'` (`unsafe-eval` only in dev);
- `X-Frame-Options: DENY`, `nosniff`, `no-referrer` and a restrictive `Permissions-Policy`;
- `poweredByHeader: false`.

The only client-side storage is two display preferences in `localStorage` (`noxx-theme`, `noxx-sidebar`). They are applied before first paint by an inline script. There are no credentials anywhere in the frontend.

## Known limitations

- **Reduced motion on first frame:** the server cannot know the preference. Motion-driven fades on Mission Control and the Proof Engine may run for a fraction of a second at hydration before it applies (motion skips transforms); the home preview starts from its final recorded state.
- **Read-only.** No write-capable control API exists in the backend, so execution controls are copy-only CLI commands.
- **Live diffs need the repository on this machine:** the path comes from `spec.json` server-side and is never sent to the browser. If git or the repository is missing, the diff panel says so.
- **Omega's live step stream is not used.** Running-stage detail comes from `events.jsonl` and the latest dispatch, so it is coarser than Omega's own view.
- **`morning-report.json` has a local fixture path** in `watch.repo` for watch-mode runs (a backend issue, backend frozen). The adapter scrubs it, and the export marks the file redacted.
- **No authentication.** Run it on localhost or behind your own access control. It serves whatever `NOXX_RUNS_DIR` contains.
- **SonarQube scope.** `sonar-project.properties` in the repository root does not yet include `web/`. The web code has no SonarQube analysis.
- **Next 16 agent files are disabled** (`agentRules: false`, `experimental.agentUpgrade: false`) so the build writes no `AGENTS.md`.
