"""noxx-vmd: the VM supervisor as a least-privilege service (intended account: `_noxxvm`, launchd daemon).

Clients (the Noxx pipeline, running as the developer) never touch VM resources directly. They submit a
job (blob bytes + steps) over ONE Unix socket; the daemon admits, runs and tears down a disposable guest
with `VmSupervisor`, and returns the sealed results.

Security properties enforced here (all fail closed):
  * Startup layout check: the service account is not root and not in `admin`; the launcher, images and the
    repository pins are NOT writable by the service account (it can run VMs but not change what runs);
    the state directories (runs, ledger, slots) are owned by it and 0700; the VM directory is outside
    every user home. In production mode any violation aborts startup. `--dev-same-user` (tests on a
    developer machine) records the violations in every reply instead and is never equivalent to the
    intended deployment.
  * Peer identity: every connection's uid (LOCAL_PEERCRED) must be in `--allow-uid`; others are closed
    before a byte is read.
  * Strict request schema `noxx-vmd/1`: exact keys, exact types, bounded sizes; no LLM steps, no guest root
    steps (unless `--allow-guest-root`), no host paths, no host commands. The daemon has no operation other
    than "run a guest job" and "status".
  * Startup crash recovery (`recover()`), stale-socket handling, SIGTERM => active guests are torn down
    through the normal teardown path, then the socket is removed and the process exits 0.
The daemon reads no credentials and needs no network; its environment is set by launchd (PATH only).
"""
from __future__ import annotations

import argparse
import base64
import errno
import grp
import json
import os
import pwd
import signal
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .admission import AdmissionPolicy, VmCapacityError
from .supervisor import PINS_FILE, GuestJob, GuestStep, VmError, VmSupervisor

PROTOCOL = 1
SOL_LOCAL = 0
LOCAL_PEERCRED = 0x001
MAX_REQUEST = 64 * 1024 * 1024
MAX_CONNECTIONS = 8
REQUEST_KEYS = {"v", "op", "job", "limits", "admission_wait"}
STEP_KEYS = {"name", "argv", "cwd", "timeout", "user", "env"}
LIMIT_KEYS = {"cpus", "memory_mib", "max_seconds"}
ADMIN_GID = 80


class RequestRejected(ValueError):
    pass


# ---------------------------------------------------------------- layout policy (pure, unit-testable)
def layout_violations(vm_dir: Path, service_uid: int, groups: list[int], *, pins_file: Path = PINS_FILE,
                      lstat: Callable[[Path], os.stat_result] = os.lstat) -> list[str]:
    out: list[str] = []
    if service_uid == 0:
        out.append("service runs as root")
    if ADMIN_GID in groups:
        out.append("service account is in the admin group")
    resolved = str(vm_dir)
    if resolved == "/Users" or resolved.startswith("/Users/") or resolved.startswith("/var/root"):
        out.append(f"VM directory {vm_dir} is inside a user home")

    def writable_by_service(p: Path) -> bool:
        st = lstat(p)
        return st.st_uid == service_uid or bool(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))

    immutable = [vm_dir, vm_dir / "bin", vm_dir / "bin" / "noxx-vmctl", vm_dir / "images", pins_file,
                 pins_file.parent]
    for p in immutable:
        try:
            if stat.S_ISLNK(lstat(p).st_mode):
                out.append(f"{p} is a symlink")
            elif writable_by_service(p):
                out.append(f"{p} is writable by the service account")
        except FileNotFoundError:
            out.append(f"{p} is missing")
    images = vm_dir / "images"
    try:
        for child in sorted(os.listdir(images)):
            for p in [images / child] + ([images / child / n for n in os.listdir(images / child)]
                                         if stat.S_ISDIR(lstat(images / child).st_mode) else []):
                if writable_by_service(p):
                    out.append(f"{p} is writable by the service account")
                    break
    except FileNotFoundError:
        pass
    for name in ("runs", "ledger", "slots"):
        p = vm_dir / name
        try:
            st = lstat(p)
        except FileNotFoundError:
            out.append(f"{p} is missing")
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != service_uid or stat.S_IMODE(st.st_mode) != 0o700:
            out.append(f"{p} must be a 0700 directory owned by the service account")
    return out


