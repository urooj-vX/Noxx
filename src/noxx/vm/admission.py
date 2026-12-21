"""Host-wide admission control for disposable guests.

Capacity = `max_vms` slot files under <vm_dir>/slots. A run holds one slot by an exclusive flock on its
slot file for its whole lifetime. The locked file descriptor is INHERITED by the launcher process
(`pass_fds`), so the slot stays held as long as either the supervisor or its VM is alive: a supervisor
crash cannot free capacity while its VM still runs, and the kernel frees it when both are gone.

Admission is atomic across processes: it happens under a global admission flock, and checks both the
slot count and the CPU/memory budget declared by every currently-locked slot. Slot metadata is only
ever *advisory accounting*; liveness is decided solely by the lock, so stale metadata cannot block or
terminate anything. Admission never signals any process.

Any doubt (unreadable or corrupt metadata on a held slot, bad configuration) fails closed.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import time
from pathlib import Path

HARD_MAX_VMS = 4
HARD_MAX_TOTAL_CPUS = 8
HARD_MAX_TOTAL_MEMORY_MIB = 8192


class VmCapacityError(RuntimeError):
    """No capacity (or capacity could not be established). Never falls back to anything."""


@dataclasses.dataclass(frozen=True)
class AdmissionPolicy:
    max_vms: int = 1  # safe default until more is explicitly validated
    max_total_cpus: int = 4
    max_total_memory_mib: int = 4096

    def __post_init__(self) -> None:
        for name, value, hard in (("max_vms", self.max_vms, HARD_MAX_VMS),
                                  ("max_total_cpus", self.max_total_cpus, HARD_MAX_TOTAL_CPUS),
                                  ("max_total_memory_mib", self.max_total_memory_mib, HARD_MAX_TOTAL_MEMORY_MIB)):
            if type(value) is not int or not 1 <= value <= hard:
                raise VmCapacityError(f"admission {name}={value!r} outside 1..{hard}")


@dataclasses.dataclass
class Slot:
    index: int
    fd: int
    path: Path

    def release(self) -> None:
        if self.fd >= 0:
            try:
                os.ftruncate(self.fd, 0)
            except OSError:
                pass
            os.close(self.fd)  # the launcher's inherited copy keeps the lock until it exits
            self.fd = -1


class Admission:
    def __init__(self, vm_dir: Path, policy: AdmissionPolicy | None = None) -> None:
        self.dir = vm_dir / "slots"
        self.policy = policy or AdmissionPolicy()

    def _open(self, name: str) -> int:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        return os.open(self.dir / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)

    def snapshot(self) -> list[dict]:
        """Currently held slots and their declared resources (for reporting and tests)."""
        g = self._open(".admission.lock")
        fcntl.flock(g, fcntl.LOCK_EX)
        try:
            return [m for _i, _fd, m in self._scan(keep_free=False)[0]]
        finally:
            os.close(g)

    def _scan(self, *, keep_free: bool) -> tuple[list[tuple[int, int, dict]], Slot | None]:
        held: list[tuple[int, int, dict]] = []
        free: Slot | None = None
        try:
            for i in range(HARD_MAX_VMS):  # scan every possible slot so a lowered limit still counts old holders
                fd = self._open(f"slot-{i}")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raw = os.pread(fd, 4096, 0)
                    os.close(fd)
                    try:
                        meta = json.loads(raw)
                        if type(meta.get("cpus")) is not int or type(meta.get("memory_mib")) is not int:
                            raise ValueError
                    except (ValueError, AttributeError):
                        raise VmCapacityError(f"slot {i} is held but its accounting is unreadable; refusing") from None
                    held.append((i, -1, meta))
                    continue
                if keep_free and free is None and i < self.policy.max_vms:
                    free = Slot(i, fd, self.dir / f"slot-{i}")
                else:
                    os.close(fd)  # free slot (stale metadata, if any, is ignored)
        except BaseException:
            if free is not None:  # never leak a slot we locked on a fail-closed path
                os.close(free.fd)
            raise
        return held, free

    def acquire(self, *, run_id: str, cpus: int, memory_mib: int, wait_seconds: float = 0.0) -> Slot:
        deadline = time.monotonic() + wait_seconds
        while True:
            g = self._open(".admission.lock")
            fcntl.flock(g, fcntl.LOCK_EX)
            free = None
            try:
                held, free = self._scan(keep_free=True)
                used_cpu = sum(m["cpus"] for _i, _fd, m in held)
                used_mem = sum(m["memory_mib"] for _i, _fd, m in held)
                reason = None
                if len(held) >= self.policy.max_vms or free is None:
                    reason = f"{len(held)} of {self.policy.max_vms} VM slots in use"
                elif used_cpu + cpus > self.policy.max_total_cpus:
                    reason = f"CPU budget: {used_cpu}+{cpus} > {self.policy.max_total_cpus}"
                elif used_mem + memory_mib > self.policy.max_total_memory_mib:
                    reason = f"memory budget: {used_mem}+{memory_mib} > {self.policy.max_total_memory_mib} MiB"
                if reason is None and free is not None:
                    data = json.dumps({"run_id": run_id, "owner": os.getpid(), "cpus": cpus,
                                       "memory_mib": memory_mib, "t": time.time()}).encode()
                    os.ftruncate(free.fd, 0)
                    os.pwrite(free.fd, data, 0)
                    os.fsync(free.fd)
                    slot, free = free, None
                    return slot
            finally:
                if free is not None:
                    os.close(free.fd)
                os.close(g)
            if time.monotonic() >= deadline:
                raise VmCapacityError(f"no VM capacity: {reason}")
            time.sleep(0.25)
