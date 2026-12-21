"""Hardened Git operations separating metadata from target-writable workspaces."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit

from noxx.path_policy import (
    collision_key,
    ExecBitApproval,
    ImportRejected,
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    check_change_set,
    fold_path,
    git_blob_sha,
)
from noxx.publication_errors import (
    GitTimeoutError,
    PublicationIntegrityError,
    PublicationTransientError,
    RemoteStateConflictError,
)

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

GIT_MODE_FILE = "100644"
GIT_MODE_EXEC = "100755"
GIT_MODE_LINK = "120000"
GIT_MODE_GITLINK = "160000"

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

    _write_neutral_attributes(git_dir)

    config_file = git_dir / "config"
    config_file.write_text(_SAFE_GIT_CONFIG, encoding="utf-8")


# Phase 1 U7 (M2/E4): `$GIT_DIR/info/attributes` outranks every in-tree `.gitattributes`, so no
# checkout, status, add or diff in a Noxx-owned repository applies eol/ident/encoding/filter
# conversions. Worktree bytes are therefore always compared with, and published as, raw blob bytes.
NEUTRAL_ATTRIBUTES = "* -text -ident -filter -working-tree-encoding\n"


def _write_neutral_attributes(git_dir: Path) -> None:
    info = git_dir / "info"
    if info.is_symlink() or (info.exists() and not info.is_dir()):
        raise RuntimeError(f"Refusing non-directory git info path {info}.")
    info.mkdir(parents=True, exist_ok=True)
    attrs_file = info / "attributes"
    if attrs_file.is_symlink() or attrs_file.exists():
        attrs_file.unlink()
    attrs_file.write_text(NEUTRAL_ATTRIBUTES, encoding="utf-8")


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


GIT_LOCAL_TIMEOUT_SECONDS = 120.0
GIT_NETWORK_TIMEOUT_SECONDS = 180.0


def _run_bounded(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    text: bool,
    timeout: float,
    check: bool,
    input_data: bytes | str | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run `cmd` in its own process group; on timeout kill the whole group (git + ssh children)."""
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL if input_data is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.communicate()
        raise GitTimeoutError(
            f"git command timed out after {timeout:.0f}s and was killed: {' '.join(cmd[-4:])}"
        ) from exc
    completed: subprocess.CompletedProcess[Any] = subprocess.CompletedProcess(
        cmd, proc.returncode, stdout, stderr
    )
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return completed


# Phase 1 (Phase 0D M2): subcommands that materialise or rewrite a worktree through Git's own
# conversion paths (attributes, filters, export-subst) or discard state. Never run by Noxx.
_FORBIDDEN_GIT_SUBCOMMANDS = frozenset({"checkout", "switch", "restore", "stash", "archive", "checkout-index"})


def _assert_allowed_git_args(args: list[str]) -> None:
    # Skip leading `-c key=value` pairs to find the subcommand.
    i = 0
    while i < len(args) and args[i] == "-c":
        i += 2
    sub = args[i] if i < len(args) else ""
    rest = args[i + 1:]
    if (sub in _FORBIDDEN_GIT_SUBCOMMANDS or (sub == "reset" and "--hard" in rest)
            or (sub == "read-tree" and any(a == "-u" or a.startswith("--reset") for a in rest))
            or (sub == "clone" and "--no-checkout" not in rest and "--bare" not in rest and "--mirror" not in rest)):
        raise PublicationIntegrityError(f"Forbidden git subcommand for Noxx: {' '.join(args[i:i + 3])!r}.")


