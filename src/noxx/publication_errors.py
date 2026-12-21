"""Typed publication errors shared by git_ops, publication, publisher, pipeline, and stage_cli.

Kept in a dependency-free module so low-level Git helpers can raise typed integrity errors
without importing the higher-level publication module (which itself imports git_ops).
"""

from __future__ import annotations


class PublicationIntegrityError(RuntimeError):
    """Worktree, commit, manifest, journal, or remote state violates verified invariants.

    Always terminal for the issue: verification and its manifest are invalidated and the
    checkpoint is recorded as `failure_kind="verification_invalidated"`.
    """


class RemoteStateConflictError(PublicationIntegrityError):
    """Remote branch exists at an unexpected SHA (or vanished after a confirmed push)."""


class PublicationLockError(RuntimeError):
    """A conflicting live worker holds (or this worker lost) the per-issue publication lease.

    Resumable: the issue is retried later and is never recorded as a permanent failure.
    """


class PublicationTransientError(RuntimeError):
    """A network/transport step (push, ls-remote) failed before remote state was confirmed.

    Resumable: a `publication_failed_needs_reconciliation` journal is recorded and the next
    run reconciles the already-validated local commit against authoritative remote state.
    """


class GitTimeoutError(RuntimeError):
    """A bounded Git subprocess exceeded its timeout and its whole process group was killed."""


class ManualReviewRequiredError(RuntimeError):
    """Remote GitHub state cannot be proven to be this run's verified publication (N3).

    For example an open PR for the issue that is not bound to the verified manifest, pushed commit
    and durable publication journal. Never retried automatically and never a "fixed" outcome; the
    checkpoint is recorded as `failure_kind="manual_review_required"`.
    """


class GitHubTimeoutError(PublicationTransientError):
    """A bounded `gh` subprocess exceeded its timeout and its whole process group was killed (N4)."""
