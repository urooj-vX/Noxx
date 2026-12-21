"""Isolated verification gates shared by RepairRole and VerifyRole (Phase 12.2.10, N1/N2/N5).

Flow for one candidate patch in `worktree_dir`:

1. Snapshot the original worktree (HEAD + every stageable entry with Git mode and content hash).
   Pre-existing ignored/untracked artifacts are recorded and *excluded*: they are never copied into
   the exports below, so they can neither influence tests/Sonar nor be published (N5).
2. Test-integrity policy (N2): patches that modify/delete existing protected test or runner files
   fail; newly added protected files are excluded from the gating export; the gating export's
   protected files must hash exactly like the baseline commit's Git objects.
3. Gating export: a fresh standalone copy of the snapshot at a new path. The reproducer and test
   suite run *there*, under process containment. Afterwards the export may only contain new files
   matching documented test-output globs; any source mutation or leaked descendant fails.
4. The original worktree must still equal the snapshot (nothing outside the gate may change it).
5. Sonar export: another fresh copy made only after every gating process was terminated, so no
   process that ever ran target code holds write access to what the scanner reads. It must still
   equal the snapshot after the scan, and so must the original.

Every gate result is therefore bound to `snapshot.content_digest`, which is what gets published.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from noxx.config import NoxxConfig
from noxx.git_ops import (
    SnapshotExportError,
    WorktreeSnapshot,
    capture_worktree_snapshot,
    check_export_after_run,
    export_snapshot,
    remove_export,
)
from noxx.models import ReproducerArtifact, SonarResult
from noxx.oracle_integrity import (
    HARNESS_PREFIX,
    harness_verdict,
    scan_patch_for_oracle_tampering,
    wrap_with_oracle_harness,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import ExecutionProfile, SandboxResult, SandboxRunner
from noxx.test_integrity import (
    baseline_protected_tree_digest,
    classify_protected_changes,
    worktree_protected_tree_digest,
)


@dataclass
class IsolatedGateResult:
    snapshot: WorktreeSnapshot | None
    failure_reasons: list[str] = field(default_factory=list)
    repro_res: SandboxResult | None = None
    repro_hash_ok: bool = False
    repro_passed: bool = False
    suite_eval: dict[str, Any] = field(default_factory=dict)
    gating_intact: bool = False
    sonar_res: SonarResult | None = None
    sonar_ran: bool = False
    sonar_intact: bool = False
    protected_modified: list[str] = field(default_factory=list)
    protected_added: list[str] = field(default_factory=list)
    excluded_artifacts: list[str] = field(default_factory=list)
    allowed_outputs: list[str] = field(default_factory=list)
    contained_descendants: list[int] = field(default_factory=list)
    baseline_test_digest: str = ""
    gating_test_digest: str = ""
    additions_suite_passed: bool | None = None
    # Test-integrity / evidence-binding violations; any entry fails the test gate (fail closed).
    policy_violations: list[str] = field(default_factory=list)

    @property
    def snapshot_digest(self) -> str:
        return self.snapshot.content_digest if self.snapshot is not None else ""

    @property
    def diff_fingerprint(self) -> str:
        return self.snapshot.diff_fingerprint if self.snapshot is not None else ""

    @property
    def tests_passed(self) -> bool:
        return (
            bool(self.suite_eval.get("existing_tests_passed"))
            and not self.protected_modified
            and not self.policy_violations
            and self.additions_suite_passed is not False
        )


class OracleGuardedSandbox:
    """Runs TARGET_CODE test/reproducer commands through the trusted oracle harness (12.2.12, R4).

    Every other attribute is delegated to the real runner. Verdict problems are collected in
    `violations`; runner commands the harness cannot wrap are listed in `unguarded`.
    """

    def __init__(self, inner: SandboxRunner, *, changed_files: list[str] | tuple[str, ...]) -> None:
        self._inner = inner
        self._changed = list(changed_files)
        self.violations: list[str] = []
        self.unguarded: list[list[str]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def run(self, command: list[str], **kwargs: Any) -> SandboxResult:
        if kwargs.get("profile", ExecutionProfile.TARGET_CODE) != ExecutionProfile.TARGET_CODE:
            return self._inner.run(command, **kwargs)
        inv = wrap_with_oracle_harness(command, changed_files=self._changed)
        if not inv.applied:
            self.unguarded.append(list(command))
            return self._inner.run(command, **kwargs)
        res = self._inner.run(inv.command, stdin_bytes=inv.stdin_bytes, **kwargs)
        problem = harness_verdict(inv, f"{res.stdout}\n{res.stderr}")
        if problem:
            self.violations.append(f"{' '.join(command[:4])} ...: {problem}")
        stderr = "\n".join(ln for ln in res.stderr.splitlines() if not ln.strip().startswith(f"{HARNESS_PREFIX}:"))
        return replace(res, command=list(command), stderr=stderr)


def _guarded(sandbox: SandboxRunner, changed: tuple[str, ...]) -> Any:
    # Duck-typed test doubles have no stdin channel; only real runners get the harness.
    return OracleGuardedSandbox(sandbox, changed_files=changed) if isinstance(sandbox, SandboxRunner) else sandbox


def _violate(res: IsolatedGateResult, reason: str) -> None:
    res.policy_violations.append(reason)
    res.failure_reasons.append(reason)


def _leak_log(sandbox: SandboxRunner) -> list[tuple[list[str], list[int]]]:
    # Duck-typed test doubles have no containment; every real SandboxRunner records leaks.
    return getattr(sandbox, "leak_log", [])


def _exports_root(config: NoxxConfig) -> Path:
    return (config.paths.runtime_dir / "exports").resolve()


def _original_unchanged(worktree_dir: Path, snap: WorktreeSnapshot) -> str:
    try:
        now = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
    except Exception as exc:  # noqa: BLE001
        return f"unable to re-snapshot original worktree: {exc}"
    if now.head != snap.head or now.entry_records != snap.entry_records:
        return "original worktree source changed during verification"
    return ""


def run_isolated_gates(
    *,
    config: NoxxConfig,
    sandbox: SandboxRunner,
    guard: ReproducerGuard,
    reproducer: ReproducerArtifact,
    worktree_dir: Path,
    issue_number: int | None,
    sonar_fn: Callable[[Path, WorktreeSnapshot], SonarResult] | None,
    run_sonar_when: Callable[[IsolatedGateResult], bool] | None = None,
) -> IsolatedGateResult:
    from noxx.roles.verify import evaluate_test_gates

    vcfg = config.verification
    try:
        snap = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
    except Exception as exc:  # noqa: BLE001
        return IsolatedGateResult(
            snapshot=None, failure_reasons=[f"Unable to snapshot worktree before verification: {exc}"]
        )
    res = IsolatedGateResult(snapshot=snap, excluded_artifacts=list(snap.artifact_paths))
    reasons = res.failure_reasons
    if not snap.diff_fingerprint:
        # Still run the gates for diagnostics; callers require a non-empty diff to verify.
        reasons.append("Worktree has no source changes to verify.")

    baseline = reproducer.baseline_commit or snap.head
    try:
        protected = classify_protected_changes(
            worktree_dir, baseline_commit=baseline, changed_files=snap.changed_files, globs=vcfg.protected_test_globs
        )
        res.protected_modified, res.protected_added = list(protected.modified), list(protected.added)
        res.baseline_test_digest = baseline_protected_tree_digest(
            worktree_dir, commit=baseline, globs=vcfg.protected_test_globs
        )
    except Exception as exc:  # noqa: BLE001
        _violate(res, f"Unable to evaluate test-integrity policy: {exc}")
        return res
    if res.protected_modified:
        reasons.append(
            "Patch modifies, deletes or replaces existing protected test/runner file(s) "
            f"{res.protected_modified[:8]}; tests used as correctness evidence must stay exactly as "
            "in the baseline (manual review required)."
        )
    try:
        tamper = scan_patch_for_oracle_tampering(
            worktree_dir,
            baseline_commit=baseline,
            changed_files=snap.changed_files,
            protected_globs=vcfg.protected_test_globs,
        )
    except Exception as exc:  # noqa: BLE001
        tamper = [f"unable to scan patch for test-oracle manipulation: {exc}"]
    if tamper:
        _violate(
            res,
            "Patch adds constructs that can manipulate the test oracle (test framework, interpreter "
            f"hooks, equality overrides, dynamic code); human review required: {tamper[:8]}",
        )
    if reproducer.baseline_inventory_reliable and not reproducer.baseline_test_tree_digest:
        _violate(
            res,
            "Baseline inventory is not bound to a baseline test-tree digest (legacy or tampered "
            "baseline evidence); re-capture the baseline before verification.",
        )
    elif reproducer.baseline_test_tree_digest and reproducer.baseline_test_tree_digest != res.baseline_test_digest:
        _violate(
            res,
            "Baseline test-tree digest recorded with the baseline inventory does not match the baseline "
            "commit's protected files; baseline test evidence is not comparable.",
        )

    repro_path = Path(reproducer.path) if reproducer.path else None
    leaks_before = len(_leak_log(sandbox))
    exports_root = _exports_root(config)
    gate_dir: Path | None = None
    try:
        try:
            gate_dir = export_snapshot(
                worktree_dir, snap, exports_root, exclude=set(res.protected_added), label="gate"
            )
            gate_before = capture_worktree_snapshot(gate_dir)
            res.gating_test_digest = worktree_protected_tree_digest(gate_dir, globs=vcfg.protected_test_globs)
        except (SnapshotExportError, OSError, RuntimeError) as exc:
            _violate(res, f"Unable to create isolated gating export: {exc}")
            return res
        if res.gating_test_digest != res.baseline_test_digest:
            _violate(
                res,
                "Gating test files differ from the baseline commit's test files (independent Git-object "
                "digest mismatch); failing closed.",
            )

        guarded = _guarded(sandbox, snap.changed_files)
        if repro_path is None:
            hash_ok_before, msg_before = False, "No reproducer file path recorded."
        else:
            hash_ok_before, msg_before = guard.verify_integrity(repro_path, reproducer.sha256, worktree_dir=gate_dir)
        if not hash_ok_before:
            reasons.append(f"Pre-verification reproducer check failed: {msg_before}")
        if hash_ok_before and repro_path is not None:
            res.repro_res = guarded.run(
                [*vcfg.reproducer_command, str(repro_path)],
                cwd=gate_dir,
                timeout_seconds=vcfg.timeout_seconds,
                extra_pythonpath=[gate_dir],
                read_only_paths=[repro_path],
                profile=ExecutionProfile.TARGET_CODE,
            )
            res.repro_passed = res.repro_res.returncode == 0
            if not res.repro_passed:
                reasons.append(
                    f"Post-patch reproducer failed (exit {res.repro_res.returncode}): "
                    f"{res.repro_res.combined_output[-600:]}"
                )

        res.suite_eval = evaluate_test_gates(
            config, guarded, issue_number=issue_number, worktree_dir=gate_dir, reproducer=reproducer
        )
        reasons.extend(res.suite_eval["failure_reasons"])
        for violation in getattr(guarded, "violations", []):
            _violate(res, f"Test-oracle integrity: {violation}")

        if repro_path is None:
            hash_ok_after, msg_after = False, "No reproducer file path recorded."
        else:
            hash_ok_after, msg_after = guard.verify_integrity(repro_path, reproducer.sha256, worktree_dir=gate_dir)
        if not hash_ok_after:
            reasons.append(f"Post-verification reproducer check failed: {msg_after}")
        res.repro_hash_ok = hash_ok_before and hash_ok_after

        # Every gating process has been terminated by containment at this point.
        res.gating_intact = True
        problems, res.allowed_outputs = check_export_after_run(
            gate_dir, gate_before, allowed_output_globs=vcfg.allowed_test_output_globs
        )
        if problems:
            res.gating_intact = False
            reasons.append(f"Worktree mutated during verification ({'; '.join(problems[:8])}); failing closed.")
        gate_leaks = [pid for _cmd, pids in _leak_log(sandbox)[leaks_before:] for pid in pids]
        if gate_leaks:
            res.gating_intact = False
            res.contained_descendants.extend(gate_leaks)
            reasons.append(
                f"Target code left {len(gate_leaks)} descendant process(es) running after its command "
                "exited; they were terminated by containment, failing closed."
            )
        original_problem = _original_unchanged(worktree_dir, snap)
        if original_problem:
            res.gating_intact = False
            reasons.append(f"Worktree mutated during verification ({original_problem}); failing closed.")
    finally:
        if gate_dir is not None:
            remove_export(gate_dir)

    if res.protected_added:
        _run_additions_suite(config, sandbox, reproducer, worktree_dir, snap, issue_number, res)

    if sonar_fn is None or (run_sonar_when is not None and not run_sonar_when(res)):
        return res

    sonar_dir: Path | None = None
    try:
        try:
            sonar_dir = export_snapshot(worktree_dir, snap, exports_root, label="sonar")
        except (SnapshotExportError, OSError, RuntimeError) as exc:
            reasons.append(f"Unable to create isolated SonarQube export: {exc}")
            return res
        res.sonar_ran = True
        res.sonar_res = sonar_fn(sonar_dir, snap)
        res.sonar_intact = True
        try:
            after = capture_worktree_snapshot(sonar_dir)
            if after.head != snap.head or after.entry_records != snap.entry_records:
                res.sonar_intact = False
                reasons.append("SonarQube export changed during the scan; failing closed.")
        except Exception as exc:  # noqa: BLE001
            res.sonar_intact = False
            reasons.append(f"Unable to re-snapshot SonarQube export: {exc}")
        original_problem = _original_unchanged(worktree_dir, snap)
        if original_problem:
            res.sonar_intact = False
            reasons.append(f"Worktree source changed during SonarQube verification ({original_problem}); failing closed.")
    finally:
        if sonar_dir is not None:
            remove_export(sonar_dir)
    return res


def _run_additions_suite(
    config: NoxxConfig,
    sandbox: SandboxRunner,
    reproducer: ReproducerArtifact,
    worktree_dir: Path,
    snap: WorktreeSnapshot,
    issue_number: int | None,
    res: IsolatedGateResult,
) -> None:
    """Newly added test files are excluded from the correctness evidence, but they are published,
    so the suite INCLUDING them must still collect and pass in its own contained export."""
    from noxx.roles.verify import evaluate_test_gates

    reasons = res.failure_reasons
    leaks_before = len(_leak_log(sandbox))
    add_dir: Path | None = None
    try:
        try:
            add_dir = export_snapshot(worktree_dir, snap, _exports_root(config), label="additions")
            add_before = capture_worktree_snapshot(add_dir)
        except (SnapshotExportError, OSError, RuntimeError) as exc:
            res.additions_suite_passed = False
            reasons.append(f"Unable to create export for newly added tests: {exc}")
            return
        guarded = _guarded(sandbox, snap.changed_files)
        add_eval = evaluate_test_gates(
            config, guarded, issue_number=issue_number, worktree_dir=add_dir, reproducer=reproducer
        )
        res.additions_suite_passed = bool(add_eval.get("existing_tests_passed"))
        for violation in getattr(guarded, "violations", []):
            res.additions_suite_passed = False
            _violate(res, f"Test-oracle integrity (newly added tests run): {violation}")
        if not res.additions_suite_passed:
            reasons.append(
                f"Test suite including newly added test file(s) {res.protected_added[:8]} fails: "
                + ("; ".join(add_eval.get("failure_reasons") or []) or "see test output")
            )
        problems, _allowed = check_export_after_run(
            add_dir, add_before, allowed_output_globs=config.verification.allowed_test_output_globs
        )
        leaks = [pid for _cmd, pids in _leak_log(sandbox)[leaks_before:] for pid in pids]
        if problems or leaks:
            res.additions_suite_passed = False
            res.gating_intact = False
            res.contained_descendants.extend(leaks)
            reasons.append(
                "Worktree mutated during verification (newly added tests run: "
                f"{'; '.join(problems[:8]) or f'{len(leaks)} leaked descendant(s)'}); failing closed."
            )
        original_problem = _original_unchanged(worktree_dir, snap)
        if original_problem:
            res.gating_intact = False
            reasons.append(f"Worktree mutated during verification ({original_problem}); failing closed.")
    finally:
        if add_dir is not None:
            remove_export(add_dir)
