"""Single crash-safe publication state machine shared by `pipeline` and `stage_cli`.

Every publication (direct pipeline or Omega stage) runs exactly this sequence while holding the
per-issue publication lease:

1. Idempotency: an existing `create_draft_pr` journal or open PR short-circuits (no new side effects).
2. Load the persisted VerificationManifest; validate integrity, identity bindings, and that the
   mutable checkpoint verification still agrees with it (`verification_manifest_hash`, fingerprints,
   Sonar IDs, reproducer, baseline).
3. Consume publication journals (`commit_created`, `push_confirmed`,
   `publication_failed_needs_reconciliation`): each must reference this manifest and agree on the commit.
4. Local state:
   * HEAD == baseline  -> revalidate the dirty worktree against the manifest, then commit exactly once.
   * HEAD != baseline  -> crash recovery: the existing commit must have the baseline as sole parent,
     the verified diff fingerprint, a clean tree, the Noxx commit message, an intact reproducer, and
     agree with every journal. Nothing is ever re-committed or amended.
5. Remote: push only when the branch is absent; accept "already at our SHA" without re-pushing; any
   other SHA (or a branch that vanished after a confirmed push) is a RemoteStateConflictError. The
   authoritative remote SHA is always confirmed after pushing.
6. Create the draft PR with a body and journal derived from the validated manifest.

Integrity violations raise PublicationIntegrityError (terminal; callers invalidate verification).
Network failures raise PublicationTransientError after recording a reconciliation journal (resumable).
Lease loss/contention raises PublicationLockError (resumable).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from noxx.config import NoxxConfig
from noxx.git_ops import (
    GitPushTransport,
    PushTransport,
    assert_changed_symlinks_safe,
    commit_verified_changes,
    committed_diff_summary,
    head_commit,
    push_and_confirm,
)
from noxx.github_client import _issue_branch_matches, _pr_references_issue, build_draft_pr_journal_payload
from noxx.logging_utils import RunLogger
from noxx.models import ExistingPullRequest, GitHubIssue, IssueCheckpoint, VerificationResult
from noxx.publication import (
    VerificationManifest,
    expected_commit_message,
    load_validated_manifest,
    revalidate_worktree_against_manifest,
    validate_commit_against_manifest,
)
from noxx.publication_errors import (
    ManualReviewRequiredError,
    PublicationIntegrityError,
    PublicationTransientError,
    RemoteStateConflictError,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.state import CheckpointStore, PublicationLease
from noxx.test_integrity import classify_protected_changes

JOURNAL_COMMIT_CREATED = "commit_created"
JOURNAL_PUSH_CONFIRMED = "push_confirmed"
JOURNAL_PUBLICATION_FAILED = "publication_failed_needs_reconciliation"
JOURNAL_ORPHAN_LOCAL_COMMIT = "orphan_local_commit"
JOURNAL_DRAFT_PR = "create_draft_pr"

DEFAULT_LOCK_WAIT_SECONDS = 30.0


@dataclass
class PublicationRequest:
    store: CheckpointStore
    run_id: str
    issue: GitHubIssue
    cp: IssueCheckpoint
    worktree_dir: Path
    guard: ReproducerGuard
    github: Any
    config: NoxxConfig
    logger: RunLogger
    worker_id: str
    transport: PushTransport | None = None
    lock_wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS


def _journal_commit(
    journal: dict[str, Any] | None,
    *,
    name: str,
    manifest: VerificationManifest,
    branch_name: str,
) -> str:
    """Validate a publication journal's binding to this manifest/branch; return its commit SHA ("" if none)."""
    if journal is None:
        return ""
    j_manifest = str(journal.get("manifest_sha256", "")).strip().lower()
    if j_manifest != manifest.manifest_sha256:
        raise PublicationIntegrityError(
            f"Journal {name!r} references manifest {j_manifest[:12] or '<none>'} != verified "
            f"{manifest.manifest_sha256[:12]}; refusing to resume publication."
        )
    j_branch = str(journal.get("branch_name", "")).strip()
    if j_branch and j_branch != branch_name:
        raise PublicationIntegrityError(
            f"Journal {name!r} branch {j_branch!r} contradicts checkpoint branch {branch_name!r}."
        )
    return str(journal.get("commit_sha", "") or "").strip().lower()