def _git_base_cmd(
    *,
    git_dir: Path | None,
    work_tree: Path | None,
    allow_ssh: bool,
    ssh_key_path: Path | None,
) -> list[str]:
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
        # Phase 1 (A1): macOS `git init`/`clone` writes core.precomposeunicode=true into new configs,
        # which makes Git report NFD names as NFC in some repositories and not others. Noxx always
        # sees the bytes Git stores; collisions are decided by path_policy, never by Git.
        "-c",
        "core.precomposeUnicode=false",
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
    return cmd


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    allow_ssh: bool = False,
    ssh_key_path: Path | None = None,
    timeout: float | None = None,
    input_text: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git with neutralized config, hooks, fsmonitor, diff, filters, credential helpers, and a timeout."""
    _assert_allowed_git_args(args)
    cmd = _git_base_cmd(
        git_dir=git_dir, work_tree=work_tree, allow_ssh=allow_ssh, ssh_key_path=ssh_key_path
    )
    cmd.extend(args)
    effective_timeout = timeout if timeout is not None else (
        GIT_NETWORK_TIMEOUT_SECONDS if allow_ssh else GIT_LOCAL_TIMEOUT_SECONDS
    )
    env = _clean_host_git_env()
    if env_extra:
        env.update(env_extra)
    return _run_bounded(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        timeout=effective_timeout,
        check=check,
        input_data=input_text,
    )


def _run_git_bytes(
    args: list[str],
    *,
    cwd: Path,
    git_dir: Path | None = None,
    work_tree: Path | None = None,
    timeout: float | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    """Hardened `_run_git` variant returning raw stdout bytes (blob reads); never network-enabled."""
    _assert_allowed_git_args(args)
    cmd = _git_base_cmd(git_dir=git_dir, work_tree=work_tree, allow_ssh=False, ssh_key_path=None)
    cmd.extend(args)
    proc = _run_bounded(
        cmd,
        cwd=cwd,
        env=_clean_host_git_env(),
        text=False,
        timeout=timeout if timeout is not None else GIT_LOCAL_TIMEOUT_SECONDS,
        check=True,
        input_data=input_bytes,
    )
    return bytes(proc.stdout)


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


_WORKTREE_META_FILENAME = "noxx_worktree_meta.json"
_WORKTREE_PENDING_FILENAME = "noxx_worktree_pending.json"


class WorktreeStateError(RuntimeError):
    """Raised when an existing worktree fails safety/identity/cleanliness checks."""


@dataclass(frozen=True)
class WorktreeAcquisition:
    """Structured result describing how an isolated worktree was acquired."""

    worktree_path: Path
    branch_name: str
    baseline_commit: str
    action: str  # "created" | "reused" | "archived_and_created"
    archived_path: Path | None = None
    archived_reason: str = ""
    previous_run_id: str = ""
    previous_dirty: bool = False


_WORKTREE_LOCKS_GUARD = threading.Lock()
_WORKTREE_THREAD_LOCKS: dict[Path, threading.RLock] = {}


@contextmanager
def _issue_worktree_lock(worktrees_dir: Path, issue_number: int) -> Iterator[None]:
    """Serialize per-issue worktree validation, acquisition, and archival across threads and processes."""
    raw_wt_root = Path(os.path.abspath(worktrees_dir))
    if raw_wt_root.is_symlink():
        raise WorktreeStateError(f"Refusing symlinked worktrees directory: {raw_wt_root}")
    raw_parent = raw_wt_root.parent
    raw_locks = raw_parent / "locks"
    if raw_locks.is_symlink():
        raise WorktreeStateError(f"Refusing symlinked locks directory: {raw_locks}")
    raw_parent.mkdir(parents=True, exist_ok=True)
    locks_dir = raw_parent.resolve() / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_file = locks_dir / f"issue-{issue_number}.lock"

    with _WORKTREE_LOCKS_GUARD:
        tlock = _WORKTREE_THREAD_LOCKS.setdefault(lock_file, threading.RLock())

    with tlock:
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _assert_no_worktree_symlinks(
    worktrees_dir: Path,
    git_meta_root: Path,
    issue_number: int,
) -> tuple[Path, Path]:
    """Reject symlinked worktree/metadata roots or issue directories before `.resolve()`."""
    raw_wt_root = Path(os.path.abspath(worktrees_dir))
    raw_meta_root = Path(os.path.abspath(git_meta_root))
    for parent_dir in (raw_wt_root, raw_meta_root):
        if parent_dir.is_symlink():
            raise WorktreeStateError(
                f"Refusing symlinked worktree/metadata directory: {parent_dir}"
            )
    raw_workspace = raw_wt_root / f"issue-{issue_number}"
    raw_meta = raw_meta_root / f"issue-{issue_number}"
    for entry in (raw_workspace, raw_meta, raw_workspace / ".git"):
        if entry.is_symlink():
            raise WorktreeStateError(
                f"Refusing symlinked worktree path or git pointer: {entry}"
            )
    return raw_workspace, raw_meta


def _fsync_dir(dir_path: Path) -> None:
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, object], *, sync: bool = False) -> None:
    """Atomically write JSON metadata inside `path.parent` using temp file + fsync + replace."""
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    payload = json.dumps(data, sort_keys=True, indent=2)
    with tmp_path.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        if sync:
            os.fsync(handle.fileno())
    os.replace(tmp_path, path)
    if sync:
        _fsync_dir(path.parent)


def _read_origin_url(repo_dir: Path) -> str:
    proc = _run_git(["remote", "get-url", "origin"], cwd=repo_dir, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _pending_stamp_path(git_meta_root: Path, issue_number: int) -> Path:
    return git_meta_root / f".pending-issue-{issue_number}.json"


def _write_worktree_metadata(
    git_meta_dir: Path,
    *,
    target_repo: Path,
    target_origin_url: str,
    base_branch: str,
    base_sha: str,
    branch_name: str,
    issue_number: int,
    run_id: str,
) -> None:
    meta = {
        "target_repo_dir": str(Path(os.path.realpath(target_repo))),
        "target_origin_url": target_origin_url,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "branch_name": branch_name,
        "issue_number": issue_number,
        "run_id": run_id,
    }
    _atomic_write_json(git_meta_dir / _WORKTREE_META_FILENAME, meta)
    for pending_path in (
        git_meta_dir / _WORKTREE_PENDING_FILENAME,
        _pending_stamp_path(git_meta_dir.parent, issue_number),
    ):
        if pending_path.exists():
            pending_path.unlink()


def _write_worktree_pending(
    git_meta_dir: Path,
    *,
    target_repo: Path,
    issue_number: int,
    run_id: str,
) -> None:
    """Record creation-in-progress metadata outside `git_meta_dir` before `git clone`."""
    git_meta_dir.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(
        _pending_stamp_path(git_meta_dir.parent, issue_number),
        {
            "target_repo_dir": str(Path(os.path.realpath(target_repo))),
            "issue_number": issue_number,
            "run_id": run_id,
            "status": "creating",
        },
    )


def _read_worktree_stamp(
    git_meta_dir: Path,
    *,
    issue_number: int | None = None,
) -> tuple[dict[str, object] | None, bool]:
    """Return `(parsed_stamp, is_complete_meta)` if a meta or pending stamp exists."""
    meta_path = git_meta_dir / _WORKTREE_META_FILENAME
    if meta_path.is_file():
        try:
            return dict(json.loads(meta_path.read_text(encoding="utf-8"))), True
        except (OSError, json.JSONDecodeError):
            return None, True
    pending_candidates = [git_meta_dir / _WORKTREE_PENDING_FILENAME]
    if issue_number is not None:
        pending_candidates.append(_pending_stamp_path(git_meta_dir.parent, issue_number))
    for pending_path in pending_candidates:
        if pending_path.is_file():
            try:
                return dict(json.loads(pending_path.read_text(encoding="utf-8"))), False
            except (OSError, json.JSONDecodeError):
                return None, False
    return None, False


def _validate_git_pointer(workspace_path: Path, git_meta_dir: Path) -> None:
    git_pointer = workspace_path / ".git"
    if git_pointer.is_symlink() or not git_pointer.is_file():
        raise WorktreeStateError(
            f"Unexpected .git entry in worktree {workspace_path}; expected regular gitdir file."
        )
    pointer_text = git_pointer.read_text(encoding="utf-8").strip()
    if not pointer_text.startswith("gitdir:"):
        raise WorktreeStateError(f"Malformed .git pointer in {workspace_path}.")
    pointed_meta = Path(pointer_text.split(":", 1)[1].strip())
    if not pointed_meta.is_absolute():
        pointed_meta = workspace_path / pointed_meta
    if os.path.realpath(pointed_meta) != os.path.realpath(git_meta_dir):
        raise WorktreeStateError(
            f"Worktree {workspace_path} points to unexpected git metadata {pointed_meta}."
        )


def validate_active_worktree_path(
    worktree_dir: Path,
    *,
    worktrees_dir: Path,
    issue_number: int,
    target_repo_dir: Path,
    run_id: str,
) -> Path:
    """Validate an already-assigned checkpoint worktree path before resume/stage execution."""
    raw_wt = Path(os.path.abspath(worktree_dir))
    if raw_wt.is_symlink():
        raise WorktreeStateError(f"Refusing symlinked active worktree path: {raw_wt}")
    raw_meta_root = Path(os.path.abspath(worktrees_dir)).parent / "git_meta"
    _assert_no_worktree_symlinks(worktrees_dir, raw_meta_root, issue_number)

    with _issue_worktree_lock(worktrees_dir, issue_number):
        _assert_no_worktree_symlinks(worktrees_dir, raw_meta_root, issue_number)
        resolved_wt = raw_wt.resolve()
        resolved_root = worktrees_dir.resolve()
        expected_wt = (resolved_root / f"issue-{issue_number}").resolve()
        if resolved_wt != expected_wt or not resolved_wt.is_dir():
            raise WorktreeStateError(
                f"Active worktree for issue #{issue_number} is missing or invalid: {resolved_wt}"
            )
        git_meta_dir = (resolved_root.parent / "git_meta" / f"issue-{issue_number}").resolve()
        if not git_meta_dir.is_dir() or not (git_meta_dir / "HEAD").is_file():
            raise WorktreeStateError(
                f"Missing isolated git metadata for active worktree {resolved_wt}."
            )
        _validate_git_pointer(resolved_wt, git_meta_dir)
        stamp, complete = _read_worktree_stamp(git_meta_dir, issue_number=issue_number)
        if not complete or stamp is None:
            raise WorktreeStateError(
                f"Worktree metadata missing or incomplete at {git_meta_dir}."
            )
        if stamp.get("target_repo_dir") != str(Path(os.path.realpath(target_repo_dir))):
            raise WorktreeStateError(
                f"Active worktree belongs to different target repository ({stamp.get('target_repo_dir')!r})."
            )
        if int(stamp.get("issue_number", -1)) != issue_number or str(stamp.get("run_id", "")) != run_id:
            raise WorktreeStateError(
                f"Active worktree metadata does not match issue #{issue_number} / run {run_id!r}."
            )
        return resolved_wt


def _validate_reusable_worktree(
    workspace_path: Path,
    git_meta_dir: Path,
    *,
    target_repo: Path,
    target_origin_url: str,
    base_branch: str,
    base_sha: str,
    branch_name: str,
    issue_number: int,
    run_id: str,
) -> None:
    """Fail closed unless an existing worktree cleanly matches repository, SHA, branch, and run."""
    if not workspace_path.is_dir() or not git_meta_dir.is_dir() or not (git_meta_dir / "HEAD").is_file():
        raise WorktreeStateError(
            f"Incomplete or stale worktree/metadata state for issue #{issue_number} at {workspace_path}; "
            "preserving directory and refusing automatic overwrite."
        )

    _validate_git_pointer(workspace_path, git_meta_dir)

    meta_path = git_meta_dir / _WORKTREE_META_FILENAME
    if not meta_path.is_file():
        raise WorktreeStateError(
            f"Worktree metadata stamp missing at {meta_path}; refusing blind reuse."
        )
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorktreeStateError(f"Corrupt worktree metadata at {meta_path}: {exc}") from exc

    if meta.get("target_repo_dir") != str(Path(os.path.realpath(target_repo))):
        raise WorktreeStateError(
            f"Worktree belongs to different target repository ({meta.get('target_repo_dir')!r})."
        )
    if meta.get("target_origin_url", "") != target_origin_url:
        raise WorktreeStateError(
            f"Worktree origin URL ({meta.get('target_origin_url')!r}) does not match target repository."
        )
    if int(meta.get("issue_number", -1)) != issue_number or meta.get("base_branch") != base_branch:
        raise WorktreeStateError(
            f"Worktree metadata mismatch for issue #{issue_number} / branch {base_branch}."
        )
    if str(meta.get("run_id", "")) != run_id:
        raise WorktreeStateError(
            f"Worktree belongs to an earlier/different run ID ({meta.get('run_id')!r} != {run_id!r}); "
            "archive explicitly before starting a new run."
        )

    cur_branch = _run_git(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=workspace_path,
        git_dir=git_meta_dir,
        work_tree=workspace_path,
    ).stdout.strip()
    if cur_branch != branch_name:
        raise WorktreeStateError(
            f"Worktree branch mismatch (expected {branch_name!r}, found {cur_branch!r})."
        )

    cur_head = _run_git(
        ["rev-parse", "HEAD"],
        cwd=workspace_path,
        git_dir=git_meta_dir,
        work_tree=workspace_path,
    ).stdout.strip()
    if cur_head != base_sha:
        raise WorktreeStateError(
            f"Worktree HEAD mismatch (expected baseline {base_sha}, found {cur_head}); "
            "refusing to discard existing commit history."
        )

    status_out = _run_git(
        ["status", "--porcelain", "-uall", "-z"],
        cwd=workspace_path,
        git_dir=git_meta_dir,
        work_tree=workspace_path,
    ).stdout
    if status_out:
        raise WorktreeStateError(
            f"Worktree {workspace_path} is dirty or has untracked files; "
            "preserving uncommitted evidence and refusing reuse."
        )


def _active_archive_pointer_path(dest_root: Path, issue_number: int) -> Path:
    return dest_root / f".active-archive-issue-{issue_number}.json"


def _move_dir_idempotent(src: Path, dest: Path) -> None:
    """Move `src` to `dest` without overwriting existing destination evidence."""
    if not src.exists():
        return
    if dest.exists():
        raise WorktreeStateError(
            f"Refusing to overwrite existing archive destination {dest} while moving {src}."
        )
    shutil.move(str(src), str(dest))
    _fsync_dir(dest.parent)


def _recover_incomplete_archive_unlocked(
    *,
    workspace_path: Path,
    git_meta_dir: Path,
    pending_sidecar: Path,
    dest_root: Path,
    issue_number: int,
) -> Path | None:
    """Finish an interrupted archival if an active-archive intent pointer is present."""
    ptr = _active_archive_pointer_path(dest_root, issue_number)
    if not ptr.is_file():
        return None
    try:
        ptr_data = json.loads(ptr.read_text(encoding="utf-8"))
        raw_archive_dir = Path(str(ptr_data["archive_dir"]))
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise WorktreeStateError(f"Corrupt active archive pointer at {ptr}: {exc}") from exc

    if raw_archive_dir.is_symlink():
        raise WorktreeStateError(f"Refusing symlinked archive destination: {raw_archive_dir}")
    archive_dir = raw_archive_dir.resolve()
    resolved_dest_root = dest_root.resolve()
    if not archive_dir.is_relative_to(resolved_dest_root) or archive_dir == resolved_dest_root:
        raise WorktreeStateError(
            f"Active archive pointer escapes archive root ({archive_dir} not in {resolved_dest_root})."
        )
    archive_dir.mkdir(parents=True, exist_ok=True)

    _move_dir_idempotent(workspace_path, archive_dir / "worktree")
    _move_dir_idempotent(git_meta_dir, archive_dir / "git_meta")
    _move_dir_idempotent(pending_sidecar, archive_dir / "pending.json")

    manifest_path = archive_dir / "archive_manifest.json"
    existing_manifest: dict[str, object] = {}
    if manifest_path.is_file():
        try:
            existing_manifest = dict(json.loads(manifest_path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            existing_manifest = {}
    existing_manifest.update(
        {
            "issue_number": issue_number,
            "status": "completed",
            "recovered_incomplete_archival": True,
            "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    _atomic_write_json(manifest_path, existing_manifest, sync=True)
    ptr.unlink()
    _fsync_dir(dest_root)
    return archive_dir


def _latest_existing_archive(dest_root: Path, issue_number: int) -> Path | None:
    if not dest_root.is_dir():
        return None
    matches = sorted(
        (p for p in dest_root.iterdir() if p.is_dir() and p.name.startswith(f"issue-{issue_number}-")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def _archive_issue_worktree_unlocked(
    worktrees_dir: Path,
    *,
    issue_number: int,
    archive_root: Path | None = None,
    reason: str = "stale",
    manifest: dict[str, object] | None = None,
) -> Path:
    raw_meta_root = Path(os.path.abspath(worktrees_dir)).parent / "git_meta"
    _assert_no_worktree_symlinks(worktrees_dir, raw_meta_root, issue_number)

    resolved_worktrees = worktrees_dir.resolve()
    git_meta_root = (resolved_worktrees.parent / "git_meta").resolve()
    workspace_path = (resolved_worktrees / f"issue-{issue_number}").resolve()
    git_meta_dir = (git_meta_root / f"issue-{issue_number}").resolve()
    pending_sidecar = _pending_stamp_path(git_meta_root, issue_number)

    dest_root = archive_root.resolve() if archive_root else (resolved_worktrees.parent / "archived_worktrees")
    dest_root.mkdir(parents=True, exist_ok=True)

    recovered = _recover_incomplete_archive_unlocked(
        workspace_path=workspace_path,
        git_meta_dir=git_meta_dir,
        pending_sidecar=pending_sidecar,
        dest_root=dest_root,
        issue_number=issue_number,
    )
    if not workspace_path.exists() and not git_meta_dir.exists() and not pending_sidecar.exists():
        if recovered is not None:
            return recovered
        existing = _latest_existing_archive(dest_root, issue_number)
        if existing is not None:
            return existing

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_reason = re.sub(r"[^A-Za-z0-9_.-]+", "_", reason).strip("_") or "stale"
    dest_base = dest_root / f"issue-{issue_number}-{stamp}-{safe_reason}"
    suffix = 1
    while dest_base.exists():
        suffix += 1
        dest_base = dest_root / f"issue-{issue_number}-{stamp}-{safe_reason}-{suffix}"
    dest_base.mkdir(parents=True, exist_ok=False)

    # Persist and fsync both the archival intent manifest and active pointer BEFORE moving anything.
    intent_record: dict[str, object] = {
        "issue_number": issue_number,
        "reason": reason,
        "status": "archiving",
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **(manifest or {}),
    }
    _atomic_write_json(dest_base / "archive_manifest.json", intent_record, sync=True)
    ptr = _active_archive_pointer_path(dest_root, issue_number)
    _atomic_write_json(
        ptr,
        {"issue_number": issue_number, "archive_dir": str(dest_base)},
        sync=True,
    )

    _move_dir_idempotent(workspace_path, dest_base / "worktree")
    _move_dir_idempotent(git_meta_dir, dest_base / "git_meta")
    _move_dir_idempotent(pending_sidecar, dest_base / "pending.json")

    final_record: dict[str, object] = {
        **intent_record,
        "status": "completed",
        "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_json(dest_base / "archive_manifest.json", final_record, sync=True)
    if ptr.exists():
        ptr.unlink()
        _fsync_dir(dest_root)
    return dest_base


def archive_issue_worktree(
    worktrees_dir: Path,
    *,
    issue_number: int,
    archive_root: Path | None = None,
    reason: str = "stale",
    manifest: dict[str, object] | None = None,
) -> Path:
    """Explicitly move an existing worktree and its git metadata to a forensic archive."""
    with _issue_worktree_lock(worktrees_dir, issue_number):
        return _archive_issue_worktree_unlocked(
            worktrees_dir,
            issue_number=issue_number,
            archive_root=archive_root,
            reason=reason,
            manifest=manifest,
        )


def _clone_isolated_worktree_unlocked(
    *,
    target_repo: Path,
    worktrees_dir: Path,
    workspace_path: Path,
    git_meta_dir: Path,
    branch_name: str,
    base_branch: str,
    base_sha: str,
    origin_url: str,
    issue_number: int,
    run_id: str,
) -> None:
    _write_worktree_pending(
        git_meta_dir,
        target_repo=target_repo,
        issue_number=issue_number,
        run_id=run_id,
    )
    _run_git(
        [
            "clone",
            "--no-hardlinks",
            "--no-checkout",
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
    # U7: no `git checkout`. The branch is created by ref, and the worktree is written from raw blobs.
    _run_git(["update-ref", f"refs/heads/{branch_name}", base_sha, ""], cwd=workspace_path,
             git_dir=git_meta_dir, work_tree=workspace_path)
    _run_git(["symbolic-ref", "HEAD", f"refs/heads/{branch_name}"], cwd=workspace_path,
             git_dir=git_meta_dir, work_tree=workspace_path)
    materialise_commit(workspace_path, base_sha, git_dir=git_meta_dir, work_tree=workspace_path)
    _sanitize_git_meta_dir(git_meta_dir)
    _write_worktree_metadata(
        git_meta_dir,
        target_repo=target_repo,
        target_origin_url=origin_url,
        base_branch=base_branch,
        base_sha=base_sha,
        branch_name=branch_name,
        issue_number=issue_number,
        run_id=run_id,
    )


def prepare_issue_worktree(
    target_repo_dir: Path,
    worktrees_dir: Path,
    *,
    issue_number: int,
    base_branch: str,
    run_id: str = "",
) -> tuple[Path, str, str]:
    """Create or strictly reuse an isolated clone whose `.git` metadata lives outside the workspace."""
    with _issue_worktree_lock(worktrees_dir, issue_number):
        target_repo = target_repo_dir.resolve()
        if not (target_repo / ".git").exists():
            raise RuntimeError(f"Target repository fork not found at {target_repo}")

        git_meta_root_raw = Path(os.path.abspath(worktrees_dir)).parent / "git_meta"
        _assert_no_worktree_symlinks(worktrees_dir, git_meta_root_raw, issue_number)
        worktrees_dir.mkdir(parents=True, exist_ok=True)
        git_meta_root = git_meta_root_raw.resolve()
        git_meta_root.mkdir(parents=True, exist_ok=True)

        workspace_path = (worktrees_dir / f"issue-{issue_number}").resolve()
        git_meta_dir = (git_meta_root / f"issue-{issue_number}").resolve()
        branch_name = f"noxx/issue-{issue_number}"
        base_sha = _run_git(["rev-parse", base_branch], cwd=target_repo).stdout.strip()
        origin_url = _read_origin_url(target_repo)

        if workspace_path.exists() or git_meta_dir.exists():
            _validate_reusable_worktree(
                workspace_path,
                git_meta_dir,
                target_repo=target_repo,
                target_origin_url=origin_url,
                base_branch=base_branch,
                base_sha=base_sha,
                branch_name=branch_name,
                issue_number=issue_number,
                run_id=run_id,
            )
            _sanitize_git_meta_dir(git_meta_dir)
            return workspace_path, branch_name, base_sha

        _clone_isolated_worktree_unlocked(
            target_repo=target_repo,
            worktrees_dir=worktrees_dir,
            workspace_path=workspace_path,
            git_meta_dir=git_meta_dir,
            branch_name=branch_name,
            base_branch=base_branch,
            base_sha=base_sha,
            origin_url=origin_url,
            issue_number=issue_number,
            run_id=run_id,
        )
        return workspace_path, branch_name, base_sha


def acquire_issue_worktree(
    target_repo_dir: Path,
    worktrees_dir: Path,
    *,
    issue_number: int,
    base_branch: str,
    run_id: str = "",
    prior_stage: str = "",
    prior_outcome: str = "",
) -> WorktreeAcquisition:
    """Create, safely reuse within the same run, or explicitly archive prior-run worktrees."""
    with _issue_worktree_lock(worktrees_dir, issue_number):
        target_repo = target_repo_dir.resolve()
        if not (target_repo / ".git").exists():
            raise RuntimeError(f"Target repository fork not found at {target_repo}")

        git_meta_root_raw = Path(os.path.abspath(worktrees_dir)).parent / "git_meta"
        _assert_no_worktree_symlinks(worktrees_dir, git_meta_root_raw, issue_number)
        worktrees_dir.mkdir(parents=True, exist_ok=True)
        git_meta_root = git_meta_root_raw.resolve()
        git_meta_root.mkdir(parents=True, exist_ok=True)

        workspace_path = (worktrees_dir / f"issue-{issue_number}").resolve()
        git_meta_dir = (git_meta_root / f"issue-{issue_number}").resolve()
        dest_root = worktrees_dir.resolve().parent / "archived_worktrees"
        dest_root.mkdir(parents=True, exist_ok=True)
        recovered_archive = _recover_incomplete_archive_unlocked(
            workspace_path=workspace_path,
            git_meta_dir=git_meta_dir,
            pending_sidecar=_pending_stamp_path(git_meta_root, issue_number),
            dest_root=dest_root,
            issue_number=issue_number,
        )
        branch_name = f"noxx/issue-{issue_number}"
        base_sha = _run_git(["rev-parse", base_branch], cwd=target_repo).stdout.strip()
        origin_url = _read_origin_url(target_repo)

        if not workspace_path.exists() and not git_meta_dir.exists():
            _clone_isolated_worktree_unlocked(
                target_repo=target_repo,
                worktrees_dir=worktrees_dir,
                workspace_path=workspace_path,
                git_meta_dir=git_meta_dir,
                branch_name=branch_name,
                base_branch=base_branch,
                base_sha=base_sha,
                origin_url=origin_url,
                issue_number=issue_number,
                run_id=run_id,
            )
            return WorktreeAcquisition(
                worktree_path=workspace_path,
                branch_name=branch_name,
                baseline_commit=base_sha,
                action="archived_and_created" if recovered_archive is not None else "created",
                archived_path=recovered_archive,
                archived_reason="recovered_incomplete_archival" if recovered_archive is not None else "",
            )

        stamp, complete_meta = _read_worktree_stamp(git_meta_dir, issue_number=issue_number)
        if stamp is None:
            raise WorktreeStateError(
                f"Existing worktree/metadata at {workspace_path} has missing or corrupt metadata; "
                "refusing blind reuse or automatic overwrite."
            )

        if stamp.get("target_repo_dir") != str(Path(os.path.realpath(target_repo))):
            raise WorktreeStateError(
                f"Worktree belongs to different target repository ({stamp.get('target_repo_dir')!r})."
            )
        if int(stamp.get("issue_number", -1)) != issue_number:
            raise WorktreeStateError(
                f"Worktree metadata issue mismatch (expected {issue_number}, got {stamp.get('issue_number')!r})."
            )

        prior_run_id = str(stamp.get("run_id", ""))
        if complete_meta and prior_run_id == run_id:
            _validate_reusable_worktree(
                workspace_path,
                git_meta_dir,
                target_repo=target_repo,
                target_origin_url=origin_url,
                base_branch=base_branch,
                base_sha=base_sha,
                branch_name=branch_name,
                issue_number=issue_number,
                run_id=run_id,
            )
            _sanitize_git_meta_dir(git_meta_dir)
            return WorktreeAcquisition(
                worktree_path=workspace_path,
                branch_name=branch_name,
                baseline_commit=base_sha,
                action="reused",
            )

        if not complete_meta and prior_run_id == run_id:
            raise WorktreeStateError(
                f"Incomplete worktree creation state for current run {run_id!r} at {workspace_path}; "
                "preserving directory and refusing automatic overwrite."
            )

        # Different/earlier run_id for the same repository & issue: inspect state and archive intact
        # without resetting dirty files, then create a clean isolated clone for the new run_id.
        is_dirty = False
        cur_head = ""
        cur_branch = ""
        if workspace_path.is_dir() and git_meta_dir.is_dir() and (git_meta_dir / "HEAD").is_file():
            status_proc = _run_git(
                ["status", "--porcelain", "-uall", "-z"],
                cwd=workspace_path,
                git_dir=git_meta_dir,
                work_tree=workspace_path,
                check=False,
            )
            is_dirty = bool(status_proc.stdout) or status_proc.returncode != 0
            cur_head = _run_git(
                ["rev-parse", "HEAD"],
                cwd=workspace_path,
                git_dir=git_meta_dir,
                work_tree=workspace_path,
                check=False,
            ).stdout.strip()
            cur_branch = _run_git(
                ["rev-parse", "--abbrev-ref", "HEAD"],
                cwd=workspace_path,
                git_dir=git_meta_dir,
                work_tree=workspace_path,
                check=False,
            ).stdout.strip()

        if not complete_meta:
            reason = f"incomplete_run_{prior_run_id or 'unknown'}"
        elif is_dirty:
            reason = f"dirty_prior_run_{prior_run_id or 'unknown'}"
        elif prior_stage and prior_stage not in ("done", "failed"):
            reason = f"interrupted_run_{prior_run_id or 'unknown'}"
        else:
            reason = f"prior_run_{prior_run_id or 'unknown'}"

        archived_dest = _archive_issue_worktree_unlocked(
            worktrees_dir,
            issue_number=issue_number,
            reason=reason,
            manifest={
                "prior_run_id": prior_run_id,
                "new_run_id": run_id,
                "dirty": is_dirty,
                "complete_meta": complete_meta,
                "prior_stage": prior_stage,
                "prior_outcome": prior_outcome,
                "head_sha": cur_head,
                "branch_name": cur_branch,
            },
        )
        _clone_isolated_worktree_unlocked(
            target_repo=target_repo,
            worktrees_dir=worktrees_dir,
            workspace_path=workspace_path,
            git_meta_dir=git_meta_dir,
            branch_name=branch_name,
            base_branch=base_branch,
            base_sha=base_sha,
            origin_url=origin_url,
            issue_number=issue_number,
            run_id=run_id,
        )
        return WorktreeAcquisition(
            worktree_path=workspace_path,
            branch_name=branch_name,
            baseline_commit=base_sha,
            action="archived_and_created",
            archived_path=archived_dest,
            archived_reason=reason,
            previous_run_id=prior_run_id,
            previous_dirty=is_dirty,
        )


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
    tracked: list[str] = []
    untracked: list[str] = []
    for status, path in parse_porcelain_z(proc.stdout):
        if _is_ignored_artifact(path):
            continue
        if status == "??":
            untracked.append(path)
        else:
            tracked.append(path)
    return tracked, untracked


_PORCELAIN_X = frozenset(" MADRCT")
_PORCELAIN_Y = frozenset(" MDT")


def parse_porcelain_z(stdout: str) -> list[tuple[str, str]]:
    """Strictly parse `git status --porcelain -z` into (status, path) records (Phase 1 U2, F10).

    Unknown or unmerged status codes, a missing separator, an empty path and a rename/copy record
    without its origin field all fail closed. A rename yields its origin as a deletion (" D") so the
    removal of the old path is never lost.
    """
    parts = stdout.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    out: list[tuple[str, str]] = []
    idx = 0
    while idx < len(parts):
        entry = parts[idx]
        idx += 1
        if len(entry) < 4 or entry[2] != " ":
            raise SnapshotExportError(f"Malformed git status record {entry[:40]!r}; refusing to continue.")
        status, path = entry[:2], entry[3:]
        if status not in ("??", "!!") and (
            status[0] not in _PORCELAIN_X or status[1] not in _PORCELAIN_Y or status == "  "
        ):
            raise SnapshotExportError(f"Unsupported git status {status!r} for {path!r}; refusing to continue.")
        out.append((status, path))
        if status[0] in ("R", "C"):
            if idx >= len(parts) or not parts[idx]:
                raise SnapshotExportError(f"Rename/copy record for {path!r} lacks its origin path.")
            origin = parts[idx]
            idx += 1
            if status[0] == "R":
                out.append((" D", origin))
    return out


def has_working_tree_changes(worktree_dir: Path) -> bool:
    """Return True if non-artifact tracked or untracked changes exist in `worktree_dir`."""
    tracked, untracked = _list_stageable_files(worktree_dir)
    return bool(tracked or untracked)


def _safe_rel_path(effective_wt: Path, rel: str) -> Path:
    """Return the *unresolved* path for `rel`; reject absolute/`..` paths and symlinked parents escaping the tree.

    The final path component is intentionally NOT resolved so symlinks are fingerprinted as links
    (never followed) and dangling/escaping link targets cannot be read.
    """
    pure = PurePosixPath(rel)
    if not rel or "\0" in rel or pure.is_absolute() or ".." in pure.parts:
        raise PublicationIntegrityError(f"Changed file path escaped worktree: {rel!r}")
    target = effective_wt / rel
    parent_real = target.parent.resolve()
    if not parent_real.is_relative_to(effective_wt):
        raise PublicationIntegrityError(f"Changed file path escaped worktree via symlinked parent: {rel!r}")
    return target


def _read_regular_file_nofollow(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def worktree_entry_record(effective_wt: Path, rel: str) -> str:
    """Canonical record for one worktree path: Git mode + content digest (links are never followed)."""
    target = _safe_rel_path(effective_wt, rel)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return f"DELETED:{rel}\n"
    if stat.S_ISLNK(st.st_mode):
        link_digest = hashlib.sha256(os.fsencode(os.readlink(target))).hexdigest()
        return f"ENTRY:{rel}:{GIT_MODE_LINK}:{link_digest}\n"
    if stat.S_ISREG(st.st_mode):
        mode = GIT_MODE_EXEC if st.st_mode & stat.S_IXUSR else GIT_MODE_FILE
        content_digest = hashlib.sha256(_read_regular_file_nofollow(target)).hexdigest()
        return f"ENTRY:{rel}:{mode}:{content_digest}\n"
    if stat.S_ISDIR(st.st_mode):
        # Nested repositories / submodule checkouts can never match a committed blob entry.
        return f"DIRECTORY:{rel}\n"
    return f"SPECIAL:{rel}:{stat.S_IFMT(st.st_mode)}\n"


def list_changed_files(worktree_dir: Path) -> list[str]:
    """Return sorted unique stageable changed/untracked paths verified inside `worktree_dir`."""
    tracked, untracked = _list_stageable_files(worktree_dir)
    _, wt = _resolve_workspace_git(worktree_dir)
    effective_wt = (wt or worktree_dir).resolve()
    result: list[str] = []
    for rel in sorted(dict.fromkeys([*tracked, *untracked])):
        _safe_rel_path(effective_wt, rel)
        result.append(rel)
    return result


def commit_parent_shas(worktree_dir: Path, commit: str = "HEAD") -> list[str]:
    """Return parent commit SHAs for `commit` (strictly read-only)."""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    proc = _run_git(
        ["rev-list", "--parents", "-n", "1", commit],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    parts = proc.stdout.strip().split()
    return [p.lower() for p in parts[1:]] if len(parts) > 1 else []


def commit_message_text(worktree_dir: Path, commit: str = "HEAD") -> str:
    """Return the raw commit message body for `commit` (read-only)."""
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    proc = _run_git(
        ["log", "-1", "--format=%B", commit],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    return proc.stdout.strip()


def _committed_entry_record(
    worktree_dir: Path,
    *,
    git_dir: Path | None,
    wt: Path | None,
    commit: str,
    rel: str,
) -> str:
    ls_out = _run_git(
        ["ls-tree", "-z", commit, "--", rel],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    ).stdout
    entry = next((e for e in ls_out.split("\0") if e), "")
    if not entry:
        return f"DELETED:{rel}\n"
    meta, _, _path = entry.partition("\t")
    parts = meta.split()
    if len(parts) != 3:
        raise PublicationIntegrityError(f"Malformed ls-tree entry for {rel!r}: {entry!r}")
    mode, obj_type, obj_sha = parts
    if mode == GIT_MODE_GITLINK or obj_type != "blob":
        return f"GITLINK:{rel}:{obj_sha}\n"
    blob = _run_git_bytes(
        ["cat-file", "blob", obj_sha],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    if mode not in (GIT_MODE_FILE, GIT_MODE_EXEC, GIT_MODE_LINK):
        raise PublicationIntegrityError(f"Unsupported committed mode {mode} for {rel!r}.")
    return f"ENTRY:{rel}:{mode}:{hashlib.sha256(blob).hexdigest()}\n"


def compute_committed_diff_fingerprint(
    worktree_dir: Path,
    *,
    commit: str = "HEAD",
    expected_parent: str | None = None,
) -> str:
    """Fingerprint a committed change in exactly the same canonical format as dirty worktrees.

    Uses only the hardened `_run_git` wrappers (no raw subprocess, no textconv/filters).
    """
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    parents = commit_parent_shas(worktree_dir, commit)
    if not parents:
        raise PublicationIntegrityError(f"Commit {commit!r} has no parent commit.")
    parent_sha = expected_parent.strip().lower() if expected_parent else parents[0]
    if expected_parent and parents != [parent_sha]:
        raise PublicationIntegrityError(
            f"Commit {commit!r} parents {parents} do not match expected [{parent_sha}]."
        )
    name_proc = _run_git(
        ["diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", parent_sha, commit],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    changed = sorted(
        {p for p in name_proc.stdout.split("\0") if p and not _is_ignored_artifact(p)}
    )
    digest = hashlib.sha256()
    digest.update(f"HEAD:{parent_sha}\n".encode("utf-8"))
    for rel in changed:
        digest.update(
            _committed_entry_record(worktree_dir, git_dir=git_dir, wt=wt, commit=commit, rel=rel).encode(
                "utf-8"
            )
        )
    return digest.hexdigest()


def compute_worktree_diff_fingerprint(worktree_dir: Path) -> str:
    """Return a deterministic SHA-256 fingerprint of HEAD plus stageable worktree edits (mode-aware)."""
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
        digest.update(worktree_entry_record(effective_wt, rel).encode("utf-8"))
    return digest.hexdigest()


# Tool caches that are safe to appear/change while tests run. Bytecode caches are only allowed
# because the sandbox redirects Python bytecode via PYTHONPYCACHEPREFIX outside the worktree, so
# planted `__pycache__/*.pyc` files are never imported. Sourceless `*.pyc` outside `__pycache__`
# (which Python CAN import) is NOT allowlisted.
_RUNNER_CACHE_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _is_runner_cache(rel: str) -> bool:
    parts = PurePosixPath(rel.rstrip("/")).parts
    if any(p in _RUNNER_CACHE_DIR_NAMES for p in parts[:-1]):
        return True
    return bool(parts) and parts[-1] in _RUNNER_CACHE_DIR_NAMES


def unsafe_symlink_reason(root: Path, rel: str) -> str:
    """Why the symlink at `rel` is unsafe to verify/publish ("" when safe) (12.2.12, R7).

    A changed symlink is accepted only if its target is relative, stays inside the repository
    lexically AND after resolving every link in the chain, does not point into `.git`, and exists.
    Its record binds the link-target string; the content it reaches is bound by the target's own
    record (or by the baseline commit), so tests and Sonar never evaluate unbound host content.
    """
    root_real = Path(os.path.realpath(root))
    link = _safe_rel_path(root_real, rel)
    try:
        target = os.readlink(link)
    except OSError as exc:
        return f"unreadable symlink {rel!r}: {exc}"
    if not target or "\0" in target:
        return f"symlink {rel!r} has an empty target"
    if os.path.isabs(target):
        return f"symlink {rel!r} has an absolute target {target!r}"
    lexical = os.path.normpath(os.path.join(os.path.dirname(rel), target))
    if lexical == ".." or lexical.startswith("../") or lexical == ".":
        return f"symlink {rel!r} points outside the repository ({target!r})"
    if lexical.split("/", 1)[0] == ".git":
        return f"symlink {rel!r} points into .git ({target!r})"
    resolved = Path(os.path.realpath(link))
    if not resolved.is_relative_to(root_real) or resolved == root_real:
        return f"symlink {rel!r} resolves outside the repository ({resolved})"
    if resolved.relative_to(root_real).parts[:1] == (".git",):
        return f"symlink {rel!r} resolves into .git"
    if not os.path.exists(resolved):
        return f"symlink {rel!r} is dangling ({target!r}); its content cannot be bound"
    return ""


def assert_changed_symlinks_safe(root: Path, changed_files: list[str] | tuple[str, ...]) -> None:
    """Raise `PublicationIntegrityError` if any changed entry is an unsafe symlink (R7)."""
    root_real = Path(os.path.realpath(root))
    for rel in changed_files:
        target = _safe_rel_path(root_real, rel)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            reason = unsafe_symlink_reason(root_real, rel)
            if reason:
                raise PublicationIntegrityError(f"Unsafe symlink in changed files: {reason}")


@dataclass(frozen=True)
class WorktreeSnapshot:
    """Immutable view of HEAD, stageable entries (mode+content), and non-cache ignored artifacts."""

    head: str
    diff_fingerprint: str
    changed_files: tuple[str, ...]
    entry_records: tuple[str, ...]
    artifact_records: tuple[str, ...]

    @property
    def content_digest(self) -> str:
        """Digest of HEAD + stageable entries only (what is tested, scanned and published)."""
        h = hashlib.sha256()
        h.update(f"HEAD:{self.head}\n".encode("utf-8"))
        for rec in self.entry_records:
            h.update(rec.encode("utf-8"))
        return h.hexdigest()

    @property
    def artifact_paths(self) -> tuple[str, ...]:
        return tuple(sorted({r.split(":", 2)[1].rstrip("\n") for r in self.artifact_records if ":" in r}))

    @property
    def digest(self) -> str:
        h = hashlib.sha256()
        h.update(f"HEAD:{self.head}\n".encode("utf-8"))
        for rec in self.entry_records:
            h.update(rec.encode("utf-8"))
        h.update(b"--artifacts--\n")
        for rec in self.artifact_records:
            h.update(rec.encode("utf-8"))
        return h.hexdigest()


def capture_worktree_snapshot(worktree_dir: Path, *, include_artifacts: bool = True) -> WorktreeSnapshot:
    """Capture stageable changes plus every untracked/ignored artifact that is not a runner cache.

    `include_artifacts=False` skips hashing ignored artifacts (paths are still listed). It is used
    for the original worktree, whose artifacts are never exported to tests/Sonar nor published.
    """
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    effective_wt = (wt or worktree_dir).resolve()
    head = _run_git(
        ["rev-parse", "HEAD"], cwd=worktree_dir, git_dir=git_dir, work_tree=wt
    ).stdout.strip().lower()
    proc = _run_git(
        ["status", "--porcelain", "-uall", "--ignored=traditional", "-z"],
        cwd=worktree_dir,
        git_dir=git_dir,
        work_tree=wt,
    )
    stageable: set[str] = set()
    artifacts: set[str] = set()
    for status, path in parse_porcelain_z(proc.stdout):
        if status == "!!" or _is_ignored_artifact(path):
            if not _is_runner_cache(path):
                artifacts.add(path.rstrip("/"))
            continue
        stageable.add(path)

    entry_records = tuple(worktree_entry_record(effective_wt, rel) for rel in sorted(stageable))
    artifact_records: list[str] = []
    for rel in sorted(artifacts):
        if not include_artifacts:
            artifact_records.append(f"ARTIFACT:{rel}\n")
            continue
        target = _safe_rel_path(effective_wt, rel)
        if target.is_dir() and not target.is_symlink():
            for sub in sorted(target.rglob("*")):
                sub_rel = sub.relative_to(effective_wt).as_posix()
                if _is_runner_cache(sub_rel) or (sub.is_dir() and not sub.is_symlink()):
                    continue
                artifact_records.append(worktree_entry_record(effective_wt, sub_rel))
            artifact_records.append(f"DIRECTORY:{rel}\n")
        else:
            artifact_records.append(worktree_entry_record(effective_wt, rel))

    diff_fp = ""
    if stageable:
        digest = hashlib.sha256()
        digest.update(f"HEAD:{head}\n".encode("utf-8"))
        for rec in entry_records:
            digest.update(rec.encode("utf-8"))
        diff_fp = digest.hexdigest()
    return WorktreeSnapshot(
        head=head,
        diff_fingerprint=diff_fp,
        changed_files=tuple(sorted(stageable)),
        entry_records=entry_records,
        artifact_records=tuple(artifact_records),
    )


def describe_snapshot_difference(before: WorktreeSnapshot, after: WorktreeSnapshot) -> str:
    """Human-readable summary of what changed between two snapshots ("" when identical)."""
    problems: list[str] = []
    if before.head != after.head:
        problems.append(f"HEAD {before.head[:12]} -> {after.head[:12]}")
    if before.entry_records != after.entry_records:
        b_set, a_set = set(before.entry_records), set(after.entry_records)
        changed = sorted({r.split(":", 2)[1] for r in b_set ^ a_set if ":" in r})
        problems.append(f"source changes mutated: {changed[:8]}")
    if before.artifact_records != after.artifact_records:
        b_set, a_set = set(before.artifact_records), set(after.artifact_records)
        changed = sorted({r.split(":", 2)[1] for r in b_set ^ a_set if ":" in r})
        problems.append(f"untracked/ignored artifacts mutated: {changed[:8]}")
    return "; ".join(problems)

# ---------------------------------------------------------------------------
# Snapshot exports: capability isolation for tests and Sonar (Phase 12.2.10, N1)
# ---------------------------------------------------------------------------


class SnapshotExportError(RuntimeError):
    """Raised when an isolated export does not reproduce the verified snapshot exactly."""


def record_path(record: str) -> str:
    """Path component of a snapshot entry/artifact record (`KIND:path[:mode:sha]`)."""
    return record.split(":", 2)[1].rstrip("\n") if ":" in record else ""


def _expected_export_records(snapshot: WorktreeSnapshot, exclude: frozenset[str]) -> tuple[str, ...]:
    return tuple(r for r in snapshot.entry_records if record_path(r) not in exclude)


def export_snapshot(
    worktree_dir: Path,
    snapshot: WorktreeSnapshot,
    dest_root: Path,
    *,
    exclude: frozenset[str] | set[str] = frozenset(),
    label: str = "export",
) -> Path:
    """Materialize `snapshot` into a fresh, Noxx-owned directory and prove it matches exactly.

    The export is a standalone clone (own object store, HEAD detached at the snapshot HEAD) plus
    the snapshot's changed entries copied byte-for-byte with Git modes; symlinks are recreated as
    links and never followed. Pre-existing ignored/untracked artifacts of the original worktree
    are NOT copied. `exclude` removes changed paths (e.g. newly added test files) from the export.

    Because each export lives at a new unpredictable path created after earlier sandboxed commands
    finished, no earlier sandboxed process (even one that escaped containment) holds write access
    to it. After copying, the export's own snapshot must equal `snapshot` minus `exclude`.
    """
    exclude_set = frozenset(exclude)
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    src_wt = (wt or Path(os.path.realpath(worktree_dir))).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    holder = Path(tempfile.mkdtemp(prefix=f"noxx-{label}-", dir=str(dest_root))).resolve()
    dest = holder / "tree"
    source = str(git_dir) if git_dir is not None else str(src_wt)
    try:
        _run_git(["clone", "--no-hardlinks", "--quiet", "--no-checkout", source, str(dest)], cwd=holder)
        _write_neutral_attributes(dest / ".git")
        head_sha = _require_sha40(snapshot.head, what="Snapshot HEAD")
        _run_git(["update-ref", "--no-deref", "HEAD", head_sha], cwd=dest)
        materialise_commit(dest, head_sha)
        for rel in snapshot.changed_files:
            if rel in exclude_set:
                continue
            src = _safe_rel_path(src_wt, rel)
            dst = _safe_rel_path(dest, rel)
            try:
                st = os.lstat(src)
            except FileNotFoundError:
                if os.path.lexists(dst):
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        raise SnapshotExportError(f"Refusing to export deletion of directory {rel!r}.")
                    os.unlink(dst)
                continue
            if os.path.lexists(dst):
                if os.path.isdir(dst) and not os.path.islink(dst):
                    raise SnapshotExportError(f"Refusing to replace directory {rel!r} in export.")
                os.unlink(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(st.st_mode):
                reason = unsafe_symlink_reason(src_wt, rel)
                if reason:
                    raise SnapshotExportError(f"Refusing to export unsafe symlink: {reason}")
                os.symlink(os.readlink(src), dst)
            elif stat.S_ISREG(st.st_mode):
                data = _read_regular_file_nofollow(src)
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
                os.chmod(dst, 0o755 if st.st_mode & stat.S_IXUSR else 0o644)
            else:
                raise SnapshotExportError(f"Unsupported changed entry type for {rel!r}.")
        exported = capture_worktree_snapshot(dest)
        expected = _expected_export_records(snapshot, exclude_set)
        if exported.head != snapshot.head or exported.entry_records != expected:
            raise SnapshotExportError(
                "Isolated export does not reproduce the verified snapshot "
                f"({describe_snapshot_difference(WorktreeSnapshot(snapshot.head, '', (), expected, ()), exported) or 'records differ'})."
            )
        if exported.artifact_records:
            raise SnapshotExportError(f"Fresh export unexpectedly contains artifacts: {exported.artifact_paths[:8]}")
        return dest
    except BaseException:
        remove_export(dest)
        raise


# --------------------------------------------------------------------------------------------------
# Phase 1 U7: materialise a commit from raw blobs (no checkout, no attribute conversion)
# --------------------------------------------------------------------------------------------------

def _ls_tree_full(cwd: Path, rev: str, *, git_dir: Path | None = None, work_tree: Path | None = None
                  ) -> dict[str, tuple[str, str]]:
    """{path: (mode, sha)} of every non-tree entry of `rev` (paths decoded strictly as UTF-8)."""
    raw = _run_git_bytes(["ls-tree", "-r", "-z", "--full-tree", rev], cwd=cwd, git_dir=git_dir, work_tree=work_tree)
    out: dict[str, tuple[str, str]] = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, sep, path_b = item.partition(b"\t")
        parts = meta.decode("ascii", "strict").split(" ")
        if not sep or len(parts) != 3 or not path_b:
            raise PublicationIntegrityError(f"Malformed ls-tree record {item[:120]!r}.")
        try:
            path = path_b.decode("utf-8")
        except UnicodeDecodeError:
            raise ImportRejected("tree path is not UTF-8", repr(path_b[:80]), kind="path") from None
        out[path] = (parts[0], parts[2])
    return out


def _cat_blobs(cwd: Path, shas: list[str], *, git_dir: Path | None = None, work_tree: Path | None = None
               ) -> dict[str, bytes]:
    """Read raw blobs with one bounded `cat-file --batch` (never through filters or textconv)."""
    uniq = sorted(set(shas))
    if not uniq:
        return {}
    raw = _run_git_bytes(["cat-file", "--batch"], cwd=cwd, git_dir=git_dir, work_tree=work_tree,
                         input_bytes="".join(f"{x}\n" for x in uniq).encode("ascii"))
    out: dict[str, bytes] = {}
    pos = 0
    for sha in uniq:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode("ascii").split(" ")
        if len(header) != 3 or header[0] != sha or header[1] != "blob":
            raise PublicationIntegrityError(f"Unexpected cat-file header {header!r} for {sha}.")
        size = int(header[2])
        out[sha] = raw[nl + 1:nl + 1 + size]
        if raw[nl + 1 + size:nl + 2 + size] != b"\n" or len(out[sha]) != size:
            raise PublicationIntegrityError(f"Truncated cat-file output for {sha}.")
        pos = nl + 2 + size
    return out


def _tree_collisions(paths: list[str] | set[str] | Mapping[str, Any]) -> list[tuple[str, str]]:
    """Pairs of differently spelled path components that share a collision key at the same location."""
    seen: dict[tuple[str, ...], str] = {}
    pairs: list[tuple[str, str]] = []
    for rel in sorted(paths):
        parts = rel.split("/")
        for i, part in enumerate(parts):
            if collision_key(part).rstrip(" .") == ".git" or part in ("", ".", ".."):
                raise ImportRejected("tree contains a .git or relative component", rel, kind="git_metadata",
                                     manual_review=True)
            key = tuple(collision_key(x) for x in parts[: i + 1])
            prev = seen.setdefault(key, "/".join(parts[: i + 1]))
            if prev != "/".join(parts[: i + 1]):
                pairs.append((prev, "/".join(parts[: i + 1])))
                break
    return pairs


def _filesystem_merges(probe_parent: Path, a: str, b: str) -> bool:
    """True if the filesystem holding `probe_parent` resolves the last components of a and b to one entry."""
    na, nb = a.rsplit("/", 1)[-1], b.rsplit("/", 1)[-1]
    probe = Path(tempfile.mkdtemp(prefix=".noxx-probe-", dir=str(probe_parent)))
    try:
        (probe / na).mkdir()
        return os.path.lexists(probe / nb)
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def materialise_commit(dest: Path, commit: str, *, git_dir: Path | None = None, work_tree: Path | None = None) -> None:
    """Write every entry of `commit` into the empty worktree `dest` from raw blob bytes, then index it.

    Fails closed (ImportRejected) on a tree whose paths collide under the APFS collision key, before
    any file is written. Files are created with O_EXCL|O_NOFOLLOW so an alias can never overwrite an
    earlier entry. Gitlinks become empty directories, as with checkout.
    """
    root = Path(os.path.realpath(dest))
    if [p.name for p in root.iterdir() if p.name != ".git"]:
        raise RuntimeError(f"Refusing to materialise into non-empty worktree {root}.")
    entries = _ls_tree_full(root, commit, git_dir=git_dir, work_tree=work_tree)
    for a, b in _tree_collisions(entries):
        if _filesystem_merges(root, a, b):
            raise ImportRejected(f"collides with {a!r} on this filesystem; refusing to materialise", b,
                                 kind="collision", manual_review=True)
    blobs = _cat_blobs(root, [sha for m, sha in entries.values() if m != GIT_MODE_GITLINK],
                       git_dir=git_dir, work_tree=work_tree)
    for rel in sorted(entries):
        mode, sha = entries[rel]
        dst = root.joinpath(*rel.split("/"))
        parent = dst.parent
        parent.mkdir(parents=True, exist_ok=True)
        if Path(os.path.realpath(parent)) != parent or not str(parent).startswith(str(root)):
            raise RuntimeError(f"Refusing to materialise {rel!r} through a link.")
        if mode == GIT_MODE_GITLINK:
            dst.mkdir()
        elif mode == GIT_MODE_LINK:
            os.symlink(os.fsdecode(blobs[sha]), dst)
        elif mode in (GIT_MODE_FILE, GIT_MODE_EXEC):
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                view = memoryview(blobs[sha])
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
            os.chmod(dst, 0o755 if mode == GIT_MODE_EXEC else 0o644)
        else:
            raise PublicationIntegrityError(f"Unsupported tree mode {mode} for {rel!r}.")
    _run_git(["read-tree", commit], cwd=root, git_dir=git_dir, work_tree=work_tree)
    _run_git(["update-index", "-q", "--refresh"], cwd=root, git_dir=git_dir, work_tree=work_tree, check=False)
    # Proof: raw bytes on disk equal the blobs (the index is not trusted for this).
    for rel, (mode, sha) in entries.items():
        if mode == GIT_MODE_GITLINK:
            continue
        p = root.joinpath(*rel.split("/"))
        got = os.fsencode(os.readlink(p)) if mode == GIT_MODE_LINK else _read_regular_file_nofollow(p)
        if got != blobs[sha]:
            raise PublicationIntegrityError(f"Materialised {rel!r} does not equal its blob.")


# --------------------------------------------------------------------------------------------------
# Phase 1 U3: candidate commits built from validated entries with Git plumbing only
# --------------------------------------------------------------------------------------------------

NOXX_COMMIT_IDENTITY = ("Noxx", "noxx@noxx.invalid")


def _hash_blob(cwd: Path, data: bytes, *, git_dir: Path | None, work_tree: Path | None) -> str:
    sha = _run_git_bytes(["hash-object", "-w", "--no-filters", "-t", "blob", "--stdin"], cwd=cwd,
                         git_dir=git_dir, work_tree=work_tree, input_bytes=data).decode("ascii").strip()
    if sha != git_blob_sha(data):
        raise PublicationIntegrityError("hash-object did not store the exact bytes.")
    return sha


def build_candidate_commit(
    repo: Path,
    base: str,
    changes: Mapping[str, tuple[str, bytes | None]],
    *,
    message: str = "noxx candidate",
    git_dir: Path | None = None,
    work_tree: Path | None = None,
) -> str:
    """Create (but never reference) commit C = base + `changes`, using hash-object/mktree/commit-tree.

    `changes` maps a path to (mode, raw bytes) or (mode, None) for a deletion. No index, worktree,
    attribute or ref is involved. Identity and dates are fixed (author/committer Noxx, dated at the
    baseline's committer time), so equal inputs give an equal SHA. The new tree is read back and
    must equal the requested entries exactly.
    """
    base = _require_sha40(base, what="Candidate baseline")
    entries = _ls_tree_full(repo, base, git_dir=git_dir, work_tree=work_tree)
    want = dict(entries)
    for rel, (mode, data) in changes.items():
        if data is None:
            if want.pop(rel, None) is None:
                raise PublicationIntegrityError(f"Deletion of {rel!r}, which is not in the baseline.")
            continue
        if mode not in (GIT_MODE_FILE, GIT_MODE_EXEC, GIT_MODE_LINK):
            raise PublicationIntegrityError(f"Refusing candidate mode {mode} for {rel!r}.")
        want[rel] = (mode, _hash_blob(repo, data, git_dir=git_dir, work_tree=work_tree))
    for a, b in _tree_collisions(want):
        if a in changes or b in changes or any(c.startswith((a + "/", b + "/")) for c in changes):
            raise ImportRejected(f"collides with {a!r} (case or Unicode normalization)", b, kind="collision")

    tree_children: dict[str, dict[str, tuple[str, str, str]]] = {"": {}}
    for rel in want:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            tree_children.setdefault("/".join(parts[:i]), {})
    for rel, (mode, sha) in want.items():
        parent, _, name = rel.rpartition("/")
        tree_children[parent][name] = (mode, "commit" if mode == GIT_MODE_GITLINK else "blob", sha)

    def _mk(prefix: str) -> str:
        kids = tree_children[prefix]
        for d in [d for d in tree_children if d and d.rpartition("/")[0] == prefix]:
            kids[d.rpartition("/")[2]] = ("040000", "tree", _mk(d))
        body = "".join(f"{m} {t} {sha}\t{n}\0" for n, (m, t, sha) in sorted(kids.items()))
        return _run_git(["mktree", "-z"], cwd=repo, git_dir=git_dir, work_tree=work_tree,
                        input_text=body).stdout.strip()

    tree = _mk("")
    when = _run_git(["log", "-1", "--format=%ct", base], cwd=repo, git_dir=git_dir, work_tree=work_tree).stdout.strip()
    name, email = NOXX_COMMIT_IDENTITY
    ident_env = {
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": f"@{when} +0000",
        "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": f"@{when} +0000",
    }
    commit = _run_git(["-c", "commit.gpgSign=false", "commit-tree", tree, "-p", base, "-F", "-"], cwd=repo,
                      git_dir=git_dir, work_tree=work_tree, input_text=message.rstrip("\n") + "\n",
                      env_extra=ident_env).stdout.strip()
    commit = _require_sha40(commit, what="Candidate commit")
    if _ls_tree_full(repo, commit, git_dir=git_dir, work_tree=work_tree) != want:
        raise PublicationIntegrityError("Candidate tree does not round-trip the validated entries.")
    return commit


def _read_worktree_changes(root: Path, files: list[str]) -> dict[str, tuple[str, bytes | None]]:
    """Raw (mode, bytes) of each changed path, without following links; a missing path is a deletion."""
    out: dict[str, tuple[str, bytes | None]] = {}
    for rel in files:
        p = _safe_rel_path(root, rel)
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            out[rel] = (GIT_MODE_FILE, None)
            continue
        if stat.S_ISLNK(st.st_mode):
            out[rel] = (GIT_MODE_LINK, os.fsencode(os.readlink(p)))
        elif stat.S_ISREG(st.st_mode):
            out[rel] = (GIT_MODE_EXEC if st.st_mode & stat.S_IXUSR else GIT_MODE_FILE, _read_regular_file_nofollow(p))
        else:
            raise PublicationIntegrityError(f"Unsupported changed entry type for {rel!r}.")
    return out


def _issue_candidate_ref(repo: Path, *, git_dir: Path | None, work_tree: Path | None) -> str | None:
    """U4: `refs/noxx/candidates/issue-N` for a worktree on branch `noxx/issue-N`, else None."""
    proc = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=repo, git_dir=git_dir, work_tree=work_tree, check=False)
    m = re.fullmatch(r"refs/heads/noxx/issue-([0-9]{1,9})", proc.stdout.strip())
    return f"refs/noxx/candidates/issue-{int(m.group(1))}" if m else None


def _ref_value(repo: Path, ref: str, *, git_dir: Path | None, work_tree: Path | None) -> str:
    return _run_git(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], cwd=repo, git_dir=git_dir,
                    work_tree=work_tree, check=False).stdout.strip().lower()


def _tree_of(repo: Path, commit: str, *, git_dir: Path | None, work_tree: Path | None) -> str:
    return _run_git(["rev-parse", f"{commit}^{{tree}}"], cwd=repo, git_dir=git_dir, work_tree=work_tree).stdout.strip()


def record_candidate(worktree_dir: Path) -> str | None:
    """U4: accumulate the worktree's current change set into `refs/noxx/candidates/issue-N`.

    Builds C = HEAD + raw worktree changes (U3 builder) and compare-and-swaps the candidate ref
    from its previous value. Returns C, or None when the worktree has no change (the ref is then
    removed, also by compare-and-swap). Raises for a worktree that is not on `noxx/issue-N`.
    """
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    root = (wt or Path(os.path.realpath(worktree_dir))).resolve()
    cref = _issue_candidate_ref(root, git_dir=git_dir, work_tree=wt)
    if cref is None:  # not a Noxx issue worktree (e.g. a stand-alone test checkout): nothing to accumulate
        return None
    base = _require_sha40(head_commit(root), what="Worktree HEAD")
    old = _ref_value(root, cref, git_dir=git_dir, work_tree=wt)
    tracked, untracked = _list_stageable_files(root)
    files = sorted(dict.fromkeys([*tracked, *untracked]))
    if not files:
        if old:
            _run_git(["update-ref", "-d", cref, old], cwd=root, git_dir=git_dir, work_tree=wt)
        return None
    commit = build_candidate_commit(root, base, _read_worktree_changes(root, files),
                                    message="noxx: accumulated repair candidate", git_dir=git_dir, work_tree=wt)
    _run_git(["update-ref", "-m", "noxx: accumulate candidate", cref, commit, old or "0" * 40], cwd=root,
             git_dir=git_dir, work_tree=wt)
    return commit


def _atomic_publish_refs(repo: Path, *, commit: str, base: str, git_dir: Path | None, work_tree: Path | None) -> None:
    """Compare-and-swap HEAD's branch base -> commit (and the issue candidate ref) in one ref transaction."""
    lines = ["start", f"update HEAD {commit} {base}"]
    cref = _issue_candidate_ref(repo, git_dir=git_dir, work_tree=work_tree)
    if cref:
        old = _ref_value(repo, cref, git_dir=git_dir, work_tree=work_tree)
        if old and _tree_of(repo, old, git_dir=git_dir, work_tree=work_tree) != _tree_of(
                repo, commit, git_dir=git_dir, work_tree=work_tree):
            raise PublicationIntegrityError(
                f"Worktree diverged from the accumulated candidate {cref} ({old[:12]}); refusing to publish."
            )
        lines.append(f"update {cref} {commit} {old or '0' * 40}")
    lines += ["prepare", "commit", ""]
    _run_git(["update-ref", "-m", "noxx: publish validated candidate", "--stdin"], cwd=repo, git_dir=git_dir,
             work_tree=work_tree, input_text="\n".join(lines))


def remove_export(export_dir: Path) -> None:
    """Delete an export (its holder directory), tolerating read-only Git object files."""
    holder = export_dir.parent if export_dir.name == "tree" else export_dir

    def _onerror(func: Any, path: str, _exc: Any) -> None:
        try:
            os.chmod(path, stat.S_IRWXU)
            func(path)
        except OSError:
            pass

    shutil.rmtree(holder, onerror=_onerror)


def _write_regular_atomic(dst: Path, data: bytes, *, executable: bool) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".noxx-import-", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o755 if executable else 0o644)
        os.replace(tmp, dst)  # replaces a link itself, never its target
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_export_entry(root: Path, rel: str, budget: list[int]) -> tuple[str, bytes] | None:
    """Bounded, no-follow read of one export path: (git mode, bytes | link target) or None if absent."""
    target = _safe_rel_path(root, rel)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    except OSError as exc:  # e.g. ENOTDIR when a parent became a file
        raise ImportRejected(f"unreadable entry ({exc.__class__.__name__})", rel, kind="type_change") from None
    if stat.S_ISDIR(st.st_mode):
        return None  # the file was replaced by a directory: its children are separate entries
    if stat.S_ISLNK(st.st_mode):
        return GIT_MODE_LINK, os.fsencode(os.readlink(target))
    if not stat.S_ISREG(st.st_mode):
        raise ImportRejected("unsupported entry type (only regular files and symlinks)", rel, kind="type")
    if st.st_size > MAX_FILE_BYTES:
        raise ImportRejected(f"entry larger than {MAX_FILE_BYTES} bytes", rel, kind="limits")
    if st.st_size > budget[0]:
        raise ImportRejected(f"change set larger than {MAX_TOTAL_BYTES} bytes", rel, kind="limits")
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise ImportRejected("entry changed while it was being read", rel, kind="type")
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_BYTES or size > budget[0]:
                raise ImportRejected("entry grew past the size limit while it was being read", rel, kind="limits")
            chunks.append(chunk)
    finally:
        os.close(fd)
    budget[0] -= size
    return (GIT_MODE_EXEC if fst.st_mode & stat.S_IXUSR else GIT_MODE_FILE), b"".join(chunks)


