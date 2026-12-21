"""Host-side supervisor for disposable Noxx guests.

Lifecycle of one run (everything fails closed: any error raises VmError after the instance is torn down,
and there is never a host-execution fallback):

  1. verify the launcher and the pinned guest image hashes;
  2. create a private run directory (0700) holding only: the read-only input disk (a tar stream of
     the job), the launcher config, the capped console log and the broker socket;
  3. write a ledger entry *before* launch, then start `noxx-vmctl` in its own session and record its
     pid plus process start time (the identity used for any later signal);
  4. readiness = the guest agent's `hello` over vsock within `ready_timeout`;
  5. collect results through the broker; each result is sealed (sha256 appended to the run's evidence
     file on the host) as it arrives;
  6. stop: the guest powers itself off after `done`; otherwise SIGTERM (vm.stop) and finally SIGKILL of
     the *exact* recorded process; then the run directory is deleted and the ledger entry removed.

`recover()` handles a crashed supervisor: for every leftover ledger entry it kills the recorded process
only if pid AND start time AND executable still match, then deletes the run directory.

Broker protocol (newline-delimited JSON, guest -> host): `hello` (exactly once, first), `result`,
`done`, `error`. Any other op, an oversized line, or a second `hello` is a protocol violation: the
connection is closed and the run fails. The broker never sends commands and never executes anything.
"""
from __future__ import annotations

import base64
import dataclasses
import fcntl
import hashlib
import io
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .admission import Admission, AdmissionPolicy, Slot, VmCapacityError  # noqa: F401
from .llm_broker import LLM_PORT, LlmBroker, MockLlmService
if TYPE_CHECKING:  # the provider broker is imported only by runs that use it (the service daemon never does)
    from .provider_broker import ProviderBroker, ProviderService

BROKER_PORT = 7000
MAX_LINE = 16 * 1024 * 1024
MAX_TOTAL_RESULT_BYTES = 64 * 1024 * 1024
MAX_INPUT_BYTES = 256 * 1024 * 1024
MAX_EVENTS = 64
ALLOWED_OPS = frozenset({"hello", "result", "done", "error"})
SOL_LOCAL, LOCAL_PEERPID = 0, 0x002  # macOS <sys/un.h>
CODESIGN, CP, PS = "/usr/bin/codesign", "/bin/cp", "/bin/ps"
PINS_FILE = Path(__file__).with_name("pins.json")
_STEP_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class VmError(RuntimeError):
    """Any VM creation, startup, protocol or teardown failure. Never falls back to host execution."""


class VmBackendUnavailable(VmError):
    pass


