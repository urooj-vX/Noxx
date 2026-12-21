"""Path and change-set policy for untrusted repair or VM output (Phase 1 U1; Phase 0D M1/M3, F1, F2).

Pure functions with no I/O. Every decision is independent of the host filesystem's case or
normalization behaviour: names are compared by the Unicode D145 canonical caseless key
NFD(casefold(NFD(x))), which matched the Phase 0B APFS oracle on all 4,397 pairs (Phase 0C N3).
"""
from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from noxx.publication_errors import PublicationIntegrityError

# The APFS oracle was produced and checked on Unicode 15.0.0. An older database misses pairs that
# were added later (Phase 0C: Glagolitic U+2C2F on Unicode 13), so the validator refuses to run.
MIN_UNICODE_VERSION: tuple[int, int, int] = (15, 0, 0)

# Limits (12.2.13 §6.2: 64 MiB total, 10 000 members; per-file cap from the Phase 1.0 plan).
MAX_ENTRIES = 10_000
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PATH_BYTES = 1024
MAX_COMPONENT_BYTES = 255

MODE_FILE, MODE_EXEC, MODE_LINK = "100644", "100755", "120000"
ALLOWED_MODES = frozenset({MODE_FILE, MODE_EXEC, MODE_LINK})

# Git-interpreted control files (Phase 0D F2): never auto-accepted, at any depth, in any case.
GIT_CONTROL_NAMES = frozenset(
    {".gitattributes", ".gitmodules", ".gitignore", ".lfsconfig", ".mailmap", ".git-blame-ignore-revs"}
)
GIT_CONTROL_GLOBS: tuple[str, ...] = tuple(f"**/{n}" for n in sorted(GIT_CONTROL_NAMES))

_WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|clock\$|conin\$|conout\$|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])$")
_SHORT_NAME = re.compile(r"^[^.~]{1,8}~[0-9]+(\.[^.]{0,3})?$")  # 8.3 aliases such as GIT~1
_NEW_PATH_SAFE = re.compile(r"^[A-Za-z0-9._+@=,-]+$")  # per component, for paths absent from the baseline
_WIN_BAD_CHARS = frozenset('<>:"|?*\\')
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class ImportRejected(PublicationIntegrityError):
    """Untrusted output was refused before it could touch any authoritative state."""

    def __init__(self, reason: str, path: str = "", *, kind: str = "policy", manual_review: bool = False) -> None:
        self.reason, self.path, self.kind, self.manual_review = reason, path, kind, manual_review
        where = f" ({path!r})" if path else ""
        super().__init__(f"Import rejected [{kind}]{where}: {reason}")


@dataclass(frozen=True)
class ExecBitApproval:
    """Operator approval for one executable entry, bound to its exact content (Phase 0D M3)."""

    issue_number: int
    baseline_commit: str
    path: str
    blob_sha: str


def require_unicode() -> None:
    """Refuse to validate with a Unicode database older than the one the oracle was checked on."""
    try:
        have = tuple(int(x) for x in unicodedata.unidata_version.split("."))
    except ValueError:
        have = (0,)
    if have < MIN_UNICODE_VERSION:
        raise ImportRejected(
            f"Unicode database {unicodedata.unidata_version} is older than the required "
            f"{'.'.join(map(str, MIN_UNICODE_VERSION))}; refusing to validate paths",
            kind="unicode_version",
        )


