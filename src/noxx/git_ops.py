"""Hardened Git operations separating metadata from target-writable workspaces."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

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


_SCP_GITHUB_RE = re.compile(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[^:/\s]+):(?P<path>.+)$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _validate_ssh_key_path(ssh_key_path: Path | None) -> Path:
    """Verify the dedicated host SSH deploy key exists and is readable."""
    if ssh_key_path is None:
        raise RuntimeError(
            "Refusing SSH git operation without an explicit dedicated [github].ssh_key_path."
        )
    resolved = Path(os.path.realpath(ssh_key_path.expanduser()))
    if not resolved.is_file() or not os.access(resolved, os.R_OK):
        raise RuntimeError(f"Configured SSH deploy key is missing or unreadable: {resolved}")
    return resolved


def _build_ssh_command(ssh_key_path: Path) -> str:
    """Construct a non-interactive SSH command pinned strictly to `ssh_key_path`."""
    resolved = _validate_ssh_key_path(ssh_key_path)
    return f"ssh -i {shlex.quote(str(resolved))} -o IdentitiesOnly=yes -o BatchMode=yes"


def _is_ssh_remote(url: str) -> bool:
    candidate = url.strip()
    if candidate.startswith("ssh://"):
        return True
    return "://" not in candidate and bool(_SCP_GITHUB_RE.match(candidate))


def normalize_github_repo_slug(remote_url: str) -> str:
    """Normalize a GitHub SSH or HTTPS remote URL into its canonical `owner/repo` slug."""
    raw = remote_url.strip()
    if not raw:
        raise RuntimeError("Empty Git remote URL cannot be validated.")

    if "://" not in raw:
        match = _SCP_GITHUB_RE.match(raw)
        if match is None:
            raise RuntimeError(f"Unsupported or non-GitHub remote destination: {raw}")
        user = match.group("user") or ""
        host = match.group("host").lower()
        path_part = match.group("path")
        if user and user != "git":
            raise RuntimeError(f"Unexpected SSH user in remote URL: {raw}")
    else:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme not in {"ssh", "https"}:
            raise RuntimeError(f"Unsupported Git remote scheme ({scheme}) in URL: {raw}")
        if parsed.query or parsed.fragment:
            raise RuntimeError(f"Unexpected query/fragment in Git remote URL: {raw}")
        if parsed.password:
            raise RuntimeError("Refusing Git remote URL containing embedded credentials.")
        if scheme == "https" and parsed.username:
            raise RuntimeError("Refusing HTTPS Git remote URL containing embedded userinfo.")
        if scheme == "ssh" and parsed.username and parsed.username != "git":
            raise RuntimeError(f"Unexpected SSH user in remote URL: {raw}")
        host = (parsed.hostname or "").lower()
        path_part = parsed.path

    if host != "github.com":
        raise RuntimeError(f"Remote host {host!r} does not match 'github.com' in {raw}")

    slug = path_part.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    slug = slug.rstrip("/")
    parts = slug.split("/")
    if len(parts) != 2 or not _REPO_SLUG_RE.match(slug) or any(p in {".", ".."} for p in parts):
        raise RuntimeError(f"Remote path {path_part!r} is not a valid GitHub owner/repo slug.")
    return slug


def validate_push_remote(push_target: str, expected_fork_repo: str) -> str:
    """Reject push destinations that do not match the configured `[github].fork_repo`."""
    expected = expected_fork_repo.strip().strip("/")
    if expected.endswith(".git"):
        expected = expected[:-4]
    if not _REPO_SLUG_RE.match(expected):
        raise RuntimeError(
            f"Configured [github].fork_repo ({expected_fork_repo!r}) is missing or invalid."
        )
    actual = normalize_github_repo_slug(push_target)
    if actual.lower() != expected.lower():
        raise RuntimeError(
            f"Refusing push: remote destination {actual!r} ({push_target}) "
            f"does not match configured fork_repo {expected!r}."
        )
    return actual


def _require_isolated_worktree(
    worktree_dir: Path,
    target_repo_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Fail closed unless `worktree_dir` is a distinct isolated issue worktree."""
    resolved_wt = Path(os.path.realpath(worktree_dir))
    if not resolved_wt.is_dir():
        raise RuntimeError(f"Isolated worktree directory does not exist: {resolved_wt}")

    resolved_target: Path | None = None
    if target_repo_dir is not None:
        resolved_target = Path(os.path.realpath(target_repo_dir))
        if (
            resolved_wt == resolved_target
            or resolved_wt.is_relative_to(resolved_target)
            or resolved_target.is_relative_to(resolved_wt)
        ):
            raise RuntimeError(
                f"Refusing publication: worktree_dir ({resolved_wt}) overlaps target_repo_dir ({resolved_target})."
            )

    if resolved_wt.parent.name != "worktrees":
        raise RuntimeError(
            f"Refusing publication: worktree_dir ({resolved_wt}) is not inside an isolated 'worktrees' directory."
        )

    ext_meta = _external_git_meta_dir(resolved_wt)
    if ext_meta is None:
        raise RuntimeError(
            f"Refusing publication: worktree_dir ({resolved_wt}) lacks external isolated git metadata."
        )

    resolved_ext_meta = Path(os.path.realpath(ext_meta))
    if resolved_target is not None and (
        resolved_ext_meta == resolved_target
        or resolved_ext_meta.is_relative_to(resolved_target)
        or Path(os.path.realpath(resolved_wt / ".git"))
        == Path(os.path.realpath(resolved_target / ".git"))
    ):
        raise RuntimeError(
            "Refusing publication: worktree metadata resolves inside target_repo_dir."
        )
    return resolved_wt, resolved_ext_meta


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    allow_ssh: bool = False,
    ssh_key_path: Path | None = None,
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
    elif ssh_key_path is not None:
        cmd.extend(["-c", f"core.sshCommand={_build_ssh_command(ssh_key_path)}"])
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
    """Locate isolated external git_dir (preferred); sanitize only external metadata when requested."""
    resolved = Path(os.path.realpath(worktree_dir))
    ext_meta = _external_git_meta_dir(resolved)
    if ext_meta is not None:
        if sanitize:
            _sanitize_git_meta_dir(ext_meta)
        return ext_meta, resolved
    if sanitize:
        raise RuntimeError(
            f"Refusing to sanitize non-isolated git metadata at {resolved}."
        )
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


