"""Role 2: Investigation & Reproduction outside Tirion's writable area."""

from __future__ import annotations

import ast
import builtins
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from noxx.bounded_parsers import (
    MAX_PY_EXPR_BYTES,
    BoundedParseError,
    bounded_literal,
    clip_issue_text,
    parse_python,
)
from noxx.config import VerificationConfig
from noxx.git_ops import (
    SnapshotExportError,
    capture_worktree_snapshot,
    check_export_after_run,
    compute_worktree_diff_fingerprint,
    export_snapshot,
    has_working_tree_changes,
    head_commit,
    remove_export,
)
from noxx.models import GitHubIssue, ReproducerArtifact, TriageResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import ExecutionProfile, SandboxResult, SandboxRunner
from noxx.test_integrity import baseline_protected_tree_digest, worktree_protected_tree_digest

_PY_FENCE_RE = re.compile(r"```(?:python|py)[ \t]*\n(?:[ \t]*\n)*+(.*?)```", flags=re.DOTALL | re.IGNORECASE)
_DOCTEST_LINE_RE = re.compile(r"^\s*>>>\s+(\S(?:.*\S)?)\s*$")
_BUILTIN_NAMES = frozenset(dir(builtins))
_EXC_LINE_RE = re.compile(
    r"(?m)(?:^(?:E\s+)?|(?:FAILED|ERROR)\s+\S+\s+-\s+)(?:[\w.]+\.)?"
    r"(SyntaxError|IndentationError|TabError|ModuleNotFoundError|ImportError|NameError|"
    r"UnboundLocalError|PermissionError|MemoryError|OSError|FileNotFoundError)\s*:"
)
_DIAGNOSTIC_EXC_RE = re.compile(
    r"(?m)(?:^(?:E\s+)?|(?:FAILED|ERROR)\s+\S+\s+-\s+)(?:[\w.]+\.)?"
    r"(?:[A-Z]\w*(?:Error|Exception)|StopIteration|GeneratorExit|SystemExit)\s*:"
)


class ReproducerGenerator(Protocol):
    """Generates a pytest/unittest reproducer source string from an issue and target repo."""

    def generate(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        worktree_dir: Path,
    ) -> str | None: ...


class ReproducerInvestigator(Protocol):
    """Bounded investigation callback executing exclusively via `SandboxRunner`."""

    def investigate(
        self,
        *,
        issue: GitHubIssue,
        triage: TriageResult,
        worktree_dir: Path,
        sandbox: SandboxRunner,
        attempt: int,
    ) -> str | None: ...


class IssueSnippetReproducerGenerator:
    """Extracts an explicit pytest/Python reproducer snippet from issue text."""

    def generate(
        self,
        issue: GitHubIssue,
        triage: TriageResult,  # noqa: ARG002
        worktree_dir: Path,  # noqa: ARG002
    ) -> str | None:
        text = clip_issue_text("\n\n".join([issue.body, *issue.comments]))
        blocks = _PY_FENCE_RE.findall(text)
        if not blocks:
            return None

        snippet = blocks[0].strip()
        if not snippet:
            return None

        if "def test_" in snippet:
            return snippet + "\n"

        indented = "\n".join(f"    {line}" if line.strip() else "" for line in snippet.splitlines())
        return f"def test_repro_issue_{issue.number}():\n{indented}\n"