def _head_tree_entries(worktree_dir: Path) -> dict[str, tuple[str, str]]:
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    raw = _run_git_bytes(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=worktree_dir, git_dir=git_dir, work_tree=wt)
    out: dict[str, tuple[str, str]] = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, _, path = item.partition(b"\t")
        mode, _type, sha = meta.decode("ascii").split(" ")
        out[path.decode("utf-8", "surrogateescape")] = (mode, sha.lower())
    return out


class _WorktreeTransaction:
    """Apply entries to a worktree so that any failure restores it byte-for-byte (Phase 0D M1 step 5).

    Every displaced entry is first renamed to a backup in its own directory (atomic, no copy);
    created directories are recorded. Backups are discarded only after `commit()`.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.token = uuid.uuid4().hex[:12]
        self.backups: list[tuple[Path, Path]] = []  # (original, backup)
        self.placed: list[Path] = []
        self.created_dirs: list[Path] = []

    def _parent(self, rel: str) -> Path:
        dst = self.root / rel
        cur = self.root
        for part in PurePosixPath(rel).parts[:-1]:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                os.mkdir(cur, 0o755)
                self.created_dirs.append(cur)
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise SnapshotExportError(f"Import parent {cur.relative_to(self.root)!s} is not a directory.")
        if not dst.parent.resolve().is_relative_to(self.root):
            raise SnapshotExportError(f"Import path {rel!r} escaped the authoritative worktree.")
        return dst

    def _displace(self, dst: Path) -> None:
        if not os.path.lexists(dst):
            return
        if os.path.isdir(dst) and not os.path.islink(dst):
            raise SnapshotExportError(f"Refusing to replace directory {dst.relative_to(self.root)!s}.")
        bak = dst.with_name(f".noxx-import-bak-{self.token}-{len(self.backups)}")
        os.rename(dst, bak)
        self.backups.append((dst, bak))

    def remove(self, rel: str) -> None:
        self._displace(self.root / rel)

    def put(self, rel: str, mode: str, data: bytes) -> None:
        dst = self._parent(rel)
        self._displace(dst)
        if mode == GIT_MODE_LINK:
            os.symlink(os.fsdecode(data), dst)
        else:
            _write_regular_atomic(dst, data, executable=mode == GIT_MODE_EXEC)
        self.placed.append(dst)

    def rollback(self) -> None:
        errors = []
        for dst in reversed(self.placed):
            try:
                if os.path.lexists(dst):
                    os.unlink(dst)
            except OSError as exc:
                errors.append(f"{dst}: {exc}")
        for dst, bak in reversed(self.backups):
            try:
                os.rename(bak, dst)
            except OSError as exc:
                errors.append(f"{dst}: {exc}")
        for d in reversed(self.created_dirs):
            with contextlib.suppress(OSError):
                os.rmdir(d)
        if errors:
            raise SnapshotExportError(
                "IMPORT ROLLBACK FAILED; the authoritative worktree needs manual repair: " + "; ".join(errors[:5])
            )

    def commit(self) -> None:
        for _dst, bak in self.backups:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(bak)


def import_export_changes(
    export_dir: Path,
    worktree_dir: Path,
    *,
    expected_head: str,
    approvals: tuple[ExecBitApproval, ...] | list[ExecBitApproval] = (),
    issue_number: int | None = None,
    record_approval_use: Callable[[list[ExecBitApproval]], None] | None = None,
) -> WorktreeSnapshot:
    """Make the authoritative worktree's stageable entries equal a repair workspace's (12.2.12, Phase 1 U1/U2).

    Validation happens before mutation: the export is read with bounded, no-follow reads; the
    baseline-relative change set must pass the path policy and the whole-tree collision check against
    the baseline tree (read from Git objects, never from disk), and executable bits need an approval
    bound to (issue, baseline, path, blob). Only then is the worktree changed, inside a transaction
    that restores every entry if anything fails, including the final reproduction check. Rejections
    raise ImportRejected (a PublicationIntegrityError); other failures raise SnapshotExportError.
    """
    head = _require_sha40(expected_head, what="Repair workspace HEAD")
    src_root = Path(os.path.realpath(export_dir))
    src_git, src_wt = _resolve_workspace_git(src_root)
    export_head = _run_git(["rev-parse", "HEAD"], cwd=src_root, git_dir=src_git, work_tree=src_wt).stdout.strip().lower()
    if export_head != head:
        raise SnapshotExportError(
            f"Repair workspace HEAD moved ({head[:12]} -> {export_head[:12]}); refusing to import."
        )
    current = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
    if current.head != head:
        raise SnapshotExportError("Authoritative worktree HEAD changed while the repair agent ran.")
    exported_paths = list_changed_files(src_root)  # strict porcelain; no content read yet
    touched = sorted(set(exported_paths) | set(current.changed_files))
    if len(touched) > MAX_ENTRIES:
        raise ImportRejected(f"{len(touched)} changed entries exceed the limit of {MAX_ENTRIES}", kind="limits")
    _git_dir, wt = _resolve_workspace_git(worktree_dir)
    dst_root = (wt or Path(os.path.realpath(worktree_dir))).resolve()

    baseline = _head_tree_entries(worktree_dir)
    budget = [MAX_TOTAL_BYTES]
    desired: dict[str, tuple[str, bytes] | None] = {rel: _read_export_entry(src_root, rel, budget) for rel in touched}
    changes: dict[str, tuple[str, bytes | None]] = {}
    for rel, entry in desired.items():
        base = baseline.get(rel)
        if entry is None:
            if base is not None:
                changes[rel] = (base[0], None)
        elif base is None or base[0] != entry[0] or base[1] != git_blob_sha(entry[1]):
            changes[rel] = entry
    check_change_set(changes, baseline, approvals=tuple(approvals), issue_number=issue_number, baseline_commit=head)
    # U4: the approvals this import actually relies on (new executable bit with the exact blob).
    used = [
        a for a in approvals
        if a.issue_number == issue_number and a.baseline_commit == head
        and (changes.get(a.path) or ("", None))[0] == GIT_MODE_EXEC
        and changes[a.path][1] is not None and git_blob_sha(changes[a.path][1]) == a.blob_sha  # type: ignore[arg-type]
        and (baseline.get(a.path) or ("",))[0] != GIT_MODE_EXEC
    ]
    if used and record_approval_use is None:
        raise ImportRejected("executable-bit approval use cannot be journalled", used[0].path, kind="exec_bit_unapproved")
    assert_changed_symlinks_safe(src_root, [r for r, e in desired.items() if e is not None and e[0] == GIT_MODE_LINK])

    txn = _WorktreeTransaction(dst_root)
    try:
        for rel in sorted((r for r, e in desired.items() if e is None), reverse=True):
            txn.remove(rel)
        for rel in sorted(r for r, e in desired.items() if e is not None):
            mode, data = desired[rel]  # type: ignore[misc]
            txn.put(rel, mode, data)
        imported = capture_worktree_snapshot(worktree_dir, include_artifacts=False)
        exported = capture_worktree_snapshot(src_root, include_artifacts=False)
        # This transaction's own backups are still present (they are removed only on success).
        own = f"/.noxx-import-bak-{txn.token}-"
        imported_records = tuple(r for r in imported.entry_records if own not in "/" + r.split(":", 2)[1])
        if imported.head != exported.head or imported_records != exported.entry_records:
            raise SnapshotExportError(
                "Authoritative worktree does not reproduce the repair workspace after import "
                f"({describe_snapshot_difference(exported, imported) or 'records differ'}); rolled back."
            )
        if used:
            record_approval_use(used)  # type: ignore[misc]  # durable before the import is final
    except BaseException as exc:
        txn.rollback()
        if isinstance(exc, (SnapshotExportError, PublicationIntegrityError)) or not isinstance(exc, Exception):
            raise
        raise SnapshotExportError(f"Import failed and was rolled back: {exc.__class__.__name__}: {exc}") from exc
    txn.commit()
    return capture_worktree_snapshot(worktree_dir, include_artifacts=False)


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a path glob (`**` spans directories, `*`/`?` do not) to an anchored regex."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(f"^{out}$")


@functools.lru_cache(maxsize=4096)
def _glob_pair(pattern: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    return glob_to_regex(pattern), glob_to_regex(fold_path(pattern))


def path_matches_any(rel: str, patterns: list[str] | tuple[str, ...]) -> bool:
    """Literal glob match, or a match of the collision-folded path against the folded glob.

    On case-insensitive / normalization-insensitive volumes `Tests/x.py` or `CONFTEST.py` IS the
    protected file, so protection never depends on the spelling the producer chose (Phase 1 U1).
    """
    folded = fold_path(rel)
    for p in patterns:
        literal, folded_re = _glob_pair(p)
        if literal.match(rel) or folded_re.match(folded):
            return True
    return False


def check_export_after_run(
    export_dir: Path,
    before: WorktreeSnapshot,
    *,
    allowed_output_globs: list[str] | tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Compare an export after target code ran in it: `(problems, allowed_new_outputs)`.

    Source entries present before the run may never change, disappear or change mode. New files
    are accepted only when they match a documented test-output glob; anything else (new untracked
    or ignored files outside the allowlist) is reported.
    """
    after = capture_worktree_snapshot(export_dir)
    problems: list[str] = []
    if after.head != before.head:
        problems.append(f"HEAD {before.head[:12]} -> {after.head[:12]}")
    before_by_path = {record_path(r): r for r in before.entry_records}
    after_by_path = {record_path(r): r for r in after.entry_records}
    for rel, rec in before_by_path.items():
        if after_by_path.get(rel) != rec:
            problems.append(f"source entry mutated: {rel}")
    allowed: list[str] = []
    new_paths = sorted(set(after_by_path) - set(before_by_path)) + list(after.artifact_paths)
    for rel in new_paths:
        if path_matches_any(rel, allowed_output_globs):
            allowed.append(rel)
        else:
            problems.append(f"unexpected new file: {rel}")
    return problems, allowed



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


