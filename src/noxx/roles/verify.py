"""Role 4: Strict verification of all 5 required gates + draft PR creation."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from noxx.config import NoxxConfig
from noxx.git_ops import WorktreeSnapshot
from noxx.models import RepairAttemptRecord, ReproducerArtifact, SonarResult, VerificationResult
from noxx.publication import canonical_sha256
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.isolated_gates import run_isolated_gates
from noxx.sandbox import ExecutionProfile, SandboxRunner
from noxx.sonarqube import SonarGateChecker

_UNITTEST_FAIL_RE = re.compile(r"(?m)^(?:FAIL|ERROR):[ \t]+(\S(?:[^\n]*\S)?)[ \t]*$")
_PYTEST_FAIL_RE = re.compile(r"(?m)^(?:FAILED|ERROR)\s+(?!\()(\S+)")
_ISSUE_BRANCH_NUM_RE = re.compile(r"^noxx/issue-(\d+)(?:-|$)")
_ZERO_TESTS_RE = re.compile(r"\b(?:Ran 0 tests|collected 0 items|NO TESTS RAN)\b")
_UNITTEST_RAN_RE = re.compile(r"(?m)^Ran\s+(\d+)\s+tests?(?:\s+in\s+[0-9.]+s)?\s*$")
_UNITTEST_FOOTER_RE = re.compile(r"(?m)^(OK|FAILED)(?:\s*\(([^)]+)\))?\s*$")
_UNITTEST_LINE_RE = re.compile(
    r"^([^\s(][^\n]*?\([^()\n]+\))\s+\.\.\.\s+(ok|FAIL|ERROR|skipped(?:\s+.*)?|expected failure|unexpected success)\s*$"
)
_UNITTEST_HEADER_ONLY_RE = re.compile(r"^([^\s(][^\n]*?\([^()\n]+\))\s*$")
_UNITTEST_CONTINUATION_RE = re.compile(
    r"\.\.\.\s+(ok|FAIL|ERROR|skipped(?:\s+.*)?|expected failure|unexpected success)\s*$"
)
_PYTEST_STATUS = r"(PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)"
# Verbose pytest nodeids: paths/params may contain spaces, punctuation, Unicode, `::`, and nested
# brackets. Lines that *start* with a status word (short-summary `FAILED x - msg`) are excluded.
_PYTEST_VERBOSE_RE = re.compile(
    r"(?m)^(?!" + _PYTEST_STATUS + r"\s)((?:[^\r\n:]+?)\.py::[^\r\n]+?)\s+" + _PYTEST_STATUS
    + r"(?:\s+\([^\r\n]*\))?(?:\s+\[\s*\d+%\])?\s*$"
)
# pytest-xdist verbose form: `[gw0] [ 50%] PASSED tests/test_a.py::test_x[case 1]`
_PYTEST_XDIST_RE = re.compile(
    r"(?m)^\[gw\d+\]\s+\[\s*\d+%\]\s+" + _PYTEST_STATUS + r"\s+((?:[^\r\n:]+?)\.py::[^\r\n]+?)(?:\s+-\s.*)?\s*$"
)
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_PYTEST_COLLECTED_RE = re.compile(r"(?m)^collected\s+(\d+)\s+items?\b")
_PYTEST_COLLECT_ERR_RE = re.compile(
    r"(?im)^(?:ERROR\s+collecting\b|Interrupted:\s+\d+\s+errors?\s+during\s+collection\b|INTERNALERROR>|ImportError while importing test module\b)"
)
_PYTEST_VERSION_RE = re.compile(r"\bpytest-(\d+(?:\.\d+)+)\b")
_PYTEST_SUMMARY_TOKEN_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)\b", flags=re.IGNORECASE
)


@dataclass(frozen=True)
class SuiteExecutionEvidence:
    """Structured discovery, execution, count, and per-test identity evidence from a suite run."""

    runner: str = "unknown"
    runner_version: str = ""
    command: list[str] = field(default_factory=list)
    has_valid_summary: bool = False
    tests_discovered: int | None = None
    tests_executed: int | None = None
    tests_passed: int | None = None
    tests_failed: int | None = None
    tests_skipped: int | None = None
    collection_errors: int = 0
    execution_errors: int = 0
    zero_tests: bool = False
    executed_test_ids: list[str] = field(default_factory=list)
    passed_test_ids: list[str] = field(default_factory=list)
    failed_test_ids: list[str] = field(default_factory=list)
    skipped_test_ids: list[str] = field(default_factory=list)
    inventory_reliable: bool = False
    duplicate_test_ids: bool = False


def _interpreter_identity(command: list[str] | None) -> str:
    """Identify the actual interpreter/runner binary (resolved path + size + mtime), not Noxx's own Python."""
    if not command:
        return ""
    exe = str(command[0])
    resolved = shutil.which(exe) if os.sep not in exe else exe
    if not resolved:
        return f"unresolved:{exe}"
    real = os.path.realpath(resolved)
    try:
        st = os.stat(real)
    except OSError:
        return f"missing:{real}"
    return f"{real}@{st.st_size}:{int(st.st_mtime)}"


def _is_pytest_token(part: str) -> bool:
    return Path(part).name.startswith(("pytest", "py.test"))


def _detect_runner_identity(command: list[str] | None, combined: str) -> tuple[str, str]:
    cmd_parts = [str(x) for x in (command or [])]
    cmd_joined = " ".join(cmd_parts).lower()
    interp = _interpreter_identity(cmd_parts)
    if "unittest" in cmd_parts or ("unittest" in cmd_joined and not any(_is_pytest_token(p) for p in cmd_parts)):
        return ("unittest", f"unittest/{interp}")
    if any(_is_pytest_token(p) for p in cmd_parts) or "pytest" in cmd_parts:
        m_ver = _PYTEST_VERSION_RE.search(combined)
        return ("pytest", f"pytest-{m_ver.group(1) if m_ver else 'unknown'}/{interp}")
    if _UNITTEST_RAN_RE.search(combined):
        return ("unittest", f"unittest/{interp}")
    if _PYTEST_COLLECTED_RE.search(combined) or _PYTEST_VERBOSE_RE.search(combined):
        m_ver = _PYTEST_VERSION_RE.search(combined)
        return ("pytest", f"pytest-{m_ver.group(1) if m_ver else 'unknown'}/{interp}")
    return ("unknown", "")