# ---------------------------------------------------------------- request schema
def _b64(s: Any, what: str) -> bytes:
    if not isinstance(s, str):
        raise RequestRejected(f"{what} must be base64 text")
    try:
        return base64.b64decode(s, validate=True)
    except ValueError:
        raise RequestRejected(f"{what} is not valid base64") from None


def _int(v: Any, lo: int, hi: int, what: str) -> int:
    if type(v) is not int or not lo <= v <= hi:
        raise RequestRejected(f"{what} must be an integer in [{lo}, {hi}]")
    return v


def parse_request(req: Any, *, allow_guest_root: bool = False) -> tuple[str, GuestJob | None, dict[str, Any], float]:
    if not isinstance(req, dict) or set(req) - REQUEST_KEYS or not {"v", "op"} <= set(req):
        raise RequestRejected("schema: unexpected or missing top-level keys")
    if type(req["v"]) is not int or req["v"] != PROTOCOL:
        raise RequestRejected("version")
    if req["op"] == "status":
        if set(req) != {"v", "op"}:
            raise RequestRejected("schema: status takes no arguments")
        return "status", None, {}, 0.0
    if req["op"] != "run" or set(req) - {"admission_wait"} != {"v", "op", "job", "limits"}:
        raise RequestRejected("unknown op or missing run arguments")
    job, limits = req["job"], req["limits"]
    if not isinstance(job, dict) or set(job) != {"files", "steps"}:
        raise RequestRejected("schema: job must be {files, steps}")
    if not isinstance(job["files"], list) or len(job["files"]) > 20000:
        raise RequestRejected("schema: files must be a list (<= 20000)")
    files: dict[str, tuple[int, bytes]] = {}
    for f in job["files"]:
        if not isinstance(f, dict) or set(f) != {"path", "mode", "data_b64"} or not isinstance(f["path"], str):
            raise RequestRejected("schema: file entries are {path, mode, data_b64}")
        if f["path"] in files:
            raise RequestRejected("duplicate file path")
        files[f["path"]] = (_int(f["mode"], 0, 0o177777, "mode"), _b64(f["data_b64"], "data_b64"))
    if not isinstance(job["steps"], list) or not 1 <= len(job["steps"]) <= 16:
        raise RequestRejected("schema: 1..16 steps")
    steps = []
    for s in job["steps"]:
        if not isinstance(s, dict) or set(s) != STEP_KEYS:
            raise RequestRejected("schema: steps are exactly {name, argv, cwd, timeout, user, env}")
        if (not isinstance(s["argv"], list) or not 1 <= len(s["argv"]) <= 256
                or not all(isinstance(a, str) and len(a) <= 65536 for a in s["argv"])):
            raise RequestRejected("schema: argv must be 1..256 strings")
        if not isinstance(s["name"], str) or not isinstance(s["cwd"], str):
            raise RequestRejected("schema: name and cwd are strings")
        if s["user"] != "noxx" and not (allow_guest_root and s["user"] == "root"):
            raise RequestRejected("guest steps run as the unprivileged guest user only")
        if (not isinstance(s["env"], dict) or len(s["env"]) > 64
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in s["env"].items())):
            raise RequestRejected("schema: env is a map of strings (<= 64)")
        steps.append(GuestStep(s["name"], list(s["argv"]), s["cwd"], _int(s["timeout"], 1, 3600, "timeout"),
                               s["user"], dict(s["env"])))
    if not isinstance(limits, dict) or set(limits) != LIMIT_KEYS:
        raise RequestRejected("schema: limits are exactly {cpus, memory_mib, max_seconds}")
    lim = {"cpus": _int(limits["cpus"], 1, 4, "cpus"), "memory_mib": _int(limits["memory_mib"], 256, 4096, "memory_mib"),
           "max_seconds": _int(limits["max_seconds"], 1, 3600, "max_seconds")}
    wait = req.get("admission_wait", 0)
    if type(wait) not in (int, float) or isinstance(wait, bool) or not 0 <= wait <= 3600:
        raise RequestRejected("admission_wait must be a number in [0, 3600]")
    return "run", GuestJob(files, steps), lim, float(wait)


def peer_uid(conn: socket.socket) -> int:
    raw = conn.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, 76)
    version, uid = struct.unpack("=II", raw[:8])
    if version != 0:
        raise OSError("unexpected xucred version")
    return uid


