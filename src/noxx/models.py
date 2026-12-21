"""Core data models and outcome definitions for Noxx."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


def utc_now_iso() -> str:
    """Return current UTC time formatted as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Outcome(StrEnum):
    """Exact terminal outcomes permitted by Noxx."""

    REPRODUCED_AND_FIXED = "reproduced and fixed"
    REPRODUCED_ONLY = "reproduced only"
    COULD_NOT_REPRODUCE = "couldn't reproduce"


class Stage(StrEnum):
    """Checkpointed workflow stages corresponding to Noxx's four logical roles."""

    PENDING = "pending"
    TRIAGE = "triage"
    REPRODUCE = "reproduce"
    REPAIR = "repair"
    VERIFY = "verify"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True)
class GitHubIssue:
    """Normalized GitHub issue fetched from the target repository."""

    number: int
    title: str
    body: str
    url: str = ""
    labels: tuple[str, ...] = ()
    comments: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExistingPullRequest:
    """Normalized GitHub pull request metadata inspected during preflight deduplication."""

    number: int
    url: str
    title: str
    body: str = ""
    state: str = "OPEN"
    is_draft: bool = True
    head_branch: str = ""
    base_branch: str = ""
    head_sha: str = ""
    # `owner/name` of the repositories holding the head branch and the base branch (12.2.12, R5);
    # empty when GitHub did not report one (e.g. the head fork was deleted) - never adoptable.
    head_repo: str = ""
    base_repo: str = ""


def issue_to_dict(issue: GitHubIssue) -> dict[str, Any]:
    """Serialize a GitHubIssue to a JSON-safe dictionary for checkpoint storage."""
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "url": issue.url,
        "labels": list(issue.labels),
        "comments": list(issue.comments),
    }


def issue_from_dict(data: dict[str, Any]) -> GitHubIssue:
    """Reconstruct a GitHubIssue from a persisted checkpoint dictionary."""
    return GitHubIssue(
        number=int(data["number"]),
        title=str(data.get("title", "")),
        body=str(data.get("body", "")),
        url=str(data.get("url", "")),
        labels=tuple(str(lbl) for lbl in data.get("labels", [])),
        comments=tuple(str(c) for c in data.get("comments", [])),
    )


@dataclass
class TriageResult:
    """Output of Role 1 (Triage)."""

    actionable: bool
    summary: str
    suspected_files: list[str] = field(default_factory=list)
    reproduction_hint: str = ""
    reason: str = ""


@dataclass
class ReproducerArtifact:
    """Hash-locked reproducer file stored outside the repair agent's writable area."""

    path: str
    sha256: str
    baseline_commit: str
    baseline_failed: bool
    baseline_output: str = ""
    reproduction_method: str = "snippet"
    reproduction_status: str = ""
    failure_category: str = ""
    baseline_full_suite_executed: bool = False
    baseline_full_suite_exit_code: int | None = None
    baseline_failing_tests: list[str] = field(default_factory=list)
    baseline_full_suite_comparable: bool = False
    baseline_full_suite_command: list[str] = field(default_factory=list)
    baseline_runner_identity: str = ""
    baseline_tests_discovered: int | None = None
    baseline_tests_executed: int | None = None
    baseline_tests_passed: int | None = None
    baseline_tests_failed: int | None = None
    baseline_tests_skipped: int | None = None
    baseline_executed_tests: list[str] = field(default_factory=list)
    baseline_skipped_tests: list[str] = field(default_factory=list)
    baseline_inventory_reliable: bool = False
    # Digest of the baseline commit's protected test/runner files (from Git objects) that the
    # baseline inventory above was captured against (Phase 12.2.10, N2).
    baseline_test_tree_digest: str = ""


@dataclass
class RepairAttemptRecord:
    """Record of one Tirion repair attempt and feedback."""

    attempt: int
    tirion_exit_code: int
    tirion_outcome: str
    tirion_session_id: str = ""
    cli_outcome: str = ""
    repair_outcome: str = ""
    patch_applied: bool = False
    reproducer_passed: bool = False
    existing_tests_passed: bool = False
    sonar_passed: bool = False
    sonar_status: str = ""
    sonar_analysis_id: str = ""
    sonar_ce_task_id: str = ""
    sonar_project_key: str = ""
    sonar_server_url: str = ""
    sonar_revision: str = ""
    baseline_commit: str = ""
    diff_fingerprint: str = ""
    reproducer_sha256: str = ""
    tirion_excerpt: str = ""
    feedback: str = ""
    # Sonar provenance is reusable by VerifyRole only when the scan ran on an isolated export of
    # exactly this snapshot (Phase 12.2.10, N1).
    sonar_scan_isolated: bool = False
    sonar_snapshot_digest: str = ""
    timestamp: str = field(default_factory=utc_now_iso)


@dataclass
class SonarResult:
    """Result of SonarQube analysis and Quality Gate evaluation."""

    executed: bool
    passed: bool
    status: str
    details: str = ""
    conditions: list[dict[str, Any]] = field(default_factory=list)
    sonar_status: str = ""
    analysis_id: str = ""
    ce_task_id: str = ""
    project_key: str = ""
    server_url: str = ""
    revision: str = ""

    def __post_init__(self) -> None:
        if not self.sonar_status:
            self.sonar_status = self.status


