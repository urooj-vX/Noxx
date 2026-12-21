"""Strict, bounded parsers for untrusted tool output (Phase 1 U6; Phase 0D F10).

Every parser has an explicit byte limit, accepts exactly one unambiguous shape and raises
BoundedParseError for anything else. Callers turn that error into a fail-closed outcome.
"""
from __future__ import annotations

import ast
import json
import os
import re
import stat
from pathlib import Path
from typing import IO, Any

MAX_REPORT_TASK_BYTES = 64 * 1024
MAX_TIRION_STDOUT_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_REPRODUCER_SOURCE_BYTES = 256 * 1024
MAX_ISSUE_TEXT_BYTES = 256 * 1024
MAX_PY_EXPR_BYTES = 4 * 1024
# Sandbox capture: at most this many bytes of each stream are kept (head and tail halves), and a
# command whose combined output passes the hard limit is stopped and reported as failed.
SANDBOX_CAPTURE_BYTES = 8 * 1024 * 1024
SANDBOX_OUTPUT_HARD_LIMIT = 256 * 1024 * 1024

_REPORT_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class BoundedParseError(ValueError):
    """Untrusted tool output was oversized, malformed or ambiguous."""


# ------------------------------------------------------------------------------------------------
# SonarScanner report-task.txt
# ------------------------------------------------------------------------------------------------

def parse_report_task_text(text: str) -> dict[str, str]:
    if len(text.encode("utf-8")) > MAX_REPORT_TASK_BYTES:
        raise BoundedParseError("report-task.txt is larger than the limit")
    meta: dict[str, str] = {}
    for n, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if _CTRL_RE.search(line):
            raise BoundedParseError(f"control character on line {n}")
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not _REPORT_KEY_RE.fullmatch(key):
            raise BoundedParseError(f"malformed line {n}")
        if key in meta:
            raise BoundedParseError(f"duplicate key {key!r}")
        meta[key] = value
    return meta


def parse_report_task_file(path: Path) -> dict[str, str]:
    """Read report-task.txt without following links, within the size limit, as strict UTF-8."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise BoundedParseError(f"cannot open report-task.txt: {exc.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BoundedParseError("report-task.txt is not a regular file")
        if st.st_size > MAX_REPORT_TASK_BYTES:
            raise BoundedParseError("report-task.txt is larger than the limit")
        data = os.read(fd, MAX_REPORT_TASK_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_REPORT_TASK_BYTES:
        raise BoundedParseError("report-task.txt is larger than the limit")
    try:
        return parse_report_task_text(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise BoundedParseError("report-task.txt is not UTF-8") from None


# ------------------------------------------------------------------------------------------------
# Tirion result JSON
# ------------------------------------------------------------------------------------------------

def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise BoundedParseError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _depth(v: Any, d: int = 0) -> int:
    if d > MAX_JSON_DEPTH:
        raise BoundedParseError("JSON nested too deeply")
    if isinstance(v, dict):
        return max([_depth(x, d + 1) for x in v.values()], default=d)
    if isinstance(v, list):
        return max([_depth(x, d + 1) for x in v], default=d)
    return d


def _strict_json_object(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates,
                          parse_constant=lambda c: (_ for _ in ()).throw(BoundedParseError(f"JSON constant {c}")))
    except (json.JSONDecodeError, RecursionError):
        raise BoundedParseError("not a JSON object") from None
    if not isinstance(data, dict):
        raise BoundedParseError("JSON result is not an object")
    _depth(data)
    return data


_TIRION_STR_FIELDS = ("exit_classification", "outcome", "final_text", "error", "session_id")


def parse_tirion_result(stdout: str) -> dict[str, Any]:
    """The single result object of a Tirion run.

    Accepted shapes: the whole stdout is one JSON object, or exactly one stdout line is a JSON
    object (other lines are logs). Several candidate objects are ambiguous and refused, as are
    duplicate keys, NaN/Infinity, excessive nesting and non-string values for the known fields.
    Empty output gives {}.
    """
    if len(stdout.encode("utf-8", "surrogatepass")) > MAX_TIRION_STDOUT_BYTES:
        raise BoundedParseError("Tirion output is larger than the limit")
    text = stdout.strip()
    if not text:
        return {}
    try:
        data = _strict_json_object(text)
    except BoundedParseError as whole_exc:
        found: list[dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                found.append(_strict_json_object(line))
            except BoundedParseError as exc:
                if "duplicate" in str(exc) or "deeply" in str(exc):
                    raise
        if len(found) > 1:
            raise BoundedParseError("several JSON result objects (ambiguous)") from None
        if not found:
            raise BoundedParseError(f"no JSON result object ({whole_exc})") from None
        data = found[0]
    for key in _TIRION_STR_FIELDS:
        if key in data and not isinstance(data[key], str):
            raise BoundedParseError(f"field {key!r} is not a string")
    return data


# ------------------------------------------------------------------------------------------------
# Reproducer and issue input
# ------------------------------------------------------------------------------------------------

def parse_python(source: str, *, mode: str = "exec", max_bytes: int = MAX_REPRODUCER_SOURCE_BYTES) -> ast.AST:
    """`ast.parse` with a size limit; every failure (including recursion or memory) is BoundedParseError."""
    if not isinstance(source, str):
        raise BoundedParseError("source is not text")
    if len(source.encode("utf-8", "surrogatepass")) > max_bytes:
        raise BoundedParseError("Python source is larger than the limit")
    if "\x00" in source:
        raise BoundedParseError("Python source contains NUL")
    try:
        return ast.parse(source, mode=mode)
    except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError) as exc:
        raise BoundedParseError(f"Python source does not parse ({type(exc).__name__})") from None


def bounded_literal(text: str, *, max_bytes: int = MAX_PY_EXPR_BYTES) -> Any:
    if len(text.encode("utf-8", "surrogatepass")) > max_bytes:
        raise BoundedParseError("literal is larger than the limit")
    try:
        return ast.literal_eval(text)
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError, OverflowError):
        raise BoundedParseError("not a Python literal") from None


def clip_issue_text(text: str) -> str:
    """Issue text used for reproducer extraction is limited; the excess is ignored, never parsed."""
    data = (text or "").encode("utf-8", "replace")
    return data[:MAX_ISSUE_TEXT_BYTES].decode("utf-8", "ignore")


# ------------------------------------------------------------------------------------------------
# Sandbox capture
# ------------------------------------------------------------------------------------------------

def read_capped(f: IO[bytes], *, cap: int = SANDBOX_CAPTURE_BYTES) -> tuple[str, bool]:
    """Read a captured stream, keeping at most `cap` bytes (head and tail). Returns (text, truncated)."""
    f.flush()
    size = os.fstat(f.fileno()).st_size
    f.seek(0)
    if size <= cap:
        return f.read(cap).decode("utf-8", errors="replace"), False
    half = cap // 2
    head = f.read(half)
    f.seek(size - half)
    tail = f.read(half)
    marker = f"\n[noxx: {size - 2 * half} bytes of output omitted]\n".encode()
    return (head + marker + tail).decode("utf-8", errors="replace"), True