# ---------------------------------------------------------------- daemon
class VmService:
    def __init__(self, vm_dir: Path, sock_path: Path, allow_uids: set[int], *, policy: AdmissionPolicy | None = None,
                 dev_same_user: bool = False, allow_guest_root: bool = False) -> None:
        self.vm_dir, self.sock_path, self.allow_uids = vm_dir, sock_path, allow_uids
        self.dev, self.allow_guest_root = dev_same_user, allow_guest_root
        self.violations = layout_violations(vm_dir, os.getuid(), os.getgroups())
        if self.violations and not dev_same_user:
            raise SystemExit("noxx-vmd refuses to start: " + "; ".join(self.violations))
        self.sup = VmSupervisor(vm_dir, admission=policy)
        self.sup.check_available()
        self.stop = threading.Event()
        self.workers: list[threading.Thread] = []
        self.refused_peers = 0
        self.runs_done = 0

    def log(self, event: str, **kw: Any) -> None:
        sys.stderr.write(json.dumps({"t": round(time.time(), 3), "event": event, **kw}, default=str) + "\n")
        sys.stderr.flush()

    def _bind(self) -> socket.socket:
        parent = self.sock_path.parent
        st = os.lstat(parent)
        if not stat.S_ISDIR(st.st_mode) or st.st_mode & stat.S_IWOTH:
            raise SystemExit(f"socket directory {parent} must be a directory that is not world-writable")
        try:
            st = os.lstat(self.sock_path)
        except FileNotFoundError:
            pass
        else:  # stale socket from a crashed daemon: remove only our own, unanswered socket
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
                raise SystemExit(f"{self.sock_path} exists and is not this service's socket")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(self.sock_path))
                raise SystemExit(f"another noxx-vmd is serving {self.sock_path}")
            except (ConnectionRefusedError, FileNotFoundError):
                os.unlink(self.sock_path)
            finally:
                probe.close()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)
        try:
            srv.bind(str(self.sock_path))
        finally:
            os.umask(old)
        os.chmod(self.sock_path, 0o660)
        srv.listen(16)
        return srv

    def serve(self) -> int:
        actions = self.sup.recover()
        self.log("start", pid=os.getpid(), uid=os.getuid(), vm_dir=str(self.vm_dir), dev_same_user=self.dev,
                 layout_violations=self.violations, recovered=actions, max_vms=self.sup.admission.policy.max_vms)
        srv = self._bind()
        srv.settimeout(0.5)

        def on_signal(signum: int, _frame: Any) -> None:
            self.log("signal", signal=signum)
            self.stop.set()
            self.sup.cancel.set()  # active guests are torn down by their own run() through the normal path
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        try:
            while not self.stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError as e:
                    if e.errno == errno.EINTR:
                        continue
                    raise
                self.workers = [w for w in self.workers if w.is_alive()]
                if len(self.workers) >= MAX_CONNECTIONS:
                    conn.close()
                    continue
                w = threading.Thread(target=self._handle, args=(conn,), daemon=True)
                w.start()
                self.workers.append(w)
        finally:
            srv.close()
            for w in self.workers:
                w.join(timeout=60)
            try:
                os.unlink(self.sock_path)
            except FileNotFoundError:
                pass
            left = [w for w in self.workers if w.is_alive()]
            self.log("stop", runs=self.runs_done, refused_peers=self.refused_peers, workers_left=len(left))
        return 0 if not left else 1

    def _reply(self, conn: socket.socket, obj: dict[str, Any]) -> None:
        obj = {"v": PROTOCOL, **obj, "service": {"dev_same_user": self.dev, "layout_violations": self.violations}}
        try:
            conn.sendall(json.dumps(obj).encode() + b"\n")
        except OSError:
            pass

    def _handle(self, conn: socket.socket) -> None:
        try:
            try:
                uid = peer_uid(conn)
            except OSError:
                uid = -1
            if uid not in self.allow_uids:
                self.refused_peers += 1
                self.log("peer_refused", uid=uid)
                return
            conn.settimeout(30)
            buf = bytearray()
            while b"\n" not in buf:
                chunk = conn.recv(1 << 20)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > MAX_REQUEST:
                    return self._reply(conn, {"ok": False, "error": "request_too_large"})
            line = bytes(buf.split(b"\n", 1)[0])
            try:
                op, job, limits, wait = parse_request(json.loads(line), allow_guest_root=self.allow_guest_root)
            except (ValueError, RecursionError) as e:
                return self._reply(conn, {"ok": False, "error": "rejected", "detail": str(e)[:300]})
            if op == "status":
                return self._reply(conn, {"ok": True, "slots": self.sup.admission.snapshot(),
                                          "max_vms": self.sup.admission.policy.max_vms})
            self.log("run_start", uid=uid, steps=[s.name for s in job.steps])  # type: ignore[union-attr]
            try:
                rec = self.sup.run(job, admission_wait=wait, **limits)  # type: ignore[arg-type]
            except VmCapacityError as e:
                return self._reply(conn, {"ok": False, "error": "capacity", "detail": str(e)[:300]})
            except VmError as e:
                self.log("run_failed", detail=str(e)[:300])
                return self._reply(conn, {"ok": False, "error": "vm_error", "detail": str(e)[:500]})
            self.runs_done += 1
            self.log("run_done", run_id=rec.run_id, teardown=rec.teardown)
            self._reply(conn, {"ok": True, "run_id": rec.run_id, "exit_code": rec.exit_code, "teardown": rec.teardown,
                               "input_disk_sha256_before": rec.input_disk_sha256_before,
                               "input_disk_sha256_after": rec.input_disk_sha256_after,
                               "results": [{"name": r.name, "rc": r.rc, "seconds": r.seconds,
                                            "stdout_b64": base64.b64encode(r.stdout).decode(),
                                            "stderr_b64": base64.b64encode(r.stderr).decode()} for r in rec.results]})
        finally:
            conn.close()


