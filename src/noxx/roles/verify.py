"""Role 4: Strict verification of all 5 required gates + draft PR creation."""

from __future__ import annotations

from pathlib import Path

from noxx.config import NoxxConfig
from noxx.git_ops import compute_worktree_diff_fingerprint, has_working_tree_changes
from noxx.models import ReproducerArtifact, VerificationResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker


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

    def run(
        self,
        reproducer: ReproducerArtifact,
        *,
        worktree_dir: Path,
        branch_name: str,
    ) -> VerificationResult:
        """Verify baseline fail, immutable reproducer hash, post-patch pass, tests, and SonarQube."""
        failure_reasons: list[str] = []
        repro_path = Path(reproducer.path)

        baseline_failed = bool(reproducer.baseline_failed)
        if not baseline_failed:
            failure_reasons.append("Original reproducer did not fail on baseline.")

        hash_ok_before, hash_msg_before = self.guard.verify_integrity(
            repro_path, reproducer.sha256, worktree_dir=worktree_dir
        )
        if not hash_ok_before:
            failure_reasons.append(f"Pre-verification reproducer check failed: {hash_msg_before}")

        repro_passed = False
        if hash_ok_before:
            repro_res = self.sandbox.run(
                [*self.config.verification.reproducer_command, str(repro_path)],
                cwd=worktree_dir,
                timeout_seconds=self.config.verification.timeout_seconds,
                extra_pythonpath=[worktree_dir],
                read_only_paths=[repro_path],
            )
            repro_passed = repro_res.returncode == 0
            if not repro_passed:
                failure_reasons.append(
                    f"Post-patch reproducer failed (exit {repro_res.returncode}): "
                    f"{repro_res.combined_output[-600:]}"
                )

        existing_res = self.sandbox.run(
            self.config.verification.existing_test_command,
            cwd=worktree_dir,
            timeout_seconds=self.config.verification.timeout_seconds,
        )
        existing_passed = existing_res.returncode == 0
        if not existing_passed:
            failure_reasons.append(
                f"Existing tests failed (exit {existing_res.returncode}): "
                f"{existing_res.combined_output[-600:]}"
            )

        hash_ok_after, hash_msg_after = self.guard.verify_integrity(
            repro_path, reproducer.sha256, worktree_dir=worktree_dir
        )
        if not hash_ok_after:
            failure_reasons.append(f"Post-verification reproducer check failed: {hash_msg_after}")

        hash_unchanged = hash_ok_before and hash_ok_after

        sonar_res = self.sonar.check_quality_gate(
            worktree_dir=worktree_dir,
            branch_name=branch_name,
        )
        sonar_status_val = (sonar_res.sonar_status or sonar_res.status).strip().upper()
        sonar_passed = (
            sonar_res.executed
            and sonar_res.passed
            and sonar_res.status == "OK"
            and sonar_status_val == "OK"
        )
        if not sonar_passed:
            failure_reasons.append(
                f"SonarQube quality gate did not pass ({sonar_res.status}): {sonar_res.details}"
            )

        diff_fp = (
            compute_worktree_diff_fingerprint(worktree_dir)
            if has_working_tree_changes(worktree_dir)
            else ""
        )

        verified = (
            baseline_failed
            and hash_unchanged
            and repro_passed
            and existing_passed
            and sonar_passed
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
            diff_fingerprint=diff_fp,
        )
