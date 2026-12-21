"""Test-integrity policy (Phase 12.2.10, review finding N2).

Identity-level inventory checks (names, counts, skips) cannot detect a patch that rewrites the body
of an existing test, so correctness evidence is bound to the *baseline test content itself*:

* A patch may not modify, delete, re-mode or replace any existing file matching the protected
  test/runner globs (tests, conftest, runner configuration, site customization). Such patches fail
  verification and require manual review.
* Newly added files matching the globs are allowed in the published diff but are EXCLUDED from the
  gating export, so they cannot monkeypatch the existing suite at import/collection time.
* The protected files in the gating export must hash exactly like the baseline commit's Git
  objects (`baseline_protected_tree_digest`), which is independent of any runner output and is the
  same tree the baseline inventory was captured against.

Residual limit: code under test executes inside the test process, so an adversarial *source* change
can still subvert assertions at runtime (e.g. an object whose `__eq__` always returns True). Tests
can only establish correctness for non-adversarial code; draft PRs still require human review.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from noxx.path_policy import path_key
from noxx.git_ops import (
    _read_regular_file_nofollow,
    _resolve_workspace_git,
    _run_git_bytes,
    _safe_rel_path,
    path_matches_any,
)


@dataclass(frozen=True)
class ProtectedChanges:
    """Classification of a patch's changes to protected test/runner paths."""

    modified: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)

    @property
    def violates(self) -> bool:
        return bool(self.modified)


def _git_args(worktree_dir: Path) -> dict[str, object]:
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    return {"cwd": Path(os.path.realpath(worktree_dir)), "git_dir": git_dir, "work_tree": wt}


def _tree_entries(worktree_dir: Path, commit: str) -> dict[str, tuple[str, str]]:
    """`{path: (mode, object_sha)}` for every entry of `commit`'s tree (recursive)."""
    raw = _run_git_bytes(["ls-tree", "-r", "-z", "--full-tree", commit], **_git_args(worktree_dir))  # type: ignore[arg-type]
    entries: dict[str, tuple[str, str]] = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, _, path = item.partition(b"\t")
        mode, _type, sha = meta.decode("ascii").split(" ")
        entries[os.fsdecode(path)] = (mode, sha.lower())
    return entries


def classify_protected_changes(
    worktree_dir: Path,
    *,
    baseline_commit: str,
    changed_files: list[str] | tuple[str, ...],
    globs: list[str] | tuple[str, ...],
) -> ProtectedChanges:
    """Split changed protected paths into modifications of baseline files and pure additions."""
    baseline = _tree_entries(worktree_dir, baseline_commit)
    # A case/normalization variant of a baseline path is the same file on APFS: it is a modification.
    baseline_keys = {path_key(p) for p in baseline}
    modified: list[str] = []
    added: list[str] = []
    for rel in sorted(changed_files):
        if not path_matches_any(rel, globs):
            continue
        (modified if rel in baseline or path_key(rel) in baseline_keys else added).append(rel)
    return ProtectedChanges(modified=modified, added=added)


def _digest(records: list[str]) -> str:
    h = hashlib.sha256()
    for rec in sorted(records):
        h.update(rec.encode("utf-8"))
    return h.hexdigest()


def baseline_protected_tree_digest(
    worktree_dir: Path, *, commit: str, globs: list[str] | tuple[str, ...]
) -> str:
    """Digest of `(path, mode, blob sha)` for protected files in `commit` (from Git objects)."""
    return _digest(
        [
            f"{path}\0{mode}\0{sha}\n"
            for path, (mode, sha) in _tree_entries(worktree_dir, commit).items()
            if path_matches_any(path, globs)
        ]
    )


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()  # noqa: S324


def worktree_protected_tree_digest(export_dir: Path, *, globs: list[str] | tuple[str, ...]) -> str:
    """Same digest as `baseline_protected_tree_digest`, computed from the files on disk.

    Every tracked or untracked (non-ignored) protected path is hashed as Git would store it, with
    lstat-derived modes and symlinks hashed by target (never followed).
    """
    root = Path(os.path.realpath(export_dir))
    raw = _run_git_bytes(
        ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], **_git_args(export_dir)  # type: ignore[arg-type]
    )
    records: list[str] = []
    for item in sorted(set(raw.split(b"\0"))):
        if not item:
            continue
        rel = os.fsdecode(item)
        if not path_matches_any(rel, globs):
            continue
        target = _safe_rel_path(root, rel)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            records.append(f"{rel}\0missing\0\n")
            continue
        if stat.S_ISLNK(st.st_mode):
            records.append(f"{rel}\0120000\0{_git_blob_sha(os.fsencode(os.readlink(target)))}\n")
        elif stat.S_ISREG(st.st_mode):
            mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
            records.append(f"{rel}\0{mode}\0{_git_blob_sha(_read_regular_file_nofollow(target))}\n")
        else:
            records.append(f"{rel}\0special\0\n")
    return _digest(records)


__all__ = [
    "ProtectedChanges",
    "baseline_protected_tree_digest",
    "classify_protected_changes",
    "worktree_protected_tree_digest",
]