def _extract_doctest_reproducer(
    issue: GitHubIssue,
    triage: TriageResult,
) -> str | None:
    """Synthesize a deterministic unit test from `>>> call() -> expected` examples when unambiguous."""
    text = clip_issue_text("\n\n".join([issue.body, *issue.comments]))
    lines = text.splitlines()
    pairs: list[tuple[str, str]] = []
    idx = 0
    while idx < len(lines):
        m = _DOCTEST_LINE_RE.match(lines[idx])
        if m and idx + 1 < len(lines):
            expr = m.group(1).strip()
            expected_raw = lines[idx + 1].strip()
            if (
                expected_raw
                and not expected_raw.startswith(">>>")
                and not expected_raw.startswith("...")
                and not expected_raw.startswith("Traceback")
            ):
                try:
                    parse_python(expr, mode="eval", max_bytes=MAX_PY_EXPR_BYTES)
                    bounded_literal(expected_raw)
                    pairs.append((expr, expected_raw))
                    idx += 2
                    continue
                except BoundedParseError:
                    pass
        idx += 1

    if not pairs:
        return None

    imports: list[str] = []
    for rel in triage.suspected_files:
        if rel.endswith(".py"):
            mod_name = rel[:-3].replace("/", ".")
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[: -len(".__init__")]
            if mod_name:
                imports.append(f"from {mod_name} import *")

    if not imports:
        for expr, _ in pairs:
            tree = parse_python(expr, mode="eval", max_bytes=MAX_PY_EXPR_BYTES)
            referenced_names = {
                node.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
            }
            if referenced_names - _BUILTIN_NAMES:
                return None

    import_block = "\n".join(imports)
    if import_block:
        import_block += "\n\n"
    assertions = "\n".join(f"    assert ({expr}) == ({exp})" for expr, exp in pairs)
    candidate = f"{import_block}def test_repro_doctest_issue_{issue.number}():\n{assertions}\n"
    try:
        parse_python(candidate)
    except BoundedParseError:
        return None
    return candidate


def classify_reproducer_execution(
    result: SandboxResult,
    *,
    is_pytest: bool,
) -> tuple[bool, str, str]:
    """Classify reproducer execution into `(baseline_failed, reproduction_status, failure_category)`."""
    if result.timed_out:
        return False, "inconclusive", "timeout"
    if result.returncode == 0:
        return False, "baseline_passed", "baseline_passed"

    combined = result.combined_output or ""
    if (
        result.returncode < 0
        or result.returncode >= 126
        or "execvp()" in combined
        or "SandboxIsolationError" in combined
        or "Operation not permitted" in combined
    ):
        return False, "inconclusive", "infrastructure_failure"

    exc_names = _EXC_LINE_RE.findall(combined)
    for exc_name in exc_names:
        if exc_name in ("SyntaxError", "IndentationError", "TabError"):
            return False, "inconclusive", "syntax_error"
        if exc_name == "ModuleNotFoundError" or (
            exc_name == "ImportError" and "No module named" in combined
        ):
            return False, "inconclusive", "missing_dependency"
        if exc_name == "ImportError":
            return False, "inconclusive", "import_error"
        if exc_name in ("NameError", "UnboundLocalError"):
            return False, "inconclusive", "name_error"
        if exc_name in ("PermissionError", "MemoryError"):
            return False, "inconclusive", "infrastructure_failure"
        if exc_name == "FileNotFoundError" and "repro_issue_" in combined:
            return False, "inconclusive", "infrastructure_failure"

    if result.returncode == 2:
        if is_pytest and "ERROR collecting " in combined:
            return False, "inconclusive", "collection_error"
        return False, "inconclusive", "no_tests_or_usage_error"

    if not combined.strip():
        return False, "inconclusive", "infrastructure_failure"

    has_traceback = "Traceback (most recent call last):" in combined
    has_diagnostic_exception = bool(_DIAGNOSTIC_EXC_RE.search(combined))

    if is_pytest:
        if "ERROR collecting " in combined:
            return False, "inconclusive", "collection_error"
        if result.returncode == 1:
            if "AssertionError" in combined or re.search(r"(?m)^E\s+assert\b", combined):
                return True, "reproduced", "assertion_failure"
            if re.search(r"(?m)^E\s+\w+Error\s*:", combined) or has_diagnostic_exception or has_traceback:
                return True, "reproduced", "behavior_failure"
            if "FAILED" in combined or re.search(r"\b\d+\s+failed\b", combined, flags=re.IGNORECASE):
                return True, "reproduced", "assertion_failure"
            return False, "inconclusive", "infrastructure_failure"
        return False, "inconclusive", "infrastructure_failure"

    if result.returncode != 1:
        return False, "inconclusive", "infrastructure_failure"

    if (
        "AssertionError" in combined
        or "FAIL:" in combined
        or "FAILED (failures=" in combined
        or (re.search(r"(?m)^FAILED\b", combined) and "FAILED (errors=" not in combined)
    ):
        return True, "reproduced", "assertion_failure"
    if has_traceback or has_diagnostic_exception or "FAILED (errors=" in combined:
        return True, "reproduced", "behavior_failure"
    return False, "inconclusive", "infrastructure_failure"


