# SonarQube Cloud analysis of Noxx

This covers the analysis of the Noxx repository itself. It is separate from the local SonarQube server that
gates repair candidates during a run (configured per run in the night-shift plan).

## Configuration

| Item | Value |
|---|---|
| Organization | `urooj-vx` |
| Project key | `urooj-vX_Noxx` (public) |
| Settings | `sonar-project.properties` |
| Scanner | `SonarSource/sonarqube-scan-action`, pinned by commit SHA, in `.github/workflows/ci.yml` |
| Token | `SONAR_TOKEN`, a GitHub Actions repository secret |
| When CI analyses | pushes to `main`, and pull requests from branches of this repository (pull requests from forks get no secrets) |
| Sources | `src`, `scripts`, `vm`, `omega/src`, `deploy`, `web/src`, `web/scripts` |
| Tests | `tests`, `web/tests` |
| Coverage | Python from `coverage run -m unittest` (`coverage.xml`); TypeScript from `vitest run --coverage` (`web/coverage/lcov.info`) |

Exclusions cover only generated or vendored output (`omega/dist`, `node_modules`, `.next`, coverage
reports, `__pycache__`). Three demonstration harnesses are left out of the coverage metric only; they are
still analysed for bugs, vulnerabilities and hotspots. The reason is recorded in `sonar-project.properties`.

### Coverage, honestly

- **Python:** the disposable-VM tests skip on hosted runners, which have no VM backend. Code reachable only from
  them is reported as uncovered.
- **TypeScript:** only the unit tests are measured (about 32% of lines at the time of writing). The browser
  end-to-end suites, which exercise most UI components, are not measured.

## Switching from Automatic Analysis to CI-based analysis

SonarQube Cloud rejects a CI scan while Automatic Analysis is on, and Automatic Analysis cannot import coverage.

1. Merge nothing yet. Confirm the CI change (the commit that adds `web/` and pull-request scanning) is on the
   pull request.
2. In SonarQube Cloud, open project `Noxx`, then **Administration → Analysis Method**, and turn
   **Automatic Analysis** off.
3. In GitHub, re-run the pull request's `ci` workflow, or push a commit. The **SonarQube Cloud analysis**
   step now runs with coverage, and the pull request gets a CI-based quality-gate result.

If step 2 happens before the CI change reaches the pull request, the pull request simply has no SonarQube
analysis until CI runs. Nothing breaks.

## Triage of the findings on pull request #1

These are the 26 open bugs and vulnerabilities reported by Automatic Analysis on the pull request's new code.
Each is listed with what was done. "Review as safe" means the code is correct as written. The project owner
should mark it in SonarQube Cloud with the reason given, rather than exclude the file.

### Fixed in code

| Rule | Location | Change |
|---|---|---|
| S9383 floating promise | `web/src/components/control/actions.tsx`, `web/src/components/shell/live-sync.tsx` | Promises explicitly ignored with `void`. They already handle their own errors. |
| S3923 identical branches | `web/src/components/proof/compare.tsx` | Redundant conditional removed (same output). |
| S2871 sort without comparator | `web/src/lib/domain/derive.ts`, `web/src/lib/evidence/canonical.ts` | Explicit ordinal comparator, identical to the default. `localeCompare` would change canonical hashes. |
| S4036 PATH contents | `web/src/lib/evidence/git-blobs.ts`, `web/src/lib/server/shift.ts` | `git` runs with `PATH=/usr/bin:/bin`. `gh` runs by absolute path (`NOXX_GH` or the usual install locations) with a system-only `PATH`. |
| S6680 unchecked loop bound | `src/noxx/vm/night_shift.py` (`drive_issue`) | `load_plan` now bounds `max_queue_seconds`, `stage_timeout_ms`, `repair_timeout_ms`, `repair_seconds` and `max_repair_attempts`, and refuses NaN and infinity. |
| S7044 API traversal | `src/noxx/vm/night_shift.py` (`Omega.api`) | Only plain path segments (and a simple query) can reach an Omega API URL. `..` is refused. |
| S6350 command argument injection | `src/noxx/vm/night_shift.py` (`_git`) | Every argument was already validated (40-hex commit, `owner/name`, integers). The patterns now also refuse a trailing newline (`\Z`). |

Tests: `tests/test_phase_11_hardening.py`.

### Review as safe (operator command-line tools)

| Rule | Location | Reason |
|---|---|---|
| S8707 path traversal via command-line argument (×14) | `scripts/openpgp_verify.py`, `scripts/vm_build_image.py`, `scripts/vm_fetch_tirion.py`, `scripts/phase6_real_repair.py`, `scripts/phase7_omega_demo.py`, `scripts/phase8_*.py`, `src/noxx/vm/stage_cli.py` | Each path is supplied by the local operator who runs the tool, on their own machine. The operator can already read and write those paths, so no trust boundary is crossed. No model output, network input or repository content reaches these arguments. (The rule's "LLM-supplied" label refers to argv in general.) In `stage_cli.py` the flagged line is the operator's `prepare` subcommand, which reads a spec file the operator names. The stages Omega invokes take their input as JSON on stdin, not as paths. |
| S4790 weak hash | `scripts/openpgp_verify.py:38` | SHA-1 here computes an OpenPGP v4 key fingerprint, which RFC 4880 defines as SHA-1. It identifies the key; it is not used for integrity. Signatures are verified with the key's own algorithm, and the artifact is pinned by SHA-256. |
| S2612 file permissions | `scripts/vm_fetch_tirion.py:133` | `0755` on the verified Tirion executable, which must be executable to be packed into the guest image. The tool creates its output directory owner-only (`0700`) when the directory is new; an existing directory keeps its permissions. The file is a pinned, signature-verified public release and holds no secret. |

## Not claimed

Passing a SonarQube quality gate is not an independent security review. Open findings F1d and F2 are tracked
separately and remain unresolved.