_SAFE_BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,200}(?<![/.])$")
_HEX40_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _require_sha40(value: str, *, what: str) -> str:
    clean = str(value or "").strip().lower()
    if not _HEX40_SHA_RE.match(clean):
        raise PublicationIntegrityError(f"{what} is not a full 40-hex commit SHA: {value!r}.")
    return clean


def _require_safe_branch(branch_name: str) -> str:
    if not _SAFE_BRANCH_RE.match(branch_name or ""):
        raise PublicationIntegrityError(f"Refusing unsafe branch name {branch_name!r}.")
    return branch_name


def verify_local_commit(
    worktree_dir: Path,
    *,
    commit_sha: str,
    expected_baseline_commit: str,
    expected_diff_fingerprint: str,
    candidate: bool = False,
) -> None:
    """Raise PublicationIntegrityError unless HEAD == commit, sole parent == baseline, exact diff, clean tree.

    `candidate=True` (U5) validates a commit that no ref points to yet: HEAD must still be the
    baseline and the worktree must hold exactly the verified change (same fingerprint).
    """
    clean_sha = _require_sha40(commit_sha, what="Local commit")
    base = _require_sha40(expected_baseline_commit, what="Expected baseline commit")
    local_head = head_commit(worktree_dir).strip().lower()
    if local_head != (base if candidate else clean_sha):
        raise PublicationIntegrityError(
            f"Local HEAD ({local_head[:12]}) != {'baseline' if candidate else 'commit'} "
            f"({(base if candidate else clean_sha)[:12]}).")
    parents = commit_parent_shas(worktree_dir, clean_sha)
    if parents != [base]:
        raise PublicationIntegrityError(
            f"Commit parent mismatch (parents={parents} != expected [{base}])."
        )
    if candidate:
        if compute_worktree_diff_fingerprint(worktree_dir) != expected_diff_fingerprint.strip().lower():
            raise PublicationIntegrityError("Worktree no longer holds the verified change set.")
    else:
        leftover = list_changed_files(worktree_dir)
        if leftover:
            raise PublicationIntegrityError(f"Worktree has uncommitted changes after commit: {leftover}.")
    committed_fp = compute_committed_diff_fingerprint(
        worktree_dir, commit=clean_sha, expected_parent=base
    )
    if committed_fp != expected_diff_fingerprint.strip().lower():
        raise PublicationIntegrityError(
            f"Committed diff fingerprint mismatch ({committed_fp[:12]} != verified "
            f"{expected_diff_fingerprint[:12]})."
        )