class BoundedInvestigationReproducerGenerator:
    """Deterministic snippet extractor with a strictly bounded sandboxed fallback."""

    def __init__(
        self,
        *,
        sandbox: SandboxRunner,
        investigator: ReproducerInvestigator | None = None,
        max_attempts: int = 1,
    ) -> None:
        self.sandbox = sandbox
        self.investigator = investigator
        self.max_attempts = max(1, min(2, max_attempts))
        self._snippet = IssueSnippetReproducerGenerator()
        self.last_method = "snippet"

    def generate(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        worktree_dir: Path,
    ) -> str | None:
        snippet_src = self._snippet.generate(issue, triage, worktree_dir)
        if snippet_src:
            self.last_method = "snippet"
            return snippet_src

        doctest_src = _extract_doctest_reproducer(issue, triage)
        if doctest_src:
            self.last_method = "doctest_fallback"
            return doctest_src

        if self.investigator is None:
            self.last_method = "none"
            return None

        self.last_method = "investigation_fallback"
        before_dirty = has_working_tree_changes(worktree_dir)
        before_fp = compute_worktree_diff_fingerprint(worktree_dir) if before_dirty else ""

        for attempt in range(1, self.max_attempts + 1):
            candidate = self.investigator.investigate(
                issue=issue,
                triage=triage,
                worktree_dir=worktree_dir,
                sandbox=self.sandbox,
                attempt=attempt,
            )
            after_dirty = has_working_tree_changes(worktree_dir)
            after_fp = compute_worktree_diff_fingerprint(worktree_dir) if after_dirty else ""
            if after_dirty != before_dirty or after_fp != before_fp:
                raise RuntimeError(
                    "Bounded reproducer investigator modified the target worktree; failing closed."
                )
            if candidate and candidate.strip():
                try:
                    parse_python(candidate)
                except BoundedParseError:
                    continue
                return candidate if candidate.endswith("\n") else candidate + "\n"

        return None


