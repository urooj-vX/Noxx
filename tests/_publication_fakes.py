"""Test doubles for the publication *network edge only*.

These replace the removed `push_branch_fn` / `push_branch` hooks. Unlike those hooks they cannot
fabricate a commit SHA: Noxx always creates and validates the real local commit, enforces 40-hex
SHAs, and confirms the remote SHA itself. The fake only simulates `git ls-remote` / non-force push.
"""

from __future__ import annotations

from pathlib import Path

from noxx.publication_errors import PublicationTransientError


class InMemoryPushTransport:
    """Simulated remote: `{branch: sha}` with non-force semantics and optional failure/lie modes."""

    def __init__(
        self,
        *,
        initial: dict[str, str] | None = None,
        fail_push_times: int = 0,
        lie_sha_after_push: str | None = None,
        fail_ls_remote: bool = False,
    ) -> None:
        self.branches: dict[str, str] = dict(initial or {})
        self.pushes: list[tuple[str, str]] = []
        self.fail_push_times = fail_push_times
        self.lie_sha_after_push = lie_sha_after_push
        self.fail_ls_remote = fail_ls_remote
        self.ls_remote_calls = 0

    def remote_branch_sha(self, branch_name: str) -> str | None:
        self.ls_remote_calls += 1
        if self.fail_ls_remote:
            raise PublicationTransientError("simulated ls-remote network failure")
        return self.branches.get(branch_name)

    def push_commit(self, worktree_dir: Path, *, branch_name: str, commit_sha: str) -> None:  # noqa: ARG002
        if self.fail_push_times > 0:
            self.fail_push_times -= 1
            raise PublicationTransientError("simulated push network failure")
        existing = self.branches.get(branch_name)
        if existing is not None and existing != commit_sha:
            raise PublicationTransientError("non-fast-forward rejected by remote")
        self.pushes.append((branch_name, commit_sha))
        self.branches[branch_name] = self.lie_sha_after_push or commit_sha