@lru_cache(maxsize=65536)
def collision_key(component: str) -> str:
    """Unicode D145 canonical caseless key: NFD(casefold(NFD(x)))."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", component).casefold())


def path_key(path: str) -> tuple[str, ...]:
    return tuple(collision_key(c) for c in path.split("/"))


def fold_path(path: str) -> str:
    return "/".join(path_key(path))


_CONTROL_KEYS = frozenset(collision_key(n) for n in GIT_CONTROL_NAMES)


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()  # noqa: S324


def _ignorable(cp: int) -> bool:
    return (
        cp in (0x00AD, 0x034F, 0x061C, 0x3164, 0xFEFF, 0xFFA0)
        or 0x115F <= cp <= 0x1160 or 0x17B4 <= cp <= 0x17B5 or 0x180B <= cp <= 0x180F
        or 0x200B <= cp <= 0x200F or 0x202A <= cp <= 0x202E or 0x2060 <= cp <= 0x206F
        or 0xFE00 <= cp <= 0xFE0F or 0xFFF0 <= cp <= 0xFFF8 or 0x1BCA0 <= cp <= 0x1BCA3
        or 0x1D173 <= cp <= 0x1D17A or 0xE0000 <= cp <= 0xE0FFF
    )


def is_git_control_path(path: str) -> bool:
    return any(collision_key(c) in _CONTROL_KEYS for c in path.split("/"))


def check_path(path: str, baseline_paths: Iterable[str] | Mapping[str, Any] = frozenset()) -> str:
    """Validate one changed path (v2 rules, D145 key). Exact baseline paths keep their existing spelling."""
    require_unicode()
    if not isinstance(path, str) or not path:
        raise ImportRejected("empty path", str(path), kind="path")
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        raise ImportRejected("path is not valid UTF-8", repr(path), kind="path") from None
    if len(encoded) > MAX_PATH_BYTES:
        raise ImportRejected(f"path longer than {MAX_PATH_BYTES} bytes", path[:80], kind="limits")
    in_baseline = path in baseline_paths
    if not in_baseline and unicodedata.normalize("NFC", path) != path:
        raise ImportRejected("new path is not NFC-normalized", path, kind="path")
    for ch in path:
        cp, cat = ord(ch), unicodedata.category(ch)
        if cp < 0x20 or cp == 0x7F or _ignorable(cp) or cat in _BAD_CATEGORIES or (cat == "Zs" and ch != " "):
            raise ImportRejected(f"control, format, unassigned or ignorable code point U+{cp:04X}", path, kind="path")
    if any(c in _WIN_BAD_CHARS for c in path):
        raise ImportRejected('reserved character (<>:"|?*\\)', path, kind="path")
    if path.startswith("/"):
        raise ImportRejected("absolute path", path, kind="path")
    for part in path.split("/"):
        if part in ("", ".", ".."):
            raise ImportRejected("empty, '.' or '..' component", path, kind="path")
        if part.startswith(".."):
            raise ImportRejected("component starting with '..' (e.g. ..namedfork)", path, kind="path")
        if len(part.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise ImportRejected(f"component longer than {MAX_COMPONENT_BYTES} bytes", path, kind="limits")
        key = collision_key(part)
        bare = key.rstrip(" .")  # NTFS and SMB ignore trailing dots and spaces: `.git.` is `.git`
        if bare == ".git" or bare.startswith(".git~") or (bare.startswith("git~") and _SHORT_NAME.match(bare)):
            raise ImportRejected(".git component or alias", path, kind="git_metadata", manual_review=True)
        if part != part.rstrip(" ."):
            raise ImportRejected("component with a trailing space or dot", path, kind="path")
        if _SHORT_NAME.match(part) and not in_baseline:
            raise ImportRejected("8.3 short-name alias", path, kind="path")
        if _WIN_RESERVED.match(key.split(".", 1)[0]):
            raise ImportRejected("reserved device name", path, kind="path")
        if key in _CONTROL_KEYS:
            raise ImportRejected("Git-interpreted control file (manual review)", path, kind="git_control",
                                 manual_review=True)
        if not in_baseline and not _NEW_PATH_SAFE.match(part):
            raise ImportRejected("new path outside the conservative character set", path, kind="path")
    # Phase 1 (C10): GitHub reads `.github/` (workflows, composite actions, dependabot, CODEOWNERS)
    # with the repository's secrets and permissions. A candidate never changes it automatically.
    if collision_key(path.split("/", 1)[0]) == ".github":
        raise ImportRejected("GitHub configuration under .github/ (manual review)", path, kind="ci_config",
                             manual_review=True)
    return path


def check_tree(entries: Mapping[str, str], baseline: Mapping[str, Any] | None = None) -> None:
    """Whole-tree check over baseline plus candidate entries ({path: git mode}): no two paths share a
    collision key, no path nests under a file, and only allowed modes (no gitlinks)."""
    require_unicode()
    every: dict[str, str] = {}
    for src in (baseline or {}, entries):
        for p, m in src.items():
            every[p] = m if isinstance(m, str) else str(m[0])
    by_key: dict[tuple[str, ...], str] = {}
    for p, mode in every.items():
        if mode not in ALLOWED_MODES:
            raise ImportRejected(f"mode {mode} is not allowed", p, kind="mode")
        k = path_key(p)
        other = by_key.get(k)
        if other is not None and other != p:
            raise ImportRejected(f"collides with {other!r} (case or Unicode normalization)", p, kind="collision")
        by_key[k] = p
    # Every directory prefix must have one spelling: `Foo/x.py` and `foo/y.py` share one directory on APFS.
    dir_spelling: dict[tuple[str, ...], tuple[str, ...]] = {}
    for k, p in by_key.items():
        parts = tuple(p.split("/"))
        for i in range(1, len(k)):
            if k[:i] in by_key:
                raise ImportRejected(f"nests under the file {by_key[k[:i]]!r}", p, kind="collision")
            seen = dir_spelling.setdefault(k[:i], parts[:i])
            if seen != parts[:i]:
                raise ImportRejected(f"directory {'/'.join(parts[:i])!r} collides with {'/'.join(seen)!r}", p,
                                     kind="collision")


def _link_target_ok(path: str, target: bytes) -> bool:
    try:
        t = target.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not t or "\0" in t or t.startswith("/"):
        return False
    lexical = posixpath.normpath(posixpath.join(posixpath.dirname(path), t))
    if lexical in (".", "..") or lexical.startswith("../"):
        return False
    return collision_key(lexical.split("/", 1)[0]) != ".git"


def check_change_set(
    changes: Mapping[str, tuple[str, bytes | None]],
    baseline: Mapping[str, Any],
    *,
    approvals: Iterable[ExecBitApproval] = (),
    issue_number: int | None = None,
    baseline_commit: str | None = None,
) -> None:
    """Validate a baseline-relative change set {path: (git mode, bytes | None = delete)}.

    `baseline` maps every baseline file path to its git mode (a str, or a tuple whose first item is
    the mode). Raises ImportRejected; returns None when the whole candidate tree is acceptable.
    """
    require_unicode()
    if len(changes) > MAX_ENTRIES:
        raise ImportRejected(f"{len(changes)} changed entries exceed the limit of {MAX_ENTRIES}", kind="limits")
    base_modes = {p: (m if isinstance(m, str) else str(m[0])) for p, m in baseline.items()}
    base_files = {path_key(p) for p in base_modes}
    base_dirs = {k[:i] for k in base_files for i in range(1, len(k))}
    approved = {(a.issue_number, a.baseline_commit, a.path, a.blob_sha) for a in approvals}
    total = 0
    for path, (mode, data) in changes.items():
        check_path(path, base_modes)
        if data is None:
            if path not in base_modes:
                raise ImportRejected("deletes a path that is not in the baseline", path, kind="path")
            continue
        if mode not in ALLOWED_MODES:
            raise ImportRejected(f"mode {mode} is not allowed", path, kind="mode")
        if len(data) > MAX_FILE_BYTES:
            raise ImportRejected(f"entry larger than {MAX_FILE_BYTES} bytes", path, kind="limits")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ImportRejected(f"change set larger than {MAX_TOTAL_BYTES} bytes", path, kind="limits")
        if mode == MODE_LINK and not _link_target_ok(path, data):
            raise ImportRejected("symlink target is absolute, escapes the tree or points into .git", path, kind="symlink")
        if mode == MODE_EXEC and base_modes.get(path) != MODE_EXEC:
            key = (issue_number, baseline_commit, path, git_blob_sha(data))
            if issue_number is None or not baseline_commit or key not in approved:
                raise ImportRejected("executable bit without a matching approval", path, kind="exec_bit_unapproved",
                                     manual_review=True)
        k = path_key(path)
        if path not in base_modes:
            # File/directory replacement relative to the baseline is always refused.
            if any(k[:i] in base_files for i in range(1, len(k))):
                raise ImportRejected("replaces a baseline file with a directory", path, kind="type_change")
            if k in base_dirs:
                raise ImportRejected("replaces a baseline directory with a file", path, kind="type_change")
    candidate = {p: m for p, m in base_modes.items() if not (p in changes and changes[p][1] is None)}
    for path, (mode, data) in changes.items():
        if data is not None:
            candidate[path] = mode
    check_tree(candidate)


def normalize_approvals(raw: Iterable[Any]) -> tuple[ExecBitApproval, ...]:
    out = []
    for a in raw:
        if isinstance(a, ExecBitApproval):
            out.append(a)
        else:
            out.append(ExecBitApproval(int(a["issue"] if "issue" in a else a["issue_number"]), str(a["baseline_commit"]),
                                       str(a["path"]), str(a["blob_sha"]).lower()))
    return tuple(out)


__all__ = [
    "ALLOWED_MODES", "ExecBitApproval", "GIT_CONTROL_GLOBS", "GIT_CONTROL_NAMES", "ImportRejected", "MAX_ENTRIES",
    "MAX_FILE_BYTES", "MAX_TOTAL_BYTES", "MIN_UNICODE_VERSION", "check_change_set", "check_path", "check_tree",
    "collision_key", "fold_path", "git_blob_sha", "is_git_control_path", "normalize_approvals", "path_key",
    "require_unicode",
]