# ---------------------------------------------------------------- client
def submit(sock_path: Path, job: GuestJob, *, cpus: int = 2, memory_mib: int = 1024, max_seconds: int = 300,
           admission_wait: float = 0, timeout: float = 3900) -> dict[str, Any]:
    req = {"v": PROTOCOL, "op": "run", "admission_wait": admission_wait,
           "limits": {"cpus": cpus, "memory_mib": memory_mib, "max_seconds": max_seconds},
           "job": {"files": [{"path": p, "mode": m, "data_b64": base64.b64encode(d).decode()}
                             for p, (m, d) in sorted(job.files.items())],
                   "steps": [{"name": s.name, "argv": s.argv, "cwd": s.cwd, "timeout": s.timeout, "user": s.user,
                              "env": s.env} for s in job.steps]}}
    return request(sock_path, req, timeout=timeout)


def request(sock_path: Path, req: Any, *, timeout: float = 60) -> dict[str, Any]:
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(timeout)
    try:
        c.connect(str(sock_path))
        c.sendall((req if isinstance(req, bytes) else json.dumps(req).encode()) + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = c.recv(1 << 20)
            if not chunk:
                raise ConnectionError("noxx-vmd closed the connection without a reply")
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0])
    finally:
        c.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="noxx-vmd")
    ap.add_argument("--vm-dir", required=True, type=Path)
    ap.add_argument("--socket", required=True, type=Path)
    ap.add_argument("--allow-uid", type=int, action="append", default=[])
    ap.add_argument("--allow-group", action="append", default=[], help="allow members of this group")
    ap.add_argument("--max-vms", type=int, default=1)
    ap.add_argument("--max-total-cpus", type=int, default=4)
    ap.add_argument("--max-total-memory-mib", type=int, default=4096)
    ap.add_argument("--dev-same-user", action="store_true",
                    help="DEVELOPMENT ONLY: run as the developer; layout violations are reported, not fatal")
    ap.add_argument("--allow-guest-root", action="store_true")
    a = ap.parse_args(argv)
    uids = set(a.allow_uid)
    for g in a.allow_group:
        gr = grp.getgrnam(g)
        uids |= {pwd.getpwnam(m).pw_uid for m in gr.gr_mem}
    if not uids:
        raise SystemExit("no client uid allowed (--allow-uid / --allow-group)")
    if os.getuid() in uids and not a.dev_same_user:
        raise SystemExit("the service account may not be its own client")
    pol = AdmissionPolicy(max_vms=a.max_vms, max_total_cpus=a.max_total_cpus, max_total_memory_mib=a.max_total_memory_mib)
    return VmService(a.vm_dir.resolve() if not a.vm_dir.is_symlink() else a.vm_dir, a.socket, uids, policy=pol,
                     dev_same_user=a.dev_same_user, allow_guest_root=a.allow_guest_root).serve()


if __name__ == "__main__":
    sys.exit(main())
