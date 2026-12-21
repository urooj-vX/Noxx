"""Test-oracle integrity for candidate patches (Phase 12.2.12, review finding R4).

Protected test files cannot change (test_integrity.py), but candidate SOURCE executes inside the
test process and can subvert the oracle at runtime: monkeypatch `unittest`/`pytest`, return
objects whose `__eq__` is always true, install trace hooks, exit early with status 0 (12.2.11
S1/S2 reached `verified=True`). Two independent layers now fail such patches closed:

1. Static review gate (`scan_patch_for_oracle_tampering`): every line the patch ADDS to a
   non-test file is checked for constructs that reach into the test framework or the
   interpreter's object/frame/module machinery, or that override equality/truthiness. Any hit
   fails verification and requires human review. Obfuscation that avoids every listed
   construct is possible in principle; the list deliberately includes the usual building
   blocks of obfuscated access (`__import__`, `importlib`, `sys.modules`, `__subclasses__`,
   `__globals__`, frames, `gc`, `ctypes`, `exec`/`eval`/`compile`).
2. Runtime harness (`oracle_harness.py`): Python runners are executed through a trusted harness
   that fingerprints the framework before any candidate module is imported, guards
   `assertEqual`-family operands whose equality comes from changed files, and reports an
   HMAC-authenticated verdict. A missing, forged or failing verdict fails verification.

LIMITS (documented, not hidden): (a) both layers target generic subversion; an adversary that
specifically defeats the harness inside the shared interpreter AND evades the static patterns
is not detected; (b) the harness applies only to Python `-m pytest`/`-m unittest`/script
runners, other ecosystems get the static gate only; (c) a semantically wrong but honest patch
that the tests do not cover is, as always, not detected. Correctness of untrusted patches is
ultimately established by human review of the draft PR, which Noxx never merges.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from noxx.git_ops import (
    _read_regular_file_nofollow,
    _resolve_workspace_git,
    _run_git_bytes,
    _safe_rel_path,
    path_matches_any,
)

HARNESS_PREFIX = "NOXX-ORACLE-HARNESS"
HARNESS_VIOLATION_EXIT = 97
_HARNESS_SOURCE = (Path(__file__).resolve().parent / "oracle_harness.py").read_text(encoding="utf-8")

_PY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bunittest\b|\bTestCase\b|\bassert[A-Z][A-Za-z]*\b", "test framework reference"),
    (r"\bpytest\b|\b_pytest\b|\bconftest\b", "test framework reference"),
    (r"\bsys\s*\.\s*modules\b", "sys.modules access"),
    (r"\bbuiltins\b|__builtins__", "builtins access"),
    (r"\bsys\s*\.\s*(settrace|setprofile|_getframe|excepthook|exit|addaudithook|meta_path|path_hooks|stdout|stderr)\b", "interpreter hook"),
    (r"\b(settrace|setprofile|monitoring)\s*\(", "interpreter hook"),
    (r"\binspect\s*\.\s*(currentframe|stack|getouterframes|getmembers)\b|\bf_back\b|\bf_locals\b|\bf_globals\b|\btb_frame\b", "frame introspection"),
    (r"\bgc\s*\.\s*(get_objects|get_referrers|get_referents)\b", "object-graph introspection"),
    (r"\bctypes\b|\bcffi\b", "native memory access"),
    (r"\b__import__\b|\bimportlib\b|\brunpy\b", "dynamic import"),
    (r"(?<![\w.])(exec|eval|compile)\s*\(", "dynamic code execution"),
    (r"\bos\s*\.\s*(_exit|kill|abort)\b|\batexit\b|\bsignal\s*\.", "process exit/signal control"),
    (r"\bdef\s+__(eq|ne|bool|hash|len|instancecheck|subclasscheck|class_getitem|getattribute|init_subclass|set_name|del)__\b", "equality/truth/type-check override"),
    (r"__class__\s*=(?!=)|__subclasses__|__globals__|__code__|__closure__|__mro__|__bases__", "object model manipulation"),
)
_JS_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(jest|vitest|mocha|chai|expect|describe|it\.skip|test\.skip)\b", "test framework reference"),
    (r"\bprocess\s*\.\s*(exit|exitCode|on)\b", "process exit control"),
    (r"\brequire\s*\.\s*cache\b|\bModule\s*\.\s*_(load|resolveFilename|compile)\b", "module loader manipulation"),
    (r"\bglobalThis\b|\bglobal\s*\.", "global object manipulation"),
    (r"__proto__|\.prototype\s*\.|Symbol\s*\.\s*toPrimitive|\bvalueOf\b|Object\s*\.\s*defineProperty", "object model manipulation"),
    (r"(?<![\w.])(eval|Function)\s*\(", "dynamic code execution"),
)
_JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")


def _patterns_for(rel: str) -> tuple[tuple[str, str], ...]:
    if rel.endswith((".py", ".pyi", ".pyx")):
        return _PY_PATTERNS
    if rel.endswith(_JS_SUFFIXES):
        return _JS_PATTERNS
    return ()


def _baseline_blob(worktree_dir: Path, commit: str, rel: str) -> bytes | None:
    git_dir, wt = _resolve_workspace_git(worktree_dir)
    try:
        return _run_git_bytes(
            ["cat-file", "blob", f"{commit}:{rel}"],
            cwd=Path(os.path.realpath(worktree_dir)),
            git_dir=git_dir,
            work_tree=wt,
        )
    except Exception:  # noqa: BLE001 - new file / not a blob
        return None


def _added_lines(old: bytes | None, new: bytes) -> list[tuple[int, str]]:
    new_lines = new.decode("utf-8", errors="replace").splitlines()
    old_lines = old.decode("utf-8", errors="replace").splitlines() if old is not None else []
    added: list[tuple[int, str]] = []
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            added.extend((j + 1, new_lines[j]) for j in range(j1, j2))
    return added


def scan_patch_for_oracle_tampering(
    worktree_dir: Path,
    *,
    baseline_commit: str,
    changed_files: list[str] | tuple[str, ...],
    protected_globs: list[str] | tuple[str, ...],
) -> list[str]:
    """`["path:line: <category>: <code>"]` for each oracle-manipulation construct the patch adds."""
    _git_dir, wt = _resolve_workspace_git(worktree_dir)
    root = (wt or Path(os.path.realpath(worktree_dir))).resolve()
    findings: list[str] = []
    for rel in sorted(changed_files):
        if path_matches_any(rel, protected_globs):
            continue  # protected files are governed by test_integrity (no edits; additions excluded)
        patterns = _patterns_for(rel)
        if not patterns:
            continue
        target = _safe_rel_path(root, rel)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        new = _read_regular_file_nofollow(target)
        for lineno, line in _added_lines(_baseline_blob(worktree_dir, baseline_commit, rel), new):
            code = line.split("#", 1)[0] if rel.endswith((".py", ".pyi", ".pyx")) else line
            for regex, category in patterns:
                if re.search(regex, code):
                    findings.append(f"{rel}:{lineno}: {category}: {line.strip()[:120]}")
                    break
    return findings


@dataclass(frozen=True)
class HarnessInvocation:
    """A runner command wrapped in the trusted harness, with the nonce that authenticates it."""

    command: list[str]
    nonce: str
    applied: bool

    @property
    def stdin_bytes(self) -> bytes | None:
        return f"{self.nonce}\n".encode("ascii") if self.applied else None


def _python_for_console_script(name: str, path_env: str | None) -> str:
    resolved = shutil.which(name, path=path_env)
    if not resolved:
        return ""
    try:
        with open(resolved, "rb") as fh:
            first = fh.readline(512)
    except OSError:
        return ""
    if not first.startswith(b"#!"):
        return ""
    interp = first[2:].decode("utf-8", errors="replace").strip().split()
    if not interp:
        return ""
    if os.path.basename(interp[0]) == "env" and len(interp) > 1:
        return shutil.which(interp[1], path=path_env) or ""
    return interp[0] if re.match(r"^python[0-9.]*$", os.path.basename(interp[0])) else ""


def wrap_with_oracle_harness(command: list[str], *, changed_files: list[str] | tuple[str, ...]) -> HarnessInvocation:
    """Wrap a Python test/reproducer runner in the trusted harness; other runners are returned as-is."""
    nonce = secrets.token_hex(32)
    changed_json = json.dumps(sorted(changed_files))
    if not command:
        return HarnessInvocation(list(command), nonce, False)
    head = os.path.basename(command[0])
    if re.match(r"^python[0-9.]*$", head) and len(command) >= 3 and command[1] == "-m" and command[2] in (
        "pytest",
        "py.test",
        "unittest",
    ):
        wrapped = [command[0], "-c", _HARNESS_SOURCE, changed_json, "m", command[2], *command[3:]]
        return HarnessInvocation(wrapped, nonce, True)
    if re.match(r"^python[0-9.]*$", head) and len(command) >= 2 and command[1].endswith(".py"):
        wrapped = [command[0], "-c", _HARNESS_SOURCE, changed_json, "p", command[1], *command[2:]]
        return HarnessInvocation(wrapped, nonce, True)
    if head in ("pytest", "py.test"):
        interp = _python_for_console_script(command[0], os.environ.get("PATH"))
        if interp:
            wrapped = [interp, "-c", _HARNESS_SOURCE, changed_json, "m", "pytest", *command[1:]]
            return HarnessInvocation(wrapped, nonce, True)
    return HarnessInvocation(list(command), nonce, False)


def harness_verdict(invocation: HarnessInvocation, output: str) -> str:
    """"" when the run carries exactly one authentic clean verdict; otherwise why it does not."""
    if not invocation.applied:
        return ""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip().startswith(f"{HARNESS_PREFIX}:")]
    authentic: list[str] = []
    for ln in lines:
        parts = ln.split(":", 2)
        if len(parts) != 3:
            continue
        mac, verdict = parts[1], parts[2]
        expected = hmac.new(invocation.nonce.encode("ascii"), verdict.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(mac, expected):
            authentic.append(verdict)
    forged = len(lines) - len(authentic)
    if not authentic:
        return "trusted test-oracle harness produced no authentic verdict (early exit or tampering)"
    if len(authentic) > 1:
        return "trusted test-oracle harness produced more than one verdict"
    if authentic[0] != "clean":
        return f"trusted test-oracle harness detected manipulation: {authentic[0][len('violation:'):][:600]}"
    if forged:
        return f"{forged} forged test-oracle harness verdict line(s) emitted by code under test"
    return ""


__all__ = [
    "HARNESS_PREFIX",
    "HARNESS_VIOLATION_EXIT",
    "HarnessInvocation",
    "harness_verdict",
    "scan_patch_for_oracle_tampering",
    "wrap_with_oracle_harness",
]
