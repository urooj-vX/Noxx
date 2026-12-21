"""Phase 1 U0 test support: known-defect markers, scratch volumes, fixture repos, state hashing.

Nothing here changes production behaviour. Any entry point that later units (U1-U7) will introduce
is reached through the `contract_*` / `production_*` adaptors at the bottom of this file. When a unit
lands, it updates only the adaptor. The assertions in the test module must not be weakened.
"""
from __future__ import annotations

import atexit
import functools
import hashlib
import importlib
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(REPO_ROOT / "src"))

from noxx import git_ops as G  # noqa: E402
from noxx.publication_errors import PublicationIntegrityError  # noqa: E402

# --------------------------------------------------------------------------------------------------
# Known-defect marker
# --------------------------------------------------------------------------------------------------

STRICT = os.environ.get("NOXX_U0_STRICT") == "1"  # report raw failures instead of expected failures
KNOWN_DEFECTS: list[dict[str, str]] = []


def known_defect(defect: str, *, fixed_by: str, exposes: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a regression test that is expected to FAIL against the current production code.

    - The test fails because the security invariant is violated (AssertionError): reported as an
      expected failure.
    - The test raises anything else (a harness or setup error): reported as an ERROR, never as the
      expected failure.
    - The test passes: reported as an unexpected success, which fails the run until the fixing unit
      removes the marker.
    - NOXX_U0_STRICT=1: no marker is applied, so the raw failures are shown.
    """

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        KNOWN_DEFECTS.append({"test": fn.__qualname__, "defect": defect, "fixed_by": fixed_by, "exposes": exposes})

        @functools.wraps(fn)
        def wrapper(self: unittest.TestCase, *a: Any, **kw: Any) -> Any:
            try:
                return fn(self, *a, **kw)
            except AssertionError:
                raise
            except unittest.SkipTest:
                raise
            except BaseException:
                outcome = getattr(self, "_outcome", None)
                if outcome is not None and hasattr(outcome, "expecting_failure"):
                    outcome.expecting_failure = False
                raise

        wrapper.__known_defect__ = (defect, fixed_by, exposes)  # type: ignore[attr-defined]
        return wrapper if STRICT else unittest.expectedFailure(wrapper)

    return deco


def missing_contract(defect: str, unit: str, what: str) -> AssertionError:
    return AssertionError(f"[{defect}] production has no {what} (to be provided by {unit})")


def contract_attr(module: str, attr: str, *, defect: str, unit: str) -> Any:
    """Return production `module.attr`; if it does not exist yet, fail the invariant (not an error)."""
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name == module:
            raise missing_contract(defect, unit, f"module {module}") from None
        raise
    if not hasattr(mod, attr):
        raise missing_contract(defect, unit, f"{module}.{attr}")
    return getattr(mod, attr)


# --------------------------------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------------------------------

def record_evidence(event: str, **data: Any) -> None:
    out = os.environ.get("NOXX_U0_EVIDENCE_DIR")
    if not out:
        return
    p = Path(out)
    p.mkdir(parents=True, exist_ok=True)
    with (p / "u0_evidence.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": event, **data}, ensure_ascii=True, default=str) + "\n")


# --------------------------------------------------------------------------------------------------
# Scratch-path guard
# --------------------------------------------------------------------------------------------------

def assert_scratch(path: Path) -> Path:
    """Refuse any test target inside the repository or the home directory (unless it is the temp dir)."""
    real = Path(os.path.realpath(path))
    tmp = Path(os.path.realpath(tempfile.gettempdir()))
    if real == REPO_ROOT or REPO_ROOT in real.parents:
        raise RuntimeError(f"Refusing to use a path inside the repository as a test target: {real}")
    home = Path(os.path.realpath(Path.home()))
    if (real == home or home in real.parents) and not (real == tmp or tmp in real.parents):
        raise RuntimeError(f"Refusing to use a path inside the home directory as a test target: {real}")
    return real


# --------------------------------------------------------------------------------------------------
# Disposable APFS disk images (no administrator rights)
# --------------------------------------------------------------------------------------------------

class VolumeUnavailable(RuntimeError):
    pass


class ScratchVolume:
    """One sparse APFS image in a fresh temp dir, attached -nobrowse at a private mount point."""

    FS = {"ci": "APFS", "cs": "Case-sensitive APFS"}

    def __init__(self, kind: str) -> None:
        if sys.platform != "darwin" or not shutil.which("hdiutil"):
            raise VolumeUnavailable("hdiutil is unavailable (macOS only)")
        self.kind = kind
        self.holder = assert_scratch(Path(tempfile.mkdtemp(prefix=f"noxx-u0-{kind}-")))
        self.image = self.holder / f"u0{kind}.sparseimage"
        self.mount = self.holder / "mnt"
        self.mount.mkdir()
        self.device = ""
        self.log: list[str] = []
        t0 = time.time()
        self._hdiutil("create", "-quiet", "-size", "1g", "-type", "SPARSE", "-fs", self.FS[kind],
                      "-volname", f"noxxu0{kind}", str(self.holder / f"u0{kind}"))
        out = self._hdiutil("attach", "-nobrowse", "-noautoopen", "-owners", "on", "-mountpoint", str(self.mount),
                            str(self.image), "-plist", capture=True)
        ents = plistlib.loads(out).get("system-entities", [])
        devs = sorted({e["dev-entry"] for e in ents if "dev-entry" in e}, key=len)
        if not devs:
            raise VolumeUnavailable(f"attach of {self.image} returned no device")
        self.device = devs[0]  # the whole-disk device created by this attach
        (self.mount / "NOXX_U0_SCRATCH_VOLUME").write_text(f"pid={os.getpid()} kind={kind}\n", encoding="utf-8")
        self.root = Path(os.path.realpath(self.mount))
        self.log.append(f"attached {kind} ({self.FS[kind]}) at {self.root} as {self.device} in {time.time() - t0:.1f}s")

    def _hdiutil(self, *args: str, capture: bool = False) -> bytes:
        proc = subprocess.run(["hdiutil", *args], capture_output=True, timeout=120)
        if proc.returncode != 0:
            raise VolumeUnavailable(f"hdiutil {args[0]} failed: {proc.stderr.decode(errors='replace')[-300:]}")
        return proc.stdout if capture else b""

    def detach(self) -> None:
        if self.device:
            for attempt, extra in enumerate(([], [], ["-force"])):
                proc = subprocess.run(["hdiutil", "detach", self.device, *extra], capture_output=True, timeout=120)
                if proc.returncode == 0:
                    self.log.append(f"detached {self.device} (attempt {attempt + 1}{' -force' if extra else ''})")
                    self.device = ""
                    break
                time.sleep(1.0)
            else:
                self.log.append(f"DETACH FAILED for {self.device}")
        if not self.device:
            shutil.rmtree(self.holder, ignore_errors=True)
            self.log.append(f"removed {self.holder}")

    def is_case_sensitive(self) -> bool:
        d = Path(tempfile.mkdtemp(dir=self.root, prefix="probe-"))
        (d / "Probe").write_bytes(b"")
        res = not (d / "probe").exists()
        shutil.rmtree(d)
        return res


_VOLUMES: dict[str, ScratchVolume] = {}
VOLUME_LOG: list[str] = []


def volume(kind: str) -> Path:
    """Return a scratch directory on the requested volume, attaching it on first use.

    On macOS a failure is a test ERROR: a required filesystem test is never silently skipped. On
    other platforms the test is skipped with a REQUIRED-BLOCKED reason, which must be counted as
    blocked, never as passed.
    """
    if kind not in _VOLUMES:
        try:
            _VOLUMES[kind] = ScratchVolume(kind)
        except VolumeUnavailable as exc:
            if sys.platform != "darwin":
                raise unittest.SkipTest(f"REQUIRED-BLOCKED: scratch {kind} volume unavailable: {exc}") from exc
            raise
        VOLUME_LOG.extend(_VOLUMES[kind].log)
        record_evidence("volume", kind=kind, log=_VOLUMES[kind].log, case_sensitive=_VOLUMES[kind].is_case_sensitive())
    return Path(tempfile.mkdtemp(dir=_VOLUMES[kind].root, prefix="t-"))


def detach_all_volumes() -> None:
    for kind in list(_VOLUMES):
        v = _VOLUMES.pop(kind)
        v.log.clear()
        v.detach()
        VOLUME_LOG.extend(v.log)
        record_evidence("volume_cleanup", kind=kind, log=v.log)


atexit.register(detach_all_volumes)


# --------------------------------------------------------------------------------------------------
# Fixture repositories
# --------------------------------------------------------------------------------------------------

_GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "u0",
            "GIT_AUTHOR_EMAIL": "u0@invalid", "GIT_COMMITTER_NAME": "u0", "GIT_COMMITTER_EMAIL": "u0@invalid",
            "GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000"}


def git(cwd: Path, *args: str, inp: bytes | None = None, check: bool = True) -> bytes:
    env = {**os.environ, **_GIT_ENV}
    proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                          cwd=cwd, env=env, input=inp, capture_output=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace')[-400:]}")
    return proc.stdout


def make_host_fork(root: Path, files: dict[str, tuple[int, bytes]]) -> Path:
    """Non-bare host fork whose `main` commit is built from raw blobs (no attributes, no checkout).

    Building from objects means a baseline can hold names that collide on the host volume (N4 corpus).
    The fork's own working directory stays empty; Noxx only ever clones from it.
    """
    host = assert_scratch(root) / "host_fork"
    host.mkdir(parents=True)
    git(host, "init", "-q", "-b", "main")
    tree: dict[str, Any] = {}
    for rel, (mode, data) in files.items():
        node = tree
        *dirs, leaf = rel.split("/")
        for d in dirs:
            node = node.setdefault(d, {})
        node[leaf] = (mode, git(host, "hash-object", "-w", "--stdin", inp=data).decode().strip())

    def emit(node: dict[str, Any]) -> str:
        ents = b""
        for name, v in node.items():
            if isinstance(v, dict):
                ents += f"040000 tree {emit(v)}\t".encode() + name.encode() + b"\0"
            else:
                mode = "100755" if v[0] & 0o111 else "100644"
                ents += f"{mode} blob {v[1]}\t".encode() + name.encode() + b"\0"
        return git(host, "mktree", "-z", inp=ents).decode().strip()

    commit = git(host, "commit-tree", emit(tree), "-m", "baseline").decode().strip()
    git(host, "update-ref", "refs/heads/main", commit)
    git(host, "symbolic-ref", "HEAD", "refs/heads/main")
    return host


def prepare(root: Path, files: dict[str, tuple[int, bytes]], *, issue: int = 7) -> tuple[Path, Path, str]:
    """Production `prepare_issue_worktree` against a fresh host fork. Returns (host, worktree, baseline)."""
    host = make_host_fork(root, files)
    ws, _branch, base = G.prepare_issue_worktree(host, root / "runtime" / "worktrees", issue_number=issue,
                                                 base_branch="main")
    return host, ws, base


def blob_at(ws: Path, rev: str, rel: str) -> bytes:
    return G._run_git_bytes(["cat-file", "blob", f"{rev}:{rel}"], cwd=ws)


def tree_entries(ws: Path, rev: str) -> dict[str, tuple[str, str]]:
    raw = G._run_git_bytes(["ls-tree", "-r", "-z", "--full-tree", rev], cwd=ws)
    out: dict[str, tuple[str, str]] = {}
    for item in filter(None, raw.split(b"\0")):
        meta, _, path = item.partition(b"\t")
        mode, _t, sha = meta.decode().split(" ")
        out[os.fsdecode(path)] = (mode, sha)
    return out


# --------------------------------------------------------------------------------------------------
# Authoritative-state hashing (Phase 0D A-M1 step 2)
# --------------------------------------------------------------------------------------------------

def authoritative_state(ws: Path) -> dict[str, Any]:
    """Refs, HEAD, `ls-tree -r HEAD` and every entry of the worktree (lstat mode plus bytes or link target)."""
    files: dict[str, str] = {}
    root = Path(os.path.realpath(ws))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                files[rel] = f"dir:{stat.S_IMODE(st.st_mode):o}"
            elif stat.S_ISLNK(st.st_mode):
                files[rel] = f"link:{os.readlink(p)}"
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                files[rel] = f"file:{stat.S_IMODE(st.st_mode):o}:{h.hexdigest()}"
            else:
                files[rel] = f"special:{stat.S_IFMT(st.st_mode):o}"
    head = G._run_git(["rev-parse", "HEAD"], cwd=ws).stdout.strip()
    refs = G._run_git(["for-each-ref", "--format=%(refname) %(objectname)"], cwd=ws).stdout
    tree = G._run_git_bytes(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=ws)
    return {"head": head, "refs": refs, "tree_sha256": hashlib.sha256(tree).hexdigest(), "files": files}


def state_diff(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    diffs = [f"{k} changed" for k in ("head", "refs", "tree_sha256") if before[k] != after[k]]
    bf, af = before["files"], after["files"]
    for rel in sorted(set(bf) | set(af)):
        if bf.get(rel) != af.get(rel):
            diffs.append(f"{rel!r}: {bf.get(rel, '<absent>')} -> {af.get(rel, '<absent>')}")
    return diffs


# --------------------------------------------------------------------------------------------------
# Adaptors: the ONLY place later units may change (to point at their new entry points)
# --------------------------------------------------------------------------------------------------

# Exceptions that count as a typed, fail-closed rejection by the import entry point.
REJECTION_TYPES: tuple[type[BaseException], ...] = (G.SnapshotExportError, PublicationIntegrityError)


APPROVAL_USES: list[Any] = []  # U4: what the adaptor's import journalled (RepairRole uses the state DB)


def production_import(export: Path, ws: Path, *, expected_head: str, approvals: Any = None, issue_number: int = 7) -> None:
    """Current production import entry point (repair.py -> git_ops.import_export_changes).

    U1/U2: approvals are passed exactly as RepairRole passes the operator's stored records. All
    U0 fixtures prepare issue 7.
    """
    from noxx.path_policy import normalize_approvals

    G.import_export_changes(export, ws, expected_head=expected_head,
                            approvals=normalize_approvals(approvals or ()), issue_number=issue_number,
                            record_approval_use=APPROVAL_USES.extend)


def production_commit(ws: Path, host: Path, base: str, *, post_commit_check: Callable[[str], None] | None = None) -> str:
    """Current production commit path (publisher -> git_ops.commit_verified_changes) with Noxx's own inputs."""
    return G.commit_verified_changes(
        ws,
        commit_message="u0 candidate",
        target_repo_dir=host,
        expected_baseline_commit=base,
        expected_diff_fingerprint=G.compute_worktree_diff_fingerprint(ws),
        expected_changed_files=G.list_changed_files(ws),
        post_commit_check=post_commit_check,
    )
