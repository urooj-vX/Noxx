"""Hash-locked external reproducer management outside Tirion's writable workspace."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


def compute_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_outside_directory(candidate: Path, forbidden_dir: Path) -> bool:
    """Return True strictly if `candidate` is not located inside `forbidden_dir`."""
    resolved_candidate = candidate.resolve()
    resolved_forbidden = forbidden_dir.resolve()
    try:
        resolved_candidate.relative_to(resolved_forbidden)
        return False
    except ValueError:
        return True


class ReproducerGuard:
    """Stores reproducers outside the repair worktree and enforces SHA-256 integrity."""

    def __init__(self, reproducers_root: Path) -> None:
        self.reproducers_root = reproducers_root.resolve()
        self.reproducers_root.mkdir(parents=True, exist_ok=True)

    def reproducer_path(self, issue_number: int) -> Path:
        """Return the canonical external path for an issue's reproducer test."""
        issue_dir = self.reproducers_root / f"issue-{issue_number}"
        issue_dir.mkdir(parents=True, exist_ok=True)
        return issue_dir / f"test_repro_issue_{issue_number}.py"

    def write_and_lock(
        self,
        issue_number: int,
        content: str,
        *,
        worktree_dir: Path,
    ) -> tuple[Path, str]:
        """Write a reproducer test outside `worktree_dir`, lock it read-only, and return (path, sha256)."""
        target = self.reproducer_path(issue_number)
        if not is_outside_directory(target, worktree_dir):
            raise RuntimeError(
                f"Reproducer path {target} must stay outside repair worktree {worktree_dir}."
            )

        if target.exists():
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)

        target.write_text(content, encoding="utf-8")
        # Lock file read-only (0444) to guard against accidental writes.
        os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        digest = compute_sha256(target)
        return target, digest

    def verify_integrity(
        self,
        path: Path,
        expected_sha256: str,
        *,
        worktree_dir: Path,
    ) -> tuple[bool, str]:
        """Verify reproducer stays outside worktree, exists, and matches `expected_sha256`."""
        if not path.exists():
            return False, f"Reproducer missing: {path}"
        if not is_outside_directory(path, worktree_dir):
            return False, f"Reproducer {path} is inside writable worktree {worktree_dir}"
        actual = compute_sha256(path)
        if actual != expected_sha256:
            return (
                False,
                f"Reproducer hash mismatch (expected {expected_sha256}, got {actual})",
            )
        return True, actual
