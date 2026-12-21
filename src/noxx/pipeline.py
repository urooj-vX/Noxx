"""End-to-end durable per-issue and queue workflow orchestration."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from noxx.config import NoxxConfig, SonarQubeConfig
from noxx.git_ops import (
    PushTransport,
    WorktreeStateError,
    acquire_issue_worktree,
    validate_active_worktree_path,
)
from noxx.github_client import (
    ExistingPrDecision,
    IssueSource,
    evaluate_existing_issue_prs,
)
from noxx.logging_utils import RunLogger
from noxx.models import (
    GitHubIssue,
    IssueCheckpoint,
    Outcome,
    RepairAttemptRecord,
    ReproducerArtifact,
    Stage,
    TriageResult,
    VerificationResult,
    issue_from_dict,
    issue_to_dict,
)
from noxx.omega_runtime import (
    OmegaDurableOrchestrator,
    OmegaExecutionError,
    OmegaFatalSecurityError,
    OmegaTerminalIssueError,
    OmegaTransport,
    OmegaWorktreeError,
)
from noxx.publication_errors import (
    ManualReviewRequiredError,
    PublicationIntegrityError,
    PublicationLockError,
    PublicationTransientError,
)
from noxx.publisher import (
    DEFAULT_LOCK_WAIT_SECONDS,
    PublicationRequest,
    build_manifest_from_verification,
    invalidate_verification,
    publish_verified_change,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.repair import RepairRole
from noxx.roles.reproduce import ReproduceRole, ReproducerGenerator
from noxx.roles.triage import TriageRole
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxIsolationError, SandboxRunner
from noxx.sonarqube import SonarGateChecker
from noxx.state import CheckpointStore
from noxx.tirion_runner import RepairAgent


def new_run_id() -> str:
    """Generate a compact UTC timestamp run identifier."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def validate_selected_queue_issues(
    issues: list[GitHubIssue],
    *,
    max_issues: int,
    expected_queue_size: int | None = None,
    reject_duplicates: bool = True,
) -> None:
    """Fail closed on duplicate IDs, excess candidate count (`max_issues`), or count mismatch."""
    if reject_duplicates:
        seen: set[int] = set()
        dups: list[int] = []
        for item in issues:
            if item.number in seen and item.number not in dups:
                dups.append(item.number)
            seen.add(item.number)
        if dups:
            raise ValueError(
                f"Duplicate issue ID(s) rejected during queue submission: {dups}"
            )
    if len(issues) > max_issues:
        raise RuntimeError(
            f"Candidate issue count ({len(issues)}) exceeds configured max_issues={max_issues}; "
            "refusing silent queue truncation."
        )
    if expected_queue_size is not None and len(issues) != expected_queue_size:
        raise RuntimeError(
            f"Expected exactly {expected_queue_size} candidate issue(s), got {len(issues)}."
        )


def record_existing_pr_decision(
    cp: IssueCheckpoint,
    decision: ExistingPrDecision,
    *,
    store: CheckpointStore,
    logger: RunLogger,
) -> bool:
    """Persist a verified existing PR or manual-review block on `cp`; return True if terminal."""
    if decision.status == "none":
        return False

    if decision.status == "verified_existing_pr" and decision.pr is not None:
        cp.draft_pr_url = decision.pr.url
        cp.branch_name = decision.pr.head_branch
        cp.outcome = Outcome.REPRODUCED_AND_FIXED
        cp.failure_kind = "existing_verified_pr"
        cp.error = ""
        cp.stage = Stage.DONE
        store.save_checkpoint(cp)
        logger.log(
            "existing_verified_pr_preserved",
            issue_number=cp.issue_number,
            details={
                "pr_number": decision.pr.number,
                "draft_pr_url": decision.pr.url,
                "head_branch": decision.pr.head_branch,
                "reason": decision.reason,
            },
        )
        return True

    cp.draft_pr_url = decision.pr.url if decision.pr else ""
    cp.branch_name = decision.pr.head_branch if decision.pr else cp.branch_name
    cp.failure_kind = "manual_review_required"
    cp.error = decision.reason or (
        f"Issue #{cp.issue_number} has an existing unverified open PR; manual review required."
    )
    cp.stage = Stage.FAILED
    store.save_checkpoint(cp)
    logger.log(
        "issue_manual_review_required",
        issue_number=cp.issue_number,
        level="WARNING",
        details={
            "pr_number": decision.pr.number if decision.pr else 0,
            "draft_pr_url": cp.draft_pr_url,
            "head_branch": cp.branch_name,
            "reason": cp.error,
        },
    )
    return True