class ReproduceRole:
    """Creates a hash-locked reproducer outside worktree and verifies baseline failure."""

    def __init__(
        self,
        *,
        guard: ReproducerGuard,
        sandbox: SandboxRunner,
        verification_config: VerificationConfig,
        generator: ReproducerGenerator | None = None,
        investigator: ReproducerInvestigator | None = None,
    ) -> None:
        self.guard = guard
        self.sandbox = sandbox
        self.verification_config = verification_config
        self.generator = generator or BoundedInvestigationReproducerGenerator(
            sandbox=sandbox,
            investigator=investigator,
            max_attempts=1,
        )

    def run(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        *,
        worktree_dir: Path,
        baseline_commit: str,
    ) -> ReproducerArtifact | None:
        """Build reproducer outside worktree, lock hash, and prove baseline fails."""
        source = self.generator.generate(issue, triage, worktree_dir)
        method = getattr(self.generator, "last_method", "snippet")
        if not source:
            return ReproducerArtifact(
                path="",
                sha256="",
                baseline_commit=baseline_commit,
                baseline_failed=False,
                baseline_output="Inconclusive: no valid executable reproducer could be generated.",
                reproduction_method=method,
                reproduction_status="inconclusive",
                failure_category="no_reproducer",
            )

        try:
            parse_python(source)
        except BoundedParseError as exc:
            return ReproducerArtifact(
                path="",
                sha256="",
                baseline_commit=baseline_commit,
                baseline_failed=False,
                baseline_output=f"SyntaxError in reproducer source: {exc}",
                reproduction_method=method,
                reproduction_status="inconclusive",
                failure_category="syntax_error",
            )

        repro_path, sha256 = self.guard.write_and_lock(
            issue.number,
            source,
            worktree_dir=worktree_dir,
        )

        ok_before, msg_before = self.guard.verify_integrity(
            repro_path, sha256, worktree_dir=worktree_dir
        )
        if not ok_before:
            raise RuntimeError(msg_before)

        cmd = [*self.verification_config.reproducer_command, str(repro_path)]
        # Target code never runs in the authoritative worktree (12.2.12): a disposable export of
        # the baseline snapshot is created, used once and checked afterwards.
        with isolated_execution_export(worktree_dir, self.sandbox, self.verification_config, label="repro") as (
            run_dir,
            export_problems,
        ):
            result = self.sandbox.run(
                cmd,
                cwd=run_dir,
                timeout_seconds=self.verification_config.timeout_seconds,
                extra_pythonpath=[run_dir],
                read_only_paths=[repro_path],
                profile=ExecutionProfile.TARGET_CODE,
            )
        if export_problems:
            return ReproducerArtifact(
                path=str(repro_path),
                sha256=sha256,
                baseline_commit=baseline_commit,
                baseline_failed=False,
                baseline_output=(
                    "Inconclusive: the reproducer mutated its isolated baseline export "
                    f"({'; '.join(export_problems[:8])})."
                ),
                reproduction_method=method,
                reproduction_status="inconclusive",
                failure_category="export_mutated",
            )

        ok_after, msg_after = self.guard.verify_integrity(
            repro_path, sha256, worktree_dir=worktree_dir
        )
        if not ok_after:
            raise RuntimeError(msg_after)

        is_pytest = any(Path(part).name.startswith("pytest") for part in cmd[:3])
        baseline_failed, repro_status, failure_category = classify_reproducer_execution(
            result,
            is_pytest=is_pytest,
        )

        baseline_fields = (
            capture_baseline_suite_evidence(
                self.verification_config,
                self.sandbox,
                issue_number=issue.number,
                worktree_dir=worktree_dir,
            )
            if baseline_failed
            else {}
        )

        return ReproducerArtifact(
            path=str(repro_path),
            sha256=sha256,
            baseline_commit=baseline_commit,
            baseline_failed=baseline_failed,
            baseline_output=result.combined_output[-2000:],
            reproduction_method=method,
            reproduction_status=repro_status,
            failure_category=failure_category,
            **baseline_fields,
        )


def _execution_exports_root(sandbox: Any) -> Path:
    home = getattr(sandbox, "sandbox_home", None)
    if home is not None:
        return (Path(home).parent / "exports").resolve()
    return Path(tempfile.gettempdir()).resolve() / "noxx-exports"


@contextmanager
def isolated_execution_export(
    worktree_dir: Path,
    sandbox: Any,
    verification_config: Any,
    *,
    label: str,
) -> Iterator[tuple[Path, list[str]]]:
    """Yield `(export_dir, problems)`: a fresh copy of the worktree snapshot in which target code runs.

    `problems` is filled when the context exits (source mutated, unexpected files, or the
    authoritative worktree changed). The export is always deleted. Exports live at new
    unpredictable paths, so nothing that ran earlier holds write access to them, and nothing that
    runs in them ever holds write access to the authoritative worktree.
    """
    snap = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
    problems: list[str] = []
    try:
        export_dir = export_snapshot(worktree_dir, snap, _execution_exports_root(sandbox), label=label)
    except (SnapshotExportError, OSError, RuntimeError) as exc:
        raise RuntimeError(f"Unable to create isolated baseline export: {exc}") from exc
    try:
        before = capture_worktree_snapshot(export_dir)
        yield export_dir, problems
        found, _allowed = check_export_after_run(
            export_dir,
            before,
            allowed_output_globs=list(getattr(verification_config, "allowed_test_output_globs", []) or []),
        )
        problems.extend(found)
        now = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
        if now.head != snap.head or now.entry_records != snap.entry_records:
            problems.append("authoritative worktree changed while baseline target code ran")
    finally:
        remove_export(export_dir)