def commit_verified_changes(
    worktree_dir: Path,
    *,
    commit_message: str,
    target_repo_dir: Path | None,
    expected_baseline_commit: str,
    expected_diff_fingerprint: str,
    expected_changed_files: list[str] | tuple[str, ...],
    pre_commit_check: Callable[[], None] | None = None,
    post_commit_check: Callable[[str], None] | None = None,
) -> str:
    """Build the verified change set as one commit and publish it to HEAD atomically (local only).

    U3/U5: the commit is built from the raw worktree bytes with hash-object/mktree/commit-tree
    (fixed identity, no index, no attributes). It is validated, and `post_commit_check(sha)` runs,
    while no ref points to it and HEAD is still the baseline. Only then does one compare-and-swap
    ref transaction move HEAD's branch (and `refs/noxx/candidates/issue-N`). A failed check leaves
    every ref unchanged; the unreferenced objects are garbage. Every mismatch raises
    PublicationIntegrityError.
    """
    resolved_wt, _ = _require_isolated_worktree(worktree_dir, target_repo_dir)
    if pre_commit_check is not None:
        pre_commit_check()
    base = _require_sha40(expected_baseline_commit, what="Expected baseline commit")
    if not expected_diff_fingerprint:
        raise PublicationIntegrityError("Refusing to commit without an expected diff fingerprint.")

    git_dir, wt = _resolve_workspace_git(resolved_wt, sanitize=True)
    cur_head = head_commit(resolved_wt).strip().lower()
    if cur_head != base:
        raise PublicationIntegrityError(f"Pre-commit HEAD mismatch ({cur_head[:12]} != {base[:12]}).")

    tracked, untracked = _list_stageable_files(resolved_wt)
    current_files = sorted(dict.fromkeys([*tracked, *untracked]))
    exp_sorted = sorted(dict.fromkeys(str(p) for p in expected_changed_files))
    if not current_files:
        raise PublicationIntegrityError("Worktree has no verified changes to commit.")
    if current_files != exp_sorted:
        raise PublicationIntegrityError(
            f"Pre-commit changed files mismatch (actual={current_files} != expected={exp_sorted})."
        )
    actual_fp = compute_worktree_diff_fingerprint(resolved_wt)
    if actual_fp != expected_diff_fingerprint.strip().lower():
        raise PublicationIntegrityError(
            f"Pre-commit diff fingerprint mismatch ({actual_fp[:12]} != {expected_diff_fingerprint[:12]})."
        )

    effective = (wt or resolved_wt).resolve()
    changes = _read_worktree_changes(effective, current_files)
    commit_sha = build_candidate_commit(resolved_wt, base, changes, message=commit_message,
                                        git_dir=git_dir, work_tree=wt)
    built_files = sorted(
        p for p in _run_git(["diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", base, commit_sha],
                            cwd=resolved_wt, git_dir=git_dir, work_tree=wt).stdout.split("\0") if p)
    if built_files != exp_sorted:
        raise PublicationIntegrityError(
            f"Candidate commit does not equal verified change set (built={built_files} != expected={exp_sorted})."
        )
    verify_local_commit(resolved_wt, commit_sha=commit_sha, expected_baseline_commit=base,
                        expected_diff_fingerprint=expected_diff_fingerprint, candidate=True)
    if post_commit_check is not None:
        post_commit_check(commit_sha)
    _atomic_publish_refs(resolved_wt, commit=commit_sha, base=base, git_dir=git_dir, work_tree=wt)
    _run_git(["read-tree", commit_sha], cwd=resolved_wt, git_dir=git_dir, work_tree=wt)
    _run_git(["update-index", "-q", "--refresh"], cwd=resolved_wt, git_dir=git_dir, work_tree=wt, check=False)
    verify_local_commit(
        resolved_wt,
        commit_sha=commit_sha,
        expected_baseline_commit=base,
        expected_diff_fingerprint=expected_diff_fingerprint,
    )
    return commit_sha


