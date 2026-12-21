"""Strict, non-extracting POSIX ustar reader for untrusted VM output (Phase 1 U2; Phase 0D M1, F3).

It never writes to disk and never uses `tarfile`. Only regular-file ustar members are accepted.
Every structural or policy problem raises ImportRejected; the result is a baseline-relative change
set already validated by `noxx.path_policy.check_change_set`.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, BinaryIO

from noxx.path_policy import (
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    MODE_EXEC,
    MODE_FILE,
    ExecBitApproval,
    ImportRejected,
    check_change_set,
    check_path,
    path_key,
)

BLOCK = 512
# Headers + padding + end blocks for MAX_ENTRIES members, on top of the content limit.
MAX_ARCHIVE_BYTES = MAX_TOTAL_BYTES + (MAX_ENTRIES * 2 + 64) * BLOCK


def _reject(reason: str, path: str = "") -> ImportRejected:
    return ImportRejected(reason, path, kind="archive")


def _octal(field: bytes, what: str) -> int:
    s = field.rstrip(b"\0 ").lstrip(b" ")
    if not s or len(s) > 12 or any(c not in b"01234567" for c in s):
        raise _reject(f"non-octal {what} field")
    return int(s, 8)


def _read_exact(stream: BinaryIO, n: int, consumed: list[int]) -> bytes:
    if consumed[0] + n > MAX_ARCHIVE_BYTES:
        raise _reject(f"archive larger than {MAX_ARCHIVE_BYTES} bytes")
    data = stream.read(n)
    if not isinstance(data, bytes) or len(data) != n:
        raise _reject("truncated archive")
    consumed[0] += n
    return data


def read_ustar(
    stream: BinaryIO,
    baseline: Mapping[str, Any],
    *,
    approvals: Iterable[ExecBitApproval] = (),
    issue_number: int | None = None,
    baseline_commit: str | None = None,
) -> dict[str, tuple[str, bytes | None]]:
    """Parse `stream` as strict ustar and return its validated change set {path: (mode, bytes)}."""
    consumed = [0]
    members: dict[str, tuple[str, bytes]] = {}
    seen_keys: dict[tuple[str, ...], str] = {}
    total = 0
    while True:
        h = _read_exact(stream, BLOCK, consumed)
        if h == b"\0" * BLOCK:
            if _read_exact(stream, BLOCK, consumed) != b"\0" * BLOCK:
                raise _reject("missing second end-of-archive block")
            while True:  # tar writers pad to a record size; anything but zeros is refused
                rest = stream.read(BLOCK)
                if not rest:
                    break
                consumed[0] += len(rest)
                if consumed[0] > MAX_ARCHIVE_BYTES:
                    raise _reject(f"archive larger than {MAX_ARCHIVE_BYTES} bytes")
                if rest.strip(b"\0"):
                    raise _reject("trailing data after the end of the archive")
            break
        if _octal(h[148:156], "checksum") != sum(h[:148]) + 8 * 32 + sum(h[156:]):
            raise _reject("bad header checksum")
        if h[257:263] != b"ustar\0" or h[263:265] != b"00":
            raise _reject("not POSIX ustar (GNU, pax and v7 headers are refused)")
        if h[156:157] not in (b"0", b"\0"):
            raise _reject(f"member type {h[156:157]!r} refused (regular files only)")
        if h[157:257].strip(b"\0"):
            raise _reject("link name set on a regular file")
        try:
            name = h[0:100].split(b"\0", 1)[0].decode("utf-8")
            prefix = h[345:500].split(b"\0", 1)[0].decode("utf-8")
        except UnicodeDecodeError:
            raise _reject("member name is not UTF-8") from None
        path = f"{prefix}/{name}" if prefix else name
        check_path(path, baseline)
        mode = _octal(h[100:108], "mode")
        if mode not in (0o644, 0o755):
            raise _reject(f"mode {oct(mode)} refused", path)
        size = _octal(h[124:136], "size")
        if size > MAX_FILE_BYTES:
            raise ImportRejected(f"member larger than {MAX_FILE_BYTES} bytes", path, kind="limits")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise ImportRejected(f"archive content larger than {MAX_TOTAL_BYTES} bytes", path, kind="limits")
        if len(members) + 1 > MAX_ENTRIES:
            raise ImportRejected(f"more than {MAX_ENTRIES} members", path, kind="limits")
        k = path_key(path)
        if k in seen_keys:
            raise ImportRejected(f"duplicate of {seen_keys[k]!r} (case or Unicode normalization)", path, kind="collision")
        seen_keys[k] = path
        data = _read_exact(stream, size, consumed)
        pad = (-size) % BLOCK
        if pad and _read_exact(stream, pad, consumed).strip(b"\0"):
            raise _reject("non-zero member padding", path)
        members[path] = (MODE_EXEC if mode == 0o755 else MODE_FILE, data)
    changes: dict[str, tuple[str, bytes | None]] = dict(members)
    check_change_set(changes, baseline, approvals=approvals, issue_number=issue_number, baseline_commit=baseline_commit)
    return changes