def build_manifest_from_verification(
    *,
    issue_number: int,
    repo: str,
    baseline_commit: str,
    reproducer_sha256: str,
    verify_res: VerificationResult,
    sonarqube_config: Any,
) -> VerificationManifest:
    """Build the immutable manifest from a freshly verified result (shared by pipeline and stage_cli).

    `verified_worktree_head` is the HEAD VerifyRole actually observed; it is never defaulted to the
    baseline, so a verification that did not record its HEAD fails manifest validation.
    """
    from noxx.publication import build_verification_manifest

    return build_verification_manifest(
        issue_number=issue_number,
        repo=repo,
        baseline_commit=baseline_commit,
        verified_worktree_head=verify_res.post_patch_commit,
        reproducer_sha256=reproducer_sha256,
        diff_fingerprint=verify_res.diff_fingerprint,
        changed_files=verify_res.changed_files,
        relevant_test_fingerprint=verify_res.relevant_test_fingerprint,
        full_suite_test_fingerprint=verify_res.full_suite_test_fingerprint,
        sonar_project_key=verify_res.sonar_project_key or sonarqube_config.project_key,
        sonar_server_url=verify_res.sonar_server_url or sonarqube_config.host_url,
        sonar_ce_task_id=verify_res.sonar_ce_task_id,
        sonar_analysis_id=verify_res.sonar_analysis_id,
        sonar_status=verify_res.sonar_status,
        sonar_revision=verify_res.sonar_revision,
    )


def invalidate_verification(
    store: CheckpointStore,
    cp: IssueCheckpoint,
    exc: BaseException,
    *,
    logger: RunLogger | None = None,
) -> None:
    """Terminally invalidate a verified result after any publication-integrity violation."""
    from noxx.models import Stage

    cp.verification = None
    cp.verification_manifest = None
    cp.error = str(exc)
    cp.failure_kind = "verification_invalidated"
    cp.stage = Stage.FAILED
    store.save_checkpoint(cp)
    if logger is not None:
        logger.log(
            "verification_invalidated",
            issue_number=cp.issue_number,
            role="verify",
            level="ERROR",
            details={"error": str(exc), "error_type": type(exc).__name__},
        )


def build_manifest_evidence(manifest: VerificationManifest) -> dict[str, str]:
    """Provenance fields for PR body/journal, sourced exclusively from the validated manifest."""
    return {
        "diff_fingerprint": manifest.diff_fingerprint,
        "sonar_analysis_id": manifest.sonar_analysis_id,
        "sonar_ce_task_id": manifest.sonar_ce_task_id,
        "sonar_project_key": manifest.sonar_project_key,
        "sonar_server_url": manifest.sonar_server_url,
        "sonar_status": manifest.sonar_status,
    }


def publish_verified_change(req: PublicationRequest) -> str:
    """Publish a verified change exactly once, crash-safely, under the per-issue publication lease."""
    with req.store.publication_lock(
        req.issue.number,
        run_id=req.run_id,
        worker_id=req.worker_id,
        wait_seconds=req.lock_wait_seconds,
    ) as lease:
        return _publish_locked(req, lease)