class PushTransport(Protocol):
    """Network edge of publication. Only `ls-remote` and a non-force push are substitutable.

    Commit creation, post-commit validation, 40-hex checks, and post-push remote confirmation
    are always performed by Noxx itself (see `push_and_confirm`), never by the transport.
    """

    def remote_branch_sha(self, branch_name: str) -> str | None: ...

    def push_commit(self, worktree_dir: Path, *, branch_name: str, commit_sha: str) -> None: ...


class GitPushTransport:
    """Production transport: hardened `git ls-remote` / non-force `git push <sha>:refs/heads/<branch>`."""

    def __init__(
        self,
        *,
        target_repo_dir: Path | None,
        remote: str = "origin",
        expected_fork_repo: str | None = None,
        ssh_key_path: Path | None = None,
        timeout_seconds: float = GIT_NETWORK_TIMEOUT_SECONDS,
    ) -> None:
        self.target_repo_dir = target_repo_dir
        self.remote = remote
        self.expected_fork_repo = expected_fork_repo
        self.ssh_key_path = ssh_key_path
        self.timeout_seconds = timeout_seconds
        self._push_target: str | None = None
        self._ssh_key: Path | None = None

    def _target(self) -> tuple[str, Path | None]:
        if self._push_target is None:
            push_target = _resolve_push_target(self.target_repo_dir, self.remote, self.expected_fork_repo)
            self._ssh_key = _validate_ssh_key_path(self.ssh_key_path) if _is_ssh_remote(push_target) else None
            self._push_target = push_target
        return self._push_target, self._ssh_key

    def _cwd(self) -> Path:
        if self.target_repo_dir is not None:
            return Path(os.path.realpath(self.target_repo_dir))
        return Path.cwd()

    def remote_branch_sha(self, branch_name: str) -> str | None:
        push_target, key = self._target()
        try:
            proc = _run_git(
                ["ls-remote", "--heads", push_target, f"refs/heads/{_require_safe_branch(branch_name)}"],
                cwd=self._cwd(),
                allow_ssh=_is_ssh_remote(push_target),
                ssh_key_path=key,
                timeout=self.timeout_seconds,
            )
        except (subprocess.CalledProcessError, GitTimeoutError, OSError) as exc:
            raise PublicationTransientError(f"git ls-remote failed for {branch_name!r}: {exc}") from exc
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == f"refs/heads/{branch_name}":
                return parts[0].strip().lower()
        return None

    def push_commit(self, worktree_dir: Path, *, branch_name: str, commit_sha: str) -> None:
        push_target, key = self._target()
        git_dir, wt = _resolve_workspace_git(Path(os.path.realpath(worktree_dir)))
        try:
            _run_git(
                ["push", "--no-verify", push_target, f"{commit_sha}:refs/heads/{_require_safe_branch(branch_name)}"],
                cwd=Path(os.path.realpath(worktree_dir)),
                git_dir=git_dir,
                work_tree=wt,
                allow_ssh=True,
                ssh_key_path=key,
                timeout=self.timeout_seconds,
            )
        except (subprocess.CalledProcessError, GitTimeoutError, OSError) as exc:
            raise PublicationTransientError(f"git push failed for {branch_name!r}: {exc}") from exc


