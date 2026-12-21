"""Phase 5: noxx-vmd service (daemon + production launcher).

[U] tests need no VM: layout policy over synthetic stat results, request schema, production-launcher
refusals (real subprocesses of /usr/bin/python3), socket handling and peer refusal against a live daemon
that never boots a guest. [B] tests boot REAL disposable guests through the daemon and are skipped, with
the reason, only when the VM backend is not provisioned. The daemon runs in --dev-same-user mode here
(same uid as the client); that mode is NOT the intended _noxxvm deployment, and the tests assert that the
daemon itself reports its layout violations in every reply.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from noxx.vm import GuestJob, GuestStep, VmBackendUnavailable, VmSupervisor  # noqa: E402
from noxx.vm.service import RequestRejected, layout_violations, parse_request, request, submit  # noqa: E402

try:
    _SUP = VmSupervisor()
    _SUP.check_available()
    _WHY = ""
except VmBackendUnavailable as e:
    _SUP, _WHY = None, str(e)

SYS_PY = "/usr/bin/python3"
LAUNCHER = ROOT / "vm" / "service" / "noxx-vmd"
SVC_UID = 498


class _St:
    def __init__(self, mode: int, uid: int) -> None:
        self.st_mode, self.st_uid = mode, uid


def _prod_tree(vm: Path, pins: Path) -> dict[Path, _St]:
    d, f = stat.S_IFDIR, stat.S_IFREG
    t = {vm: _St(d | 0o755, 0), vm / "bin": _St(d | 0o755, 0), vm / "bin" / "noxx-vmctl": _St(f | 0o555, 0),
         vm / "images": _St(d | 0o755, 0), pins: _St(f | 0o444, 0), pins.parent: _St(d | 0o755, 0)}
    for n in ("runs", "ledger", "slots"):
        t[vm / n] = _St(d | 0o700, SVC_UID)
    return t


class LayoutPolicyTests(unittest.TestCase):
    """[U] synthetic stat results; no filesystem changes."""

    vm, pins = Path("/var/noxx/vm"), Path("/usr/local/libexec/noxx/lib/noxx/vm/pins.json")

    def _check(self, tree: dict, uid: int = SVC_UID, groups: tuple = (SVC_UID,), vm: Path | None = None) -> list[str]:
        def lstat(p: Path):
            if p not in tree:
                raise FileNotFoundError(p)
            return tree[p]
        return layout_violations(vm or self.vm, uid, list(groups), pins_file=self.pins, lstat=lstat)

    def test_U_intended_layout_has_no_violations(self) -> None:
        self.assertEqual(self._check(_prod_tree(self.vm, self.pins)), [])

    def test_U_each_weakening_is_reported(self) -> None:
        d, f = stat.S_IFDIR, stat.S_IFREG
        cases = {
            "service runs as root": ({}, 0, (0,)),
            "admin group": ({}, SVC_UID, (SVC_UID, 80)),
            "noxx-vmctl is writable": ({self.vm / "bin" / "noxx-vmctl": _St(f | 0o755, SVC_UID)}, SVC_UID, (SVC_UID,)),
            "bin is writable": ({self.vm / "bin": _St(d | 0o775, 0)}, SVC_UID, (SVC_UID,)),
            "pins.json is writable": ({self.pins: _St(f | 0o644, SVC_UID)}, SVC_UID, (SVC_UID,)),
            "noxx-vmctl is a symlink": ({self.vm / "bin" / "noxx-vmctl": _St(stat.S_IFLNK | 0o755, 0)}, SVC_UID, (SVC_UID,)),
            "runs must be a 0700": ({self.vm / "runs": _St(d | 0o755, SVC_UID)}, SVC_UID, (SVC_UID,)),
            "ledger must be a 0700": ({self.vm / "ledger": _St(d | 0o700, 501)}, SVC_UID, (SVC_UID,)),
        }
        for want, (patch, uid, groups) in cases.items():
            tree = {**_prod_tree(self.vm, self.pins), **patch}
            got = self._check(tree, uid, groups)
            self.assertTrue(any(want in v for v in got), (want, got))
        tree = _prod_tree(self.vm, self.pins)
        del tree[self.vm / "slots"]
        self.assertTrue(any("slots is missing" in v for v in self._check(tree)))
        home = Path("/Users/someone/.noxx-dev/vm")
        self.assertTrue(any("inside a user home" in v for v in self._check(_prod_tree(home, self.pins), vm=home)))

    def test_U_current_developer_layout_is_flagged(self) -> None:
        if _SUP is None:
            self.skipTest(_WHY)
        got = layout_violations(_SUP.vm_dir, os.getuid(), os.getgroups())
        self.assertTrue(any("inside a user home" in v for v in got))
        self.assertTrue(any("noxx-vmctl is writable by the service account" in v for v in got))


def _run_req(**over):
    base = {"v": 1, "op": "run", "limits": {"cpus": 1, "memory_mib": 512, "max_seconds": 60},
            "job": {"files": [{"path": "a", "mode": 0o644, "data_b64": "aGk="}],
                    "steps": [{"name": "s", "argv": ["true"], "cwd": ".", "timeout": 10, "user": "noxx", "env": {}}]}}
    base.update(over)
    return base


class RequestSchemaTests(unittest.TestCase):
    """[U] noxx-vmd/1 request validation."""

    def test_U_valid_run_and_status(self) -> None:
        op, job, lim, wait = parse_request(_run_req(admission_wait=5))
        self.assertEqual((op, job.files["a"], lim["cpus"], wait), ("run", (0o644, b"hi"), 1, 5.0))
        self.assertEqual(parse_request({"v": 1, "op": "status"})[0], "status")

    def test_U_rejections(self) -> None:
        step = {"name": "s", "argv": ["true"], "cwd": ".", "timeout": 10, "user": "noxx", "env": {}}
        job = lambda **s: {"files": [], "steps": [{**step, **s}]}  # noqa: E731
        bad = [
            {"v": 1, "op": "exec", "argv": ["sh"]}, {"v": True, "op": "status"}, {"v": 2, "op": "status"},
            {"v": 1, "op": "status", "x": 1}, _run_req(extra=1), _run_req(admission_wait=True),
            _run_req(admission_wait=10**6), _run_req(limits={"cpus": 5, "memory_mib": 512, "max_seconds": 1}),
            _run_req(limits={"cpus": 1, "memory_mib": 512}), _run_req(job=job(user="root")),
            _run_req(job={"files": [], "steps": [{**step, "llm": True}]}), _run_req(job=job(argv=[])),
            _run_req(job=job(argv="sh -c id")), _run_req(job=job(env={"A": 1})), _run_req(job=job(timeout=True)),
            _run_req(job={"files": [{"path": "a", "mode": 0o644, "data_b64": "!!"}], "steps": [step]}),
            _run_req(job={"files": [{"path": "a", "mode": 0o644, "data_b64": ""}] * 2, "steps": [step]}),
            _run_req(job={"files": [], "steps": [step] * 17}), _run_req(job={"files": [], "steps": [], "x": 1}),
            [1, 2], "run",
        ]
        for req in bad:
            with self.assertRaises(RequestRejected, msg=str(req)[:120]):
                parse_request(req)
        self.assertEqual(parse_request(_run_req(job=job(user="root")), allow_guest_root=True)[1].steps[0].user, "root")


class ProductionLauncherTests(unittest.TestCase):
    """[U] the production entry point refuses anything that is not a root-owned install (exit 78)."""

    def _launch(self, launcher: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([SYS_PY, "-I", "-B", str(launcher), *args, "--vm-dir", "/nonexistent",
                               "--socket", "/nonexistent/s", "--allow-uid", "0"],
                              capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin"})

    def _prefix(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="nvl-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, d, True)
        (d / "lib" / "noxx" / "vm").mkdir(parents=True)
        shutil.copy(LAUNCHER, d / "noxx-vmd")
        shutil.copy(ROOT / "src" / "noxx" / "__init__.py", d / "lib" / "noxx")
        for f in ("__init__.py", "supervisor.py", "admission.py", "llm_broker.py", "service.py", "pins.json"):
            shutil.copy(ROOT / "src" / "noxx" / "vm" / f, d / "lib" / "noxx" / "vm")
        return d

    def test_U_refuses_source_checkout(self) -> None:
        r = self._launch(LAUNCHER)
        self.assertEqual(r.returncode, 78, r.stderr)
        self.assertIn("is not owned by root", r.stderr)

    def test_U_refuses_user_owned_prefix_and_dev_flag(self) -> None:
        d = self._prefix()
        r = self._launch(d / "noxx-vmd")
        self.assertEqual((r.returncode, "not owned by root" in r.stderr), (78, True), r.stderr)
        r = self._launch(d / "noxx-vmd", "--dev-same-user")
        self.assertEqual((r.returncode, "development option" in r.stderr), (78, True), r.stderr)

    def test_U_refuses_missing_library_and_symlinked_library(self) -> None:
        d = self._prefix()
        shutil.rmtree(d / "lib")
        self.assertEqual(self._launch(d / "noxx-vmd").returncode, 78)
        d2 = self._prefix()
        shutil.rmtree(d2 / "lib")
        os.symlink(ROOT / "src", d2 / "lib")
        self.assertEqual(self._launch(d2 / "noxx-vmd").returncode, 78)

    def _as_test_owner(self, d: Path) -> Path:
        """TEST-ONLY copy whose single 'owned by uid 0' requirement is replaced by the test uid, so that every
        later check (library presence, symlinks, writability, import origin) is exercised for real."""
        src = (d / "noxx-vmd").read_text()
        self.assertEqual(src.count("st.st_uid != 0"), 1)
        (d / "noxx-vmd").write_text(src.replace("st.st_uid != 0", f"st.st_uid != {os.getuid()}"))
        for root, dirs, files in os.walk(d):
            for n in dirs + files:
                os.chmod(os.path.join(root, n), 0o755 if n in dirs or n == "noxx-vmd" else 0o644)
        os.chmod(d, 0o755)
        return d / "noxx-vmd"

    def test_U_library_checks_with_root_requirement_substituted(self) -> None:
        ok = self._as_test_owner(self._prefix())
        r = self._launch(ok)
        self.assertNotEqual(r.returncode, 78, r.stderr)  # passed every launcher check and imported from lib
        self.assertIn("noxx-vmd refuses to start", r.stderr)  # then the daemon's own layout check refused
        cases = {
            "missing lib": lambda d: shutil.rmtree(d / "lib"),
            "symlinked lib": lambda d: (shutil.rmtree(d / "lib"), os.symlink(ROOT / "src", d / "lib")),
            "group-writable module": lambda d: os.chmod(d / "lib" / "noxx" / "vm" / "service.py", 0o664),
            "world-writable directory": lambda d: os.chmod(d / "lib" / "noxx" / "vm", 0o757),
            "symlink inside lib": lambda d: os.symlink("/etc/hosts", d / "lib" / "noxx" / "vm" / "extra.py"),
            "missing noxx package": lambda d: shutil.rmtree(d / "lib" / "noxx"),
        }
        for name, mutate in cases.items():
            d = self._prefix()
            launcher = self._as_test_owner(d)
            mutate(d)
            r = self._launch(launcher)
            self.assertEqual(r.returncode, 78, (name, r.stderr))
            self.assertIn("launcher refuses to start", r.stderr, name)

    def test_U_launcher_has_no_source_fallback(self) -> None:
        text = LAUNCHER.read_text()
        self.assertNotIn("src", text.split('"""', 2)[2])  # no path to a source checkout in the code
        self.assertIn("sys.path[0] = lib", text)