def _publish_locked(req: PublicationRequest, lease: PublicationLease) -> str:
    store, run_id, issue, cp = req.store, req.run_id, req.issue, req.cp
    cfg = req.config

    manifest = load_validated_manifest(
        cp.verification_manifest,
        verification=cp.verification,
        reproducer=cp.reproducer,
        baseline_commit=cp.baseline_commit,
        expected_issue_number=issue.number,
        expected_repo=cfg.github.fork_repo,
        expected_sonar_project=cfg.sonarqube.project_key,
        expected_sonar_server=cfg.sonarqube.host_url,
    )
    push_j_initial = store.get_journal(run_id, issue.number, JOURNAL_PUSH_CONFIRMED)
    pushed_commit = _journal_commit(
        push_j_initial, name=JOURNAL_PUSH_CONFIRMED, manifest=manifest, branch_name=cp.branch_name
    ) if push_j_initial is not None else ""

    existing_journal = store.get_journal(run_id, issue.number, JOURNAL_DRAFT_PR)
    if existing_journal is not None:
        # A recorded PR is trusted only if it is bound to THIS manifest and the confirmed push (N3/N6).
        j_manifest = str(existing_journal.get("manifest_sha256", "") or "").lower()
        j_commit = str(existing_journal.get("commit_sha", "") or "").lower()
        if j_manifest != manifest.manifest_sha256 or not pushed_commit or j_commit != pushed_commit:
            raise ManualReviewRequiredError(
                f"Recorded draft PR journal for issue #{issue.number} is not bound to the current "
                "verification manifest and confirmed push; manual review required."
            )
        return str(existing_journal.get("draft_pr_url", ""))

    # Never push into, or adopt, an open PR that this run cannot prove it created (N3).
    candidates = _open_issue_prs(req.github, issue_number=issue.number, branch=cp.branch_name, base=cfg.github.base_branch)
    if candidates and not pushed_commit:
        raise ManualReviewRequiredError(
            f"Open PR(s) {[c.url or c.number for c in candidates][:5]} already exist for issue #{issue.number} "
            "but this run has no confirmed push; refusing to adopt or push over them (manual review)."
        )

    repro_raw = str((cp.reproducer or {}).get("path", "") or "")
    if not repro_raw:
        raise PublicationIntegrityError(f"Missing reproducer path for issue #{issue.number}; refusing publication.")
    repro_path = Path(repro_raw)
    branch = cp.branch_name
    commit_msg = expected_commit_message(issue.number, issue.title)

    commit_j = store.get_journal(run_id, issue.number, JOURNAL_COMMIT_CREATED)
    push_j = store.get_journal(run_id, issue.number, JOURNAL_PUSH_CONFIRMED)
    fail_j = store.get_journal(run_id, issue.number, JOURNAL_PUBLICATION_FAILED)
    journal_commits = {
        name: sha
        for name, sha in (
            (JOURNAL_COMMIT_CREATED, _journal_commit(commit_j, name=JOURNAL_COMMIT_CREATED, manifest=manifest, branch_name=branch)),
            (JOURNAL_PUSH_CONFIRMED, _journal_commit(push_j, name=JOURNAL_PUSH_CONFIRMED, manifest=manifest, branch_name=branch)),
            (JOURNAL_PUBLICATION_FAILED, _journal_commit(fail_j, name=JOURNAL_PUBLICATION_FAILED, manifest=manifest, branch_name=branch)),
        )
        if sha
    }
    if len(set(journal_commits.values())) > 1:
        raise PublicationIntegrityError(f"Publication journals disagree on the commit SHA: {journal_commits}.")
    if push_j is not None and not journal_commits.get(JOURNAL_PUSH_CONFIRMED):
        raise PublicationIntegrityError("push_confirmed journal lacks a commit_sha; refusing to resume.")

    def _pre_commit() -> None:
        # Defence in depth (N2): never commit a change to an existing protected test/runner file,
        # whatever the stored verification claims.
        protected = classify_protected_changes(
            req.worktree_dir,
            baseline_commit=manifest.baseline_commit,
            changed_files=list(manifest.changed_files),
            globs=cfg.verification.protected_test_globs,
        )
        if protected.violates:
            raise PublicationIntegrityError(
                f"Refusing to publish changes to existing protected test/runner files {protected.modified[:8]}."
            )
        # 12.2.12 (R7): never publish a link whose content the verification did not bind.
        assert_changed_symlinks_safe(req.worktree_dir, list(manifest.changed_files))
        ok_wt, err_wt = revalidate_worktree_against_manifest(
            manifest,
            worktree_dir=req.worktree_dir,
            guard=req.guard,
            reproducer_path=repro_path,
            expected_issue_number=issue.number,
            expected_repo=cfg.github.fork_repo,
            expected_baseline_commit=cp.baseline_commit,
            expected_sonar_project=cfg.sonarqube.project_key,
            expected_sonar_server=cfg.sonarqube.host_url,
        )
        if not ok_wt:
            raise PublicationIntegrityError(
                f"Pre-commit manifest revalidation failed for issue #{issue.number}: {err_wt}"
            )

    def _validate_commit(sha: str, *, candidate: bool = False) -> None:
        ok_c, err_c = validate_commit_against_manifest(
            manifest,
            worktree_dir=req.worktree_dir,
            commit_sha=sha,
            guard=req.guard,
            reproducer_path=repro_path,
            expected_message=commit_msg,
            candidate=candidate,
        )
        if not ok_c:
            raise PublicationIntegrityError(
                f"Commit manifest validation failed for issue #{issue.number}: {err_c}"
            )

    local_head = head_commit(req.worktree_dir).strip().lower()
    orphan_j = store.get_journal(run_id, issue.number, JOURNAL_ORPHAN_LOCAL_COMMIT)
    if orphan_j is not None:
        raise ManualReviewRequiredError(
            f"ORPHAN_LOCAL_COMMIT {str(orphan_j.get('commit_sha', ''))[:12]} was recorded for issue "
            f"#{issue.number}; publication stays blocked until an operator resolves it."
        )
    if local_head == manifest.baseline_commit:
        if journal_commits:
            raise PublicationIntegrityError(
                "Journals record a publication commit but the worktree HEAD is back at the baseline; "
                "the worktree was reset or replaced after commit."
            )
        lease.ensure_held(phase="commit")
        commit_sha = commit_verified_changes(
            req.worktree_dir,
            commit_message=commit_msg,
            target_repo_dir=cfg.paths.target_repo_dir,
            expected_baseline_commit=manifest.baseline_commit,
            expected_diff_fingerprint=manifest.diff_fingerprint,
            expected_changed_files=list(manifest.changed_files),
            pre_commit_check=_pre_commit,
            post_commit_check=lambda sha: _validate_commit(sha, candidate=True),
        )
        _validate_commit(commit_sha)
        store.record_journal(
            run_id,
            issue.number,
            JOURNAL_COMMIT_CREATED,
            {
                "issue_number": issue.number,
                "branch_name": branch,
                "commit_sha": commit_sha,
                "parent_sha": manifest.baseline_commit,
                "manifest_sha256": manifest.manifest_sha256,
                "recovered": False,
            },
        )
    else:
        commit_sha = local_head
        try:
            _validate_commit(commit_sha)
        except PublicationIntegrityError as exc:
            if not journal_commits:
                # U5 (F13): HEAD moved to a commit that no journal records and that fails validation.
                # It is never pushed, reset or adopted; an operator must decide. U4: the finding is
                # journalled durably first, so a resumed run sees it without re-deriving it.
                store.record_journal(
                    run_id,
                    issue.number,
                    JOURNAL_ORPHAN_LOCAL_COMMIT,
                    {
                        "issue_number": issue.number,
                        "branch_name": branch,
                        "commit_sha": commit_sha,
                        "baseline_commit": manifest.baseline_commit,
                        "manifest_sha256": manifest.manifest_sha256,
                        "reason": str(exc)[:500],
                    },
                )
                raise ManualReviewRequiredError(
                    f"ORPHAN_LOCAL_COMMIT: worktree HEAD {commit_sha[:12]} for issue #{issue.number} is an "
                    f"unjournaled local commit that fails validation ({exc}); manual review required."
                ) from exc
            raise
        expected = next(iter(journal_commits.values()), "")
        if expected and expected != commit_sha:
            raise PublicationIntegrityError(
                f"Worktree HEAD {commit_sha[:12]} contradicts journaled publication commit {expected[:12]}."
            )
        if commit_j is None:
            store.record_journal(
                run_id,
                issue.number,
                JOURNAL_COMMIT_CREATED,
                {
                    "issue_number": issue.number,
                    "branch_name": branch,
                    "commit_sha": commit_sha,
                    "parent_sha": manifest.baseline_commit,
                    "manifest_sha256": manifest.manifest_sha256,
                    "recovered": True,
                },
            )
        req.logger.log(
            "publication_commit_recovered",
            issue_number=issue.number,
            role="verify",
            details={"commit_sha": commit_sha, "journals": sorted(journal_commits)},
        )

    transport = req.transport or GitPushTransport(
        target_repo_dir=cfg.paths.target_repo_dir,
        expected_fork_repo=cfg.github.fork_repo,
        ssh_key_path=cfg.github.ssh_key_path,
    )
    lease.ensure_held(phase="push")
    try:
        push_action = push_and_confirm(
            transport,
            req.worktree_dir,
            branch_name=branch,
            commit_sha=commit_sha,
            allow_missing_remote=push_j is None,
        )
    except PublicationTransientError as exc:
        prior_attempts = int((fail_j or {}).get("attempts", 0) or 0)
        store.record_journal(
            run_id,
            issue.number,
            JOURNAL_PUBLICATION_FAILED,
            {
                "issue_number": issue.number,
                "branch_name": branch,
                "commit_sha": commit_sha,
                "manifest_sha256": manifest.manifest_sha256,
                "error": str(exc),
                "attempts": prior_attempts + 1,
            },
        )
        raise
    if push_j is None:
        store.record_journal(
            run_id,
            issue.number,
            JOURNAL_PUSH_CONFIRMED,
            {
                "issue_number": issue.number,
                "branch_name": branch,
                "commit_sha": commit_sha,
                "manifest_sha256": manifest.manifest_sha256,
                "action": push_action,
            },
        )

    # Final local re-check immediately before the outward-facing PR side effect.
    _validate_commit(commit_sha)
    gh_budget = float(getattr(cfg.github, "gh_timeout_seconds", 120) or 120)
    # Two bounded gh calls follow (listing pages + create); never start them without enough
    # absolute lease hold left to finish (12.2.12, R6).
    lease.ensure_held(min_remaining_seconds=gh_budget * 2 + 5, phase="pr_lookup")

    candidates = _open_issue_prs(req.github, issue_number=issue.number, branch=branch, base=cfg.github.base_branch)
    if candidates:
        adopted = _provably_ours(
            candidates,
            fork_repo=cfg.github.fork_repo,
            branch=branch,
            base=cfg.github.base_branch,
            commit_sha=commit_sha,
            manifest_sha256=manifest.manifest_sha256,
            push_journaled=bool(pushed_commit) and pushed_commit == commit_sha,
        )
        if adopted is None:
            raise ManualReviewRequiredError(
                f"Open PR(s) {[c.url or c.number for c in candidates][:5]} for issue #{issue.number} are not "
                "provably this run's verified publication (repository, branch, base, head SHA, manifest "
                "and commit must all match); manual review required."
            )
        journal_payload = build_draft_pr_journal_payload(
            issue_number=issue.number,
            repo=manifest.repo,
            head_branch=branch,
            base_branch=cfg.github.base_branch,
            pr_url=adopted.url,
            commit_sha=commit_sha,
            baseline_commit=manifest.baseline_commit,
            reproducer_sha256=manifest.reproducer_sha256,
            verify_res=build_manifest_evidence(manifest),
            project_key=manifest.sonar_project_key,
            server_url=manifest.sonar_server_url,
        )
        journal_payload["manifest_sha256"] = manifest.manifest_sha256
        journal_payload["recovered_existing"] = True
        store.record_journal(run_id, issue.number, JOURNAL_DRAFT_PR, journal_payload)
        req.logger.log(
            "draft_pr_reused",
            issue_number=issue.number,
            role="verify",
            details={"draft_pr_url": adopted.url, "commit_sha": commit_sha},
        )
        return adopted.url

    from noxx.report import build_draft_pr_body

    verify_res = VerificationResult(**(cp.verification or {}))
    pr_body = build_draft_pr_body(
        issue,
        cp,
        verify_res,
        commit_sha=commit_sha,
        diff_stat=committed_diff_summary(req.worktree_dir, commit=commit_sha),
        project_key=manifest.sonar_project_key,
        server_url=manifest.sonar_server_url,
        manifest=manifest,
    )
    lease.ensure_held(min_remaining_seconds=gh_budget + 5, phase="pr_create")
    pr_url = req.github.create_draft_pr(
        head_branch=branch,
        base_branch=cfg.github.base_branch,
        title=f"[Noxx Draft] Fix #{issue.number}: {issue.title}",
        body=pr_body,
    )
    journal_payload = build_draft_pr_journal_payload(
        issue_number=issue.number,
        repo=manifest.repo,
        head_branch=branch,
        base_branch=cfg.github.base_branch,
        pr_url=pr_url,
        commit_sha=commit_sha,
        baseline_commit=manifest.baseline_commit,
        reproducer_sha256=manifest.reproducer_sha256,
        verify_res=build_manifest_evidence(manifest),
        project_key=manifest.sonar_project_key,
        server_url=manifest.sonar_server_url,
    )
    journal_payload["manifest_sha256"] = manifest.manifest_sha256
    store.record_journal(run_id, issue.number, JOURNAL_DRAFT_PR, journal_payload)
    req.logger.log(
        "draft_pr_created",
        issue_number=issue.number,
        role="verify",
        details={"draft_pr_url": pr_url, "commit_sha": commit_sha, "push": push_action},
    )
    return pr_url


