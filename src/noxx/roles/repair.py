"""Role 3: Repair attempts via Tirion with strict retries and test/Sonar feedback."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from noxx.config import NoxxConfig
from noxx.git_ops import (
    compute_worktree_diff_fingerprint,
    has_working_tree_changes,
    head_commit,
)
from noxx.logging_utils import RunLogger
from noxx.models import (
    GitHubIssue,
    RepairAttemptRecord,
    ReproducerArtifact,
    SonarResult,
    TriageResult,
    VerificationResult,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker
from noxx.tirion_runner import RepairAgent, build_redacted_excerpt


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
            diff_fp = compute_worktree_diff_fingerprint(worktree_dir) if patch_applied else ""
            try:
                base_sha = head_commit(worktree_dir)
            except Exception:  # noqa: BLE001
                base_sha = ""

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

            sonar_res: SonarResult | None = None
            sonar_passed = False
            sonar_feedback = ""
            if repro_passed and existing_passed:
                sonar_res = self.sonar.check_quality_gate(
                    worktree_dir=worktree_dir,
                    branch_name=branch_name,
                )
                sonar_status_val = (sonar_res.sonar_status or sonar_res.status).strip().upper()
                sonar_passed = (
                    sonar_res.executed
                    and sonar_res.passed
                    and sonar_status_val == "OK"
                )
                if not sonar_passed:
                    sonar_feedback = f"SonarQube ({sonar_res.status}): {sonar_res.details}"
            else:
                sonar_feedback = "SonarQube skipped until reproducer and existing tests pass."

            cli_outcome = tirion_res.outcome or (
                "cli_completed" if tirion_res.exit_code == 0 else "cli_failed"
            )
            tirion_excerpt = build_redacted_excerpt(
                tirion_res.final_text or tirion_res.raw_stderr
            )
            if patch_applied and repro_passed and existing_passed and sonar_passed:
                repair_outcome = "verified_fix"
                record_tirion_outcome = cli_outcome
            elif patch_applied:
                repair_outcome = "patch_failed_verification"
                record_tirion_outcome = cli_outcome
            elif tirion_res.exit_code == 0:
                repair_outcome = "no_patch_applied"
                record_tirion_outcome = "no_patch_applied"
            else:
                repair_outcome = "cli_failed"
                record_tirion_outcome = cli_outcome

            feedback_parts: list[str] = []
            if not patch_applied:
                feedback_parts.append(
                    "No repository changes were produced by Tirion "
                    f"(patch_applied=False, cli_exit_code={tirion_res.exit_code}, "
                    f"cli_outcome={cli_outcome}, repair_outcome={repair_outcome})."
                )
                if tirion_excerpt:
                    feedback_parts.append(f"Tirion response excerpt: {tirion_excerpt}")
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
                tirion_outcome=record_tirion_outcome,
                tirion_session_id=tirion_res.session_id,
                cli_outcome=cli_outcome,
                repair_outcome=repair_outcome,
                patch_applied=patch_applied,
                reproducer_passed=repro_passed,
                existing_tests_passed=existing_passed,
                sonar_passed=sonar_passed,
                sonar_status=(sonar_res.sonar_status or sonar_res.status) if sonar_res else "",
                sonar_analysis_id=sonar_res.analysis_id if sonar_res else "",
                sonar_ce_task_id=sonar_res.ce_task_id if sonar_res else "",
                sonar_project_key=sonar_res.project_key if sonar_res else "",
                sonar_server_url=sonar_res.server_url if sonar_res else "",
                baseline_commit=base_sha,
                diff_fingerprint=diff_fp,
                reproducer_sha256=reproducer.sha256,
                tirion_excerpt=tirion_excerpt,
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
                    "cli_outcome": cli_outcome,
                    "repair_outcome": repair_outcome,
                    "tirion_outcome": record_tirion_outcome,
                    "tirion_session_id": tirion_res.session_id,
                    "patch_applied": patch_applied,
                    "reproducer_passed": repro_passed,
                    "existing_tests_passed": existing_passed,
                    "sonar_passed": sonar_passed,
                    "sonar_status": record.sonar_status,
                    "sonar_analysis_id": record.sonar_analysis_id,
                    "diff_fingerprint": diff_fp,
                    "tirion_excerpt": tirion_excerpt,
                },
            )

            if repro_passed and existing_passed and sonar_passed:
                break

        return attempts


@dataclass(frozen=True)
class ReconciliationResult:
    """Result of reconciling a persisted repair attempt with SonarQube provenance."""

    reconciled: bool
    verified: bool
    attempt_record: RepairAttemptRecord
    verification: VerificationResult
    failure_reasons: list[str]


def reconcile_attempt_with_sonar(
    *,
    attempt_record: RepairAttemptRecord,
    reproducer: ReproducerArtifact,
    worktree_dir: Path,
    sonar_result: SonarResult | None,
    guard: ReproducerGuard,
    config: NoxxConfig,
    expected_baseline_commit: str,
    expected_diff_fingerprint: str,
    expected_analysis_id: str = "",
    expected_ce_task_id: str = "",
    scanned_diff_fingerprint: str = "",
    sandbox: SandboxRunner | None = None,
    recheck_tests: bool = False,
) -> ReconciliationResult:
    """Fail-closed reconciliation of a repair attempt against analysisId-verified SonarQube evidence."""
    failure_reasons: list[str] = []
    repro_path = Path(reproducer.path)

    baseline_failed = bool(reproducer.baseline_failed)
    if not baseline_failed:
        failure_reasons.append("Original reproducer did not fail on baseline.")

    try:
        actual_head = head_commit(worktree_dir)
    except Exception as exc:  # noqa: BLE001
        actual_head = ""
        failure_reasons.append(f"Unable to read worktree HEAD: {exc}")

    if not expected_baseline_commit:
        failure_reasons.append("Missing expected_baseline_commit.")
    elif actual_head != expected_baseline_commit:
        failure_reasons.append(
            f"Worktree HEAD {actual_head!r} != expected baseline commit {expected_baseline_commit!r}."
        )
    if expected_baseline_commit and reproducer.baseline_commit != expected_baseline_commit:
        failure_reasons.append(
            f"Reproducer baseline_commit {reproducer.baseline_commit!r} != expected {expected_baseline_commit!r}."
        )

    hash_ok_pre, hash_msg_pre = guard.verify_integrity(
        repro_path, reproducer.sha256, worktree_dir=worktree_dir
    )
    if not hash_ok_pre:
        failure_reasons.append(f"Pre-reconciliation reproducer integrity failed: {hash_msg_pre}")

    if not attempt_record.patch_applied:
        failure_reasons.append("Attempt record has patch_applied=False.")

    try:
        wt_changed = has_working_tree_changes(worktree_dir)
        actual_diff_fp = compute_worktree_diff_fingerprint(worktree_dir) if wt_changed else ""
    except Exception as exc:  # noqa: BLE001
        wt_changed = False
        actual_diff_fp = ""
        failure_reasons.append(f"Unable to compute worktree diff fingerprint: {exc}")

    if not wt_changed or not actual_diff_fp:
        failure_reasons.append("Worktree has no repaired changes (empty diff fingerprint).")
    elif not expected_diff_fingerprint:
        failure_reasons.append("Missing expected_diff_fingerprint for worktree verification.")
    elif actual_diff_fp != expected_diff_fingerprint:
        failure_reasons.append(
            f"Repaired-worktree diff fingerprint mismatch: actual={actual_diff_fp!r} != expected={expected_diff_fingerprint!r}."
        )

    if not scanned_diff_fingerprint:
        failure_reasons.append(
            "Missing scanned_diff_fingerprint proving source-to-analysis correspondence for SonarQube run."
        )
    elif actual_diff_fp and scanned_diff_fingerprint != actual_diff_fp:
        failure_reasons.append(
            f"SonarQube scanned_diff_fingerprint {scanned_diff_fingerprint!r} != worktree diff {actual_diff_fp!r}."
        )

    if recheck_tests:
        if sandbox is None:
            repro_passed = False
            existing_passed = False
            failure_reasons.append("Cannot recheck tests without SandboxRunner.")
        else:
            repro_run = sandbox.run(
                [*config.verification.reproducer_command, str(repro_path)],
                cwd=worktree_dir,
                timeout_seconds=config.verification.timeout_seconds,
                extra_pythonpath=[worktree_dir],
                read_only_paths=[repro_path],
            )
            repro_passed = repro_run.returncode == 0
            if not repro_passed:
                failure_reasons.append(f"Post-patch reproducer failed (exit {repro_run.returncode}).")
            existing_run = sandbox.run(
                config.verification.existing_test_command,
                cwd=worktree_dir,
                timeout_seconds=config.verification.timeout_seconds,
            )
            existing_passed = existing_run.returncode == 0
            if not existing_passed:
                failure_reasons.append(f"Existing tests failed (exit {existing_run.returncode}).")
    else:
        repro_passed = bool(attempt_record.reproducer_passed)
        existing_passed = bool(attempt_record.existing_tests_passed)
        if not repro_passed:
            failure_reasons.append("Attempt record shows post-patch reproducer did not pass.")
        if not existing_passed:
            failure_reasons.append("Attempt record shows existing tests did not pass.")

    hash_ok_post, hash_msg_post = guard.verify_integrity(
        repro_path, reproducer.sha256, worktree_dir=worktree_dir
    )
    if not hash_ok_post:
        failure_reasons.append(f"Post-reconciliation reproducer integrity failed: {hash_msg_post}")
    hash_unchanged = hash_ok_pre and hash_ok_post

    sonar_gate_ok = False
    sonar_status_out = ""
    sonar_aid_out = ""
    sonar_ce_out = ""
    sonar_proj_out = ""
    sonar_server_out = ""
    sonar_details_str = "Missing SonarQube evidence."

    if sonar_result is None:
        failure_reasons.append("Missing SonarQube evidence (sonar_result is None).")
    else:
        sonar_status_out = (sonar_result.sonar_status or sonar_result.status or "").strip().upper()
        raw_status = (sonar_result.status or "").strip().upper()
        sonar_aid_out = sonar_result.analysis_id.strip()
        sonar_ce_out = sonar_result.ce_task_id.strip()
        sonar_proj_out = sonar_result.project_key.strip()
        sonar_server_out = sonar_result.server_url.strip().rstrip("/")
        sonar_details_str = f"{sonar_status_out or 'MISSING'}: {sonar_result.details}".strip()

        if not sonar_result.executed:
            failure_reasons.append(
                f"SonarQube analysis was not executed (status={sonar_status_out or 'UNKNOWN'})."
            )
        if raw_status != "OK" or sonar_status_out != "OK" or not sonar_result.passed:
            failure_reasons.append(
                f"SonarQube Quality Gate did not explicitly report OK (status={raw_status!r}, sonar_status={sonar_status_out!r}, passed={sonar_result.passed})."
            )
        if not sonar_aid_out:
            failure_reasons.append("Missing SonarQube analysis_id provenance.")
        elif expected_analysis_id and sonar_aid_out != expected_analysis_id.strip():
            failure_reasons.append(
                f"SonarQube analysis_id mismatch: actual={sonar_aid_out!r} != expected={expected_analysis_id.strip()!r}."
            )
        if expected_ce_task_id and sonar_ce_out != expected_ce_task_id.strip():
            failure_reasons.append(
                f"SonarQube ce_task_id mismatch: actual={sonar_ce_out!r} != expected={expected_ce_task_id.strip()!r}."
            )
        if config.sonarqube.project_key and sonar_proj_out != config.sonarqube.project_key:
            failure_reasons.append(
                f"SonarQube project_key mismatch: actual={sonar_proj_out!r} != expected={config.sonarqube.project_key!r}."
            )
        expected_host = config.sonarqube.host_url.strip().rstrip("/")
        if expected_host and sonar_server_out != expected_host:
            failure_reasons.append(
                f"SonarQube server_url mismatch: actual={sonar_server_out!r} != expected={expected_host!r}."
            )
        sonar_gate_ok = (
            sonar_result.executed
            and sonar_result.passed
            and raw_status == "OK"
            and sonar_status_out == "OK"
        )

    all_verified = len(failure_reasons) == 0 and sonar_gate_ok and hash_unchanged and baseline_failed and repro_passed and existing_passed
    new_repair_outcome = (
        "verified_fix"
        if all_verified
        else ("patch_failed_verification" if attempt_record.patch_applied else (attempt_record.repair_outcome or "unverified"))
    )
    new_feedback = (
        "All repair and verification checks passed (reconciled)."
        if all_verified
        else "; ".join(failure_reasons)
    )
    updated_record = replace(
        attempt_record,
        repair_outcome=new_repair_outcome,
        reproducer_passed=repro_passed,
        existing_tests_passed=existing_passed,
        sonar_passed=all_verified,
        sonar_status=sonar_status_out,
        sonar_analysis_id=sonar_aid_out,
        sonar_ce_task_id=sonar_ce_out,
        sonar_project_key=sonar_proj_out,
        sonar_server_url=sonar_server_out,
        baseline_commit=actual_head or expected_baseline_commit,
        diff_fingerprint=actual_diff_fp,
        reproducer_sha256=reproducer.sha256,
        feedback=new_feedback,
    )
    verification = VerificationResult(
        baseline_reproducer_failed=baseline_failed,
        reproducer_hash_unchanged=hash_unchanged,
        post_patch_reproducer_passed=repro_passed,
        existing_tests_passed=existing_passed,
        sonarqube_gate_passed=all_verified,
        verified=all_verified,
        failure_reasons=failure_reasons,
        sonar_details=sonar_details_str,
        sonar_status=sonar_status_out,
        sonar_analysis_id=sonar_aid_out,
        sonar_ce_task_id=sonar_ce_out,
        diff_fingerprint=actual_diff_fp,
    )
    return ReconciliationResult(
        reconciled=all_verified,
        verified=all_verified,
        attempt_record=updated_record,
        verification=verification,
        failure_reasons=failure_reasons,
    )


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