class _Daemon:
    def __init__(self, testcase: unittest.TestCase, *args: str, python: str = sys.executable) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="nvd-", dir="/tmp"))
        testcase.addCleanup(shutil.rmtree, self.dir, True)
        self.sock = self.dir / "vmd.sock"
        self.log = self.dir / "daemon.log"
        self.args, self.python = args, python
        self.proc: subprocess.Popen | None = None
        testcase.addCleanup(self.kill)

    def start(self, *, wait: bool = True) -> "_Daemon":
        boot = f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); from noxx.vm.service import main; sys.exit(main())"
        self.proc = subprocess.Popen([self.python, "-I", "-B", "-c", boot, "--vm-dir", str(_SUP.vm_dir),  # type: ignore[union-attr]
                                      "--socket", str(self.sock), "--dev-same-user", *self.args],
                                     stderr=open(self.log, "ab"), env={"PATH": "/usr/bin:/bin"})
        if wait:
            for _ in range(200):
                if self.sock.exists() or self.proc.poll() is not None:
                    break
                time.sleep(0.05)
            for _ in range(100):  # bound before the first accept
                if '"event": "start"' in self.log.read_text():
                    break
                time.sleep(0.05)
        return self

    def events(self) -> list[dict]:
        return [json.loads(l) for l in self.log.read_text().splitlines() if l.startswith("{")]

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()  # our own daemon, by PID
            self.proc.wait()


