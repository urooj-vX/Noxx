"""Role 3: Repair attempts via Tirion with strict retries and test/Sonar feedback."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from noxx.config import NoxxConfig
from noxx.git_ops import has_working_tree_changes
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, RepairAttemptRecord, ReproducerArtifact, TriageResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker
from noxx.tirion_runner import RepairAgent


class RepairRole:
    """Drives Tirion to patch the target fork within a strict retry limit."""

    def __init__(
        self,
        *,
        config: NoxxConfig,
        tirion: RepairAgent,
        guard: ReproducerGuard,
        sandbox: SandboxRunner,
        sonar: SonarGateChecker,
        logger: RunLogger,
    ) -> None:
        self.config = config
        self.tirion = tirion
        self.guard = guard
        self.sandbox = sandbox
        self.sonar = sonar
        self.logger = logger

    def run(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        reproducer: ReproducerArtifact,
        *,
        worktree_dir: Path,
        branch_name: str,
        prior_attempts: list[RepairAttemptRecord] | None = None,
        on_attempt: Callable[[RepairAttemptRecord], None] | None = None,
    ) -> list[RepairAttemptRecord]:
        """Run up to `max_repair_attempts` Tirion attempts, feeding failures back."""
        attempts: list[RepairAttemptRecord] = list(prior_attempts or [])
        max_attempts = self.config.tirion.max_repair_attempts
        repro_path = Path(reproducer.path)

        feedback = (
            f"Baseline reproducer failed as expected:\n{reproducer.baseline_output}"
            if not attempts
            else attempts[-1].feedback
        )

        for attempt_num in range(len(attempts) + 1, max_attempts + 1):
            ok_pre, msg_pre = self.guard.verify_integrity(
                repro_path, reproducer.sha256, worktree_dir=worktree_dir
            )
            if not ok_pre:
                raise RuntimeError(f"Aborted repair before attempt {attempt_num}: {msg_pre}")

            prompt = _build_repair_prompt(
                issue=issue,
                triage=triage,
                reproducer=reproducer,
                attempt=attempt_num,
                max_attempts=max_attempts,
                feedback=feedback,
            )

            self.logger.log(
                "tirion_repair_started",
                issue_number=issue.number,
                role="repair",
                attempt=attempt_num,
            )
            tirion_res = self.tirion.run_repair(
                worktree_dir=worktree_dir,
                prompt=prompt,
                attempt=attempt_num,
            )

            ok_post, msg_post = self.guard.verify_integrity(
                repro_path, reproducer.sha256, worktree_dir=worktree_dir
            )
            if not ok_post:
                raise RuntimeError(
                    f"Reproducer integrity check failed after Tirion attempt {attempt_num}: {msg_post}"
                )

            patch_applied = has_working_tree_changes(worktree_dir)

            repro_run = self.sandbox.run(
                [*self.config.verification.reproducer_command, str(repro_path)],
                cwd=worktree_dir,
                timeout_seconds=self.config.verification.timeout_seconds,
                extra_pythonpath=[worktree_dir],
                read_only_paths=[repro_path],
            )
            repro_passed = repro_run.returncode == 0

            existing_run = self.sandbox.run(
                self.config.verification.existing_test_command,
                cwd=worktree_dir,
                timeout_seconds=self.config.verification.timeout_seconds,
            )
            existing_passed = existing_run.returncode == 0

            sonar_passed = False
            sonar_feedback = ""
            if repro_passed and existing_passed:
                sonar_res = self.sonar.check_quality_gate(
                    worktree_dir=worktree_dir,
                    branch_name=branch_name,
                )
                sonar_passed = sonar_res.executed and sonar_res.passed
                if not sonar_passed:
                    sonar_feedback = f"SonarQube ({sonar_res.status}): {sonar_res.details}"
            else:
                sonar_feedback = "SonarQube skipped until reproducer and existing tests pass."

            feedback_parts: list[str] = []
            if not patch_applied:
                feedback_parts.append("No repository changes were produced by Tirion.")
            if not repro_passed:
                feedback_parts.append(
                    f"Reproducer test failed (exit {repro_run.returncode}):\n"
                    f"{repro_run.combined_output[-1500:]}"
                )
            if not existing_passed:
                feedback_parts.append(
                    f"Existing test suite failed (exit {existing_run.returncode}):\n"
                    f"{existing_run.combined_output[-1500:]}"
                )
            if sonar_feedback and not sonar_passed:
                feedback_parts.append(sonar_feedback)

            feedback = "\n\n".join(feedback_parts) if feedback_parts else "All repair checks passed."
            record = RepairAttemptRecord(
                attempt=attempt_num,
                tirion_exit_code=tirion_res.exit_code,
                tirion_outcome=tirion_res.outcome,
                tirion_session_id=tirion_res.session_id,
                patch_applied=patch_applied,
                reproducer_passed=repro_passed,
                existing_tests_passed=existing_passed,
                sonar_passed=sonar_passed,
                feedback=feedback,
            )
            attempts.append(record)
            if on_attempt is not None:
                on_attempt(record)

            self.logger.log(
                "tirion_repair_finished",
                issue_number=issue.number,
                role="repair",
                attempt=attempt_num,
                details={
                    "tirion_exit_code": tirion_res.exit_code,
                    "patch_applied": patch_applied,
                    "reproducer_passed": repro_passed,
                    "existing_tests_passed": existing_passed,
                    "sonar_passed": sonar_passed,
                },
            )

            if repro_passed and existing_passed and sonar_passed:
                break

        return attempts


def _build_repair_prompt(
    *,
    issue: GitHubIssue,
    triage: TriageResult,
    reproducer: ReproducerArtifact,
    attempt: int,
    max_attempts: int,
    feedback: str,
) -> str:
    suspected = ", ".join(triage.suspected_files) if triage.suspected_files else "unknown"
    repro_source = Path(reproducer.path).read_text(encoding="utf-8")
    return (
        f"You are repairing GitHub issue #{issue.number}: {issue.title}\n"
        f"Attempt {attempt} of {max_attempts}.\n\n"
        f"Suspected files: {suspected}\n\n"
        f"Issue description:\n{issue.body}\n\n"
        f"External read-only reproducer test (do NOT modify or recreate this file; "
        f"it is hash-verified outside the repository):\n"
        f"```python\n{repro_source}\n```\n\n"
        f"Feedback from previous check:\n{feedback}\n\n"
        "Instructions:\n"
        "- Edit only files inside the current repository worktree to fix the root cause.\n"
        "- Add or update unit tests inside the repository if helpful, keeping changes minimal and clean.\n"
        "- Ensure existing tests and code quality (SonarQube) pass.\n"
    )
