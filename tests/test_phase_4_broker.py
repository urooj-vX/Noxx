"""Phase 4 (development only): mock LLM broker, admission control, mock end-to-end pipeline.

[U] tests drive LlmBroker / Admission directly (MOCKED boundary: the test process plays the launcher peer
or the lease holder). [B] tests boot REAL disposable guests and are skipped, with the reason, only when the
VM backend is not provisioned. The full real-VM matrix is scripts/phase4_acceptance.py.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from noxx.vm import (AdmissionPolicy, GuestJob, GuestStep, MockLlmService, MockModel, VmBackendUnavailable,  # noqa: E402
                     VmCapacityError, VmError, VmSupervisor)
from noxx.vm.admission import Admission  # noqa: E402
from noxx.vm.llm_broker import LlmBroker  # noqa: E402
from noxx.vm.supervisor import _input_disk  # noqa: E402

try:
    _SUP = VmSupervisor()
    _SUP.check_available()
    _WHY = ""
except VmBackendUnavailable as e:
    _SUP, _WHY = None, str(e)

TOKEN = "ab" * 16


def _req(seq: int = 1, **kw) -> dict:
    r = {"v": 1, "type": "complete", "run": TOKEN, "seq": seq, "model": "noxx-mock-1", "max_tokens": 8,
         "messages": [{"role": "user", "content": "hi"}]}
    r.update(kw)
    return r


class LlmBrokerUnitTests(unittest.TestCase):
    """[U] mocked peer: the test process is registered as the launcher."""

    def _session(self, frames: list, model: MockModel | None = None, peer_ok: bool = True) -> tuple[LlmBroker, list]:
        d = tempfile.mkdtemp(prefix="nl-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        b = LlmBroker(Path(d) / "l.sock", Path(d) / "ev", TOKEN, model or MockModel([], default='{"action":"decline"}'))
        b.expect_peer(os.getpid() if peer_ok else os.getpid() + 99999)
        replies: list = []
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(str(Path(d) / "l.sock"))
        buf = b""
        try:
            for f in frames:
                c.sendall((f if isinstance(f, bytes) else json.dumps(f).encode()) + b"\n")
                while b"\n" not in buf:
                    chunk = c.recv(1 << 16)
                    if not chunk:
                        raise ConnectionError
                    buf += chunk
                line, buf = buf.split(b"\n", 1)
                replies.append(json.loads(line))
                if replies[-1]["type"] == "error":
                    break
        except (ConnectionError, OSError, socket.timeout):
            replies.append("EOF")
        c.close()
        b.finished.wait(2)
        b.close()
        return b, replies

    def test_U_valid_exchange_and_strict_sequencing(self) -> None:
        b, r = self._session([_req(1), _req(2)], MockModel([("hi", '{"action":"decline"}')]))
        self.assertEqual([x["type"] for x in r], ["completion", "completion"])
        self.assertEqual([x["seq"] for x in r], [1, 2])
        self.assertIsNone(b.violation)
        self.assertEqual(len(b.sealed), 2)

    def test_U_rejections(self) -> None:
        cases = [
            ([_req(1), _req(1)], "replay_or_reorder"), ([_req(3)], "replay_or_reorder"),
            ([_req(1, run="cd" * 16)], "wrong_run"), ([_req(1, type="exec")], "unknown_type"),
            ([{"v": 1, "type": "exec", "argv": ["sh"]}], "unknown_type"), ([_req(1, extra=1)], "schema"),
            ([{k: v for k, v in _req(1).items() if k != "model"}], "schema"), ([_req(1, v=2)], "version"),
            ([_req(1, v=True)], "version"), ([{**_req(1), "seq": True}], "replay_or_reorder"),
            ([_req(1, model="gpt-x")], "schema"), ([_req(1, max_tokens=10**6)], "schema"),
            ([_req(1, messages=[{"role": "tool", "content": "x"}])], "schema"),
            ([_req(1, messages=[{"role": "user", "content": {"nested": {"deep": 1}}}])], "schema"),
            ([b"{not json"], "malformed_json"), ([b"[" * 60000], "malformed_json"),
            ([b"[[[[[[[[[1]]]]]]]]]"], "schema"),
            ([b'{"pad":"' + b"A" * (130 * 1024) + b'"}'], "request_too_large"),
        ]
        for frames, code in cases:
            b, r = self._session(frames)
            self.assertEqual(b.violation, code, frames[-1] if isinstance(frames[-1], dict) else frames[-1][:30])
            self.assertTrue(r[-1] == "EOF" or r[-1].get("type") == "error")

    def test_U_quotas_and_response_cap(self) -> None:
        b, r = self._session([_req(i) for i in range(1, 20)])
        self.assertEqual((b.violation, len([x for x in r if x != "EOF" and x["type"] == "completion"])), ("quota_exceeded", 16))
        b, r = self._session([_req(1)], MockModel([("hi", "x" * (70 * 1024))]))
        self.assertEqual(b.violation, "response_too_large")
        self.assertNotIn("completion", [x if x == "EOF" else x["type"] for x in r])

    def test_U_foreign_peer_is_never_served(self) -> None:
        b, r = self._session([_req(1)], peer_ok=False)
        self.assertEqual(r, ["EOF"])
        self.assertEqual(b.requests, 0)

    def test_U_crash_fails_closed(self) -> None:
        d = tempfile.mkdtemp(prefix="nl-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        b = LlmBroker(Path(d) / "l.sock", Path(d) / "ev", TOKEN, MockModel([]))
        b.expect_peer(os.getpid())
        c = socket.socket(socket.AF_UNIX)
        c.connect(str(Path(d) / "l.sock"))
        self.assertTrue(b.connected.wait(5))
        b.crash()
        c.settimeout(5)
        try:
            c.sendall(json.dumps(_req(1)).encode() + b"\n")
            got = c.recv(100)
        except OSError:
            got = b""
        self.assertEqual(got, b"")
        self.assertEqual(b.violation, "llm broker stopped during the run")

    def test_U_llm_token_reaches_only_flagged_unprivileged_steps(self) -> None:
        import io
        import tarfile
        disk = _input_disk(GuestJob({}, [GuestStep("a", ["true"]), GuestStep("b", ["true"], llm=True)]), TOKEN)
        with tarfile.open(fileobj=io.BytesIO(disk)) as tf:
            spec = json.load(tf.extractfile("job.json"))  # type: ignore[arg-type]
        self.assertNotIn("NOXX_LLM_TOKEN", spec["steps"][0]["env"])
        self.assertEqual(spec["steps"][1]["env"]["NOXX_LLM_TOKEN"], TOKEN)
        for bad in (GuestStep("r", ["true"], llm=True, user="root"), GuestStep("e", ["true"], env={"NOXX_LLM_TOKEN": "x"})):
            with self.assertRaises(VmError):
                _input_disk(GuestJob({}, [bad]), TOKEN)
        with self.assertRaises(VmError):
            _input_disk(GuestJob({}, [GuestStep("b", ["true"], llm=True)]), None)


class AdmissionUnitTests(unittest.TestCase):
    """[U] real flock semantics across real processes; no VM involved."""

    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp(prefix="na-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.d, True)

    def _holder(self, slot: int, payload: bytes) -> subprocess.Popen:
        (self.d / "slots").mkdir(exist_ok=True)
        p = subprocess.Popen([sys.executable, "-I", "-c",
                              "import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
                              "fcntl.flock(fd, fcntl.LOCK_EX)\nos.ftruncate(fd, 0)\nos.pwrite(fd, sys.argv[2].encode(), 0)\n"
                              "print('held', flush=True)\ntime.sleep(60)", str(self.d / "slots" / f"slot-{slot}"),
                              payload.decode()], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        p.stdout.readline()  # type: ignore[union-attr]
        return p

    def test_U_limit_and_budgets(self) -> None:
        a = Admission(self.d, AdmissionPolicy(max_vms=2, max_total_cpus=4, max_total_memory_mib=2048))
        s1 = a.acquire(run_id="1", cpus=2, memory_mib=1024)
        with self.assertRaises(VmCapacityError):
            a.acquire(run_id="x", cpus=3, memory_mib=256)  # CPU budget
        with self.assertRaises(VmCapacityError):
            a.acquire(run_id="x", cpus=1, memory_mib=1025)  # memory budget
        s2 = a.acquire(run_id="2", cpus=2, memory_mib=1024)
        with self.assertRaises(VmCapacityError):
            a.acquire(run_id="3", cpus=1, memory_mib=1)  # slot count
        self.assertEqual(len(a.snapshot()), 2)
        s1.release()
        s2.release()
        self.assertEqual(a.snapshot(), [])

    def test_U_stale_metadata_ignored_live_holder_respected_and_never_signalled(self) -> None:
        (self.d / "slots").mkdir()
        (self.d / "slots" / "slot-0").write_text('{"cpus": 4, "memory_mib": 4096, "owner": 1}')
        a = Admission(self.d)
        a.acquire(run_id="x", cpus=1, memory_mib=256).release()
        p = self._holder(0, b'{"cpus": 1, "memory_mib": 256}')
        with self.assertRaises(VmCapacityError):
            a.acquire(run_id="y", cpus=1, memory_mib=256)
        self.assertIsNone(p.poll())
        p.kill()
        p.wait()
        a.acquire(run_id="z", cpus=1, memory_mib=256).release()  # crash-safe release by the kernel

    def test_U_unreadable_accounting_fails_closed_and_lowered_limits_still_count_old_holders(self) -> None:
        self._holder(1, b"garbage")
        with self.assertRaisesRegex(VmCapacityError, "unreadable"):
            Admission(self.d, AdmissionPolicy(max_vms=2)).acquire(run_id="x", cpus=1, memory_mib=1)
        # regression: the free slot-0 locked during that scan must not leak (it stays acquirable)
        import fcntl
        fd = os.open(self.d / "slots" / "slot-0", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        d2 = Path(tempfile.mkdtemp(prefix="na-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, d2, True)
        self.d = d2
        self._holder(3, b'{"cpus": 1, "memory_mib": 256}')
        with self.assertRaises(VmCapacityError):
            Admission(d2, AdmissionPolicy(max_vms=1)).acquire(run_id="x", cpus=1, memory_mib=1)

    def test_U_policy_bounds(self) -> None:
        for kw in ({"max_vms": 0}, {"max_vms": 5}, {"max_vms": 1.0}, {"max_total_cpus": 0},
                   {"max_total_memory_mib": 10**6}):
            with self.assertRaises(VmCapacityError):
                AdmissionPolicy(**kw)


@unittest.skipIf(_SUP is None, f"VM backend not provisioned: {_WHY}")
class RealGuestPhase4Tests(unittest.TestCase):
    def test_B_end_to_end_fixable_and_fabricated_success(self) -> None:
        import phase4_acceptance as A  # noqa: PLC0415 -- reuse the synthetic repository and mock rules
        from noxx.vm.mock_pipeline import Issue, MockPipeline
        out = Path(tempfile.mkdtemp(prefix="p4e-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, out, True)
        repo, base = A.make_repo(out / "repo")
        svc = MockLlmService(MockModel([(m, json.dumps(r)) for m, r in A.RULES]))
        pipe = MockPipeline(repo, VmSupervisor(), svc, out / "outcomes.jsonl")
        r1 = pipe.run_issue(Issue(1, "add", "x", "tests/test_issue_1.py"), base)
        r4 = pipe.run_issue(Issue(4, "sub", "x", "tests/test_issue_4.py"), base)
        self.assertEqual(r1.outcome, "FIXED_VERIFIED")
        self.assertEqual(r4.outcome, "VERIFICATION_FAILED")
        self.assertTrue(next(t for t in r4.transitions if t["stage"] == "repair_proposal")["claims_ignored"]["verified"])
        self.assertEqual(os.listdir(_SUP.runs), [])  # type: ignore[union-attr]

    def test_B_guest_replay_is_rejected_and_fails_closed(self) -> None:
        import phase4_acceptance as A  # noqa: PLC0415
        outcome, _rec, _svc = A.attack_run("replay")
        self.assertIn("replay_or_reorder", outcome)

    def test_B_simultaneous_launches_never_exceed_the_limit(self) -> None:
        res: list[str] = []
        barrier = threading.Barrier(2)
        def one() -> None:
            barrier.wait()
            try:
                VmSupervisor().run(GuestJob({}, [GuestStep("s", ["sleep", "2"])]))
                res.append("ok")
            except VmCapacityError:
                res.append("capacity")
        ts = [threading.Thread(target=one) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(res), ["capacity", "ok"])
        self.assertEqual(_SUP.admission.snapshot(), [])  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
