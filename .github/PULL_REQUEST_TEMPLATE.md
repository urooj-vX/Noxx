## What and why

<!-- What this changes, and the problem it solves. Link the issue: "Fixes #123". -->

## How it was checked

<!-- Commands you ran and their results. Say whether the real-VM tests ([B]) ran, on what Mac, or why not. -->

- [ ] `.venv/bin/python -m unittest discover -s tests`
- [ ] `cd web && npm test && npm run typecheck && npm run lint && npm run build` (if `web/` changed)
- [ ] Real-VM tests on Apple silicon (if `src/noxx/vm/`, `vm/` or `scripts/vm_*` changed)

## Boundaries

- [ ] Nothing new runs on the host from a target repository or from the agent
- [ ] No new path to a model or the network outside the provider broker
- [ ] No verification gate is weakened, and a gate that cannot be evaluated still fails
- [ ] No credentials, tokens or local paths in code, tests, logs or docs
- [ ] Recorded evidence (`runs/`, `web/evidence/`) is unchanged
- [ ] The SonarQube quality gate, coverage settings and exclusions are unchanged

## Screenshots

<!-- For user-visible changes: before and after. -->