@dataclass
class VerificationResult:
    """Strict 5-gate verification result from Role 4 (Verification)."""

    baseline_reproducer_failed: bool
    reproducer_hash_unchanged: bool
    post_patch_reproducer_passed: bool
    existing_tests_passed: bool
    sonarqube_gate_passed: bool
    verified: bool
    failure_reasons: list[str] = field(default_factory=list)
    sonar_details: str = ""
    sonar_status: str = ""
    sonar_analysis_id: str = ""
    sonar_ce_task_id: str = ""
    sonar_project_key: str = ""
    sonar_server_url: str = ""
    sonar_revision: str = ""
    diff_fingerprint: str = ""
    changed_files: list[str] = field(default_factory=list)
    relevant_test_fingerprint: str = ""
    full_suite_test_fingerprint: str = ""
    verification_manifest_hash: str = ""
    test_scope: str = "full_suite"
    relevant_test_command: list[str] = field(default_factory=list)
    relevant_tests_passed: bool = True
    reproducer_passed: bool = True
    baseline_failures: list[str] = field(default_factory=list)
    post_patch_failures: list[str] = field(default_factory=list)
    newly_introduced_failures: list[str] = field(default_factory=list)
    unchanged_baseline_failures: list[str] = field(default_factory=list)
    baseline_full_suite_comparable: bool = False
    diagnostic_full_suite_executed: bool = False
    diagnostic_full_suite_passed: bool | None = None
    diagnostic_full_suite_summary: str = ""
    baseline_tests_executed: int | None = None
    post_patch_tests_executed: int | None = None
    baseline_tests_skipped: int | None = None
    post_patch_tests_skipped: int | None = None
    removed_tests: list[str] = field(default_factory=list)
    newly_skipped_tests: list[str] = field(default_factory=list)
    newly_discovered_tests: list[str] = field(default_factory=list)
    test_runner_identity: str = ""
    baseline_commit: str = ""
    post_patch_commit: str = ""
    # Phase 12.2.10 isolation / test-integrity evidence.
    isolated_execution: bool = False
    verification_snapshot_digest: str = ""
    protected_test_violations: list[str] = field(default_factory=list)
    excluded_new_test_files: list[str] = field(default_factory=list)
    excluded_preexisting_artifacts: list[str] = field(default_factory=list)
    allowed_test_outputs: list[str] = field(default_factory=list)
    contained_descendants: list[int] = field(default_factory=list)
    baseline_test_tree_digest: str = ""
    gating_test_tree_digest: str = ""


@dataclass
class IssueCheckpoint:
    """Durable per-issue state persisted after every stage transition."""

    run_id: str
    issue_number: int
    issue_title: str
    issue_url: str
    stage: Stage = Stage.PENDING
    omega_thread_id: str = ""
    omega_run_id: str = ""
    omega_dispatch_seq: int = 0
    worktree_path: str = ""
    branch_name: str = ""
    baseline_commit: str = ""
    triage: dict[str, Any] | None = None
    reproducer: dict[str, Any] | None = None
    repair_attempts: list[dict[str, Any]] = field(default_factory=list)
    verification: dict[str, Any] | None = None
    verification_manifest: dict[str, Any] | None = None
    issue_data: dict[str, Any] | None = None
    outcome: Outcome | None = None
    draft_pr_url: str = ""
    error: str = ""
    queue_position: int = 0
    failure_kind: str = ""
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        """Serialize checkpoint to a JSON-safe dictionary."""
        raw = asdict(self)
        raw["stage"] = self.stage.value
        raw["outcome"] = self.outcome.value if self.outcome is not None else None
        return raw

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IssueCheckpoint:
        """Deserialize checkpoint from a stored dictionary."""
        outcome_raw = data.get("outcome")
        return cls(
            run_id=data["run_id"],
            issue_number=int(data["issue_number"]),
            issue_title=data.get("issue_title", ""),
            issue_url=data.get("issue_url", ""),
            stage=Stage(data.get("stage", Stage.PENDING.value)),
            omega_thread_id=data.get("omega_thread_id", ""),
            omega_run_id=data.get("omega_run_id", ""),
            omega_dispatch_seq=int(data.get("omega_dispatch_seq", 0)),
            worktree_path=data.get("worktree_path", ""),
            branch_name=data.get("branch_name", ""),
            baseline_commit=data.get("baseline_commit", ""),
            triage=data.get("triage"),
            reproducer=data.get("reproducer"),
            repair_attempts=list(data.get("repair_attempts", [])),
            verification=data.get("verification"),
            verification_manifest=data.get("verification_manifest"),
            issue_data=data.get("issue_data"),
            outcome=Outcome(outcome_raw) if outcome_raw else None,
            draft_pr_url=data.get("draft_pr_url", ""),
            error=data.get("error", ""),
            queue_position=int(data.get("queue_position", 0)),
            failure_kind=data.get("failure_kind", ""),
            updated_at=data.get("updated_at", utc_now_iso()),
        )
