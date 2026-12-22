# SonarQube Cloud findings: individual review

These are the 18 open vulnerabilities on pull request #1. They were first reported by the CI analysis of commit
`3407b64` and are still open in the analysis of `5007897`, the last analysed head (2026-12-22).

**Revalidated against the release candidate** (`feat/product-redesign`, 2026-12-22). Line numbers below are those
of that analysis. Every flagged file except `scripts/vm_fetch_tirion.py` is byte-identical between `5007897` and the
release candidate (`git diff --quiet 5007897 -- <files>`). Each flagged line was re-read in the final code, and each
assessment below still holds. One finding, #15, is now **fixed in code** and is no longer proposed for Accept.

Each finding below was read against its code and judged on four questions:
- who supplies the input;
- which trust boundary, if any, the input crosses;
- what validation already applies;
- what an attacker could gain.

**Resolution (2026-12-22, approved by the maintainer).** The classifications below were applied in SonarQube Cloud
through the API with a short-lived personal token, after re-reading each flagged line in the release candidate.
Every finding has its own justification comment.
- 16 are marked **False positive**: #2–14 and #16–18.
- #1 is marked **Accept**.
- #15 was fixed in code (`f2707ca`) and closed by the analysis.

The fix for #15 changed the line that #13 was raised on. SonarQube Cloud therefore closed #13 as "fixed" and raised
the same path finding again as a new issue on the same `os.chmod` statement (`vm_fetch_tirion.py:135`). That issue
received #13's approved False positive classification, with a comment explaining the move. No other finding was
changed, and the quality gate was not modified.

SonarQube Cloud offers two resolutions for a vulnerability:
- **False positive:** the finding is wrong for this code; the vulnerability it describes does not exist.
- **Accept:** the finding describes the code accurately, but the behaviour is intended and its risk is acceptable.