def capture_baseline_suite_evidence(
    verification_config: Any,
    sandbox: SandboxRunner,
    *,
    issue_number: int | None,
    worktree_dir: Path,
) -> dict[str, Any]:
    """Run the inventory-normalized baseline suite and return `ReproducerArtifact` baseline_* fields.

    Inventory is required for every structured runner, scoped or unscoped, so deletion,
    replacement, and newly skipped tests are always detectable at verification time.
    """
    from noxx.roles.verify import (
        assess_suite_comparability_with_evidence,
        is_structured_test_runner,
        resolve_inventory_test_commands,
    )

    relevant_cmd, full_suite_cmd, _ = resolve_inventory_test_commands(verification_config, issue_number)
    baseline_cmd = full_suite_cmd if full_suite_cmd is not None else relevant_cmd
    if not baseline_cmd:
        return {}
    # Bind the baseline inventory to the exact protected test/runner content it ran against
    # (Phase 12.2.10, N2): on-disk files before and after the run must equal the baseline commit's
    # Git objects, otherwise the inventory is not attributable to the baseline tests.
    globs = list(getattr(verification_config, "protected_test_globs", []) or [])
    try:
        head = head_commit(worktree_dir)
        tree_digest = baseline_protected_tree_digest(worktree_dir, commit=head, globs=globs)
    except Exception:  # noqa: BLE001 - unknowable digest -> evidence not comparable
        tree_digest = ""
    with isolated_execution_export(worktree_dir, sandbox, verification_config, label="baseline") as (
        run_dir,
        export_problems,
    ):
        try:
            disk_before = worktree_protected_tree_digest(run_dir, globs=globs)
        except Exception:  # noqa: BLE001
            disk_before = "unavailable"
        base_res = sandbox.run(
            baseline_cmd,
            cwd=run_dir,
            timeout_seconds=verification_config.timeout_seconds,
            profile=ExecutionProfile.TARGET_CODE,
        )
        try:
            disk_after = worktree_protected_tree_digest(run_dir, globs=globs)
        except Exception:  # noqa: BLE001
            disk_after = "unavailable"
    comparable, failing, _, base_ev = assess_suite_comparability_with_evidence(
        base_res,
        command=baseline_cmd,
        require_inventory=is_structured_test_runner(baseline_cmd),
    )
    digest_bound = (
        bool(tree_digest) and disk_before == tree_digest and disk_after == tree_digest and not export_problems
    )
    if not digest_bound:
        comparable = False
    return {
        "baseline_test_tree_digest": tree_digest if digest_bound else "",
        "baseline_full_suite_executed": True,
        "baseline_full_suite_exit_code": base_res.returncode,
        "baseline_failing_tests": list(failing),
        "baseline_full_suite_comparable": comparable,
        "baseline_full_suite_command": list(baseline_cmd),
        "baseline_runner_identity": base_ev.runner_version or base_ev.runner,
        "baseline_tests_discovered": base_ev.tests_discovered,
        "baseline_tests_executed": base_ev.tests_executed,
        "baseline_tests_passed": base_ev.tests_passed,
        "baseline_tests_failed": base_ev.tests_failed,
        "baseline_tests_skipped": base_ev.tests_skipped,
        "baseline_executed_tests": list(base_ev.executed_test_ids),
        "baseline_skipped_tests": list(base_ev.skipped_test_ids),
        "baseline_inventory_reliable": bool(base_ev.inventory_reliable),
    }