def apply_existing_pr_preflight(
    cp: IssueCheckpoint,
    *,
    github: IssueSource,
    base_branch: str,
    store: CheckpointStore,
    logger: RunLogger,
    expected_fork_repo: str = "",
    sonar: SonarGateChecker | None = None,
    sonarqube_config: SonarQubeConfig | None = None,
) -> bool:
    """Inspect open PRs before repair or branching; return True if issue reached a terminal guard state."""
    if cp.stage != Stage.PENDING or cp.triage is not None or cp.verification is not None:
        return False

    decision = evaluate_existing_issue_prs(
        github,
        issue_number=cp.issue_number,
        base_branch=base_branch,
        expected_fork_repo=expected_fork_repo,
        sonar=sonar,
        sonarqube_config=sonarqube_config,
        store=store,
    )
    return record_existing_pr_decision(cp, decision, store=store, logger=logger)


class IssuePipeline:
    """Coordinates the four logical roles via Omega (`omega.enabled=true`) or local SQLite."""

    def __init__(
        self,
        *,
        config: NoxxConfig,
        store: CheckpointStore,
        logger: RunLogger,
        github: IssueSource,
        tirion: RepairAgent,
        sonar: SonarGateChecker,
        reproducer_generator: ReproducerGenerator | None = None,
        omega_client_factory: Callable[[str, str, int], OmegaTransport] | None = None,
        push_transport: PushTransport | None = None,
        publication_lock_wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
    ) -> None:
        self.config = config
        self.store = store
        self.logger = logger
        self.github = github
        self.omega = OmegaDurableOrchestrator(
            config.omega,
            store,
            logger,
            client_factory=omega_client_factory,
        )
        self.guard = ReproducerGuard(config.reproducers_dir)
        self.sandbox = SandboxRunner.from_config(config)
        self.triage_role = TriageRole()
        self.reproduce_role = ReproduceRole(
            guard=self.guard,
            sandbox=self.sandbox,
            verification_config=config.verification,
            generator=reproducer_generator,
        )
        self.repair_role = RepairRole(
            config=config,
            tirion=tirion,
            guard=self.guard,
            sandbox=self.sandbox,
            sonar=sonar,
            logger=logger,
        )
        self.verify_role = VerifyRole(
            config=config,
            guard=self.guard,
            sandbox=self.sandbox,
            sonar=sonar,
        )
        self._worker_id = f"pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        # Only the network edge (ls-remote / non-force push) is substitutable; commit creation and all
        # integrity checks always run in `noxx.publisher.publish_verified_change`.
        self._push_transport = push_transport
        self._lock_wait_seconds = publication_lock_wait_seconds

    def process_issue(
        self,
        run_id: str,
        issue: GitHubIssue,
        *,
        retry_failed: bool = False,
    ) -> IssueCheckpoint:
        """Execute or resume the 4-role workflow for a single GitHub issue."""
        cp = self.store.load_checkpoint(run_id, issue.number)
        if cp is None:
            cp = IssueCheckpoint(
                run_id=run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                issue_url=issue.url,
                stage=Stage.PENDING,
                issue_data=issue_to_dict(issue),
            )
            self.store.save_checkpoint(cp)
            self.logger.log(
                "issue_queued",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
            self.logger.log(
                "issue_started",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
        elif cp.stage == Stage.DONE and cp.outcome is not None:
            return cp
        elif cp.stage == Stage.FAILED:
            if not retry_failed:
                self.logger.log(
                    "issue_skipped_terminal_failed",
                    issue_number=issue.number,
                    details={
                        "stage": cp.stage.value,
                        "failure_kind": cp.failure_kind,
                        "error": cp.error,
                    },
                )
                return cp
            cp.error = ""
            cp.failure_kind = ""
            if not cp.worktree_path:
                cp.stage = Stage.PENDING
            elif cp.triage is None:
                cp.stage = Stage.TRIAGE
            elif cp.reproducer is None:
                cp.stage = Stage.REPRODUCE
            elif not cp.repair_attempts:
                cp.stage = Stage.REPAIR
            else:
                cp.stage = Stage.VERIFY
            self.store.save_checkpoint(cp)
            self.logger.log(
                "issue_retry_explicit",
                issue_number=issue.number,
                details={"stage": cp.stage.value, "attempts": len(cp.repair_attempts)},
            )
        elif (
            cp.stage == Stage.PENDING
            and cp.triage is None
            and not cp.worktree_path
            and not cp.repair_attempts
            and not cp.error
        ):
            self.logger.log(
                "issue_started",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
        else:
            self.logger.log(
                "issue_resumed",
                issue_number=issue.number,
                details={"stage": cp.stage.value, "attempts": len(cp.repair_attempts)},
            )

        with self.store.publication_lock(
            cp.issue_number,
            run_id=run_id,
            worker_id=self._worker_id,
            wait_seconds=self._lock_wait_seconds,
        ):
            if apply_existing_pr_preflight(
                cp,
                github=self.github,
                base_branch=self.config.github.base_branch,
                store=self.store,
                logger=self.logger,
                expected_fork_repo=self.config.github.fork_repo,
                sonar=self.verify_role.sonar,
                sonarqube_config=self.config.sonarqube,
            ):
                self._log_outcome(cp)
                return cp

        if self.config.omega.enabled:
            if self.config.config_path is None:
                raise RuntimeError(
                    "NoxxConfig.config_path is required when [omega].enabled = true so Omega "
                    "workflow steps can pass configPath."
                )
            self.omega.run_omega_workflow(cp, str(self.config.config_path))
            reloaded = self.store.load_checkpoint(run_id, issue.number)
            if reloaded is not None and reloaded.failure_kind == "fatal_sandbox_error":
                raise OmegaFatalSecurityError(
                    reloaded.error or f"Fatal sandbox isolation error for issue #{issue.number}."
                )
            if reloaded is not None and reloaded.stage == Stage.FAILED:
                if reloaded.failure_kind == "worktree_state_error":
                    raise OmegaWorktreeError(
                        reloaded.error or f"Worktree state error for issue #{issue.number}."
                    )
                if reloaded.failure_kind == "manual_review_required":
                    self._log_outcome(reloaded)
                    return reloaded
                raise OmegaTerminalIssueError(
                    reloaded.error or f"Issue #{issue.number} reached terminal FAILED state in Omega."
                )
            if reloaded is None or reloaded.stage != Stage.DONE or reloaded.outcome is None:
                raise OmegaExecutionError(
                    f"Omega workflow completed for issue #{issue.number}, but checkpoint did not "
                    f"reach Stage.DONE with an outcome (stage={reloaded.stage.value if reloaded else 'missing'})."
                )
            self._log_outcome(reloaded)
            return reloaded

        self.omega.ensure_issue_thread(cp)

        if not cp.worktree_path:
            prior_cp = self.store.find_latest_checkpoint_for_issue(issue.number, exclude_run_id=run_id)
            acq = acquire_issue_worktree(
                self.config.paths.target_repo_dir,
                self.config.worktrees_dir,
                issue_number=issue.number,
                base_branch=self.config.github.base_branch,
                run_id=run_id,
                prior_stage=prior_cp.stage.value if prior_cp else "",
                prior_outcome=prior_cp.outcome.value if prior_cp and prior_cp.outcome else "",
            )
            cp.worktree_path = str(acq.worktree_path)
            cp.branch_name = acq.branch_name
            cp.baseline_commit = acq.baseline_commit
            self.store.save_checkpoint(cp)
            if acq.action == "archived_and_created":
                self.logger.log(
                    "worktree_archived",
                    issue_number=issue.number,
                    details={
                        "archived_path": str(acq.archived_path) if acq.archived_path else "",
                        "reason": acq.archived_reason,
                        "previous_run_id": acq.previous_run_id,
                        "previous_dirty": acq.previous_dirty,
                    },
                )
        else:
            validate_active_worktree_path(
                Path(cp.worktree_path),
                worktrees_dir=self.config.worktrees_dir,
                issue_number=issue.number,
                target_repo_dir=self.config.paths.target_repo_dir,
                run_id=run_id,
            )

        worktree_dir = Path(cp.worktree_path)

        # Role 1: Triage (local SQLite fallback mode when omega.enabled=false)
        if cp.triage is None:
            triage_res = self.omega.run_stage_with_retry(
                cp,
                Stage.TRIAGE,
                lambda: self.triage_role.run(issue, worktree_dir),
            )
            cp.triage = asdict(triage_res)
            if not triage_res.actionable:
                cp.outcome = Outcome.COULD_NOT_REPRODUCE
                cp.stage = Stage.DONE
                self.store.save_checkpoint(cp)
                self._log_outcome(cp)
                return cp
            cp.stage = Stage.REPRODUCE
            self.store.save_checkpoint(cp)

        triage = TriageResult(**cp.triage)

        # Role 2: Investigation / Reproduction
        if cp.reproducer is None:
            repro_res = self.omega.run_stage_with_retry(
                cp,
                Stage.REPRODUCE,
                lambda: self.reproduce_role.run(
                    issue,
                    triage,
                    worktree_dir=worktree_dir,
                    baseline_commit=cp.baseline_commit,
                ),
            )
            if repro_res is None or not repro_res.baseline_failed:
                if repro_res is not None:
                    cp.reproducer = asdict(repro_res)
                cp.outcome = Outcome.COULD_NOT_REPRODUCE
                cp.stage = Stage.DONE
                self.store.save_checkpoint(cp)
                self._log_outcome(cp)
                return cp
            cp.reproducer = asdict(repro_res)
            cp.stage = Stage.REPAIR
            self.store.save_checkpoint(cp)

        reproducer = ReproducerArtifact(**cp.reproducer)
        if not reproducer.baseline_failed:
            cp.outcome = Outcome.COULD_NOT_REPRODUCE
            cp.stage = Stage.DONE
            self.store.save_checkpoint(cp)
            self._log_outcome(cp)
            return cp

        # Role 3: Repair (Tirion + strict retry limit + durable per-attempt checkpoint)
        prior_records = [RepairAttemptRecord(**item) for item in cp.repair_attempts]
        already_green = any(
            r.reproducer_passed and r.existing_tests_passed and r.sonar_passed
            for r in prior_records
        )
        if (
            cp.verification is None
            and not already_green
            and len(prior_records) < self.config.tirion.max_repair_attempts
        ):
            def _on_attempt(rec: RepairAttemptRecord) -> None:
                cp.repair_attempts.append(asdict(rec))
                self.store.save_checkpoint(cp)

            self.omega.run_stage_with_retry(
                cp,
                Stage.REPAIR,
                lambda: self.repair_role.run(
                    issue,
                    triage,
                    reproducer,
                    worktree_dir=worktree_dir,
                    branch_name=cp.branch_name,
                    prior_attempts=prior_records,
                    on_attempt=_on_attempt,
                ),
                max_attempts=1,
            )
            cp.stage = Stage.VERIFY
            self.store.save_checkpoint(cp)

        # Role 4: Verification (all 5 checks mandatory)
        if cp.verification is None:
            latest_attempt = (
                RepairAttemptRecord(**cp.repair_attempts[-1]) if cp.repair_attempts else None
            )
            verify_res = self.omega.run_stage_with_retry(
                cp,
                Stage.VERIFY,
                lambda: self.verify_role.run(
                    reproducer,
                    worktree_dir=worktree_dir,
                    branch_name=cp.branch_name,
                    latest_attempt=latest_attempt,
                    issue_number=issue.number,
                ),
                max_attempts=1,
            )
            cp.verification = asdict(verify_res)
            if verify_res.verified:
                manifest = build_manifest_from_verification(
                    issue_number=issue.number,
                    repo=self.config.github.fork_repo,
                    baseline_commit=cp.baseline_commit,
                    reproducer_sha256=reproducer.sha256,
                    verify_res=verify_res,
                    sonarqube_config=self.config.sonarqube,
                )
                cp.verification_manifest = manifest.to_dict()
                verify_res.verification_manifest_hash = manifest.manifest_sha256
                cp.verification = asdict(verify_res)
            self.store.save_checkpoint(cp)
        else:
            verify_res = VerificationResult(**cp.verification)

        if verify_res.verified:
            try:
                pr_url = self._create_draft_pr_idempotent(run_id, issue, cp, worktree_dir, verify_res)
            except PublicationIntegrityError as exc:
                invalidate_verification(self.store, cp, exc, logger=self.logger)
                raise
            except ManualReviewRequiredError:
                # Unprovable remote PR state (N3): verification stays valid, outcome is NOT fixed.
                cp.outcome = Outcome.REPRODUCED_ONLY
                self.store.save_checkpoint(cp)
                raise
            cp.draft_pr_url = pr_url
            cp.outcome = Outcome.REPRODUCED_AND_FIXED
            cp.failure_kind = ""
        else:
            cp.outcome = Outcome.REPRODUCED_ONLY
            cp.failure_kind = "verification_failure"

        cp.stage = Stage.DONE
        self.store.save_checkpoint(cp)
        self._log_outcome(cp)
        return cp

    def _create_draft_pr_idempotent(
        self,
        run_id: str,
        issue: GitHubIssue,
        cp: IssueCheckpoint,
        worktree_dir: Path,
        verify_res: VerificationResult,  # noqa: ARG002 - provenance comes from the manifest
    ) -> str:
        return publish_verified_change(
            PublicationRequest(
                store=self.store,
                run_id=run_id,
                issue=issue,
                cp=cp,
                worktree_dir=worktree_dir,
                guard=self.guard,
                github=self.github,
                config=self.config,
                logger=self.logger,
                worker_id=self._worker_id,
                transport=self._push_transport,
                lock_wait_seconds=self._lock_wait_seconds,
            )
        )

    def _log_outcome(self, cp: IssueCheckpoint) -> None:
        self.logger.log(
            "issue_finished",
            issue_number=cp.issue_number,
            details={
                "outcome": cp.outcome.value if cp.outcome else None,
                "attempts": len(cp.repair_attempts),
                "draft_pr_url": cp.draft_pr_url,
            },
        )

    def _record_issue_failure(
        self,
        run_id: str,
        issue: GitHubIssue,
        exc: Exception,
        *,
        resumable: bool,
        failure_kind: str | None = None,
    ) -> IssueCheckpoint:
        """Persist an isolated issue-level failure without clobbering other queued issues."""
        cp = self.store.load_checkpoint(run_id, issue.number) or IssueCheckpoint(
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            issue_url=issue.url,
            stage=Stage.PENDING,
        )
        cp.error = str(exc)
        cp.failure_kind = failure_kind or ("resumable_failure" if resumable else "execution_failure")
        if not resumable:
            cp.stage = Stage.FAILED
        self.store.save_checkpoint(cp)
        self.logger.log(
            "issue_failed",
            issue_number=issue.number,
            role=cp.stage.value,
            level="ERROR",
            details={
                "error": str(exc),
                "error_type": type(exc).__name__,
                "failure_kind": cp.failure_kind,
                "resumable": resumable,
                "stage": cp.stage.value,
            },
        )
        return cp

    def _run_issue_sequence(
        self,
        run_id: str,
        issues: list[GitHubIssue],
    ) -> list[IssueCheckpoint]:
        """Execute a sequence of issues with strict per-issue operational fault isolation."""
        results: list[IssueCheckpoint] = []
        had_failures = False
        try:
            for issue in issues:
                try:
                    results.append(self.process_issue(run_id, issue))
                except (SandboxIsolationError, OmegaFatalSecurityError):
                    raise
                except PublicationIntegrityError as exc:
                    # Verification was already invalidated in process_issue; keep the precise kind.
                    had_failures = True
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=False,
                            failure_kind="verification_invalidated",
                        )
                    )
                except ManualReviewRequiredError as exc:
                    had_failures = True
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=False,
                            failure_kind="manual_review_required",
                        )
                    )
                except (PublicationLockError, PublicationTransientError) as exc:
                    # Lease contention and transport failures are resumable, never permanent failures.
                    had_failures = True
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=True,
                            failure_kind=(
                                "publication_lock_contention"
                                if isinstance(exc, PublicationLockError)
                                else "publication_pending_reconciliation"
                            ),
                        )
                    )
                except (OmegaWorktreeError, WorktreeStateError) as exc:
                    had_failures = True
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=False,
                            failure_kind="worktree_state_error",
                        )
                    )
                except OmegaTerminalIssueError as exc:
                    had_failures = True
                    existing_cp = self.store.load_checkpoint(run_id, issue.number)
                    preserved_kind = (
                        existing_cp.failure_kind
                        if existing_cp is not None
                        and existing_cp.failure_kind
                        in ("manual_review_required", "worktree_state_error", "verification_invalidated")
                        else "execution_failure"
                    )
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=False,
                            failure_kind=preserved_kind,
                        )
                    )
                except OmegaExecutionError as exc:
                    had_failures = True
                    existing_cp = self.store.load_checkpoint(run_id, issue.number)
                    resumable_kind = (
                        existing_cp.failure_kind
                        if existing_cp is not None
                        and existing_cp.failure_kind
                        in ("publication_lock_contention", "publication_pending_reconciliation")
                        else "resumable_failure"
                    )
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=True,
                            failure_kind=resumable_kind,
                        )
                    )
                except (
                    RuntimeError,
                    OSError,
                    ValueError,
                    subprocess.SubprocessError,
                ) as exc:
                    if isinstance(exc, SandboxIsolationError):
                        raise
                    had_failures = True
                    results.append(
                        self._record_issue_failure(
                            run_id,
                            issue,
                            exc,
                            resumable=False,
                            failure_kind="execution_failure",
                        )
                    )
            if any(r.stage == Stage.FAILED or bool(r.failure_kind and r.failure_kind != "verification_failure") for r in results):
                had_failures = True
            final_status = "completed_with_failures" if had_failures else "completed"
            self.store.finish_run(run_id, final_status)
            self.logger.log(
                "run_finished",
                details={"processed": len(results), "status": final_status},
            )
        except (SandboxIsolationError, sqlite3.Error, BaseException) as exc:
            try:
                self.store.finish_run(run_id, "interrupted")
            except sqlite3.Error:
                pass
            try:
                self.logger.log(
                    "run_interrupted",
                    level="ERROR",
                    details={"error": str(exc), "error_type": type(exc).__name__},
                )
            except OSError:
                pass
            raise
        return results

    def run_queue(self, run_id: str, issues: list[GitHubIssue]) -> list[IssueCheckpoint]:
        """Validate queue upfront, then atomically persist run + PENDING checkpoints before processing."""
        validate_selected_queue_issues(
            issues,
            max_issues=self.config.github.max_issues,
            expected_queue_size=self.config.github.expected_queue_size,
            reject_duplicates=True,
        )
        checkpoints, duplicates = self.store.start_run_and_initialize_queue(
            run_id,
            issues,
            reject_duplicates=True,
        )
        self.logger.log(
            "queue_initialized",
            details={
                "total_submitted": len(issues),
                "unique_queued": len(checkpoints),
                "duplicates_ignored": duplicates,
            },
        )
        self.logger.log("run_started", details={"issue_count": len(checkpoints)})
        unique_issues = [
            issue_from_dict(cp.issue_data)
            if cp.issue_data is not None
            else GitHubIssue(number=cp.issue_number, title=cp.issue_title, body="", url=cp.issue_url)
            for cp in checkpoints
        ]
        return self._run_issue_sequence(run_id, unique_issues)

    def resume_run(self, run_id: str) -> list[IssueCheckpoint]:
        """Recover and finish all resumable issues from a previous interrupted run."""
        incomplete = self.store.list_incomplete_issues(run_id)
        seen_nums: set[int] = set()
        dup_nums: list[int] = []
        for cp in incomplete:
            if cp.issue_number in seen_nums and cp.issue_number not in dup_nums:
                dup_nums.append(cp.issue_number)
            seen_nums.add(cp.issue_number)
        if dup_nums:
            raise ValueError(f"Duplicate issue ID(s) found while resuming run {run_id!r}: {dup_nums}")
        self.store.start_run(run_id)
        self.logger.log("run_resumed", details={"incomplete_count": len(incomplete)})
        issues = [
            issue_from_dict(cp.issue_data)
            if cp.issue_data is not None
            else self.github.get_issue(cp.issue_number)
            for cp in incomplete
        ]
        return self._run_issue_sequence(run_id, issues)