def committed_diff_summary(worktree_dir: Path, *, commit: str = "HEAD") -> str:
    """Return `git show --stat` for `commit` without invoking external diff or textconv drivers."""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    proc = _run_git(
        ["show", "--stat", "--no-ext-diff", "--no-textconv", "--format=", commit],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    return proc.stdout.strip()


def _resolve_push_target(
    target_repo_dir: Path | None,
    remote: str,
    expected_fork_repo: str | None,
) -> str:
    """Read remote URL from `target_repo_dir` read-only and validate against `expected_fork_repo`."""
    push_target = ""
    if target_repo_dir is not None and (target_repo_dir / ".git").exists():
        url_proc = _run_git(
            ["remote", "get-url", remote],
            cwd=Path(os.path.realpath(target_repo_dir)),
            check=False,
        )
        if url_proc.returncode == 0 and url_proc.stdout.strip():
            push_target = url_proc.stdout.strip()
    if not push_target:
        if expected_fork_repo is not None:
            raise RuntimeError(
                f"Target repository has no configured {remote!r} remote URL for {expected_fork_repo!r}."
            )
        push_target = remote
    if expected_fork_repo is not None:
        validate_push_remote(push_target, expected_fork_repo)
    return push_target


def verify_ssh_push_auth(
    target_repo_dir: Path,
    *,
    ssh_key_path: Path | None,
    remote: str = "origin",
    expected_fork_repo: str | None = None,
) -> str:
    """Verify remote destination and non-mutating SSH deploy-key authentication via `ls-remote`."""
    resolved_target = Path(os.path.realpath(target_repo_dir))
    push_target = _resolve_push_target(resolved_target, remote, expected_fork_repo)
    if _is_ssh_remote(push_target):
        validated_key = _validate_ssh_key_path(ssh_key_path)
        _run_git(
            ["ls-remote", push_target, "HEAD"],
            cwd=resolved_target,
            allow_ssh=True,
            ssh_key_path=validated_key,
        )
    elif ssh_key_path is not None:
        _validate_ssh_key_path(ssh_key_path)
    return push_target


def commit_and_push_branch(
    worktree_dir: Path,
    *,
    branch_name: str,
    commit_message: str,
    target_repo_dir: Path | None = None,
    remote: str = "origin",
    expected_fork_repo: str | None = None,
    ssh_key_path: Path | None = None,
) -> str:
    """Stage allowed changes safely, commit, and push using externalized/neutralized git config."""
    resolved_wt, _ = _require_isolated_worktree(worktree_dir, target_repo_dir)
    push_target = _resolve_push_target(target_repo_dir, remote, expected_fork_repo)
    effective_ssh_key: Path | None = None
    if _is_ssh_remote(push_target):
        effective_ssh_key = _validate_ssh_key_path(ssh_key_path)

    git_dir, wt = _resolve_workspace_git(resolved_wt, sanitize=True)
    tracked, untracked = _list_stageable_files(resolved_wt)
    if tracked:
        _run_git(
            ["add", "-u", "--", *tracked],
            cwd=resolved_wt,
            git_dir=git_dir,
            work_tree=wt,
        )
    if untracked:
        _run_git(
            ["add", "--", *untracked],
            cwd=resolved_wt,
            git_dir=git_dir,
            work_tree=wt,
        )

    staged = _run_git(
        ["diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only"],
        cwd=resolved_wt,
        git_dir=git_dir,
        work_tree=wt,
    ).stdout.strip()
    if staged:
        _run_git(
            ["commit", "-m", commit_message],
            cwd=resolved_wt,
            git_dir=git_dir,
            work_tree=wt,
        )

    commit_sha = head_commit(resolved_wt)

    _run_git(
        ["push", push_target, f"HEAD:refs/heads/{branch_name}"],
        cwd=resolved_wt,
        git_dir=git_dir,
        work_tree=wt,
        allow_ssh=True,
        ssh_key_path=effective_ssh_key,
    )
    return commit_sha
