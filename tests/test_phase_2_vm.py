"""Phase 2: disposable guest backend.

[B] tests boot a REAL ARM64 Linux guest (Virtualization.framework, ~2 s each) and are skipped, with the
reason stated, only when the launcher or pinned image is not provisioned on this machine.
[U] tests exercise the host broker protocol and input-disk builder directly.
The full real-boundary matrix is scripts/phase2_vm_acceptance.py.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from noxx.vm import GuestJob, GuestStep, VmBackendUnavailable, VmError, VmSupervisor  # noqa: E402
from noxx.vm.supervisor import _Broker, _input_disk  # noqa: E402

try:
    _SUP = VmSupervisor()
    _SUP.check_available()
    _WHY = ""
except VmBackendUnavailable as e:  # not provisioned on this machine
    _SUP, _WHY = None, str(e)


@unittest.skipIf(_SUP is None, f"VM backend not provisioned: {_WHY}")
class RealGuestTests(unittest.TestCase):
    def test_B_steps_run_in_the_guest_as_uid_1000_and_the_instance_is_destroyed(self) -> None:
        rec = _SUP.run(GuestJob({"in.txt": (0o644, b"payload")},  # type: ignore[union-attr]
                                [GuestStep("id", ["id", "-u"]), GuestStep("cat", ["cat", "in.txt"]),
                                 GuestStep("where", ["cat", "/proc/sys/kernel/osrelease"])]))
        out = {r.name: r for r in rec.results}
        self.assertEqual(out["id"].stdout, b"1000\n")
        self.assertEqual(out["cat"].stdout, b"payload")
        self.assertIn(b"-virt", out["where"].stdout)  # Linux guest kernel, not the macOS host
        self.assertEqual(rec.teardown, "guest_poweroff")
        self.assertEqual(rec.input_disk_sha256_before, rec.input_disk_sha256_after)
        self.assertFalse((_SUP.runs / rec.run_id).exists())  # type: ignore[union-attr]
        self.assertEqual([n for n in os.listdir(_SUP.ledger) if n != ".lock"], [])  # type: ignore[union-attr]
        self.assertEqual([e["kind"] for e in rec.evidence], ["hello", "result", "result", "result", "done"])

    def test_B_guest_has_no_network_and_cannot_see_the_host(self) -> None:
        home = str(Path.home())
        rec = _SUP.run(GuestJob({}, [GuestStep(  # type: ignore[union-attr]
            "probe", ["python3", "-I", "/noxx/probe.py", f"{home},/Users,{Path(__file__).resolve().parents[1]}",
                      "7000,7001,22"], user="root")]))
        r = json.loads(rec.results[0].stdout)
        self.assertEqual(r["net_interfaces"], ["lo"])
        self.assertEqual(r["virtio_devices"], ["block", "console", "entropy", "vsock"])
        self.assertFalse(any(r["host_paths_exist"].values()))
        self.assertFalse([k for k, v in {**r["net"], **r["vsock"]}.items() if v.startswith("OK")])
        self.assertEqual((r["vda_ro_flag"], r["vda_write"][:3] != "OK:"), ("1", True))

    def test_B_hung_guest_fails_closed_and_leaves_nothing(self) -> None:
        with self.assertRaisesRegex(VmError, "wall-clock limit"):
            _SUP.run(GuestJob({}, [GuestStep("hang", ["sleep", "300"], timeout=300)]),  # type: ignore[union-attr]
                     max_seconds=5)
        self.assertEqual(os.listdir(_SUP.runs), [])  # type: ignore[union-attr]
        self.assertEqual([n for n in os.listdir(_SUP.ledger) if n != ".lock"], [])  # type: ignore[union-attr]

    def test_B_concurrent_supervisors_do_not_reclaim_each_others_vms(self) -> None:
        # Recovery isolation, not admission: both supervisors run under an explicit 2-VM policy (Phase 4).
        from noxx.vm import AdmissionPolicy
        pol = AdmissionPolicy(max_vms=2)
        out: dict[str, object] = {}
        def long_run() -> None:
            try:
                out["A"] = VmSupervisor(admission=pol).run(GuestJob({}, [GuestStep("s", ["sleep", "6"])])).results[0].rc
            except VmError as e:
                out["A"] = e
        t = threading.Thread(target=long_run)
        t.start()
        try:
            import time as _t
            _t.sleep(2.5)
            out["B"] = VmSupervisor(admission=pol).run(GuestJob({}, [GuestStep("t", ["true"])])).results[0].rc
        finally:
            t.join()
        self.assertEqual((out["A"], out["B"]), (0, 0))

    def test_B_steps_in_one_guest_cannot_contaminate_later_steps(self) -> None:
        rec = _SUP.run(GuestJob({"victim.py": (0o644, b'print("GENUINE")\n')}, [  # type: ignore[union-attr]
            GuestStep("plant", ["sh", "-c", "echo left > /tmp/drop; touch /drop 2>/dev/null; "
                                            "(sleep 2; echo 'print(1+1)' > victim.py) >/dev/null 2>&1 </dev/null &"]),
            GuestStep("victim", ["sh", "-c", "sleep 4; python3 victim.py; ls /tmp /drop 2>&1; ls -ld / | cut -c1-10"])]))
        out = rec.results[1].stdout.decode()
        self.assertTrue(out.startswith("GENUINE\n"), out)
        self.assertNotIn("drop", out.replace("/drop: No such file", ""))  # nothing survives in /tmp or /
        self.assertTrue(out.rstrip().endswith("drwxr-xr-x"), out)


class BrokerProtocolTests(unittest.TestCase):
    """[U] adversarial broker protocol (Phase 3 regressions). The test process is the permitted peer."""

    HELLO = b'{"op":"hello","boot_id":"x","uname":"y"}'

    def _broker(self, lines: list[bytes], steps=("a",), *, peer_ok: bool = True, max_total: int | None = None) -> _Broker:
        d = tempfile.mkdtemp(prefix="nb-", dir="/tmp")
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        kw = {} if max_total is None else {"max_total": max_total}
        b = _Broker(Path(d) / "b.sock", Path(d) / "ev.jsonl", list(steps), **kw)
        b.expect_peer(os.getpid() if peer_ok else os.getpid() + 100000)
        def client() -> None:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(str(Path(d) / "b.sock"))
            try:
                c.sendall(b"".join(l + b"\n" for l in lines))
            except OSError:
                pass
            if peer_ok:
                b.done.wait(1)  # like the launcher relay, keep the connection open until the verdict
            else:
                __import__("time").sleep(0.3)
            c.close()
        def clients() -> None:  # sequential, as a persistent local attacker would retry
            for _ in range(1 if peer_ok else _Broker.MAX_FOREIGN_PEERS):
                try:
                    client()
                except OSError:
                    pass
        threading.Thread(target=clients).start()
        self.assertTrue(b.done.wait(10), f"broker never reached a verdict for {lines[-1][:60]!r}")
        b.close()
        return b

    @staticmethod
    def _res(step: str, rc=0, out: str = "") -> bytes:
        return json.dumps({"op": "result", "step": step, "rc": rc, "stdout_b64": out, "stderr_b64": ""}).encode()

    def test_U_forbidden_ops_and_ordering_violations_fail_the_run(self) -> None:
        h = self.HELLO
        for lines, steps, why in (
                ([h, b'{"op":"exec","argv":["sh"]}'], ("a",), "forbidden broker op 'exec'"),
                ([self._res("a")], ("a",), "result before hello"),
                ([h, h], ("a",), "duplicate hello"),
                ([h, b"not json"], ("a",), "malformed broker message"),
                ([h, b"[" * 100000], ("a",), "malformed broker message"),
                ([h], ("a",), "guest closed the broker channel before `done`"),
                ([h, b'{"op":"done"}'], ("a",), "done after 0 of 1 job steps"),
                ([h, self._res("a"), self._res("a")], ("a",), "more results than job steps"),
                ([h, self._res("b"), self._res("a")], ("a", "b"), "result for 'b' but the next job step is 'a'"),
                ([h, self._res("zzz")], ("a",), "result for 'zzz' but the next job step is 'a'"),
                ([h, self._res("a", rc=True)], ("a",), "malformed result"),
                ([h, self._res("a", rc=10**9)], ("a",), "malformed result")):
            self.assertEqual(self._broker(lines, steps).violation, why, lines[-1][:40])

    def test_U_total_output_is_capped(self) -> None:
        big = __import__("base64").b64encode(b"A" * 4096).decode()
        b = self._broker([self.HELLO] + [self._res(f"s{i}", out=big) for i in range(4)],
                         steps=[f"s{i}" for i in range(4)], max_total=10000)
        self.assertEqual(b.violation, "guest output exceeds the per-run limit")
        self.assertEqual(len(b.results), 2)

    def test_U_a_foreign_same_user_peer_cannot_feed_the_broker(self) -> None:
        b = self._broker([self.HELLO, self._res("a", out="Rk9SR0VE"), b'{"op":"done"}'], peer_ok=False)
        self.assertEqual(b.violation, "too many foreign connections to the broker socket")
        self.assertIsNone(b.hello)
        self.assertEqual(b.results, [])

    def test_U_results_are_sealed_on_arrival(self) -> None:
        b = self._broker([self.HELLO, self._res("a", rc=3, out="aGk="), b'{"op":"done"}'])
        self.assertIsNone(b.violation)
        self.assertEqual((b.results[0].rc, b.results[0].stdout), (3, b"hi"))
        self.assertEqual([json.loads(l)["kind"] for l in b.evidence.read_text().splitlines()], ["hello", "result", "done"])

    def test_U_job_validation(self) -> None:
        from noxx.vm import supervisor as SV
        for files in ({"/etc/passwd": (0o644, b"")}, {"../x": (0o644, b"")}, {"a/../../x": (0o644, b"")},
                      {"job.json": (0o644, b"{}")}, {"./job.json": (0o644, b"")}, {"a//b": (0o644, b"")},
                      {"x": (0o4755, b"")}, {"x": (0o020644, b"")}):
            with self.assertRaises(VmError, msg=files):
                _input_disk(GuestJob(files, [GuestStep("s", ["true"])]))
        for steps in ([], [GuestStep("a", ["true"]), GuestStep("a", ["true"])], [GuestStep("bad name", ["true"])]):
            with self.assertRaises(VmError):
                _input_disk(GuestJob({}, steps))
        old = SV.MAX_INPUT_BYTES
        SV.MAX_INPUT_BYTES = 10
        try:
            with self.assertRaises(VmError):
                _input_disk(GuestJob({"x": (0o644, b"x" * 11)}, [GuestStep("s", ["true"])]))
        finally:
            SV.MAX_INPUT_BYTES = old

    def test_U_unpinned_artifacts_are_refused(self) -> None:
        if _SUP is None:
            self.skipTest(_WHY)
        for key in ("kernel_sha256", "initramfs_sha256", "launcher_sha256"):
            pins = {**_SUP.pins, key: "0" * 64}
            with self.assertRaises(VmBackendUnavailable, msg=key):
                VmSupervisor(_SUP.vm_dir, pins=pins).check_available()

    def test_U_provenance_key_names_are_pinned_and_sanitised(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import vm_fetch_alpine as F
        for bad in (".SIGN.RSA.../../x.rsa.pub", ".SIGN.RSA.evil@example.org-1.rsa.pub", ".SIGN.RSA.", "x"):
            with self.assertRaises(F.ProvenanceError):
                F.key_name(bad)
        self.assertEqual(F.key_name(".SIGN.RSA.alpine-devel@lists.alpinelinux.org-616ae350.rsa.pub"),
                         "alpine-devel@lists.alpinelinux.org-616ae350.rsa.pub")


if __name__ == "__main__":
    unittest.main()
