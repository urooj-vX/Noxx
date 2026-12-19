"""Python stage runner invoked by the Omega TypeScript workflow (`omega/src/workflow.ts`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from noxx.config import load_config
from noxx.git_ops import (
    commit_and_push_branch,
    committed_diff_summary,
    diff_summary,
    has_working_tree_changes,
    prepare_issue_worktree,
)
from noxx.github_client import GhCliClient, IssueSource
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
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.repair import RepairRole
from noxx.roles.reproduce import ReproduceRole
from noxx.roles.triage import TriageRole
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker, SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import RepairAgent, TirionCliRunner


def _ensure_checkpoint(
    store: CheckpointStore,
    run_id: str,
    issue_number: int,
    gh: IssueSource,
    cfg_path: Path,
) -> tuple[IssueCheckpoint, GitHubIssue]:
    cfg = load_config(cfg_path)
    cp = store.load_checkpoint(run_id, issue_number)
    if cp is not None and cp.issue_data is not None:
        issue = issue_from_dict(cp.issue_data)
    else:
        issue = gh.get_issue(issue_number)

    if cp is None:
        wt, branch, base_sha = prepare_issue_worktree(
            cfg.paths.target_repo_dir,
            cfg.worktrees_dir,
            issue_number=issue.number,
            base_branch=cfg.github.base_branch,
        )
        cp = IssueCheckpoint(
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            issue_url=issue.url,
            stage=Stage.PENDING,
            worktree_path=str(wt),
            branch_name=branch,
            baseline_commit=base_sha,
            issue_data=issue_to_dict(issue),
        )
        store.save_checkpoint(cp)
    else:
        changed = False
        if cp.issue_data is None:
            cp.issue_data = issue_to_dict(issue)
            if not cp.issue_title:
                cp.issue_title = issue.title
            if not cp.issue_url:
                cp.issue_url = issue.url
            changed = True
        if not cp.worktree_path:
            wt, branch, base_sha = prepare_issue_worktree(
                cfg.paths.target_repo_dir,
                cfg.worktrees_dir,
                issue_number=issue.number,
                base_branch=cfg.github.base_branch,
            )
            cp.worktree_path = str(wt)
            cp.branch_name = branch
            cp.baseline_commit = base_sha
            changed = True
        if changed:
            store.save_checkpoint(cp)
    return cp, issue


def execute_stage(
    *,
    stage: str,
    payload: dict[str, object],
    github: IssueSource | None = None,
    tirion: RepairAgent | None = None,
    sonar: SonarGateChecker | None = None,
    push_branch: Callable[[Path, str, str], str] | None = None,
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
    )
    existing_cp = store.load_checkpoint(run_id, issue_number)
    if stage == "verify" and existing_cp is not None and existing_cp.stage == Stage.DONE and existing_cp.outcome is not None:
        return existing_cp.to_dict()

    cp, issue = _ensure_checkpoint(store, run_id, issue_number, gh, cfg_path)
    wt = Path(cp.worktree_path)

    sandbox = SandboxRunner(
        cfg.sandbox_home_dir,
        require_os_sandbox=cfg.sandbox.require_os_sandbox,
        allow_network=cfg.sandbox.allow_network,
        sandbox_exec_binary=cfg.sandbox.sandbox_exec_binary,
        tirion_home=cfg.tirion_home_dir,
        denied_read_paths=[
            cfg.state_db_path,
            cfg.logs_dir,
            cfg.paths.runtime_dir / "git_meta",
            cfg.paths.target_repo_dir,
            cfg_path.parent / ".env",
            *([cfg.github.ssh_key_path] if cfg.github.ssh_key_path else []),
        ],
    )
    guard = ReproducerGuard(cfg.reproducers_dir)
    sonar_client: SonarGateChecker = sonar or SonarQubeClient(cfg.sonarqube, sandbox=sandbox)
    tirion_agent: RepairAgent = tirion or TirionCliRunner(
        cfg.tirion, sandbox=sandbox, tirion_home=cfg.tirion_home_dir
    )

    if stage == "triage":
        if cp.triage is not None:
            return dict(cp.triage)
        res = TriageRole().run(issue, wt)
        cp.triage = asdict(res)
        if not res.actionable:
            cp.outcome = Outcome.COULD_NOT_REPRODUCE
            cp.stage = Stage.DONE
        else:
            cp.stage = Stage.REPRODUCE
        store.save_checkpoint(cp)
        return dict(cp.triage)

    if stage == "reproduce":
        if cp.reproducer is not None:
            return dict(cp.reproducer)
        if cp.triage is None:
            raise RuntimeError("Cannot run reproduce before triage.")
        triage = TriageResult(**cp.triage)
        if not triage.actionable:
            return {"baseline_failed": False, "skipped": True}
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
            store.save_checkpoint(cp)
            return {"baseline_failed": False}
        cp.reproducer = asdict(repro)
        cp.stage = Stage.REPAIR
        store.save_checkpoint(cp)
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
        return {"attempts": len(cp.repair_attempts)}

    if stage == "verify":
        if cp.stage == Stage.DONE and cp.outcome is not None:
            return cp.to_dict()
        if cp.reproducer is None:
            raise RuntimeError("Cannot run verify before reproduce.")
        repro = ReproducerArtifact(**cp.reproducer)

        if cp.verification is None:
            verify_res = VerifyRole(
                config=cfg,
                guard=guard,
                sandbox=sandbox,
                sonar=sonar_client,
            ).run(repro, worktree_dir=wt, branch_name=cp.branch_name)
            cp.verification = asdict(verify_res)
            store.save_checkpoint(cp)
        else:
            verify_res = VerificationResult(**cp.verification)

        if verify_res.verified:
            existing = store.get_journal(run_id, issue.number, "create_draft_pr")
            if existing is not None:
                cp.draft_pr_url = str(existing.get("draft_pr_url", ""))
            else:
                existing_pr = gh.find_existing_pr(
                    head_branch=cp.branch_name,
                    base_branch=cfg.github.base_branch,
                )
                if existing_pr:
                    cp.draft_pr_url = existing_pr
                    store.record_journal(
                        run_id,
                        issue.number,
                        "create_draft_pr",
                        {"draft_pr_url": existing_pr, "recovered_existing": True},
                    )
                else:
                    commit_msg = f"fix: address issue #{issue.number} ({issue.title[:60]})"
                    if push_branch is not None:
                        commit_sha = push_branch(wt, cp.branch_name, commit_msg)
                    else:
                        commit_sha = commit_and_push_branch(
                            wt,
                            branch_name=cp.branch_name,
                            commit_message=commit_msg,
                            target_repo_dir=cfg.paths.target_repo_dir,
                            expected_fork_repo=cfg.github.fork_repo,
                            ssh_key_path=cfg.github.ssh_key_path,
                        )
                    stats = (
                        diff_summary(wt)
                        if has_working_tree_changes(wt)
                        else committed_diff_summary(wt)
                    )
                    pr_url = gh.create_draft_pr(
                        head_branch=cp.branch_name,
                        base_branch=cfg.github.base_branch,
                        title=f"[Noxx Draft] Fix #{issue.number}: {issue.title}",
                        body=(
                            f"Automated Night Shift draft PR for #{issue.number}.\n\n"
                            f"Commit: `{commit_sha}`\n{stats}\n"
                        ),
                    )
                    cp.draft_pr_url = pr_url
                    store.record_journal(
                        run_id,
                        issue.number,
                        "create_draft_pr",
                        {"draft_pr_url": pr_url, "commit_sha": commit_sha},
                    )
            cp.outcome = Outcome.REPRODUCED_AND_FIXED
        else:
            cp.outcome = Outcome.REPRODUCED_ONLY

        cp.stage = Stage.DONE
        store.save_checkpoint(cp)
        return cp.to_dict()

    raise ValueError(f"Unsupported stage: {stage!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute one Noxx stage for Omega.")
    parser.add_argument(
        "--stage",
        required=True,
        choices=["triage", "reproduce", "repair", "verify"],
    )
    args = parser.parse_args(argv)

    payload = json.loads(sys.stdin.read() or "{}")
    with contextlib.redirect_stdout(sys.stderr):
        result = execute_stage(stage=args.stage, payload=payload)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