_QUIET_FLAGS = frozenset({"-q", "--quiet", "-qq", "-qqq"})
_VERBOSE_FLAGS = frozenset({"-v", "--verbose", "-vv", "-vvv"})


def inventory_test_command(command: list[str]) -> list[str]:
    """Normalize a unittest/pytest command so it always emits a complete per-test inventory.

    Quiet flags are removed and `-v` is inserted at a position each runner accepts. Applied
    identically to baseline and post-patch runs, so the comparison stays like-for-like while a
    configured `-q` can no longer hide test deletion, replacement, or skips. Unknown runners are
    returned unchanged (and are rejected later because they cannot provide an inventory).
    """
    cmd = [str(x) for x in command]
    if "--" in cmd:
        head, tail = cmd[: cmd.index("--")], cmd[cmd.index("--") :]
    else:
        head, tail = cmd, []
    if "unittest" in head:
        k = head.index("unittest")
        pre, post = head[: k + 1], [p for p in head[k + 1 :] if p not in _QUIET_FLAGS]
        if not any(p in _VERBOSE_FLAGS for p in post):
            if post and post[0] == "discover":
                post = ["discover", "-v", *post[1:]]
            else:
                post = ["-v", *post]
        return [*pre, *post, *tail]
    pt_idx = next((i for i, p in enumerate(head) if _is_pytest_token(p) or (p == "pytest" and i > 0 and head[i - 1] == "-m")), None)
    if pt_idx is not None:
        pre, post = head[: pt_idx + 1], [p for p in head[pt_idx + 1 :] if p not in _QUIET_FLAGS]
        if not any(p in _VERBOSE_FLAGS for p in post):
            post = ["-v", *post]
        return [*pre, *post, *tail]
    return cmd


def resolve_inventory_test_commands(
    verification_config: Any, issue_number: int | None
) -> tuple[list[str], list[str] | None, str]:
    """`resolve_test_commands` with inventory-normalized commands (shared by reproduce and verify)."""
    relevant_cmd, full_cmd, scope = verification_config.resolve_test_commands(issue_number)
    return (
        inventory_test_command(relevant_cmd),
        inventory_test_command(full_cmd) if full_cmd is not None else None,
        scope,
    )


def is_structured_test_runner(command: list[str]) -> bool:
    parts = [str(p) for p in command]
    return "unittest" in parts or any(_is_pytest_token(p) for p in parts) or (
        "pytest" in parts and "-m" in parts
    )


def parse_failing_test_names(output: str) -> list[str]:
    """Extract failing test identifiers from unittest/pytest output for regression comparison."""
    found: list[str] = []
    for regex in (_UNITTEST_FAIL_RE, _PYTEST_FAIL_RE):
        for match in regex.findall(output or ""):
            item = match.strip()
            if item and item not in found:
                found.append(item)
    return found


