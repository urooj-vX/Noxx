"""Python stage runner invoked by the Omega TypeScript workflow (`omega/src/workflow.ts`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

from noxx.config import load_config
from noxx.git_ops import (
    PushTransport,
    WorktreeStateError,
    acquire_issue_worktree,
    validate_active_worktree_path,
)
from noxx.github_client import (
    GhCliClient,
    IssueSource,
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
from noxx.omega_runtime import OmegaTerminalIssueError
from noxx.pipeline import apply_existing_pr_preflight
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
from noxx.roles.reproduce import ReproduceRole
from noxx.roles.triage import TriageRole
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxIsolationError, SandboxRunner
from noxx.sonarqube import SonarGateChecker, SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import RepairAgent, TirionCliRunner


def _ensure_checkpoint(
    store: CheckpointStore,
    run_id: str,
    issue_number: int,
    gh: IssueSource,
    cfg_path: Path,
    logger: RunLogger | None = None,
    *,
    preloaded_issue: GitHubIssue | None = None,
) -> tuple[IssueCheckpoint, GitHubIssue]:
    cfg = load_config(cfg_path)
    cp = store.load_checkpoint(run_id, issue_number)
    if cp is not None and cp.issue_data is not None:
        issue = issue_from_dict(cp.issue_data)
    elif preloaded_issue is not None:
        issue = preloaded_issue
    else:
        issue = gh.get_issue(issue_number)

    if cp is None:
        prior_cp = store.find_latest_checkpoint_for_issue(issue.number, exclude_run_id=run_id)
        acq = acquire_issue_worktree(
            cfg.paths.target_repo_dir,
            cfg.worktrees_dir,
            issue_number=issue.number,
            base_branch=cfg.github.base_branch,
            run_id=run_id,
            prior_stage=prior_cp.stage.value if prior_cp else "",
            prior_outcome=prior_cp.outcome.value if prior_cp and prior_cp.outcome else "",
        )
        cp = IssueCheckpoint(
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            issue_url=issue.url,
            stage=Stage.PENDING,
            worktree_path=str(acq.worktree_path),
            branch_name=acq.branch_name,
            baseline_commit=acq.baseline_commit,
            issue_data=issue_to_dict(issue),
        )
        store.save_checkpoint(cp)
        if logger is not None:
            if acq.action == "archived_and_created":
                logger.log(
                    "worktree_archived",
                    issue_number=issue.number,
                    details={
                        "archived_path": str(acq.archived_path) if acq.archived_path else "",
                        "reason": acq.archived_reason,
                        "previous_run_id": acq.previous_run_id,
                        "previous_dirty": acq.previous_dirty,
                    },
                )
            logger.log(
                "issue_queued",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
            logger.log(
                "issue_started",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
    else:
        changed = False
        is_fresh_pending = (
            cp.stage == Stage.PENDING
            and cp.triage is None
            and not cp.worktree_path
            and not cp.repair_attempts
            and not cp.error
        )
        if cp.issue_data is None:
            cp.issue_data = issue_to_dict(issue)
            if not cp.issue_title:
                cp.issue_title = issue.title
            if not cp.issue_url:
                cp.issue_url = issue.url
            changed = True
        if not cp.worktree_path:
            prior_cp = store.find_latest_checkpoint_for_issue(issue.number, exclude_run_id=run_id)
            acq = acquire_issue_worktree(
                cfg.paths.target_repo_dir,
                cfg.worktrees_dir,
                issue_number=issue.number,
                base_branch=cfg.github.base_branch,
                run_id=run_id,
                prior_stage=prior_cp.stage.value if prior_cp else "",
                prior_outcome=prior_cp.outcome.value if prior_cp and prior_cp.outcome else "",
            )
            cp.worktree_path = str(acq.worktree_path)
            cp.branch_name = acq.branch_name
            cp.baseline_commit = acq.baseline_commit
            changed = True
            if logger is not None and acq.action == "archived_and_created":
                logger.log(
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
                worktrees_dir=cfg.worktrees_dir,
                issue_number=issue.number,
                target_repo_dir=cfg.paths.target_repo_dir,
                run_id=run_id,
            )
        if changed:
            store.save_checkpoint(cp)
        if logger is not None and is_fresh_pending:
            logger.log(
                "issue_started",
                issue_number=issue.number,
                details={"title": issue.title, "url": issue.url},
            )
    return cp, issue


def execute_stage(
    *,
    stage: str,
    payload: dict[str, object],
    github: IssueSource | None = None,
    tirion: RepairAgent | None = None,
    sonar: SonarGateChecker | None = None,
    push_transport: PushTransport | None = None,
    publication_lock_wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
) -> dict[str, object]:
    """Execute one idempotent workflow stage using consistent `runId` and SQLite checkpoints."""
    if "issueNumber" not in payload or "configPath" not in payload or not payload.get("runId"):
        raise ValueError("Stage payload must include 'issueNumber', 'configPath', and non-empty 'runId'.")

    issue_number = int(payload["issueNumber"])  # type: ignore[arg-type]
    cfg_path = Path(str(payload["configPath"])).resolve()
    run_id = str(payload["runId"])

    cfg = load_config(cfg_path)
    store = CheckpointStore(cfg.state_db_path)
    logger = RunLogger(cfg.logs_dir, run_id)
    gh: IssueSource = github or GhCliClient(
        issue_repo=cfg.github.issue_repo,
        fork_repo=cfg.github.fork_repo,
        timeout_seconds=cfg.github.gh_timeout_seconds,
    )
    existing_cp = store.load_checkpoint(run_id, issue_number)
    if existing_cp is not None and existing_cp.stage == Stage.FAILED:
        raise OmegaTerminalIssueError(
            f"Issue #{issue_number} in run {run_id!r} is in terminal FAILED state "
            f"({existing_cp.failure_kind or 'execution_failure'}); refusing silent reprocessing."
        )
    if existing_cp is not None and existing_cp.stage == Stage.DONE and existing_cp.outcome is not None:
        if stage == "triage" and existing_cp.triage is not None:
            return dict(existing_cp.triage)
        if stage == "reproduce":
            return dict(existing_cp.reproducer) if existing_cp.reproducer is not None else {"baseline_failed": False, "skipped": True}
        if stage == "repair":
            return {"attempts": len(existing_cp.repair_attempts), "skipped": True}
        if stage == "verify":
            return existing_cp.to_dict()

    def _persist_stage_failure(
        *,
        failure_kind: str,
        exc: Exception,
        mark_terminal_failed: bool,
    ) -> None:
        latest = store.load_checkpoint(run_id, issue_number) or existing_cp or IssueCheckpoint(
            run_id=run_id,
            issue_number=issue_number,
            issue_title="",
            issue_url="",
            stage=Stage.PENDING,
        )
        latest.error = str(exc)
        latest.failure_kind = failure_kind
        if mark_terminal_failed:
            latest.stage = Stage.FAILED
        with contextlib.suppress(Exception):
            store.save_checkpoint(latest)
        with contextlib.suppress(Exception):
            logger.log(
                "stage_failed",
                issue_number=issue_number,
                role=stage,
                level="ERROR",
                details={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "failure_kind": failure_kind,
                    "terminal_failed": mark_terminal_failed,
                },
            )

    worker_id = f"stage-pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        sandbox = SandboxRunner.from_config(cfg)
        guard = ReproducerGuard(cfg.reproducers_dir)
        sonar_client: SonarGateChecker = sonar or SonarQubeClient(cfg.sonarqube, sandbox=sandbox)
        tirion_agent: RepairAgent = tirion or TirionCliRunner(
            cfg.tirion, sandbox=sandbox, tirion_home=cfg.tirion_home_dir
        )

        preloaded_issue: GitHubIssue | None = None
        if stage in ("triage", "reproduce", "repair") and (
            existing_cp is None
            or (
                existing_cp.stage == Stage.PENDING
                and existing_cp.triage is None
                and existing_cp.verification is None
            )
        ):
            preloaded_issue = (
                issue_from_dict(existing_cp.issue_data)
                if existing_cp is not None and existing_cp.issue_data is not None
                else gh.get_issue(issue_number)
            )
            preflight_cp = existing_cp or IssueCheckpoint(
                run_id=run_id,
                issue_number=preloaded_issue.number,
                issue_title=preloaded_issue.title,
                issue_url=preloaded_issue.url,
                stage=Stage.PENDING,
                issue_data=issue_to_dict(preloaded_issue),
            )
            with store.publication_lock(
                preloaded_issue.number,
                run_id=run_id,
                worker_id=worker_id,
                wait_seconds=publication_lock_wait_seconds,
            ):
                preflight_hit = apply_existing_pr_preflight(
                    preflight_cp,
                    github=gh,
                    base_branch=cfg.github.base_branch,
                    store=store,
                    logger=logger,
                    expected_fork_repo=cfg.github.fork_repo,
                    sonar=sonar_client,
                    sonarqube_config=cfg.sonarqube,
                )
            if preflight_hit:
                if preflight_cp.stage == Stage.FAILED:
                    raise OmegaTerminalIssueError(
                        preflight_cp.error or f"Manual review required for issue #{preloaded_issue.number}."
                    )
                return {
                    "actionable": False,
                    "existing_verified_pr": True,
                    "draft_pr_url": preflight_cp.draft_pr_url,
                }

        cp, issue = _ensure_checkpoint(
            store,
            run_id,
            issue_number,
            gh,
            cfg_path,
            logger=logger,
            preloaded_issue=preloaded_issue,
        )
        wt = Path(cp.worktree_path)

        if stage == "triage":
            if cp.triage is not None:
                return dict(cp.triage)
            logger.log("stage_started", issue_number=issue.number, role="triage", attempt=1)
            res = TriageRole().run(issue, wt)
            cp.triage = asdict(res)
            if not res.actionable:
                cp.outcome = Outcome.COULD_NOT_REPRODUCE
                cp.stage = Stage.DONE
            else:
                cp.stage = Stage.REPRODUCE
            cp.error = ""
            cp.failure_kind = ""
            store.save_checkpoint(cp)
            logger.log(
                "stage_completed",
                issue_number=issue.number,
                role="triage",
                attempt=1,
                details={"actionable": res.actionable},
            )
            return dict(cp.triage)

        if stage == "reproduce":
            if cp.reproducer is not None:
                return dict(cp.reproducer)
            if cp.triage is None:
                raise RuntimeError("Cannot run reproduce before triage.")
            triage = TriageResult(**cp.triage)
            if not triage.actionable:
                return {"baseline_failed": False, "skipped": True}
            logger.log("stage_started", issue_number=issue.number, role="reproduce", attempt=1)
            repro = ReproduceRole(
                guard=guard,
                sandbox=sandbox,
                verification_config=cfg.verification,
            ).run(issue, triage, worktree_dir=wt, baseline_commit=cp.baseline_commit)
            if repro is None or not repro.baseline_failed:
                if repro is not None:
                    cp.reproducer = asdict(repro)
                cp.outcome = Outcome.COULD_NOT_REPRODUCE
                cp.stage = Stage.DONE
                cp.error = ""
                cp.failure_kind = ""
                store.save_checkpoint(cp)
                logger.log(
                    "stage_completed",
                    issue_number=issue.number,
                    role="reproduce",
                    attempt=1,
                    details={"baseline_failed": False},
                )
                return {"baseline_failed": False}
            cp.reproducer = asdict(repro)
            cp.stage = Stage.REPAIR
            cp.error = ""
            cp.failure_kind = ""
            store.save_checkpoint(cp)
            logger.log(
                "stage_completed",
                issue_number=issue.number,
                role="reproduce",
                attempt=1,
                details={"baseline_failed": True, "method": repro.reproduction_method},
            )
            return dict(cp.reproducer)

        if stage == "repair":
            if cp.triage is None or cp.reproducer is None:
                raise RuntimeError("Cannot run repair before reproduce.")
            triage = TriageResult(**cp.triage)
            repro = ReproducerArtifact(**cp.reproducer)
            if not repro.baseline_failed:
                return {"attempts": len(cp.repair_attempts), "skipped": True}

            prior_records = [RepairAttemptRecord(**a) for a in cp.repair_attempts]
            already_green = any(
                r.reproducer_passed and r.existing_tests_passed and r.sonar_passed
                for r in prior_records
            )
            if (
                cp.verification is None
                and not already_green
                and len(prior_records) < cfg.tirion.max_repair_attempts
            ):
                logger.log("stage_started", issue_number=issue.number, role="repair", attempt=len(prior_records) + 1)

                def _on_attempt(rec: RepairAttemptRecord) -> None:
                    cp.repair_attempts.append(asdict(rec))
                    store.save_checkpoint(cp)

                RepairRole(
                    config=cfg,
                    tirion=tirion_agent,
                    guard=guard,
                    sandbox=sandbox,
                    sonar=sonar_client,
                    logger=logger,
                ).run(
                    issue,
                    triage,
                    repro,
                    worktree_dir=wt,
                    branch_name=cp.branch_name,
                    prior_attempts=prior_records,
                    on_attempt=_on_attempt,
                )
                cp.stage = Stage.VERIFY
                store.save_checkpoint(cp)
                logger.log(
                    "stage_completed",
                    issue_number=issue.number,
                    role="repair",
                    attempt=len(cp.repair_attempts),
                )
            return {"attempts": len(cp.repair_attempts)}

        if stage == "verify":
            if cp.stage == Stage.DONE and cp.outcome is not None:
                return cp.to_dict()
            if cp.reproducer is None:
                raise RuntimeError("Cannot run verify before reproduce.")
            repro = ReproducerArtifact(**cp.reproducer)

            if cp.verification is None:
                logger.log("stage_started", issue_number=issue.number, role="verify", attempt=1)
                latest_attempt = (
                    RepairAttemptRecord(**cp.repair_attempts[-1]) if cp.repair_attempts else None
                )
                verify_res = VerifyRole(
                    config=cfg,
                    guard=guard,
                    sandbox=sandbox,
                    sonar=sonar_client,
                ).run(
                    repro,
                    worktree_dir=wt,
                    branch_name=cp.branch_name,
                    latest_attempt=latest_attempt,
                    issue_number=issue.number,
                )
                cp.verification = asdict(verify_res)
                if verify_res.verified:
                    manifest = build_manifest_from_verification(
                        issue_number=issue.number,
                        repo=cfg.github.fork_repo,
                        baseline_commit=cp.baseline_commit,
                        reproducer_sha256=repro.sha256,
                        verify_res=verify_res,
                        sonarqube_config=cfg.sonarqube,
                    )
                    cp.verification_manifest = manifest.to_dict()
                    verify_res.verification_manifest_hash = manifest.manifest_sha256
                    cp.verification = asdict(verify_res)
                store.save_checkpoint(cp)
                logger.log(
                    "stage_completed",
                    issue_number=issue.number,
                    role="verify",
                    attempt=1,
                    details={"verified": verify_res.verified},
                )
            else:
                verify_res = VerificationResult(**cp.verification)

            if verify_res.verified:
                try:
                    cp.draft_pr_url = publish_verified_change(
                        PublicationRequest(
                            store=store,
                            run_id=run_id,
                            issue=issue,
                            cp=cp,
                            worktree_dir=wt,
                            guard=guard,
                            github=gh,
                            config=cfg,
                            logger=logger,
                            worker_id=worker_id,
                            transport=push_transport,
                            lock_wait_seconds=publication_lock_wait_seconds,
                        )
                    )
                except PublicationIntegrityError as exc:
                    invalidate_verification(store, cp, exc, logger=logger)
                    raise OmegaTerminalIssueError(
                        f"Publication integrity violation for issue #{issue.number}; verification invalidated: {exc}"
                    ) from exc
                except ManualReviewRequiredError as exc:
                    # Unprovable remote PR state (N3): terminal, never a "fixed" outcome.
                    cp.outcome = Outcome.REPRODUCED_ONLY
                    store.save_checkpoint(cp)
                    _persist_stage_failure(
                        failure_kind="manual_review_required",
                        exc=exc,
                        mark_terminal_failed=True,
                    )
                    raise OmegaTerminalIssueError(
                        f"Manual review required for issue #{issue.number}: {exc}"
                    ) from exc
                cp.outcome = Outcome.REPRODUCED_AND_FIXED
                cp.failure_kind = ""
            else:
                cp.outcome = Outcome.REPRODUCED_ONLY
                cp.failure_kind = "verification_failure"

            cp.stage = Stage.DONE
            store.save_checkpoint(cp)
            return cp.to_dict()

        raise ValueError(f"Unsupported stage: {stage!r}")
    except SandboxIsolationError as exc:
        _persist_stage_failure(
            failure_kind="fatal_sandbox_error",
            exc=exc,
            mark_terminal_failed=False,
        )
        raise
    except WorktreeStateError as exc:
        _persist_stage_failure(
            failure_kind="worktree_state_error",
            exc=exc,
            mark_terminal_failed=True,
        )
        raise
    except OmegaTerminalIssueError:
        raise
    except (PublicationLockError, PublicationTransientError) as exc:
        # Resumable: never terminal, never a generic retryable stage error that Omega would promote.
        _persist_stage_failure(
            failure_kind=(
                "publication_lock_contention"
                if isinstance(exc, PublicationLockError)
                else "publication_pending_reconciliation"
            ),
            exc=exc,
            mark_terminal_failed=False,
        )
        raise
    except sqlite3.Error:
        raise
    except Exception as exc:
        # Preserve retryable stage status so Omega toolStep retries (e.g. triage/reproduce maxAttempts=2)
        # can re-run without hitting a premature Stage.FAILED lock; omega_runtime promotes if retries exhaust.
        _persist_stage_failure(
            failure_kind="stage_retryable_error",
            exc=exc,
            mark_terminal_failed=False,
        )
        raise


_STAGE_PROTOCOL_PREFIX = "__NOXX_STAGE_ERROR_V1__="


def _emit_stage_error_record(
    *,
    exit_code: int,
    exc: Exception,
    failure_kind: str,
    protocol_token: str,
) -> None:
    record: dict[str, object] = {
        "exit_code": exit_code,
        "error_type": type(exc).__name__,
        "failure_kind": failure_kind,
        "message": str(exc),
    }
    if protocol_token:
        record["token"] = protocol_token
    print(f"{_STAGE_PROTOCOL_PREFIX}{json.dumps(record, sort_keys=True)}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute one Noxx stage for Omega.")
    parser.add_argument(
        "--stage",
        required=True,
        choices=["triage", "reproduce", "repair", "verify"],
    )
    args = parser.parse_args(argv)

    protocol_token = os.environ.pop("NOXX_STAGE_PROTOCOL_TOKEN", "")
    payload = json.loads(sys.stdin.read() or "{}")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = execute_stage(stage=args.stage, payload=payload)
    except SandboxIsolationError as exc:
        _emit_stage_error_record(
            exit_code=2,
            exc=exc,
            failure_kind="fatal_sandbox_error",
            protocol_token=protocol_token,
        )
        return 2
    except WorktreeStateError as exc:
        _emit_stage_error_record(
            exit_code=3,
            exc=exc,
            failure_kind="worktree_state_error",
            protocol_token=protocol_token,
        )
        return 3
    except OmegaTerminalIssueError as exc:
        _emit_stage_error_record(
            exit_code=4,
            exc=exc,
            failure_kind="execution_failure",
            protocol_token=protocol_token,
        )
        return 4
    except Exception as exc:  # noqa: BLE001
        _emit_stage_error_record(
            exit_code=1,
            exc=exc,
            failure_kind="stage_retryable_error",
            protocol_token=protocol_token,
        )
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
