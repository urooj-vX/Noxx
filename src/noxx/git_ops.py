"""Hardened Git operations separating metadata from target-writable workspaces."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

IGNORED_DIR_NAMES = frozenset(
    {
        ".scannerwork",
        ".pytest_cache",
        "__pycache__",
        ".noxx_runtime",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".git",
    }
)
IGNORED_FILE_SUFFIXES = (".pyc", ".pyo", ".scannerwork")

_SAFE_GIT_CONFIG = (
    "[core]\n"
    "\trepositoryformatversion = 0\n"
    "\tfilemode = true\n"
    "\tbare = false\n"
    "\tlogallrefupdates = true\n"
)

_HOST_GIT_ENV_STRIP = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_EXTERNAL_DIFF",
        "GIT_DIFF_OPTS",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
    }
)


def _clean_host_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _HOST_GIT_ENV_STRIP}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_EXTERNAL_DIFF"] = ""
    return env


def _external_git_meta_dir(workspace_dir: Path) -> Path | None:
    """Return the external `git_meta/issue-<N>` directory if present for `workspace_dir`."""
    resolved = workspace_dir.resolve()
    candidate = resolved.parent.parent / "git_meta" / resolved.name
    if candidate.is_dir() and (candidate / "HEAD").exists():
        return candidate
    return None


def _sanitize_git_meta_dir(git_dir: Path) -> None:
    """Strip hooks, remotes, attributes, and untrusted config keys from an isolated git dir."""
    hooks_dir = git_dir / "hooks"
    if hooks_dir.exists():
        shutil.rmtree(hooks_dir, ignore_errors=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)

    attrs_file = git_dir / "info" / "attributes"
    if attrs_file.exists():
        attrs_file.unlink()

    config_file = git_dir / "config"
    config_file.write_text(_SAFE_GIT_CONFIG, encoding="utf-8")


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    allow_ssh: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run git with neutralized config, hooks, fsmonitor, diff, filters, and credential helpers."""
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "credential.helper=",
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "core.pager=cat",
    ]
    if not allow_ssh:
        cmd.extend(["-c", "core.sshCommand=/usr/bin/false"])
    if git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    if work_tree is not None:
        cmd.extend(["--work-tree", str(work_tree)])
    cmd.extend(args)

    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=_clean_host_git_env(),
        capture_output=True,
        text=True,
        check=check,
    )


def _resolve_workspace_git(
    worktree_dir: Path,
    *,
    sanitize: bool = False,
) -> tuple[Path | None, Path | None]:
    """Locate isolated external git_dir (preferred); sanitize only when explicitly requested."""
    resolved = worktree_dir.resolve()
    ext_meta = _external_git_meta_dir(resolved)
    if ext_meta is not None:
        if sanitize:
            _sanitize_git_meta_dir(ext_meta)
        return ext_meta, resolved
    if sanitize and (resolved / ".git").is_dir():
        _sanitize_git_meta_dir(resolved / ".git")
    return None, None


def head_commit(repo_dir: Path) -> str:
    """Return the current HEAD commit SHA of `repo_dir`."""
    git_dir, wt = _resolve_workspace_git(repo_dir)
    proc = _run_git(["rev-parse", "HEAD"], cwd=repo_dir, git_dir=git_dir, work_tree=wt)
    return proc.stdout.strip()


def prepare_issue_worktree(
    target_repo_dir: Path,
    worktrees_dir: Path,
    *,
    issue_number: int,
    base_branch: str,
) -> tuple[Path, str, str]:
    """Create or reuse an isolated clone whose `.git` metadata lives outside the workspace."""
    target_repo = target_repo_dir.resolve()
    if not (target_repo / ".git").exists():
        raise RuntimeError(f"Target repository fork not found at {target_repo}")

    worktrees_dir.mkdir(parents=True, exist_ok=True)
    git_meta_root = (worktrees_dir.parent / "git_meta").resolve()
    git_meta_root.mkdir(parents=True, exist_ok=True)

    workspace_path = (worktrees_dir / f"issue-{issue_number}").resolve()
    git_meta_dir = (git_meta_root / f"issue-{issue_number}").resolve()
    branch_name = f"noxx/issue-{issue_number}"
    base_sha = _run_git(["rev-parse", base_branch], cwd=target_repo).stdout.strip()

    if workspace_path.exists() and git_meta_dir.is_dir() and (git_meta_dir / "HEAD").exists():
        _sanitize_git_meta_dir(git_meta_dir)
        return workspace_path, branch_name, base_sha

    if workspace_path.exists():
        shutil.rmtree(workspace_path)
    if git_meta_dir.exists():
        shutil.rmtree(git_meta_dir)

    _run_git(
        [
            "clone",
            "--no-hardlinks",
            "--single-branch",
            "--branch",
            base_branch,
            "--separate-git-dir",
            str(git_meta_dir),
            str(target_repo),
            str(workspace_path),
        ],
        cwd=worktrees_dir,
    )
    _sanitize_git_meta_dir(git_meta_dir)
    _run_git(
        ["checkout", "-B", branch_name, base_sha],
        cwd=workspace_path,
        git_dir=git_meta_dir,
        work_tree=workspace_path,
    )
    _sanitize_git_meta_dir(git_meta_dir)

    return workspace_path, branch_name, base_sha