def _checked_remote_sha(transport: PushTransport, branch_name: str) -> str | None:
    raw = transport.remote_branch_sha(branch_name)
    if raw is None:
        return None
    return _require_sha40(raw, what=f"Remote branch {branch_name!r} SHA")


def push_and_confirm(
    transport: PushTransport,
    worktree_dir: Path,
    *,
    branch_name: str,
    commit_sha: str,
    allow_missing_remote: bool = True,
) -> str:
    """Push a validated commit without overwrite and confirm the authoritative remote SHA.

    Returns "pushed" or "already_present". Raises RemoteStateConflictError when the remote
    branch is at any other SHA (never overwritten) or confirmation disagrees, and
    PublicationTransientError for network failures.
    """
    _require_safe_branch(branch_name)
    clean_sha = _require_sha40(commit_sha, what="Commit to publish")
    existing = _checked_remote_sha(transport, branch_name)
    action = "already_present"
    if existing is None:
        if not allow_missing_remote:
            raise RemoteStateConflictError(
                f"Remote branch {branch_name!r} vanished after a confirmed push; refusing blind re-push."
            )
        transport.push_commit(worktree_dir, branch_name=branch_name, commit_sha=clean_sha)
        action = "pushed"
    elif existing != clean_sha:
        raise RemoteStateConflictError(
            f"Remote branch {branch_name!r} already exists at {existing[:12]} "
            f"(refusing to overwrite with {clean_sha[:12]})."
        )
    confirmed = _checked_remote_sha(transport, branch_name)
    if confirmed != clean_sha:
        raise RemoteStateConflictError(
            f"Post-push remote confirmation failed for {branch_name!r}: "
            f"remote={confirmed!r} != verified={clean_sha!r}."
        )
    return action