def _open_issue_prs(github: Any, *, issue_number: int, branch: str, base: str) -> list[ExistingPullRequest]:
    """Every OPEN PR that could represent this issue's publication (exact branch or issue match).

    A client that can only answer "is there a PR URL for this branch" yields an unprovable
    placeholder candidate (no head SHA / body), which can never be adopted.
    """
    found: dict[str, ExistingPullRequest] = {}
    if hasattr(github, "find_prs_for_issue"):
        for pr in github.find_prs_for_issue(issue_number=issue_number, base_branch=base):
            if str(pr.state).upper() != "OPEN":
                continue
            # Filter here too; never rely on the client having filtered by issue.
            if pr.head_branch == branch or _issue_branch_matches(pr.head_branch, issue_number) or _pr_references_issue(
                pr, issue_number
            ):
                found[pr.url or f"#{pr.number}"] = pr
    exact = github.find_existing_pr(head_branch=branch, base_branch=base)
    if exact and str(exact) not in found:
        found[str(exact)] = ExistingPullRequest(number=0, url=str(exact), title="", head_branch=branch)
    return sorted(found.values(), key=lambda p: (p.number, p.url))


def _provably_ours(
    candidates: list[ExistingPullRequest],
    *,
    fork_repo: str,
    branch: str,
    base: str,
    commit_sha: str,
    manifest_sha256: str,
    push_journaled: bool,
) -> ExistingPullRequest | None:
    """Adopt only a single open PR bound to this repo, branch, base, pushed commit and manifest."""
    if not push_journaled or len(candidates) != 1:
        return None
    pr = candidates[0]
    body = pr.body or ""
    expected_repo = fork_repo.strip().lower()
    if (
        pr.number > 0
        # 12.2.12 (R5): the head branch must live in OUR repository. A PR from another fork with
        # the same branch name, SHA and copied body is controlled by that fork's owner.
        and (pr.head_repo or "").strip().lower() == expected_repo
        and (pr.base_repo or "").strip().lower() == expected_repo
        and pr.is_draft
        and pr.head_branch == branch
        and pr.base_branch == base
        and pr.url.startswith(f"https://github.com/{fork_repo}/pull/")
        and pr.url.rstrip("/").rsplit("/", 1)[-1] == str(pr.number)
        and (pr.head_sha or "").strip().lower() == commit_sha
        and re.search(rf"(?m)^Verification_manifest: `{re.escape(manifest_sha256)}`\s*$", body)
        and re.search(rf"(?m)^Commit: `{re.escape(commit_sha)}`\s*$", body)
        and len(re.findall(r"(?m)^Verification_manifest: ", body)) == 1
        and len(re.findall(r"(?m)^Commit: ", body)) == 1
    ):
        return pr
    return None


__all__ = [
    "JOURNAL_COMMIT_CREATED",
    "ManualReviewRequiredError",
    "JOURNAL_DRAFT_PR",
    "JOURNAL_PUBLICATION_FAILED",
    "JOURNAL_PUSH_CONFIRMED",
    "PublicationRequest",
    "RemoteStateConflictError",
    "build_manifest_evidence",
    "build_manifest_from_verification",
    "invalidate_verification",
    "publish_verified_change",
]