def parse_suite_execution_evidence(
    output: str,
    *,
    returncode: int = 0,
    timed_out: bool = False,
    command: list[str] | None = None,
) -> SuiteExecutionEvidence:
    """Parse runner summary counts, errors, and per-test identities from unittest/pytest output."""
    combined = output or ""
    runner, runner_version = _detect_runner_identity(command, combined)
    cmd_list = [str(x) for x in (command or [])]

    executed_ids: list[str] = []
    passed_ids: list[str] = []
    failed_ids: list[str] = []
    skipped_ids: list[str] = []
    duplicate_ids = False
    seen_exec: set[str] = set()

    def _record_test(tid: str, outcome: str) -> None:
        nonlocal duplicate_ids
        clean = tid.strip()
        if not clean:
            return
        if clean in seen_exec:
            duplicate_ids = True
        else:
            seen_exec.add(clean)
            executed_ids.append(clean)
        low_out = outcome.lower()
        if low_out.startswith("skip"):
            if clean not in skipped_ids:
                skipped_ids.append(clean)
        elif low_out in ("fail", "error", "failed"):
            if clean not in failed_ids:
                failed_ids.append(clean)
        elif clean not in passed_ids:
            passed_ids.append(clean)

    lines = combined.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        m_one = _UNITTEST_LINE_RE.match(line)
        if m_one:
            _record_test(m_one.group(1), m_one.group(2))
            idx += 1
            continue
        m_hdr = _UNITTEST_HEADER_ONLY_RE.match(line)
        if m_hdr and idx + 1 < len(lines):
            m_cont = _UNITTEST_CONTINUATION_RE.search(lines[idx + 1])
            if m_cont:
                _record_test(m_hdr.group(1), m_cont.group(1))
                idx += 2
                continue
        m_pt = _PYTEST_VERBOSE_RE.match(line)
        if m_pt:
            _record_test(m_pt.group(2), m_pt.group(3))
        else:
            m_x = _PYTEST_XDIST_RE.match(line)
            if m_x:
                _record_test(m_x.group(2), m_x.group(1))
        idx += 1

    # Merge explicit FAIL/ERROR header lines (important when non-verbose summaries only print failures)
    header_failures = parse_failing_test_names(combined)
    for hf in header_failures:
        if hf not in failed_ids:
            failed_ids.append(hf)

    collection_errors = len(_PYTEST_COLLECT_ERR_RE.findall(combined))
    for tid in failed_ids:
        if "unittest.loader._FailedTest" in tid:
            collection_errors += 1

    zero_tests = bool(_ZERO_TESTS_RE.search(combined))

    has_valid_summary = False
    tests_discovered: int | None = None
    tests_executed: int | None = None
    tests_passed: int | None = None
    tests_failed: int | None = None
    tests_skipped: int | None = None
    execution_errors = 0

    m_ran = _UNITTEST_RAN_RE.search(combined)
    m_footer = _UNITTEST_FOOTER_RE.search(combined[m_ran.end() :] if m_ran else "")
    if m_ran and m_footer:
        has_valid_summary = True
        ran_n = int(m_ran.group(1))
        tests_discovered = ran_n
        tests_executed = ran_n
        status_word = m_footer.group(1).upper()
        suffix = m_footer.group(2) or ""
        fail_n = 0
        err_n = 0
        skip_n = 0
        for part in suffix.split(","):
            part_s = part.strip()
            if "=" in part_s:
                k, v = part_s.split("=", 1)
                k_low = k.strip().lower()
                if v.strip().isdigit():
                    val = int(v.strip())
                    if k_low.startswith("failure"):
                        fail_n = val
                    elif k_low.startswith("error"):
                        err_n = val
                    elif k_low.startswith("skip"):
                        skip_n = val
        tests_failed = fail_n + err_n
        execution_errors = err_n
        tests_skipped = skip_n
        tests_passed = max(0, ran_n - tests_failed - tests_skipped)
        if status_word == "OK" and returncode != 0:
            has_valid_summary = False
    elif runner == "pytest" or _PYTEST_COLLECTED_RE.search(combined):
        m_col = _PYTEST_COLLECTED_RE.search(combined)
        if m_col:
            tests_discovered = int(m_col.group(1))
        summary_lines = [
            ln
            for ln in lines
            if _PYTEST_SUMMARY_TOKEN_RE.search(ln)
            and (" in " in ln or ln.strip().startswith("="))
        ]
        if summary_lines:
            has_valid_summary = True
            counts: dict[str, int] = {}
            for num_s, lbl in _PYTEST_SUMMARY_TOKEN_RE.findall(summary_lines[-1]):
                key = lbl.lower()
                if key == "errors":
                    key = "error"
                counts[key] = counts.get(key, 0) + int(num_s)
            p_n = counts.get("passed", 0)
            f_n = counts.get("failed", 0)
            e_n = counts.get("error", 0)
            s_n = counts.get("skipped", 0)
            xf_n = counts.get("xfailed", 0)
            xp_n = counts.get("xpassed", 0)
            tests_passed = p_n
            tests_failed = f_n + e_n
            tests_skipped = s_n
            execution_errors = e_n
            tests_executed = p_n + f_n + e_n + s_n + xf_n + xp_n
            if tests_discovered is None:
                tests_discovered = tests_executed
        elif zero_tests:
            has_valid_summary = True
            tests_executed = 0
            tests_discovered = 0
            tests_passed = 0
            tests_failed = 0
            tests_skipped = 0

    if timed_out or returncode < 0 or returncode >= 126:
        has_valid_summary = False

    inventory_reliable = (
        has_valid_summary
        and not duplicate_ids
        and tests_executed is not None
        and tests_executed > 0
        and len(executed_ids) == tests_executed
    )

    return SuiteExecutionEvidence(
        runner=runner,
        runner_version=runner_version,
        command=cmd_list,
        has_valid_summary=has_valid_summary,
        tests_discovered=tests_discovered,
        tests_executed=tests_executed,
        tests_passed=tests_passed,
        tests_failed=tests_failed,
        tests_skipped=tests_skipped,
        collection_errors=collection_errors,
        execution_errors=execution_errors,
        zero_tests=zero_tests or (tests_executed == 0),
        executed_test_ids=executed_ids,
        passed_test_ids=passed_ids,
        failed_test_ids=failed_ids,
        skipped_test_ids=skipped_ids,
        inventory_reliable=inventory_reliable,
        duplicate_test_ids=duplicate_ids,
    )


def assess_suite_comparability_with_evidence(
    result: Any,
    *,
    command: list[str] | None = None,
    require_inventory: bool = False,
) -> tuple[bool, list[str], str, SuiteExecutionEvidence]:
    """Verify suite executed cleanly with valid summary, zero collection errors, and optional test inventory."""
    combined = result.combined_output or ""
    ev = parse_suite_execution_evidence(
        combined,
        returncode=result.returncode,
        timed_out=result.timed_out,
        command=command,
    )
    failures = list(ev.failed_test_ids)
    if result.timed_out:
        return False, failures, f"test suite timed out (exit {result.returncode})", ev
    if result.returncode < 0 or result.returncode >= 126:
        return False, failures, f"test suite crashed or failed to launch (exit {result.returncode})", ev
    if ev.zero_tests:
        return False, failures, "test runner reported zero tests executed", ev
    if ev.collection_errors > 0:
        return False, failures, f"test suite hit {ev.collection_errors} collection error(s)", ev
    if result.returncode != 0 and not failures:
        return (
            False,
            failures,
            f"test suite crashed or failed without parsed test failures (exit {result.returncode})",
            ev,
        )
    if not ev.has_valid_summary:
        return False, failures, "test suite output has missing or malformed test summary", ev
    if (
        ev.tests_discovered is not None
        and ev.tests_executed is not None
        and ev.tests_executed < ev.tests_discovered
    ):
        return (
            False,
            failures,
            f"incomplete execution: executed {ev.tests_executed} of {ev.tests_discovered} discovered tests",
            ev,
        )
    if ev.executed_test_ids and ev.tests_executed is not None and len(ev.executed_test_ids) != ev.tests_executed:
        return (
            False,
            failures,
            f"incomplete execution: parsed {len(ev.executed_test_ids)} test lines vs summary count {ev.tests_executed}",
            ev,
        )
    if ev.tests_failed is not None and len(failures) < ev.tests_failed:
        return (
            False,
            failures,
            f"incomplete failure output: parsed {len(failures)} failing tests vs summary failures {ev.tests_failed}",
            ev,
        )
    if require_inventory and not ev.inventory_reliable:
        return (
            False,
            failures,
            "test runner output did not provide complete per-test inventory; comparability cannot be established",
            ev,
        )
    return True, failures, "", ev


def assess_suite_comparability(
    result: Any,
    *,
    command: list[str] | None = None,
    require_inventory: bool = False,
) -> tuple[bool, list[str], str]:
    """Verify test execution completed comparably without crash, timeout, zero-tests, or unparsed errors."""
    ok, failures, err, _ = assess_suite_comparability_with_evidence(
        result,
        command=command,
        require_inventory=require_inventory,
    )
    return ok, failures, err