def remote_branch_sha(
    worktree_dir: Path,  # noqa: ARG001 - kept for API compatibility
    *,
    push_target: str,
    branch_name: str,
    ssh_key_path: Path | None = None,
) -> str | None:
    """Query authoritative remote branch SHA via hardened `git ls-remote`; None if absent."""
    proc = _run_git(
        ["ls-remote", "--heads", push_target, f"refs/heads/{branch_name}"],
        cwd=Path(os.path.realpath(worktree_dir)),
        allow_ssh=_is_ssh_remote(push_target),
        ssh_key_path=ssh_key_path,
    )
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{branch_name}":
            return parts[0].strip().lower()
    return None


def commit_and_push_branch(
    worktree_dir: Path,
    *,
    branch_name: str,
    commit_message: str,
    target_repo_dir: Path | None = None,
    remote: str = "origin",
    expected_fork_repo: str | None = None,
    ssh_key_path: Path | None = None,
    expected_baseline_commit: str | None = None,
    expected_diff_fingerprint: str | None = None,
    expected_changed_files: list[str] | tuple[str, ...] | None = None,
    pre_commit_check: Callable[[], None] | None = None,
    post_commit_check: Callable[[str], None] | None = None,
    pre_push_check: Callable[[str], None] | None = None,
    confirm_remote_branch: bool = True,  # noqa: ARG001 - confirmation is now unconditional
    allow_overwrite_remote: bool = False,
    transport: PushTransport | None = None,
) -> str:
    """Low-level Git utility: commit worktree changes, push without overwrite, confirm remote SHA.

    NOT the production publication path: issue publication goes exclusively through
    `noxx.publisher.publish_verified_change`, which always supplies the verified manifest
    expectations. When expectations are supplied here, `commit_verified_changes` enforces them.
    Remote overwrite is never permitted and post-push confirmation is always performed.
    """
    if allow_overwrite_remote:
        raise PublicationIntegrityError("Remote branch overwrite is not supported.")
    resolved_wt, _ = _require_isolated_worktree(worktree_dir, target_repo_dir)
    effective_transport = transport or GitPushTransport(
        target_repo_dir=target_repo_dir,
        remote=remote,
        expected_fork_repo=expected_fork_repo,
        ssh_key_path=ssh_key_path,
    )
    if isinstance(effective_transport, GitPushTransport):
        effective_transport._target()  # validate remote + SSH key before any local mutation

    has_expectations = (
        expected_baseline_commit is not None
        or expected_diff_fingerprint is not None
        or expected_changed_files is not None
    )
    if has_expectations:
        if not (expected_baseline_commit and expected_diff_fingerprint and expected_changed_files is not None):
            raise PublicationIntegrityError(
                "Partial verification expectations supplied; baseline, fingerprint, and changed files are all required."
            )
        if has_working_tree_changes(resolved_wt) or head_commit(resolved_wt).strip().lower() == expected_baseline_commit.strip().lower():
            commit_sha = commit_verified_changes(
                resolved_wt,
                commit_message=commit_message,
                target_repo_dir=target_repo_dir,
                expected_baseline_commit=expected_baseline_commit,
                expected_diff_fingerprint=expected_diff_fingerprint,
                expected_changed_files=expected_changed_files,
                pre_commit_check=pre_commit_check,
                post_commit_check=post_commit_check,
            )
        else:
            commit_sha = head_commit(resolved_wt).strip().lower()
            verify_local_commit(
                resolved_wt,
                commit_sha=commit_sha,
                expected_baseline_commit=expected_baseline_commit,
                expected_diff_fingerprint=expected_diff_fingerprint,
            )
            if post_commit_check is not None:
                post_commit_check(commit_sha)
    else:
        if pre_commit_check is not None:
            pre_commit_check()
        git_dir, wt = _resolve_workspace_git(resolved_wt, sanitize=True)
        tracked, untracked = _list_stageable_files(resolved_wt)
        if tracked:
            _run_git(["add", "-u", "--", *tracked], cwd=resolved_wt, git_dir=git_dir, work_tree=wt)
        if untracked:
            _run_git(["add", "--", *untracked], cwd=resolved_wt, git_dir=git_dir, work_tree=wt)
        staged = _run_git(
            ["diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only"],
            cwd=resolved_wt,
            git_dir=git_dir,
            work_tree=wt,
        ).stdout.strip()
        if staged:
            _run_git(["commit", "--no-verify", "-m", commit_message], cwd=resolved_wt, git_dir=git_dir, work_tree=wt)
        commit_sha = head_commit(resolved_wt).strip().lower()
        if post_commit_check is not None:
            post_commit_check(commit_sha)

    if pre_push_check is not None:
        pre_push_check(commit_sha)
    if head_commit(resolved_wt).strip().lower() != commit_sha:
        raise PublicationIntegrityError(f"Local HEAD changed before push (expected {commit_sha[:12]}).")
    push_and_confirm(effective_transport, resolved_wt, branch_name=branch_name, commit_sha=commit_sha)
    return commit_sha