def _host_clean() -> dict:
    vz = subprocess.run(["pgrep", "-f", "com.apple.Virtualization.VirtualMachine"], capture_output=True, text=True).stdout.split()
    return {"runs": os.listdir(_SUP.runs), "ledger": [n for n in os.listdir(_SUP.ledger) if n != ".lock"],  # type: ignore[union-attr]
            "slots": _SUP.admission.snapshot(), "vz": vz}  # type: ignore[union-attr]


def _wait_clean(seconds: float = 30) -> dict:
    state: dict = {}
    for _ in range(int(seconds * 10)):
        state = _host_clean()
        if not any(state.values()):
            break
        time.sleep(0.1)
    return state


@unittest.skipIf(_SUP is None, f"VM backend not provisioned: {_WHY}")
class DaemonSocketTests(unittest.TestCase):
    """[U] live daemon process, no guest booted: peer identity, socket handling, schema over the wire."""

    def test_U_foreign_uid_is_refused_before_reading(self) -> None:
        d = _Daemon(self, "--allow-uid", "0").start()
        with self.assertRaises(ConnectionError):
            request(d.sock, {"v": 1, "op": "status"}, timeout=10)
        d.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        self.assertEqual(d.proc.wait(30), 0)  # type: ignore[union-attr]
        self.assertTrue(any(e["event"] == "peer_refused" and e["uid"] == os.getuid() for e in d.events()))

    def test_U_socket_mode_stale_socket_and_second_daemon(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid()))
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(d.sock))
        stale.close()  # a socket file nobody serves, as left by a crashed daemon
        d.start()
        self.assertEqual(stat.S_IMODE(os.lstat(d.sock).st_mode), 0o660)
        self.assertTrue(request(d.sock, {"v": 1, "op": "status"})["ok"])
        second = subprocess.run([sys.executable, "-I", "-B", "-c",
                                 f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); from noxx.vm.service import main; sys.exit(main())",
                                 "--vm-dir", str(_SUP.vm_dir), "--socket", str(d.sock), "--dev-same-user",  # type: ignore[union-attr]
                                 "--allow-uid", str(os.getuid())], capture_output=True, text=True, timeout=60)
        self.assertIn("another noxx-vmd is serving", second.stderr)
        self.assertTrue(request(d.sock, {"v": 1, "op": "status"})["ok"])  # first daemon unaffected
        d.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        self.assertEqual(d.proc.wait(30), 0)  # type: ignore[union-attr]
        self.assertFalse(d.sock.exists())

    def test_U_non_socket_at_path_is_not_removed(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid()))
        d.sock.write_text("not a socket")
        d.start(wait=False)
        self.assertNotEqual(d.proc.wait(60), 0)  # type: ignore[union-attr]
        self.assertEqual(d.sock.read_text(), "not a socket")

    def test_U_production_mode_refuses_the_developer_layout(self) -> None:
        r = subprocess.run([sys.executable, "-I", "-B", "-c",
                            f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); from noxx.vm.service import main; sys.exit(main())",
                            "--vm-dir", str(_SUP.vm_dir), "--socket", "/tmp/never.sock", "--allow-uid", "0"],  # type: ignore[union-attr]
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refuses to start", r.stderr)
        self.assertFalse(Path("/tmp/never.sock").exists())

    def test_U_schema_rejections_over_the_wire_start_no_vm(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid())).start()
        step = {"name": "s", "argv": ["id"], "cwd": ".", "timeout": 10, "user": "noxx", "env": {}}
        for req in (b"{not json", b"[" * 100000, _run_req(job={"files": [], "steps": [{**step, "user": "root"}]}),
                    _run_req(job={"files": [], "steps": [{**step, "llm": True}]}), {"v": 1, "op": "exec", "argv": ["id"]}):
            r = request(d.sock, req)
            self.assertEqual((r["ok"], r["error"]), (False, "rejected"), str(req)[:80])
            self.assertTrue(r["service"]["dev_same_user"])
        self.assertFalse(any(e["event"] == "run_start" for e in d.events()))
        self.assertEqual(os.listdir(_SUP.runs), [])  # type: ignore[union-attr]