def real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def default_vm_dir() -> Path:
    return Path(os.environ.get("NOXX_VM_DIR") or real_home() / ".noxx-dev" / "vm")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _proc_start(pid: int) -> str | None:
    r = subprocess.run([PS, "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip() or None


def _proc_comm(pid: int) -> str | None:
    r = subprocess.run([PS, "-o", "comm=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip() or None


@dataclasses.dataclass(frozen=True)
class VmImage:
    kernel: Path
    initramfs: Path
    kernel_sha256: str
    initramfs_sha256: str

    @classmethod
    def load(cls, image_dir: Path) -> "VmImage":
        manifest = image_dir / "image.json"
        if not manifest.is_file():
            raise VmBackendUnavailable(f"guest image manifest missing: {manifest}")
        m = json.loads(manifest.read_text())
        return cls(image_dir / "Image", image_dir / "initramfs.cpio.gz", m["kernel_sha256"], m["initramfs_sha256"])

    def verify(self) -> None:
        for path, want in ((self.kernel, self.kernel_sha256), (self.initramfs, self.initramfs_sha256)):
            if not path.is_file() or _sha256(path) != want:
                raise VmBackendUnavailable(f"guest image file {path.name} missing or does not match its pinned hash")


@dataclasses.dataclass(frozen=True)
class GuestStep:
    name: str
    argv: list[str]
    cwd: str = "."
    timeout: int = 120
    user: str = "noxx"  # "noxx" (uid 1000) or "root" (guest root; used by the boundary probe)
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    llm: bool = False  # step may talk to the (mock) LLM broker: it alone receives this run's LLM token
    provider: bool = False  # step may use the restricted provider broker (Phase 6): it alone gets the channel


@dataclasses.dataclass
class GuestJob:
    files: dict[str, tuple[int, bytes]]  # relative path -> (mode, bytes); typically blob-materialised
    steps: list[GuestStep]


@dataclasses.dataclass
class GuestResult:
    name: str
    rc: int
    stdout: bytes
    stderr: bytes
    seconds: float


@dataclasses.dataclass
class VmRunRecord:
    run_id: str
    results: list[GuestResult]
    hello: dict[str, Any]
    launcher_events: list[dict[str, Any]]
    exit_code: int | None
    teardown: str
    console_tail: str
    evidence: list[dict[str, Any]]
    input_disk_sha256_before: str
    input_disk_sha256_after: str
    llm: dict[str, Any] = dataclasses.field(default_factory=dict)
    provider: dict[str, Any] = dataclasses.field(default_factory=dict)


class _Broker:
    """One Unix-socket listener per run; the launcher relays the guest's vsock connection here.

    Only a peer whose LOCAL_PEERPID is the launcher's pid is served (other same-user processes are
    refused). Results are bound to the job: exactly one `result` per step, in job order, then `done`.
    Total payload and message count are capped; any internal error is a violation (fail closed now).
    """

    MAX_FOREIGN_PEERS = 8

    def __init__(self, path: Path, evidence: Path, steps: list[str], *, max_total: int = MAX_TOTAL_RESULT_BYTES) -> None:
        self.path = path
        self.evidence = evidence
        self.expected = list(steps)
        self.max_total = max_total
        self.total = 0
        self.hello: dict[str, Any] | None = None
        self.results: list[GuestResult] = []
        self.done = threading.Event()
        self.ready = threading.Event()
        self.violation: str | None = None
        self.guest_error: str | None = None
        self.sealed: list[dict[str, Any]] = []
        self.foreign_peers = 0
        self._peer_pid: int | None = None
        self._pid_known = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(path))
        os.chmod(path, 0o600)
        self._srv.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def expect_peer(self, pid: int) -> None:
        self._peer_pid = pid
        self._pid_known.set()

    def _seal(self, kind: str, payload: dict[str, Any]) -> None:
        line = json.dumps({"kind": kind, **payload}, sort_keys=True)
        rec = {"kind": kind, "sha256": hashlib.sha256(line.encode()).hexdigest(), "t": time.time()}
        with open(self.evidence, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.sealed.append(rec)

    def _fail(self, why: str) -> None:
        self.violation = self.violation or why
        self.done.set()

    def _serve(self) -> None:
        try:
            self._serve_inner()
        except Exception as e:  # noqa: BLE001 -- any broker crash fails the run immediately
            self._fail(f"broker internal error: {type(e).__name__}")

    def _accept_launcher(self) -> socket.socket | None:
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return None
            if not self._pid_known.wait(10):
                conn.close()
                self._fail("launcher pid unknown")
                return None
            try:
                peer = conn.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
            except OSError:
                peer = None
            if peer == self._peer_pid:
                return conn
            conn.close()
            self.foreign_peers += 1
            self._seal("foreign_peer_refused", {"peer_pid": peer})
            if self.foreign_peers >= self.MAX_FOREIGN_PEERS:
                self._fail("too many foreign connections to the broker socket")
                return None

    def _serve_inner(self) -> None:
        conn = self._accept_launcher()
        if conn is None:
            return
        with conn:
            buf = bytearray()
            scan = 0
            while not self.done.is_set():
                try:
                    chunk = conn.recv(1 << 16)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while True:
                    nl = buf.find(b"\n", scan)
                    if nl < 0:
                        scan = len(buf)
                        break
                    line = bytes(buf[:nl])
                    del buf[:nl + 1]
                    scan = 0
                    self._handle(line)
                    if self.done.is_set():
                        return
                if len(buf) > MAX_LINE:
                    return self._fail("oversized broker message")
        if not self.done.is_set():
            self._fail("guest closed the broker channel before `done`")

    def _handle(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return self._fail("malformed broker message")
        op = msg.get("op") if isinstance(msg, dict) else None
        if op not in ALLOWED_OPS:
            return self._fail(f"forbidden broker op {_clean(op)!r}")
        if op == "hello":
            if self.hello is not None:
                return self._fail("duplicate hello")
            self.hello = {k: _clean(msg.get(k, "")) for k in ("boot_id", "uname")}
            self._seal("hello", self.hello)
            self.ready.set()
            return
        if self.hello is None:
            return self._fail(f"{op} before hello")
        if op == "result":
            if len(self.results) >= len(self.expected):
                return self._fail("more results than job steps")
            want = self.expected[len(self.results)]
            rc, out, err = msg.get("rc"), msg.get("stdout_b64"), msg.get("stderr_b64")
            if msg.get("step") != want:
                return self._fail(f"result for {_clean(msg.get('step'))!r} but the next job step is {want!r}")
            if type(rc) is not int or not -255 <= rc <= 255 or not isinstance(out, str) or not isinstance(err, str):
                return self._fail("malformed result")
            try:
                stdout, stderr = base64.b64decode(out, validate=True), base64.b64decode(err, validate=True)
            except ValueError:
                return self._fail("malformed result")
            self.total += len(stdout) + len(stderr)
            if self.total > self.max_total:
                return self._fail("guest output exceeds the per-run limit")
            secs = msg.get("seconds", 0)
            res = GuestResult(want, rc, stdout, stderr, float(secs) if isinstance(secs, (int, float)) and secs == secs else 0.0)
            self._seal("result", {"step": res.name, "rc": res.rc,
                                  "stdout_sha256": hashlib.sha256(res.stdout).hexdigest(),
                                  "stderr_sha256": hashlib.sha256(res.stderr).hexdigest()})
            self.results.append(res)
        elif op == "error":
            self.guest_error = _clean(msg.get("message", ""), 2000)
            self._seal("guest_error", {"message": self.guest_error})
            self.done.set()
        elif op == "done":
            if len(self.results) != len(self.expected):
                return self._fail(f"done after {len(self.results)} of {len(self.expected)} job steps")
            self._seal("done", {"results": len(self.results)})
            self.done.set()

    def close(self) -> None:
        try:
            self._srv.close()
        except OSError:
            pass


def _clean(value: Any, limit: int = 200) -> str:
    """Guest-controlled text: printable ASCII only, bounded."""
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in str(value)[:limit])


def _validate_job(job: GuestJob) -> None:
    for s in job.steps:
        if (any(k.startswith("NOXX_") for k in s.env) or s.user not in ("noxx", "root")
                or ((s.llm or s.provider) and s.user != "noxx")):
            raise VmError(f"step {s.name!r}: NOXX_* env is reserved; LLM access only for unprivileged steps")
    names = [s.name for s in job.steps]
    if not names or len(set(names)) != len(names) or not all(_STEP_RE.match(n) for n in names):
        raise VmError("job steps must be 1+ uniquely named [A-Za-z0-9_.-]{1,64}")
    total = 0
    for rel, (mode, data) in job.files.items():
        parts = rel.split("/")
        if (not rel or "\0" in rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts)
                or parts[0] == "job.json"):
            raise VmError(f"unsafe input path {rel!r}")
        if mode not in (0o644, 0o755, 0o600, 0o700, 0o120000):
            raise VmError(f"unsupported input mode {oct(mode)} for {rel!r}")
        total += len(data)
    if total > MAX_INPUT_BYTES:
        raise VmError(f"job input is {total} bytes; the limit is {MAX_INPUT_BYTES}")


def _input_disk(job: GuestJob, llm_token: str | None = None, provider_token: str | None = None) -> bytes:
    _validate_job(job)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        steps = []
        for s in job.steps:
            d = dataclasses.asdict(s)
            if s.llm:
                if llm_token is None:
                    raise VmError(f"step {s.name!r} needs the LLM broker but the run has none")
                d["env"] = {**d["env"], "NOXX_LLM_TOKEN": llm_token, "NOXX_LLM_PORT": str(LLM_PORT)}
            if s.provider:
                if provider_token is None:
                    raise VmError(f"step {s.name!r} needs the provider broker but the run has none")
                from .provider_broker import PROVIDER_PORT
                d["env"] = {**d["env"], "NOXX_PROVIDER_TOKEN": provider_token, "NOXX_PROVIDER_PORT": str(PROVIDER_PORT)}
            d.pop("provider", None)
            steps.append(d)
        spec = {"steps": steps}
        entries = {**job.files, "job.json": (0o644, json.dumps(spec, sort_keys=True).encode())}
        for rel in sorted(entries):
            mode, data = entries[rel]
            ti = tarfile.TarInfo(rel)
            ti.mtime, ti.uid, ti.gid = 0, 1000, 1000
            if mode & 0o170000 == 0o120000:
                ti.type, ti.linkname, ti.mode = tarfile.SYMTYPE, data.decode("utf-8"), 0o777
                tf.addfile(ti)
            else:
                ti.size, ti.mode = len(data), mode & 0o777
                tf.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    return raw + b"\0" * ((-len(raw)) % (1 << 20)) + b"\0" * (1 << 20)


def load_pins(profile: str | None = None) -> dict[str, str]:
    """`pins.json` (guest-v4, default) or `pins-<profile>.json` (e.g. 'tirion' -> guest-v5)."""
    if profile is None:
        return json.loads(PINS_FILE.read_text())
    if not re.fullmatch(r"[a-z0-9]{1,16}", profile):
        raise VmBackendUnavailable("bad pins profile")
    return json.loads(PINS_FILE.with_name(f"pins-{profile}.json").read_text())


class VmSupervisor:
    def __init__(self, vm_dir: Path | None = None, *, image: str | None = None, pins: dict[str, str] | None = None,
                 admission: AdmissionPolicy | None = None) -> None:
        self.vm_dir = vm_dir or default_vm_dir()
        self.admission = Admission(self.vm_dir, admission)
        # Set by a service on shutdown: active runs are torn down (normal teardown path) and new runs refused.
        self.cancel = threading.Event()
        self.launcher = self.vm_dir / "bin" / "noxx-vmctl"
        self.pins = pins or load_pins()
        self.image = VmImage.load(self.vm_dir / "images" / (image or self.pins.get("image", "guest-v3")))
        self.runs = self.vm_dir / "runs"
        self.ledger = self.vm_dir / "ledger"

    # ---- discovery / verification ----
    def check_available(self) -> None:
        if not self.launcher.is_file() or not os.access(self.launcher, os.X_OK):
            raise VmBackendUnavailable(f"launcher missing: {self.launcher}")
        self._verify_launcher(self.launcher)
        if (self.image.kernel_sha256, self.image.initramfs_sha256) != (self.pins["kernel_sha256"], self.pins["initramfs_sha256"]):
            raise VmBackendUnavailable("guest image manifest does not match the hashes pinned in the repository")
        self.image.verify()

    def _verify_launcher(self, path: Path) -> None:
        if _sha256(path) != self.pins["launcher_sha256"]:
            raise VmBackendUnavailable("launcher does not match the hash pinned in the repository")
        v = subprocess.run([CODESIGN, "--verify", "--strict", str(path)], capture_output=True, text=True)
        ent = subprocess.run([CODESIGN, "-d", "--entitlements", "-", "--xml", str(path)], capture_output=True, text=True)
        if v.returncode != 0 or "com.apple.security.virtualization" not in ent.stdout:
            raise VmBackendUnavailable("launcher signature invalid or lacks the virtualization entitlement")

    # ---- ledger ownership ----
    def _global_lock(self) -> int:
        self.ledger.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.ledger / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    # ---- crash recovery ----
    def recover(self) -> list[dict[str, Any]]:
        """Reclaim entries whose owning supervisor is gone (its flock was released by the kernel).

        Entries still locked by a live supervisor (this or another process) are never touched.
        """
        actions = []
        g = self._global_lock()
        try:
            for entry in sorted(self.ledger.glob("*.json")):
                fd = os.open(entry, os.O_RDWR)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # live owner
                    rec = json.loads(entry.read_text() or "{}")
                    run_id = rec.get("run_id", entry.stem)
                    action = {"run_id": run_id, "killed": False}
                    pid, start, exe = rec.get("pid"), rec.get("start"), rec.get("exe")
                    if (pid and start and exe and _proc_start(pid) == start and _proc_comm(pid) == exe
                            and Path(exe).parent == self.runs / run_id):
                        os.kill(pid, signal.SIGKILL)
                        self._wait_gone(pid, 10)
                        action["killed"] = True
                        if _proc_start(pid) == start:
                            raise VmError(f"recovery could not stop recorded launcher pid {pid}")
                    if _STEP_RE.match(run_id) and (self.runs / run_id).exists():
                        shutil.rmtree(self.runs / run_id)
                    entry.unlink()
                    actions.append(action)
                finally:
                    os.close(fd)
        finally:
            os.close(g)
        return actions

    @staticmethod
    def _wait_gone(pid: int, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    # ---- one run ----
    def run(self, job: GuestJob, *, cpus: int = 2, memory_mib: int = 1024, max_seconds: float = 300,
            ready_timeout: float = 60, console_cap: int = 256 * 1024, llm: MockLlmService | None = None,
            provider: ProviderService | None = None,
            admission_wait: float = 0.0, _crash_after_launch: bool = False) -> VmRunRecord:
        if self.cancel.is_set():
            raise VmError("supervisor is shutting down; run refused")
        if llm is not None and provider is not None:
            raise VmError("a run uses either the mock LLM broker or the provider broker, never both")
        llm_token = secrets.token_hex(16) if llm is not None else None
        provider_token = secrets.token_hex(16) if provider is not None else None
        disk_bytes = _input_disk(job, llm_token, provider_token)  # validates the job before anything is created
        if provider is not None:
            from .provider_broker import ProviderError
            try:
                provider.check_ready()  # key present and well-formed, quota left: before any VM exists
            except ProviderError as e:
                raise VmError(f"provider not ready: {e}") from None
        self.check_available()
        self.recover()
        run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)
        run_dir = self.runs / run_id
        slot = self.admission.acquire(run_id=run_id, cpus=cpus, memory_mib=memory_mib, wait_seconds=admission_wait)
        try:
            return self._run_admitted(job, run_id, run_dir, slot, disk_bytes, llm, llm_token, cpus, memory_mib,
                                      max_seconds, ready_timeout, console_cap, _crash_after_launch,
                                      provider, provider_token)
        finally:
            slot.release()  # the launcher held an inherited copy of the lock; it is gone after teardown

    def _run_admitted(self, job: GuestJob, run_id: str, run_dir: Path, slot: Slot, disk_bytes: bytes,
                      llm: MockLlmService | None, llm_token: str | None, cpus: int, memory_mib: int,
                      max_seconds: float, ready_timeout: float, console_cap: int,
                      _crash_after_launch: bool, provider: ProviderService | None = None,
                      provider_token: str | None = None) -> VmRunRecord:
        g = self._global_lock()
        try:
            run_dir.mkdir(parents=True, mode=0o700)
            ledger_entry = self.ledger / f"{run_id}.json"
            lfd = os.open(ledger_entry, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            fcntl.flock(lfd, fcntl.LOCK_EX)  # held for the whole run; released by the kernel if we die
        finally:
            os.close(g)
        def ledger_write(obj: dict[str, Any]) -> None:
            data = json.dumps(obj).encode()
            os.ftruncate(lfd, 0)
            os.pwrite(lfd, data, 0)
            os.fsync(lfd)
        proc: subprocess.Popen | None = None
        try:
            ledger_write({"run_id": run_id, "pid": None, "start": None, "exe": None, "owner": os.getpid()})
            os.chmod(run_dir, 0o700)
            # Clone (APFS copy-on-write) the pinned artifacts into the run dir and verify the clones, so the
            # bytes that boot are the bytes that were hashed.
            exe, kernel, initrd = run_dir / "noxx-vmctl", run_dir / "Image", run_dir / "initramfs.cpio.gz"
            for src, dst in ((self.launcher, exe), (self.image.kernel, kernel), (self.image.initramfs, initrd)):
                subprocess.run([CP, "-c", str(src), str(dst)], check=True, capture_output=True)
            self._verify_launcher(exe)
            if (_sha256(kernel), _sha256(initrd)) != (self.pins["kernel_sha256"], self.pins["initramfs_sha256"]):
                raise VmBackendUnavailable("guest image clone does not match the pinned hashes")
            disk = run_dir / "input.img"
            disk.write_bytes(disk_bytes)
            os.chmod(disk, 0o400)
            disk_sha = _sha256(disk)
            sock_path = run_dir / "b.sock"
            broker = _Broker(sock_path, run_dir / "evidence.jsonl", [s.name for s in job.steps])
            ports = [{"port": BROKER_PORT, "unix_socket": str(sock_path)}]
            llm_broker = None
            if llm is not None:
                llm_broker = llm.open(run_dir, llm_token)  # type: ignore[arg-type]
                ports.append({"port": LLM_PORT, "unix_socket": str(llm_broker.path)})
            provider_broker = None
            if provider is not None:
                from .provider_broker import PROVIDER_PORT
                provider_broker = provider.open(run_dir, provider_token)  # type: ignore[arg-type]
                ports.append({"port": PROVIDER_PORT, "unix_socket": str(provider_broker.path)})
            cfg = {
                "kernel": str(kernel), "initrd": str(initrd),
                "cmdline": f"console=hvc0 quiet loglevel=3 panic=-1 noxx.port={BROKER_PORT}",
                "cpus": cpus, "memory_mib": memory_mib, "input_disk": str(disk),
                "console_log": str(run_dir / "console.log"), "console_cap_bytes": console_cap,
                "max_seconds": max_seconds, "vsock_ports": ports,
            }
            (run_dir / "vmctl.json").write_text(json.dumps(cfg))
            os.set_inheritable(slot.fd, True)  # the VM process itself holds its capacity slot
            proc = subprocess.Popen([str(exe), str(run_dir / "vmctl.json")], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                                    env={"PATH": "/usr/bin:/bin"}, close_fds=True, pass_fds=(slot.fd,))
            os.set_inheritable(slot.fd, False)
            broker.expect_peer(proc.pid)
            if llm_broker is not None:
                llm_broker.expect_peer(proc.pid)
            if provider_broker is not None:
                provider_broker.expect_peer(proc.pid)
            start = _proc_start(proc.pid)
            ledger_write({"run_id": run_id, "pid": proc.pid, "start": start, "exe": str(exe), "owner": os.getpid()})
            if _crash_after_launch:  # test hook: simulate the supervisor dying with a live VM
                os.close(lfd)  # what the kernel does when the owner dies
                return VmRunRecord(run_id, [], {}, [], None, "crashed", "", [], disk_sha, "")
            return self._supervise(job, run_id, run_dir, proc, start, broker, disk, disk_sha, ready_timeout,
                                   max_seconds, ledger_entry, lfd, llm_broker, provider_broker)
        except BaseException:
            if proc is not None and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
            if not _crash_after_launch:
                shutil.rmtree(run_dir, ignore_errors=True)
                if ledger_entry.exists():
                    ledger_entry.unlink()
                try:
                    os.close(lfd)
                except OSError:
                    pass
            raise

    def _supervise(self, job: GuestJob, run_id: str, run_dir: Path, proc: subprocess.Popen, start: str | None,
                   broker: "_Broker", disk: Path, disk_sha: str, ready_timeout: float, max_seconds: float,
                   ledger_entry: Path, lfd: int, llm_broker: LlmBroker | None = None,
                   provider_broker: ProviderBroker | None = None) -> VmRunRecord:
        events: list[dict[str, Any]] = []
        counters = {"events": 0, "vsock_reject": 0}
        reader = threading.Thread(target=self._read_events, args=(proc, events, counters), daemon=True)
        reader.start()
        teardown = "guest_poweroff"
        error: str | None = None
        try:
            deadline = time.monotonic() + ready_timeout
            while (not broker.ready.is_set() and not broker.done.is_set() and proc.poll() is None
                   and time.monotonic() < deadline and not self.cancel.is_set()):
                broker.ready.wait(0.2)
            if self.cancel.is_set():
                error = "cancelled: supervisor shutting down"
            elif broker.violation:
                error = f"broker protocol violation: {broker.violation}"
            elif not broker.ready.is_set():
                error = "guest did not become ready (no hello over vsock)"
            else:
                deadline = time.monotonic() + max_seconds
                while (not broker.done.is_set() and proc.poll() is None and time.monotonic() < deadline
                       and not (llm_broker and llm_broker.violation)
                       and not (provider_broker and provider_broker.violation) and not self.cancel.is_set()):
                    broker.done.wait(0.2)
                if provider_broker is not None and (self.cancel.is_set() or not broker.done.is_set()):
                    provider_broker.cancel("run ended before the guest finished")
                if not self.cancel.is_set():
                    broker.done.wait(1)
                if self.cancel.is_set() and not broker.done.is_set():
                    error = "cancelled: supervisor shutting down"
                elif llm_broker is not None and llm_broker.violation:
                    error = f"LLM broker violation: {llm_broker.violation}"
                elif provider_broker is not None and provider_broker.violation:
                    error = f"provider broker violation: {provider_broker.violation}"
                elif broker.violation:
                    error = f"broker protocol violation: {broker.violation}"
                elif broker.guest_error:
                    error = f"guest agent error: {broker.guest_error}"
                elif not broker.done.is_set():
                    error = "guest did not finish"
        finally:
            try:
                proc.wait(timeout=20 if error is None else 1)
            except subprocess.TimeoutExpired:
                teardown = "sigterm"
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    teardown = "sigkill"
                    os.killpg(proc.pid, signal.SIGKILL)  # our own unreaped child: pid cannot be reused
                    proc.wait(timeout=10)
            reader.join(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            broker.close()
            if llm_broker is not None:
                llm_broker.close()
            if provider_broker is not None:
                provider_broker.close()
            console = (run_dir / "console.log").read_text(errors="replace")[-4000:] if (run_dir / "console.log").exists() else ""
            disk_after = _sha256(disk)
            sealed = list(broker.sealed)
            shutil.rmtree(run_dir)
            if run_dir.exists() or not self._wait_gone(proc.pid, 5):
                raise VmError(f"teardown of run {run_id} failed")
            ledger_entry.unlink()
            os.close(lfd)
        if proc.returncode == 6:
            error = "guest exceeded the wall-clock limit; VM force-stopped"
        elif proc.returncode not in (0,) and error is None:
            error = f"launcher exited {proc.returncode}: {events[-1:]}"
        if disk_after != disk_sha:
            error = error or "input disk changed during the run"
        if counters["vsock_reject"]:
            events.append({"event": "vsock_reject_total", "count": counters["vsock_reject"]})
        if llm_broker is not None and llm_broker.violation and error is None:
            error = f"LLM broker violation: {llm_broker.violation}"
        if provider_broker is not None and provider_broker.violation and error is None:
            error = f"provider broker violation: {provider_broker.violation}"
        llm_info = {} if llm_broker is None else {"requests": llm_broker.requests, "violation": llm_broker.violation,
                                                  "connected": llm_broker.connected.is_set(),
                                                  "foreign_peers": llm_broker.foreign_peers,
                                                  "sealed_exchanges": len(llm_broker.sealed)}
        rec = VmRunRecord(run_id, broker.results, broker.hello or {}, events, proc.returncode, teardown, _clean(console, 4000),
                          sealed, disk_sha, disk_after, llm_info,
                          {} if provider_broker is None else provider_broker.summary())
        if error:
            err = VmError(_clean(error, 500))
            err.record = rec  # type: ignore[attr-defined]
            raise err
        return rec

    @staticmethod
    def _read_events(proc: subprocess.Popen, events: list[dict[str, Any]], counters: dict[str, int]) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            counters["events"] += 1
            try:
                ev = json.loads(raw)
            except ValueError:
                ev = {"event": "raw", "line": raw.decode(errors="replace")[:200]}
            if isinstance(ev, dict) and ev.get("event") == "vsock_reject":
                counters["vsock_reject"] += 1
                if counters["vsock_reject"] > 2:
                    continue  # keep the first two; count the rest
            if len(events) < MAX_EVENTS:
                events.append(ev)
