"""End-to-end durable per-issue and queue workflow orchestration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from noxx.config import NoxxConfig
from noxx.git_ops import (
    commit_and_push_branch,
    committed_diff_summary,
    diff_summary,
    has_working_tree_changes,
    prepare_issue_worktree,
)
from noxx.github_client import IssueSource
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
)
from noxx.omega_runtime import OmegaDurableOrchestrator, OmegaExecutionError, OmegaTransport
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.repair import RepairRole
from noxx.roles.reproduce import ReproduceRole, ReproducerGenerator
from noxx.roles.triage import TriageRole
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker
from noxx.state import CheckpointStore
from noxx.tirion_runner import RepairAgent


def new_run_id() -> str:
    """Generate a compact UTC timestamp run identifier."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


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
        push_branch_fn: Callable[[Path, str, str], str] | None = None,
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
        env_dir = config.config_path.parent if config.config_path else Path.cwd()
        self.sandbox = SandboxRunner(
            config.sandbox_home_dir,
            require_os_sandbox=config.sandbox.require_os_sandbox,
            allow_network=config.sandbox.allow_network,
            sandbox_exec_binary=config.sandbox.sandbox_exec_binary,
            tirion_home=config.tirion_home_dir,
            denied_read_paths=[
                config.state_db_path,
                config.logs_dir,
                config.paths.runtime_dir / "git_meta",
                config.paths.target_repo_dir,
                env_dir / ".env",
                *([config.github.ssh_key_path] if config.github.ssh_key_path else []),
            ],
        )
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
        self._push_branch = push_branch_fn or (
            lambda wt, branch, msg: commit_and_push_branch(
                wt,
                branch_name=branch,
                commit_message=msg,
                target_repo_dir=self.config.paths.target_repo_dir,
                expected_fork_repo=self.config.github.fork_repo,
                ssh_key_path=self.config.github.ssh_key_path,
            )
        )

    def process_issue(self, run_id: str, issue: GitHubIssue) -> IssueCheckpoint:
        """Execute or resume the 4-role workflow for a single GitHub issue."""
        cp = self.store.load_checkpoint(run_id, issue.number)
        if cp is None:
            cp = IssueCheckpoint(
                run_id=run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                issue_url=issue.url,
                stage=Stage.PENDING,
            )
            self.store.save_checkpoint(cp)
            self.logger.log(
                "issue_queued",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
        else:
            self.logger.log(
                "issue_resumed",
                issue_number=issue.number,
                details={"stage": cp.stage.value, "attempts": len(cp.repair_attempts)},
            )

        if cp.stage == Stage.DONE and cp.outcome is not None:
            return cp

        if self.config.omega.enabled:
            if self.config.config_path is None:
                raise RuntimeError(
                    "NoxxConfig.config_path is required when [omega].enabled = true so Omega "
                    "workflow steps can pass configPath."
                )
            self.omega.run_omega_workflow(cp, str(self.config.config_path))
            reloaded = self.store.load_checkpoint(run_id, issue.number)
            if reloaded is None or reloaded.stage != Stage.DONE or reloaded.outcome is None:
                raise OmegaExecutionError(
                    f"Omega workflow completed for issue #{issue.number}, but checkpoint did not "
                    f"reach Stage.DONE with an outcome (stage={reloaded.stage.value if reloaded else 'missing'})."
                )
            self._log_outcome(reloaded)
            return reloaded

        self.omega.ensure_issue_thread(cp)

        if not cp.worktree_path:
            worktree_path, branch_name, baseline_commit = prepare_issue_worktree(
                self.config.paths.target_repo_dir,
                self.config.worktrees_dir,
                issue_number=issue.number,
                base_branch=self.config.github.base_branch,
            )
            cp.worktree_path = str(worktree_path)
            cp.branch_name = branch_name
            cp.baseline_commit = baseline_commit
            self.store.save_checkpoint(cp)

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
            verify_res = self.omega.run_stage_with_retry(
                cp,
                Stage.VERIFY,
                lambda: self.verify_role.run(
                    reproducer,
                    worktree_dir=worktree_dir,
                    branch_name=cp.branch_name,
                ),
                max_attempts=1,
            )
            cp.verification = asdict(verify_res)
            self.store.save_checkpoint(cp)
        else:
            verify_res = VerificationResult(**cp.verification)

        if verify_res.verified:
            pr_url = self._create_draft_pr_idempotent(run_id, issue, cp, worktree_dir, verify_res)
            cp.draft_pr_url = pr_url
            cp.outcome = Outcome.REPRODUCED_AND_FIXED
        else:
            cp.outcome = Outcome.REPRODUCED_ONLY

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
        verify_res: VerificationResult,
    ) -> str:
        existing_journal = self.store.get_journal(run_id, issue.number, "create_draft_pr")
        if existing_journal is not None:
            return str(existing_journal.get("draft_pr_url", ""))

        existing_pr_url = self.github.find_existing_pr(
            head_branch=cp.branch_name,
            base_branch=self.config.github.base_branch,
        )
        if existing_pr_url:
            self.store.record_journal(
                run_id,
                issue.number,
                "create_draft_pr",
                {"draft_pr_url": existing_pr_url, "recovered_existing": True},
            )
            self.logger.log(
                "draft_pr_reused",
                issue_number=issue.number,
                role="verify",
                details={"draft_pr_url": existing_pr_url},
            )
            return existing_pr_url

        commit_msg = f"fix: address issue #{issue.number} ({issue.title[:60]})"
        commit_sha = self._push_branch(worktree_dir, cp.branch_name, commit_msg)

        stats = (
            diff_summary(worktree_dir)
            if has_working_tree_changes(worktree_dir)
            else committed_diff_summary(worktree_dir)
        )
        pr_body = (
            f"Automated Night Shift draft PR for #{issue.number}.\n\n"
            "### Verification Gates\n"
            f"- Baseline reproducer failed: `{verify_res.baseline_reproducer_failed}`\n"
            f"- Reproducer hash unchanged (`{cp.reproducer['sha256'][:12] if cp.reproducer else ''}`): "
            f"`{verify_res.reproducer_hash_unchanged}`\n"
            f"- Post-patch reproducer passed: `{verify_res.post_patch_reproducer_passed}`\n"
            f"- Existing tests passed: `{verify_res.existing_tests_passed}`\n"
            f"- SonarQube quality gate passed: `{verify_res.sonarqube_gate_passed}` ({verify_res.sonar_details})\n\n"
            f"Commit: `{commit_sha}`\n"
            f"{stats}\n"
        )
        pr_url = self.github.create_draft_pr(
            head_branch=cp.branch_name,
            base_branch=self.config.github.base_branch,
            title=f"[Noxx Draft] Fix #{issue.number}: {issue.title}",
            body=pr_body,
        )
        self.store.record_journal(
            run_id,
            issue.number,
            "create_draft_pr",
            {"draft_pr_url": pr_url, "commit_sha": commit_sha},
        )
        self.logger.log(
            "draft_pr_created",
            issue_number=issue.number,
            role="verify",
            details={"draft_pr_url": pr_url, "commit_sha": commit_sha},
        )
        return pr_url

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

    def run_queue(self, run_id: str, issues: list[GitHubIssue]) -> list[IssueCheckpoint]:
        """Process a list of GitHub issues sequentially with durable checkpoints."""
        self.store.start_run(run_id)
        self.logger.log("run_started", details={"issue_count": len(issues)})
        results: list[IssueCheckpoint] = []
        try:
            for issue in issues:
                results.append(self.process_issue(run_id, issue))
            self.store.finish_run(run_id, "completed")
            self.logger.log("run_finished", details={"processed": len(results)})
        except Exception as exc:
            self.store.finish_run(run_id, "interrupted")
            self.logger.log("run_interrupted", level="ERROR", details={"error": str(exc)})
            raise
        return results

    def resume_run(self, run_id: str) -> list[IssueCheckpoint]:
        """Recover and finish all incomplete issues from a previous interrupted run."""
        self.store.start_run(run_id)
        incomplete = self.store.list_incomplete_issues(run_id)
        self.logger.log("run_resumed", details={"incomplete_count": len(incomplete)})
        results: list[IssueCheckpoint] = []
        try:
            for cp in incomplete:
                issue = (
                    issue_from_dict(cp.issue_data)
                    if cp.issue_data is not None
                    else self.github.get_issue(cp.issue_number)
                )
                results.append(self.process_issue(run_id, issue))
            self.store.finish_run(run_id, "completed")
            self.logger.log("run_finished", details={"resumed_processed": len(results)})
        except Exception as exc:
            self.store.finish_run(run_id, "interrupted")
            self.logger.log("run_interrupted", level="ERROR", details={"error": str(exc)})
            raise
        return results