@unittest.skipIf(_SUP is None, f"VM backend not provisioned: {_WHY}")
class DaemonRealGuestTests(unittest.TestCase):
    """[B] real disposable guests through noxx-vmd."""

    def setUp(self) -> None:
        self.assertEqual(_wait_clean(), {"runs": [], "ledger": [], "slots": [], "vz": []})

    def test_B_job_runs_in_guest_on_system_python_39(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid()), python=SYS_PY).start()
        r = submit(d.sock, GuestJob({"a.txt": (0o644, b"hi")}, [GuestStep("s", ["sh", "-c", "id -u; cat a.txt"])]))
        self.assertTrue(r["ok"], r)
        self.assertEqual([(x["rc"], base64.b64decode(x["stdout_b64"])) for x in r["results"]], [(0, b"1000\nhi")])
        self.assertEqual(r["input_disk_sha256_before"], r["input_disk_sha256_after"])
        self.assertTrue(r["service"]["layout_violations"])  # same-user mode is never silent about it
        d.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        self.assertEqual(d.proc.wait(30), 0)  # type: ignore[union-attr]
        self.assertEqual(_wait_clean(), {"runs": [], "ledger": [], "slots": [], "vz": []})

    def test_B_sigterm_tears_down_the_active_guest(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid())).start()
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(r=submit(
            d.sock, GuestJob({}, [GuestStep("s", ["sleep", "300"], timeout=400)]), max_seconds=400)))
        t.start()
        for _ in range(600):
            if _host_clean()["vz"] and any(e["event"] == "run_start" for e in d.events()):
                break
            time.sleep(0.1)
        time.sleep(3)
        t0 = time.monotonic()
        d.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        rc = d.proc.wait(90)  # type: ignore[union-attr]
        t.join(30)
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - t0, 60)
        self.assertEqual((out["r"]["ok"], out["r"]["error"]), (False, "vm_error"))
        self.assertIn("cancelled", out["r"]["detail"])
        self.assertEqual(_wait_clean(), {"runs": [], "ledger": [], "slots": [], "vz": []})

    def test_B_daemon_crash_orphan_is_recovered_on_restart(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid())).start()
        t = threading.Thread(target=lambda: self._swallow(lambda: submit(
            d.sock, GuestJob({}, [GuestStep("s", ["sleep", "300"], timeout=400)]), max_seconds=400)))
        t.start()
        for _ in range(600):
            if _host_clean()["vz"] and _host_clean()["ledger"]:
                break
            time.sleep(0.1)
        time.sleep(3)
        d.proc.kill()  # simulate a daemon crash (our own process, by PID)
        d.proc.wait()
        t.join(30)
        time.sleep(1)
        orphan = _host_clean()
        self.assertTrue(orphan["vz"] and orphan["slots"], orphan)  # the VM still holds its capacity slot
        d2 = _Daemon(self, "--allow-uid", str(os.getuid()))
        d2.sock = d.sock  # restart on the same (now stale) socket
        d2.log = d.dir / "daemon2.log"
        d2.start()
        start = next(e for e in d2.events() if e["event"] == "start")
        self.assertTrue(start["recovered"] and start["recovered"][0]["killed"], start)
        r = submit(d2.sock, GuestJob({}, [GuestStep("s", ["true"])]), admission_wait=30)
        self.assertTrue(r["ok"], r)
        d2.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        self.assertEqual(d2.proc.wait(30), 0)  # type: ignore[union-attr]
        self.assertEqual(_wait_clean(), {"runs": [], "ledger": [], "slots": [], "vz": []})

    def test_B_admission_through_daemon_refuses_a_second_concurrent_vm(self) -> None:
        d = _Daemon(self, "--allow-uid", str(os.getuid())).start()
        res: list = []
        def one() -> None:
            res.append(submit(d.sock, GuestJob({}, [GuestStep("s", ["sleep", "3"])])))
        ts = [threading.Thread(target=one) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted((r["ok"], r.get("error")) for r in res), [(False, "capacity"), (True, None)])
        d.proc.send_signal(signal.SIGTERM)  # type: ignore[union-attr]
        self.assertEqual(d.proc.wait(30), 0)  # type: ignore[union-attr]

    @staticmethod
    def _swallow(fn) -> None:
        try:
            fn()
        except (ConnectionError, OSError, ValueError):
            pass


if __name__ == "__main__":
    unittest.main()