def _is_ignored_artifact(rel_path: str) -> bool:
    """Return True for build/cache/scanner/coverage/runtime artifacts at any nesting depth."""
    normalized = rel_path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.rstrip("/")
    if not normalized:
        return True

    parts = PurePosixPath(normalized).parts
    for part in parts:
        if part in IGNORED_DIR_NAMES or part.endswith(".egg-info"):
            return True

    filename = parts[-1]
    if filename == ".coverage" or filename.startswith(".coverage."):
        return True
    return filename.endswith(IGNORED_FILE_SUFFIXES)


def _list_stageable_files(worktree_dir: Path) -> tuple[list[str], list[str]]:
    """Return `(tracked_modified, untracked_allowed)` paths from `git status --porcelain -uall -z`."""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    proc = _run_git(
        ["status", "--porcelain", "-uall", "-z"],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    parts = proc.stdout.split("\0")
    tracked: list[str] = []
    untracked: list[str] = []
    idx = 0
    while idx < len(parts):
        entry = parts[idx]
        idx += 1
        if not entry:
            continue
        status = entry[:2]
        path = entry[3:]
        if status[0] in ("R", "C") and idx < len(parts):
            idx += 1
        if _is_ignored_artifact(path):
            continue
        if status == "??":
            untracked.append(path)
        else:
            tracked.append(path)
    return tracked, untracked


def has_working_tree_changes(worktree_dir: Path) -> bool:
    """Return True if non-artifact tracked or untracked changes exist in `worktree_dir`."""
    tracked, untracked = _list_stageable_files(worktree_dir)
    return bool(tracked or untracked)


def compute_worktree_diff_fingerprint(worktree_dir: Path) -> str:
    """Return a deterministic SHA-256 fingerprint of HEAD plus stageable worktree edits."""
    tracked, untracked = _list_stageable_files(worktree_dir)
    if not tracked and not untracked:
        return ""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    effective_wt = (wt or worktree_dir).resolve()
    head_sha = _run_git(
        ["rev-parse", "HEAD"],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    ).stdout.strip()
    digest = hashlib.sha256()
    digest.update(f"HEAD:{head_sha}\n".encode("utf-8"))
    for rel in sorted(dict.fromkeys([*tracked, *untracked])):
        target = (effective_wt / rel).resolve()
        if not target.is_relative_to(effective_wt):
            raise RuntimeError(f"Changed file path escaped worktree: {rel}")
        if target.is_file():
            file_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            digest.update(f"FILE:{rel}:{file_hash}\n".encode("utf-8"))
        elif target.is_symlink():
            digest.update(f"LINK:{rel}:{os.readlink(target)}\n".encode("utf-8"))
        else:
            digest.update(f"DELETED:{rel}\n".encode("utf-8"))
    return digest.hexdigest()


def diff_summary(worktree_dir: Path) -> str:
    """Return git diff --stat against HEAD without invoking external diff or textconv drivers."""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    proc = _run_git(
        ["diff", "--no-ext-diff", "--no-textconv", "--stat"],
        cwd=worktree_dir,
        check=False,
        git_dir=git_dir,
        work_tree=wt,
    )
    return proc.stdout.strip()


def commit_and_push_branch(
    worktree_dir: Path,
    *,
    branch_name: str,
    commit_message: str,
    target_repo_dir: Path | None = None,
    remote: str = "origin",
) -> str:
    """Stage allowed changes safely, commit, and push using externalized/neutralized git config."""
    git_dir, wt = _resolve_workspace_git(worktree_dir, sanitize=True)
    tracked, untracked = _list_stageable_files(worktree_dir)
    if tracked:
        _run_git(
            ["add", "-u", "--", *tracked],
            cwd=worktree_dir,
            git_dir=git_dir,
            work_tree=wt,
        )
    if untracked:
        _run_git(
            ["add", "--", *untracked],
            cwd=worktree_dir,
            git_dir=git_dir,
            work_tree=wt,
        )

    staged = _run_git(
        ["diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only"],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    ).stdout.strip()
    if staged:
        _run_git(
            ["commit", "-m", commit_message],
            cwd=worktree_dir,
            git_dir=git_dir,
            work_tree=wt,
        )

    commit_sha = head_commit(worktree_dir)

    push_target = remote
    if target_repo_dir is not None and (target_repo_dir / ".git").exists():
        url_proc = _run_git(
            ["remote", "get-url", remote],
            cwd=target_repo_dir.resolve(),
            check=False,
        )
        if url_proc.returncode == 0 and url_proc.stdout.strip():
            push_target = url_proc.stdout.strip()

    _run_git(
        ["push", push_target, f"HEAD:refs/heads/{branch_name}"],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
        allow_ssh=True,
    )
    return commit_sha