The proposed classification is **False positive** for 16 findings and **Accept** for 1 (#1); #15 is fixed in code.
The SHA-1 use is real and deliberate, so calling it a false positive would be inaccurate.

Earlier fixes from this review:
- `7e44626`: three findings in `night_shift.py`, fixed in code.
- `9c8b9fb`: six workspace findings, fixed in code.
- `3407b64`: eight CI findings, which ran tools through `npx`, fixed by calling the lockfile binaries directly.
- `675c6bb`: four reliability findings (S2871, sorting without a comparator).

## The trust model these scripts run in

Noxx has three kinds of executable code:

1. **Runtime code** handles untrusted input:
   - repository content and GitHub issue text;
   - model output from inside the VM;
   - the workspace's HTTP requests.
   This code is where path and argument validation matters, and it is enforced there. Examples are
   `night_shift.load_plan`, the broker's request allowlist, `control.ts`, and the path checks for harnesses and
   evidence.
2. **Operator scripts** (`scripts/*.py`) are command-line tools the operator runs by hand, with the operator's own
   account and arguments. They are never called by the runtime, the workspace or a model. They cross no trust
   boundary: whoever can pass them a path can already read and write that path themselves.
3. **Build scripts** fetch and verify pinned third-party artifacts. Their inputs are checked against hashes and
   signatures pinned in the repository.

Rule S8707's message reads "Path Traversal via faulty LLM-supplied CLI arguments". It assumes an AI agent might
call these scripts with arguments a model chose. No component of Noxx does that. The only model in the system
runs inside a disposable VM, and it reaches the host only through the provider broker, which accepts
Chat Completions requests and nothing else.

## Findings

| # | Rule | File:line | Assessment | Recommended resolution |
|---|---|---|---|---|
| 1 | python:S4790 (weak hash) | `scripts/openpgp_verify.py:38` | **Accurate, and safe as used.** SHA-1 is used only to compute an OpenPGP v4 key fingerprint, whose format the standard fixes (RFC 4880 §12.2, RFC 9580 §5.5.4). The fingerprint is compared with a value pinned in the repository. Forging a key with the same fingerprint would need a second preimage, not a collision. The key file itself is also pinned by SHA-256 (`vm_fetch_tirion.py:96`). Signatures are accepted only with SHA-256 or SHA-512 (`HASH`, line 6); SHA-1 signatures are refused. | **Accept**: SHA-1 is required by the fingerprint format and is not relied on for collision resistance. |
| 2–4 | pythonsecurity:S8707 | `scripts/openpgp_verify.py:68, 76, 95` | **False positive.** `verify()` opens the key, signature and data files that the operator names on the command line (`sys.argv`). It only reads them, and it crosses no boundary. Its only caller in the repository, `vm_fetch_tirion.py`, passes files from its own temporary working directory. | **False positive**. |
| 5 | pythonsecurity:S8707 | `scripts/phase6_real_repair.py:86` | **False positive.** The `--out` path is the operator's. `mkdir(exist_ok=False, mode=0o700)` refuses an existing directory, so nothing is overwritten. | **False positive**. |
| 6 | pythonsecurity:S8707 | `scripts/phase7_omega_demo.py:155` | **False positive.** Same pattern: the operator's `--out`, `exist_ok=False`. | **False positive**. |
| 7 | pythonsecurity:S8707 | `scripts/phase8_pull_the_plug.py:50` | **False positive.** Same pattern; `mkdir` defaults to `exist_ok=False`. | **False positive**. |
| 8 | pythonsecurity:S8707 | `scripts/phase8_sonar_fixture_demo.py:67` | **False positive.** Same pattern. | **False positive**. |
| 9 | pythonsecurity:S8707 | `scripts/phase8_watch_fixture_demo.py:60` | **False positive.** Same pattern. | **False positive**. |
| 10–11 | pythonsecurity:S8707 | `scripts/vm_build_image.py:144, 150` | **False positive.** These lines read files from the Tirion directory that the operator gives. Line 144 reads the executable, which goes into the image only if its SHA-256 and size match `tirion_pins.json` (line 146); otherwise the build stops. Line 150 reads the two licence texts, which are copied as non-executable files (mode 0644). A different path cannot put a different executable into the image. | **False positive**. |
| 12–14 | pythonsecurity:S8707 | `scripts/vm_fetch_tirion.py:130, 133, 137` (now 130, 135, 139) | **False positive**, with one optional hardening noted below. The script writes the verified files into the operator's output directory, after the archive's signatures (two verifiers), the key, the archive and the executable have all been checked against pins. | **False positive**. |
| 15 | python:S2612 (permissions) | `scripts/vm_fetch_tirion.py:133` (`chmod 0o755`) | **Accurate. Fixed in code.** The host never runs this file. `vm_build_image.py` re-hashes it and writes it into the guest image with its own explicit mode (`0o100755`, line 148), so the host copy does not need to be executable by anyone else. The host copy is now `0o700`. `tests/test_phase_8_2_fetch_tirion.py` asserts the new mode, and the guest image is unchanged. | **Fixed** (no status change needed; it closes on the next analysis). |
| 16 | pythonsecurity:S8707 | `src/noxx/vm/stage_cli.py:507` | **False positive.** This is the operator's `prepare` subcommand on the host. It reads the spec file named by `--spec-json` and creates a run store under `--state-dir`. Omega's stages do not call `prepare`. They receive a run store that `prepare` already created, and their inputs are validated by `RunStore`. | **False positive**. |
| 17 | pythonsecurity:S6350 (command argument injection) | `src/noxx/vm/night_shift.py:238` (`_git`) | **False positive.** Every value that reaches git comes from a plan that `load_plan` has already validated: a repository matching `_GH_REPO` (anchored with `\Z` since `7e44626`), a commit matching 40 lowercase hex characters, and integer issue numbers. Repositories are passed as an `https://github.com/…` URL, so no value can begin with `-` and be read as an option. Hooks, fsmonitor and `protocol.file` are disabled for every git call. | **False positive**. |
| 18 | pythonsecurity:S6680 (loop condition from input) | `src/noxx/vm/night_shift.py:559` | **False positive.** The polling loop `while time.time() < deadline or cancel_sent` has two bounds. The deadline comes from the plan's `max_queue_seconds`, which `load_plan` limits to 60–86,400 s and checks as a number, which also rejects NaN and infinity (since `7e44626`). Once a cancel is sent, the loop stops after 180 s however Omega responds. Each pass sleeps 2 s. | **False positive**. |

## Optional hardening (not a vulnerability)

`vm_fetch_tirion.py` creates its output directory with `exist_ok=True` and copies files into it with
`shutil.copyfile`, which follows a symlink already sitting at the destination. Only the operator's own account
could place such a symlink, so this crosses no boundary. Still, a cheap defensive change would make the
script refuse an output directory that is not an owner-only real directory, and refuse destination entries that
are symlinks. It is not made here, to keep the frozen build scripts unchanged. Proposed for review.

## Coverage condition

The gate also requires 80% coverage of new code. On `3407b64` it measured 47.9%. The backend's new code was
already 88% covered. The gap was the workspace's React components and pages, which had almost no tests.

Commits `ad18fba` and `5ece539` add behavioural tests that raise web/src line coverage from 32% to 90%. No
coverage exclusions were added and the coverage settings were not changed. The figure the gate reports will be
known after the next CI analysis.

Some VM-dependent backend tests skip on GitHub's hosted runners, because those runners cannot start nested
virtual machines. Their coverage is therefore not counted in CI, even though they run on a developer Mac.

## Why the remaining 17 are not "fixed" in code

A fix for the path findings (S8707) would mean confining each operator tool's `--out`, `--spec-json` or key-file
arguments to one fixed directory. These are hand-run command-line tools. The operator already owns every path they
could name. A confinement would remove legitimate use and add no protection. The two runtime findings (#17 and #18)
are already guarded by `load_plan`'s validation and by the loop's two independent bounds. Changing the code only to
silence the analyser, for example by wrapping values in a no-op sanitiser, would hide the analysis rather than
improve the code, so it was not done.

## Quality gate on main

After PR #1 was merged (fast-forward of `main` to `b634292`), the CI analysis of `main` on 2026-12-22 passed the
unchanged gate:

| Condition | Threshold | Value | Status |
|---|---|---|---|
| Security rating on new code | A | A | passing |
| Reliability rating on new code | A | A | passing |
| Maintainability rating on new code | A | A | passing |
| Coverage on new code | ≥ 80% | 81.5% | passing |
| Duplicated lines on new code | ≤ 3% | 0.4% | passing |
| Security hotspots reviewed | 100% | 100% | passing |

The gate judges new code. Outside it, `main` still reports 23 vulnerabilities and 7 bugs in code from before the new-code
period (created 19–21 December, mostly operator scripts under `scripts/` and `vm/`). They were not part of this review
and have not been triaged or changed.

## Quality gate on pull request #1 before the resolution (analysis of `5007897`)

| Condition | Threshold | Value | Status |
|---|---|---|---|
| Security rating on new code | A | D (the 18 vulnerabilities) | **failing** |
| Reliability rating on new code | A | A | passing |
| Maintainability rating on new code | A | A | passing |
| Coverage on new code | ≥ 80% | 81.4% | passing |
| Duplicated lines on new code | ≤ 3% | 0.5% | passing |
| Security hotspots reviewed | 100% | 100% | passing |

Security is the only failing condition. The gate has not been changed or weakened. Once the maintainer approves the
resolution of findings #1–14 and #16–18 and the statuses are set in SonarQube Cloud, and #15 closes on the next
analysis, every condition is met. The gate must then also pass on `main` after the merge.

There are also 13 open code smells (maintainability). They do not affect the gate, because maintainability is
rated A. One of them was in `web/src/components/control/shift.tsx`, which the redesign removed.