def _suite_evidence_fingerprint(
    command: list[str],
    ev: SuiteExecutionEvidence,
) -> str:
    return canonical_sha256(
        {
            "command": list(command),
            "runner": ev.runner,
            "runner_version": ev.runner_version,
            "tests_discovered": ev.tests_discovered,
            "tests_executed": ev.tests_executed,
            "tests_passed": ev.tests_passed,
            "tests_failed": ev.tests_failed,
            "tests_skipped": ev.tests_skipped,
            "collection_errors": ev.collection_errors,
            "execution_errors": ev.execution_errors,
            "executed_test_ids": sorted(ev.executed_test_ids),
            "failed_test_ids": sorted(ev.failed_test_ids),
            "skipped_test_ids": sorted(ev.skipped_test_ids),
        }
    )


def _compare_baseline_and_post_evidence(
    reproducer: ReproducerArtifact,
    post_ev: SuiteExecutionEvidence,
    *,
    post_command: list[str],
    require_inv: bool,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return `(integrity_errors, removed_tests, newly_skipped_tests, newly_discovered_tests)`."""
    integrity_errors: list[str] = []
    removed_tests: list[str] = []
    newly_skipped_tests: list[str] = []
    newly_discovered_tests: list[str] = []

    if reproducer.baseline_full_suite_command and list(reproducer.baseline_full_suite_command) != list(post_command):
        integrity_errors.append(
            "Test command changed between baseline and post-patch; failing closed."
        )
    post_runner_id = post_ev.runner_version or post_ev.runner
    if not reproducer.baseline_runner_identity or not post_runner_id or post_ev.runner == "unknown":
        integrity_errors.append(
            "Test runner identity missing for baseline or post-patch run; comparability cannot be established."
        )
    elif post_runner_id != reproducer.baseline_runner_identity:
        integrity_errors.append(
            f"Test runner/version changed between baseline ({reproducer.baseline_runner_identity!r}) "
            f"and post-patch ({post_runner_id!r}); failing closed."
        )
    if reproducer.baseline_tests_discovered is not None and post_ev.tests_discovered is not None:
        if post_ev.tests_discovered < reproducer.baseline_tests_discovered:
            integrity_errors.append(
                f"Test discovery decreased from {reproducer.baseline_tests_discovered} to {post_ev.tests_discovered}."
            )
    if reproducer.baseline_tests_executed is None:
        integrity_errors.append("Baseline suite did not report an executed test count.")
    else:
        if post_ev.tests_executed is None:
            integrity_errors.append("Post-patch suite did not report executed test count.")
        elif post_ev.tests_executed < reproducer.baseline_tests_executed:
            integrity_errors.append(
                f"Executed test count decreased from {reproducer.baseline_tests_executed} to {post_ev.tests_executed}."
            )
    if reproducer.baseline_tests_skipped is not None:
        post_skip_n = post_ev.tests_skipped or 0
        if post_skip_n > reproducer.baseline_tests_skipped:
            integrity_errors.append(
                f"Skipped test count increased from {reproducer.baseline_tests_skipped} to {post_skip_n}."
            )

    if require_inv and not (reproducer.baseline_inventory_reliable and reproducer.baseline_executed_tests):
        integrity_errors.append(
            "Baseline test runner output did not provide a complete per-test inventory."
        )
    if require_inv:
        if not post_ev.inventory_reliable:
            integrity_errors.append(
                "Post-patch test runner output did not provide complete per-test inventory."
            )
        else:
            base_exec_set = set(reproducer.baseline_executed_tests)
            post_exec_set = set(post_ev.executed_test_ids)
            base_skip_set = set(reproducer.baseline_skipped_tests)
            removed_tests = [t for t in reproducer.baseline_executed_tests if t not in post_exec_set]
            newly_discovered_tests = [t for t in post_ev.executed_test_ids if t not in base_exec_set]
            newly_skipped_tests = [t for t in post_ev.skipped_test_ids if t not in base_skip_set]
            if removed_tests:
                integrity_errors.append(
                    f"Patch removed or omitted {len(removed_tests)} baseline test(s): "
                    f"{', '.join(removed_tests[:8])}"
                )
            if newly_skipped_tests:
                integrity_errors.append(
                    f"Patch newly skipped {len(newly_skipped_tests)} test(s): "
                    f"{', '.join(newly_skipped_tests[:8])}"
                )
    return integrity_errors, removed_tests, newly_skipped_tests, newly_discovered_tests


def evaluate_test_gates(
    config: NoxxConfig,
    sandbox: SandboxRunner,
    *,
    issue_number: int | None,
    worktree_dir: Path,
    reproducer: ReproducerArtifact,
) -> dict[str, Any]:
    """Run issue-scoped tests and compare post-patch full-suite inventory/counts against clean baseline."""
    relevant_cmd, full_suite_diag_cmd, test_scope = resolve_inventory_test_commands(
        config.verification, issue_number
    )
    existing_res = sandbox.run(
        relevant_cmd,
        cwd=worktree_dir,
        timeout_seconds=config.verification.timeout_seconds,
        profile=ExecutionProfile.TARGET_CODE,
    )
    rel_out = existing_res.combined_output or ""
    rel_ev = parse_suite_execution_evidence(
        rel_out,
        returncode=existing_res.returncode,
        timed_out=existing_res.timed_out,
        command=relevant_cmd,
    )
    relevant_failures = list(rel_ev.failed_test_ids)
    is_structured_runner = rel_ev.runner in ("unittest", "pytest") or any(
        Path(part).name.startswith(("pytest", "py.test")) or part == "unittest" for part in relevant_cmd[:4]
    )
    rel_skipped = bool(rel_ev.tests_skipped and rel_ev.tests_skipped > 0)
    rel_bad_summary = not is_structured_runner or not rel_ev.has_valid_summary
    relevant_passed = (
        existing_res.returncode == 0
        and not existing_res.timed_out
        and not rel_ev.zero_tests
        and rel_ev.collection_errors == 0
        and not rel_bad_summary
        and not rel_skipped
    )

    failure_reasons: list[str] = []
    if not relevant_passed:
        if rel_ev.zero_tests:
            failure_reasons.append(f"Relevant tests executed zero tests ({test_scope}).")
        elif rel_ev.collection_errors > 0:
            failure_reasons.append(f"Relevant tests hit collection error ({test_scope}).")
        elif rel_skipped:
            failure_reasons.append(
                f"Relevant tests skipped {rel_ev.tests_skipped} test(s) ({test_scope}); failing closed."
            )
        elif not is_structured_runner:
            failure_reasons.append(
                f"Relevant test command is not a recognized unittest/pytest runner ({test_scope}); "
                "per-test inventory comparison is impossible, failing closed."
            )
        elif rel_bad_summary:
            failure_reasons.append(
                f"Relevant tests missing valid summary ({test_scope}, exit {existing_res.returncode})."
            )
        else:
            detail_names = f" [{', '.join(relevant_failures[:6])}]" if relevant_failures else ""
            failure_reasons.append(
                f"Relevant tests failed ({test_scope}, exit {existing_res.returncode}){detail_names}: "
                f"{rel_out[-600:]}"
            )

    if full_suite_diag_cmd is None:
        unscoped_removed: list[str] = []
        unscoped_skipped = list(rel_ev.skipped_test_ids)
        unscoped_added: list[str] = []
        unscoped_comparable = True
        if not reproducer.baseline_full_suite_executed:
            failure_reasons.append(
                "Baseline suite evidence is missing for the unscoped suite; comparability cannot be established."
            )
            relevant_passed = False
            unscoped_comparable = False
        else:
            req_inv = True
            int_errs, unscoped_removed, new_skips, unscoped_added = _compare_baseline_and_post_evidence(
                reproducer,
                rel_ev,
                post_command=relevant_cmd,
                require_inv=req_inv,
            )
            if int_errs:
                failure_reasons.extend(int_errs)
                relevant_passed = False
                unscoped_comparable = False
            if new_skips:
                unscoped_skipped = new_skips
        rel_fp = _suite_evidence_fingerprint(relevant_cmd, rel_ev)
        return {
            "existing_tests_passed": relevant_passed,
            "relevant_tests_passed": relevant_passed,
            "test_scope": test_scope,
            "relevant_test_command": relevant_cmd,
            "failure_reasons": failure_reasons,
            "raw_output": rel_out,
            "baseline_failures": list(reproducer.baseline_failing_tests),
            "post_patch_failures": relevant_failures,
            "newly_introduced_failures": relevant_failures,
            "unchanged_baseline_failures": [],
            "baseline_full_suite_comparable": unscoped_comparable,
            "diagnostic_full_suite_executed": False,
            "diagnostic_full_suite_passed": None,
            "diagnostic_full_suite_summary": "",
            "baseline_tests_executed": reproducer.baseline_tests_executed,
            "post_patch_tests_executed": rel_ev.tests_executed,
            "baseline_tests_skipped": reproducer.baseline_tests_skipped,
            "post_patch_tests_skipped": rel_ev.tests_skipped,
            "removed_tests": unscoped_removed,
            "newly_skipped_tests": unscoped_skipped,
            "newly_discovered_tests": unscoped_added,
            "test_runner_identity": rel_ev.runner_version or rel_ev.runner,
            "relevant_test_fingerprint": rel_fp,
            "full_suite_test_fingerprint": rel_fp,
        }

    diag_res = sandbox.run(
        full_suite_diag_cmd,
        cwd=worktree_dir,
        timeout_seconds=config.verification.timeout_seconds,
        profile=ExecutionProfile.TARGET_CODE,
    )
    require_inv = True
    post_comparable, post_failures, post_err, post_ev = assess_suite_comparability_with_evidence(
        diag_res,
        command=full_suite_diag_cmd,
        require_inventory=require_inv,
    )
    baseline_comparable = bool(
        reproducer.baseline_full_suite_executed and reproducer.baseline_full_suite_comparable
    )
    baseline_failures = list(reproducer.baseline_failing_tests)
    baseline_set = set(baseline_failures)
    unchanged = [t for t in post_failures if t in baseline_set]
    newly_introduced = [t for t in post_failures if t not in baseline_set]
    removed_tests: list[str] = []
    newly_skipped_tests: list[str] = []
    newly_discovered_tests: list[str] = []

    cmd_changed = bool(
        reproducer.baseline_full_suite_command
        and list(reproducer.baseline_full_suite_command) != list(full_suite_diag_cmd)
    )

    if not baseline_comparable:
        unchanged = []
        newly_introduced = []
        failure_reasons.append(
            "Full-suite baseline comparison unavailable or incomparable; failing closed."
        )
        all_gates_ok = False
        diag_summary = (
            f"full suite post-patch exit {diag_res.returncode}; baseline execution missing or incomparable"
        )
    elif cmd_changed:
        failure_reasons.append(
            "Full-suite test command changed between baseline and post-patch; failing closed."
        )
        all_gates_ok = False
        diag_summary = "full-suite test command changed between baseline and post-patch"
    elif not post_comparable:
        failure_reasons.append(
            f"Post-patch full-suite comparison failed closed: {post_err}"
        )
        all_gates_ok = False
        diag_summary = post_err
    else:
        integrity_errors, removed_tests, newly_skipped_tests, newly_discovered_tests = (
            _compare_baseline_and_post_evidence(
                reproducer,
                post_ev,
                post_command=full_suite_diag_cmd,
                require_inv=require_inv,
            )
        )

        if newly_introduced:
            integrity_errors.append(
                f"Patch introduced {len(newly_introduced)} newly failing test(s) outside baseline: "
                f"{', '.join(newly_introduced[:8])}"
            )
        failure_reasons.extend(integrity_errors)
        all_gates_ok = relevant_passed and not integrity_errors
        if diag_res.returncode == 0 and not post_failures and not integrity_errors:
            diag_summary = "full suite passed (exit 0)"
        else:
            diag_summary = (
                f"full suite exit {diag_res.returncode} — unchanged baseline failures: "
                f"{len(unchanged)} ({', '.join(unchanged) or 'none'}); "
                f"newly introduced failures: {len(newly_introduced)} ({', '.join(newly_introduced) or 'none'})"
                + (f"; removed tests: {len(removed_tests)}" if removed_tests else "")
                + (f"; newly skipped: {len(newly_skipped_tests)}" if newly_skipped_tests else "")
            )

    rel_fp = _suite_evidence_fingerprint(relevant_cmd, rel_ev)
    full_fp = _suite_evidence_fingerprint(full_suite_diag_cmd, post_ev)
    return {
        "existing_tests_passed": all_gates_ok,
        "relevant_tests_passed": relevant_passed,
        "test_scope": test_scope,
        "relevant_test_command": relevant_cmd,
        "failure_reasons": failure_reasons,
        "raw_output": diag_res.combined_output or rel_out,
        "baseline_failures": baseline_failures,
        "post_patch_failures": post_failures,
        "newly_introduced_failures": newly_introduced,
        "unchanged_baseline_failures": unchanged,
        "baseline_full_suite_comparable": baseline_comparable and post_comparable and not cmd_changed,
        "diagnostic_full_suite_executed": True,
        "diagnostic_full_suite_passed": (
            diag_res.returncode == 0
            and post_comparable
            and not cmd_changed
            and not removed_tests
            and not newly_skipped_tests
        ),
        "diagnostic_full_suite_summary": diag_summary,
        "baseline_tests_executed": reproducer.baseline_tests_executed,
        "post_patch_tests_executed": post_ev.tests_executed,
        "baseline_tests_skipped": reproducer.baseline_tests_skipped,
        "post_patch_tests_skipped": post_ev.tests_skipped,
        "removed_tests": removed_tests,
        "newly_skipped_tests": newly_skipped_tests,
        "newly_discovered_tests": newly_discovered_tests,
        "test_runner_identity": post_ev.runner_version or post_ev.runner,
        "relevant_test_fingerprint": rel_fp,
        "full_suite_test_fingerprint": full_fp,
    }


class VerifyRole:
    """Enforces every mandatory verification gate before a fix may be marked verified."""

    def __init__(
        self,
        *,
        config: NoxxConfig,
        guard: ReproducerGuard,
        sandbox: SandboxRunner,
        sonar: SonarGateChecker,
    ) -> None:
        self.config = config
        self.guard = guard
        self.sandbox = sandbox
        self.sonar = sonar

    def _verify_sonar_with_provenance(
        self,
        *,
        reproducer: ReproducerArtifact,
        worktree_dir: Path,
        branch_name: str,
        current_head: str,
        diff_fp: str,
        latest_attempt: RepairAttemptRecord | None,
        snapshot_digest: str = "",
    ) -> SonarResult:
        """Reuse and re-verify authoritative repair Sonar provenance when valid; never trust stale state.

        `worktree_dir` is always a fresh isolated export of the verified snapshot. A repair-stage
        analysis is reused only if that scan also ran on an isolated export of exactly this snapshot
        (`sonar_scan_isolated` + matching `sonar_snapshot_digest`); otherwise Noxx scans the export.
        """
        if latest_attempt is None or not self.config.sonarqube.enabled:
            return self.sonar.check_quality_gate(worktree_dir=worktree_dir, branch_name=branch_name)

        # If repair skipped Sonar (because repro/tests failed) or worktree changed afterward, fail/recheck cleanly.
        if not latest_attempt.sonar_status:
            return self.sonar.check_quality_gate(worktree_dir=worktree_dir, branch_name=branch_name)

        # Legacy or non-isolated repair scans are never reused (N1): rescan the isolated export.
        if not (
            latest_attempt.sonar_scan_isolated
            and snapshot_digest
            and latest_attempt.sonar_snapshot_digest == snapshot_digest
        ):
            return self.sonar.check_quality_gate(worktree_dir=worktree_dir, branch_name=branch_name)

        provenance_errors: list[str] = []
        if not latest_attempt.diff_fingerprint or latest_attempt.diff_fingerprint != diff_fp:
            provenance_errors.append(
                "Worktree diff fingerprint is missing or changed since SonarQube scan."
            )
        if not current_head:
            provenance_errors.append(
                "Missing or unreadable Git HEAD commit; cannot verify baseline provenance."
            )
        elif not latest_attempt.baseline_commit or latest_attempt.baseline_commit != current_head:
            provenance_errors.append("Baseline commit SHA mismatch against SonarQube scan.")
        if not reproducer.sha256 or latest_attempt.reproducer_sha256 != reproducer.sha256:
            provenance_errors.append("Reproducer SHA-256 mismatch against SonarQube scan.")

        if hasattr(self.sonar, "fetch_quality_gate_by_analysis_id"):
            if not latest_attempt.sonar_analysis_id:
                provenance_errors.append(
                    "Missing SonarQube analysisId in repair attempt provenance."
                )
            if not latest_attempt.sonar_ce_task_id:
                provenance_errors.append(
                    "Missing SonarQube ceTaskId in repair attempt provenance."
                )
            if (
                self.config.sonarqube.project_key
                and latest_attempt.sonar_project_key != self.config.sonarqube.project_key
            ):
                provenance_errors.append(
                    f"SonarQube project_key mismatch ({latest_attempt.sonar_project_key!r} != "
                    f"{self.config.sonarqube.project_key!r})."
                )
            expected_host = self.config.sonarqube.host_url.rstrip("/")
            if expected_host and latest_attempt.sonar_server_url.rstrip("/") != expected_host:
                provenance_errors.append(
                    f"SonarQube server_url mismatch ({latest_attempt.sonar_server_url!r} != "
                    f"{expected_host!r})."
                )
            if provenance_errors:
                return SonarResult(
                    executed=True,
                    passed=False,
                    status="PROVENANCE_MISMATCH",
                    sonar_status="PROVENANCE_MISMATCH",
                    details="; ".join(provenance_errors),
                    analysis_id=latest_attempt.sonar_analysis_id,
                    ce_task_id=latest_attempt.sonar_ce_task_id,
                    project_key=latest_attempt.sonar_project_key,
                    server_url=latest_attempt.sonar_server_url,
                )
            fetched = self.sonar.fetch_quality_gate_by_analysis_id(
                analysis_id=latest_attempt.sonar_analysis_id,
                ce_task_id=latest_attempt.sonar_ce_task_id,
                expected_project_key=self.config.sonarqube.project_key,
                expected_server_url=expected_host,
            )
            post_fetch_errors: list[str] = []
            if fetched.analysis_id and fetched.analysis_id != latest_attempt.sonar_analysis_id:
                post_fetch_errors.append(
                    f"Returned analysisId ({fetched.analysis_id!r}) != attempt analysisId "
                    f"({latest_attempt.sonar_analysis_id!r})."
                )
            if (
                self.config.sonarqube.project_key
                and fetched.project_key
                and fetched.project_key != self.config.sonarqube.project_key
            ):
                post_fetch_errors.append(
                    f"Returned project_key ({fetched.project_key!r}) != configured "
                    f"({self.config.sonarqube.project_key!r})."
                )
            if (
                latest_attempt.sonar_ce_task_id
                and fetched.ce_task_id
                and fetched.ce_task_id != latest_attempt.sonar_ce_task_id
            ):
                post_fetch_errors.append(
                    f"Returned ceTaskId ({fetched.ce_task_id!r}) != attempt ceTaskId "
                    f"({latest_attempt.sonar_ce_task_id!r})."
                )
            fetched_rev = str(getattr(fetched, "revision", "") or "").strip().lower()
            if fetched_rev and current_head and fetched_rev != current_head.lower():
                post_fetch_errors.append(
                    f"Returned SonarQube revision ({fetched_rev[:12]}) != baseline HEAD ({current_head[:12]})."
                )
            if (
                expected_host
                and fetched.server_url
                and fetched.server_url.rstrip("/") != expected_host
            ):
                post_fetch_errors.append(
                    f"Returned server_url ({fetched.server_url!r}) != configured "
                    f"({expected_host!r})."
                )
            if post_fetch_errors:
                return SonarResult(
                    executed=True,
                    passed=False,
                    status="PROVENANCE_MISMATCH",
                    sonar_status="PROVENANCE_MISMATCH",
                    details="; ".join(post_fetch_errors),
                    analysis_id=fetched.analysis_id,
                    ce_task_id=fetched.ce_task_id,
                    project_key=fetched.project_key,
                    server_url=fetched.server_url,
                )
            return fetched

        if (
            self.config.sonarqube.project_key
            and latest_attempt.sonar_project_key
            and latest_attempt.sonar_project_key != self.config.sonarqube.project_key
        ):
            provenance_errors.append(
                f"SonarQube project_key mismatch ({latest_attempt.sonar_project_key!r} != "
                f"{self.config.sonarqube.project_key!r})."
            )
        expected_host = self.config.sonarqube.host_url.rstrip("/")
        if (
            expected_host
            and latest_attempt.sonar_server_url
            and latest_attempt.sonar_server_url.rstrip("/") != expected_host
        ):
            provenance_errors.append(
                f"SonarQube server_url mismatch ({latest_attempt.sonar_server_url!r} != "
                f"{expected_host!r})."
            )

        if provenance_errors:
            return SonarResult(
                executed=True,
                passed=False,
                status="PROVENANCE_MISMATCH",
                sonar_status="PROVENANCE_MISMATCH",
                details="; ".join(provenance_errors),
            )

        attempt_status = latest_attempt.sonar_status.strip().upper()
        return SonarResult(
            executed=True,
            passed=bool(latest_attempt.sonar_passed and attempt_status == "OK"),
            status=attempt_status,
            sonar_status=attempt_status,
            details=(
                f"Authoritative attempt #{latest_attempt.attempt} SonarQube status={attempt_status}"
            ),
            analysis_id=latest_attempt.sonar_analysis_id,
            ce_task_id=latest_attempt.sonar_ce_task_id,
            project_key=latest_attempt.sonar_project_key,
            server_url=latest_attempt.sonar_server_url,
            revision=latest_attempt.sonar_revision,
        )

    def run(
        self,
        reproducer: ReproducerArtifact,
        *,
        worktree_dir: Path,
        branch_name: str,
        latest_attempt: RepairAttemptRecord | None = None,
        issue_number: int | None = None,
    ) -> VerificationResult:
        """Verify baseline fail, immutable reproducer hash, post-patch pass, tests, and SonarQube."""
        if issue_number is None:
            branch_match = _ISSUE_BRANCH_NUM_RE.match(branch_name or "")
            if branch_match:
                issue_number = int(branch_match.group(1))
        relevant_cmd, _, test_scope = resolve_inventory_test_commands(
            self.config.verification, issue_number
        )
        baseline_failed = bool(reproducer.baseline_failed)

        def _sonar_on_export(export_dir: Path, snap: WorktreeSnapshot) -> SonarResult:
            return self._verify_sonar_with_provenance(
                reproducer=reproducer,
                worktree_dir=export_dir,
                branch_name=branch_name,
                current_head=snap.head,
                diff_fp=snap.diff_fingerprint,
                latest_attempt=latest_attempt,
                snapshot_digest=snap.content_digest,
            )

        # Reproducer, tests and Sonar all run on isolated exports of ONE snapshot (N1/N2/N5).
        gates = run_isolated_gates(
            config=self.config,
            sandbox=self.sandbox,
            guard=self.guard,
            reproducer=reproducer,
            worktree_dir=worktree_dir,
            issue_number=issue_number,
            sonar_fn=_sonar_on_export,
            run_sonar_when=lambda g: g.snapshot is not None and bool(g.snapshot.diff_fingerprint),
        )
        failure_reasons = list(gates.failure_reasons)
        if not baseline_failed:
            failure_reasons.append("Original reproducer did not fail on baseline.")
        suite_eval: dict[str, Any] = gates.suite_eval or {
            "existing_tests_passed": False,
            "relevant_tests_passed": False,
            "test_scope": test_scope,
            "relevant_test_command": relevant_cmd,
            "failure_reasons": [],
            "diagnostic_full_suite_executed": False,
            "diagnostic_full_suite_passed": None,
            "diagnostic_full_suite_summary": "",
            "relevant_test_fingerprint": "",
            "full_suite_test_fingerprint": "",
            "baseline_failures": [],
            "post_patch_failures": [],
            "newly_introduced_failures": [],
            "unchanged_baseline_failures": [],
            "baseline_full_suite_comparable": False,
            "baseline_tests_executed": reproducer.baseline_tests_executed,
            "post_patch_tests_executed": None,
            "baseline_tests_skipped": reproducer.baseline_tests_skipped,
            "post_patch_tests_skipped": None,
            "removed_tests": [],
            "newly_skipped_tests": [],
            "newly_discovered_tests": [],
            "test_runner_identity": "",
        }
        existing_passed = gates.tests_passed
        test_scope = str(suite_eval["test_scope"])
        relevant_cmd = list(suite_eval["relevant_test_command"])
        diag_executed = bool(suite_eval["diagnostic_full_suite_executed"])
        diag_passed = suite_eval["diagnostic_full_suite_passed"]
        diag_summary = str(suite_eval["diagnostic_full_suite_summary"])
        hash_unchanged = gates.repro_hash_ok
        repro_passed = gates.repro_passed
        snapshot_intact = gates.gating_intact and gates.sonar_ran and gates.sonar_intact
        snap = gates.snapshot
        current_head = snap.head if snap is not None else ""
        diff_fp = snap.diff_fingerprint if snap is not None else ""
        changed_files = list(snap.changed_files) if snap is not None and diff_fp else []

        sonar_res = gates.sonar_res or SonarResult(
            executed=False, passed=False, status="NOT_RUN", details="SonarQube not run (no verifiable snapshot)."
        )
        sonar_status_val = (sonar_res.sonar_status or sonar_res.status).strip().upper()
        sonar_rev = str(getattr(sonar_res, "revision", "") or "").strip().lower()
        sonar_passed = (
            sonar_res.executed
            and sonar_res.passed
            and sonar_res.status == "OK"
            and sonar_status_val == "OK"
        )
        if sonar_passed and self.config.sonarqube.enabled:
            if not sonar_res.analysis_id or not sonar_res.ce_task_id:
                sonar_passed = False
                failure_reasons.append(
                    "SonarQube Quality Gate OK lacks mandatory analysisId/ceTaskId provenance; refusing project-level fallback."
                )
            elif not _HEX40_RE.match(sonar_rev):
                sonar_passed = False
                failure_reasons.append(
                    f"SonarQube analysis lacks valid 40-hex commit revision (got {sonar_rev!r}); failing closed."
                )
            elif current_head and sonar_rev != current_head.lower():
                sonar_passed = False
                failure_reasons.append(
                    f"SonarQube analysis revision ({sonar_rev[:12]}) != worktree HEAD ({current_head[:12]})."
                )
        elif not sonar_passed:
            failure_reasons.append(
                f"SonarQube quality gate did not pass ({sonar_res.status}): {sonar_res.details}"
            )

        verified = (
            baseline_failed
            and hash_unchanged
            and repro_passed
            and existing_passed
            and sonar_passed
            and snapshot_intact
            and bool(diff_fp)
        )

        return VerificationResult(
            baseline_reproducer_failed=baseline_failed,
            reproducer_hash_unchanged=hash_unchanged,
            post_patch_reproducer_passed=repro_passed,
            existing_tests_passed=existing_passed,
            sonarqube_gate_passed=sonar_passed,
            verified=verified,
            failure_reasons=failure_reasons,
            sonar_details=f"{sonar_res.status}: {sonar_res.details}".strip(),
            sonar_status=sonar_status_val,
            sonar_analysis_id=sonar_res.analysis_id,
            sonar_ce_task_id=sonar_res.ce_task_id,
            sonar_project_key=sonar_res.project_key or self.config.sonarqube.project_key,
            sonar_server_url=(sonar_res.server_url or self.config.sonarqube.host_url).rstrip("/"),
            sonar_revision=sonar_rev,
            diff_fingerprint=diff_fp,
            changed_files=changed_files,
            relevant_test_fingerprint=str(suite_eval["relevant_test_fingerprint"]),
            full_suite_test_fingerprint=str(suite_eval["full_suite_test_fingerprint"]),
            test_scope=test_scope,
            relevant_test_command=relevant_cmd,
            relevant_tests_passed=bool(suite_eval["relevant_tests_passed"]),
            reproducer_passed=repro_passed,
            baseline_failures=list(suite_eval["baseline_failures"]),
            post_patch_failures=list(suite_eval["post_patch_failures"]),
            newly_introduced_failures=list(suite_eval["newly_introduced_failures"]),
            unchanged_baseline_failures=list(suite_eval["unchanged_baseline_failures"]),
            baseline_full_suite_comparable=bool(suite_eval["baseline_full_suite_comparable"]),
            diagnostic_full_suite_executed=diag_executed,
            diagnostic_full_suite_passed=diag_passed,
            diagnostic_full_suite_summary=diag_summary,
            baseline_tests_executed=suite_eval["baseline_tests_executed"],
            post_patch_tests_executed=suite_eval["post_patch_tests_executed"],
            baseline_tests_skipped=suite_eval["baseline_tests_skipped"],
            post_patch_tests_skipped=suite_eval["post_patch_tests_skipped"],
            removed_tests=list(suite_eval["removed_tests"]),
            newly_skipped_tests=list(suite_eval["newly_skipped_tests"]),
            newly_discovered_tests=list(suite_eval["newly_discovered_tests"]),
            test_runner_identity=str(suite_eval["test_runner_identity"]),
            baseline_commit=reproducer.baseline_commit,
            post_patch_commit=current_head,
            isolated_execution=True,
            verification_snapshot_digest=gates.snapshot_digest,
            protected_test_violations=list(gates.protected_modified),
            excluded_new_test_files=list(gates.protected_added),
            excluded_preexisting_artifacts=list(gates.excluded_artifacts),
            allowed_test_outputs=list(gates.allowed_outputs),
            contained_descendants=list(gates.contained_descendants),
            baseline_test_tree_digest=gates.baseline_test_digest,
            gating_test_tree_digest=gates.gating_test_digest,
        )
