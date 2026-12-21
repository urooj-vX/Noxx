"""Noxx execution path into the disposable guest.

Inputs are taken from Git objects, never from a host worktree: every file of `commit` is read as a raw
blob (`ls-tree` + `cat-file --batch`, no filters, no checkout), packed into the read-only input disk,
and the steps run inside the guest. There is no host fallback: if the VM backend is unavailable or any
lifecycle step fails, VmError propagates to the caller.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ..git_ops import GIT_MODE_GITLINK, _cat_blobs, _ls_tree_full
from .supervisor import GuestJob, GuestStep, VmError, VmRunRecord, VmSupervisor


def job_files_from_commit(repo: Path, commit: str, *, git_dir: Path | None = None,
                          work_tree: Path | None = None) -> dict[str, tuple[int, bytes]]:
    entries = _ls_tree_full(repo, commit, git_dir=git_dir, work_tree=work_tree)
    blobs = _cat_blobs(repo, [sha for m, sha in entries.values() if m != GIT_MODE_GITLINK],
                       git_dir=git_dir, work_tree=work_tree)
    files: dict[str, tuple[int, bytes]] = {}
    for rel, (mode, sha) in entries.items():
        if rel == "job.json":
            raise VmError("repository contains a top-level job.json, which would shadow the job spec")
        if mode == GIT_MODE_GITLINK:
            continue
        files[rel] = ({"100644": 0o644, "100755": 0o755, "120000": 0o120000}[mode], blobs[sha])
    return files


def run_steps_on_commit(repo: Path, commit: str, steps: list[GuestStep], *, supervisor: VmSupervisor | None = None,
                        git_dir: Path | None = None, work_tree: Path | None = None, **limits) -> tuple[VmRunRecord, dict[str, str]]:
    """Run `steps` in a fresh guest against `commit`'s blobs. Returns the record and {path: sha256} of the inputs."""
    files = job_files_from_commit(repo, commit, git_dir=git_dir, work_tree=work_tree)
    digests = {rel: hashlib.sha256(data).hexdigest() for rel, (_m, data) in files.items()}
    sup = supervisor or VmSupervisor()
    return sup.run(GuestJob(files, steps), **limits), digests
