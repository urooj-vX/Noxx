"""Best-effort descendant sweep for sandboxed commands that are ALLOWED to create processes.

Phase 12.2.12 status: this module is NOT a security boundary and is no longer used for the
default execution path. Independent review 12.2.11 reproduced two bypasses against it:

* R1 - identification keyed on a target-writable directory: deleting it made every escaped
  process unidentifiable. Fixed here: the identity anchor is a Noxx-owned file outside every
  writable path (the target may write its data but can neither unlink nor rename it).
* R2 - a relay of short-lived `setsid` processes is never present in a process-table snapshot
  long enough to be identified. NOT fixable by scanning; any snapshot/kill loop races.

The enforced boundary on macOS is therefore `ContainmentGuarantee.SEATBELT_NO_FORK`: the kernel
refuses process creation inside the sandbox, so no descendant can exist (see `sandbox.py`). This
sweep only runs for profiles an operator explicitly listed in
`sandbox.best_effort_forking_profiles`, and for `require_os_sandbox=false` (trusted code only).
Results from those runs carry a non-boundary `containment_guarantee`.

Identification (Seatbelt): a process belongs to the run iff it is sandboxed, may write this run's
anchor file (only this run's profile grants it), and may not write a sentinel sibling that no
profile grants. Outside Seatbelt: process group plus an environment token (non-adversarial).
Nothing is ever matched by process name.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

CONTAINMENT_ENV_VAR = "NOXX_CONTAINMENT_ID"

_SANDBOX_FILTER_NONE = 0
_SANDBOX_FILTER_PATH = 1
_SANDBOX_CHECK_NO_REPORT = 0x40000000


class ContainmentError(RuntimeError):
    """Raised when descendants of a sandboxed command cannot be terminated."""


@dataclass
class ContainmentReport:
    """What containment found and terminated after a sandboxed command."""

    method: str
    terminated_pids: list[int] = field(default_factory=list)
    rounds: int = 0

    @property
    def leaked(self) -> bool:
        return bool(self.terminated_pids)


class _SeatbeltIdentity:
    """Kernel-backed identification of processes confined by one specific Seatbelt profile."""

    _fn = None

    @classmethod
    def available(cls) -> bool:
        if sys.platform != "darwin":
            return False
        if cls._fn is None:
            try:
                lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
                fn = lib.sandbox_check
            except (OSError, AttributeError):
                return False
            fn.restype = ctypes.c_int
            # The trailing filter argument is variadic; ctypes builds a variadic call for extras.
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
            cls._fn = fn
        return True

    @classmethod
    def is_sandboxed(cls, pid: int) -> bool:
        return cls._fn(pid, None, _SANDBOX_FILTER_NONE) == 1  # type: ignore[misc]

    @classmethod
    def write_allowed(cls, pid: int, path: str) -> bool:
        res = cls._fn(  # type: ignore[misc]
            pid,
            b"file-write-data",
            _SANDBOX_FILTER_PATH | _SANDBOX_CHECK_NO_REPORT,
            ctypes.c_char_p(os.fsencode(path)),
        )
        return res == 0


def _list_user_processes() -> list[tuple[int, int, str, str]]:
    """Return `(pid, pgid, start_time, command_with_env)` for every live process of this user."""
    # `-E` (append the environment) is BSD/macOS-only; procps would reject it and the sweep would
    # silently see nothing (12.2.11 Linux finding). Elsewhere only the process group identifies.
    env_flag = ["-E"] if sys.platform == "darwin" else []
    proc = subprocess.run(
        ["/bin/ps", "-axww", *env_flag, "-o", "pid=,pgid=,uid=,stat=,lstart=,command="],
        capture_output=True,
        text=True,
        timeout=15,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        check=False,
    )
    uid = os.getuid()
    rows: list[tuple[int, int, str, str]] = []
    for line in proc.stdout.splitlines():
        # lstart is a fixed five-token timestamp, e.g. "Mon Dec 21 02:36:00 2026".
        parts = line.split(None, 9)
        if len(parts) < 9:
            continue
        try:
            pid, pgid, row_uid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        # Zombies are already dead (awaiting reaping by their parent) and hold no capabilities.
        if row_uid != uid or parts[3].startswith("Z"):
            continue
        rows.append((pid, pgid, " ".join(parts[4:9]), parts[9] if len(parts) > 9 else ""))
    return rows


class ProcessContainer:
    """Identify and terminate every process belonging to one sandboxed command."""

    def __init__(
        self,
        *,
        token: str,
        private_dir: Path | None,
        os_sandboxed: bool,
        sentinel_root: Path | None = None,
        anchor_path: Path | None = None,
    ) -> None:
        self.token = token
        # The identity path: the undeletable anchor when given (R1), else the legacy private dir.
        identity = anchor_path if anchor_path is not None else private_dir
        self.private_dir = str(identity.resolve()) if identity is not None else ""
        self.os_sandboxed = os_sandboxed
        self.leader_pgid = 0
        self._sentinel_dir = ""
        self._preexisting: frozenset[tuple[int, str]] = frozenset()
        self._seatbelt = bool(os_sandboxed and self.private_dir and _SeatbeltIdentity.available())
        if self._seatbelt:
            # The sentinel is a *sibling* of the private dir. A process whose own profile is broad
            # enough to write the private dir's parent (e.g. a system agent allowed `/private/tmp`)
            # can write both and is therefore excluded; only this run's profile grants exactly one.
            parent = sentinel_root or Path(self.private_dir).parent
            self._sentinel_dir = tempfile.mkdtemp(prefix="noxx-sentinel-", dir=str(parent))

    def mark_launch(self) -> None:
        """Record processes that already existed; they can never be descendants of this command.

        Keyed by `(pid, start time)` so a descendant that recycles a pre-existing PID is NOT
        excluded.
        """
        self._preexisting = frozenset((pid, start) for pid, _pgid, start, _cmd in _list_user_processes())

    @property
    def method(self) -> str:
        return "seatbelt-identity+pgid+env" if self._seatbelt else "pgid+env(best-effort)"

    def _belongs(self, pid: int, pgid: int, start: str, command: str) -> bool:
        if pid == os.getpid() or (pid, start) in self._preexisting:
            return False
        if self.leader_pgid and pgid == self.leader_pgid:
            return True
        if f"{CONTAINMENT_ENV_VAR}={self.token}" in command:
            return True
        if self._seatbelt:
            try:
                return (
                    _SeatbeltIdentity.is_sandboxed(pid)
                    and _SeatbeltIdentity.write_allowed(pid, self.private_dir)
                    and not _SeatbeltIdentity.write_allowed(pid, self._sentinel_dir)
                )
            except Exception:  # noqa: BLE001 - a vanished pid is simply not a member
                return False
        return False

    def members(self) -> list[int]:
        return sorted(
            pid for pid, pgid, start, cmd in _list_user_processes() if self._belongs(pid, pgid, start, cmd)
        )

    def terminate_all(self, *, deadline_seconds: float = 10.0) -> ContainmentReport:
        """SIGKILL the group and every escaped member; verify none remain (fail closed)."""
        report = ContainmentReport(method=self.method)
        deadline = time.monotonic() + deadline_seconds
        seen: set[int] = set()
        try:
            while True:
                report.rounds += 1
                if self.leader_pgid:
                    try:
                        os.killpg(self.leader_pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                live = self.members()
                if not live:
                    break
                for pid in live:
                    seen.add(pid)
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if time.monotonic() >= deadline:
                    remaining = self.members()
                    if remaining:
                        raise ContainmentError(
                            f"Sandboxed command left descendants that could not be terminated: {remaining}"
                        )
                    break
                time.sleep(0.05)
        finally:
            if self._sentinel_dir:
                try:
                    os.rmdir(self._sentinel_dir)
                except OSError:
                    pass
        report.terminated_pids = sorted(seen)
        return report
