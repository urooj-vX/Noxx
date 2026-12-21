"""Phase 8.2: the night-shift driver against REAL Omega, on a machine without the VM backend.

[O] REAL `omega serve` (SQLite store) and the real stage runner subprocesses it spawns; NO VM (the run's VM
    directory is empty), NO provider, NO network. This is the situation of a CI runner. The test checks that
    the driver dispatches through Omega exactly once, that the missing VM backend surfaces truthfully as a
    stage failure (never a mock fallback), that a restarted driver does not dispatch the issue again, and that
    the morning report and logs say what happened. Skipped with the reason when node or the built Omega
    project is missing.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx.vm import night_shift as ns  # noqa: E402

NODE = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")


def _omega_missing() -> str | None:
    if NODE is None:
        return "node not found"
    if not (ROOT / "omega" / "node_modules" / ".bin" / "omega").exists():
        return "omega/node_modules not installed"
    if not (ROOT / "omega" / "dist" / "workflow.js").is_file():
        return "omega/dist not built"
    return None


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p82o-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)
        self.repo, self.base = make_repo(self.tmp / "w")
        (self.tmp / "h").mkdir()
        (self.tmp / "h" / "repro.py").write_text((self.repo / ISSUE.reproducer).read_text())
        self.novm = self.tmp / "novm"
        self.novm.mkdir()
        env = mock.patch.dict(os.environ, {"NOXX_VM_DIR": str(self.novm)})
        env.start()
        self.addCleanup(env.stop)
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in handlers.items()])

    def plan(self, **kw) -> Path:
        p = {"v": 1, "queue_id": "p82-real-omega", "fixture": True,
             "repo": {"local_fixture": str(self.repo), "commit": self.base},
             "issues": [{"number": 7, "reproducer": "tests/test_noxx_issue_7.py", "tests": list(ISSUE.tests),
                         "harness_files": {"tests/test_noxx_issue_7.py": "h/repro.py"},
                         "fixture_issue": {"title": ISSUE.title, "body": ISSUE.body}}],
             "provider": {"mode": "disabled"}, "stage_timeout_ms": 120_000, "max_queue_seconds": 300}
        p.update(kw)
        f = self.tmp / "plan.json"
        f.write_text(json.dumps(p))
        return f

    def run_driver(self, state: Path) -> int:
        return ns.cmd_run(Namespace(plan=str(self.plan()), state_dir=str(state), python=sys.executable))


class DriverGuardTests(Tmp):
    """[U] the driver refuses unsafe state directories and a second concurrent driver, before any work."""

    def test_U_state_dir_must_be_owner_only(self):
        state = self.tmp / "st"
        state.mkdir(mode=0o755)
        state.chmod(0o755)
        self.assertEqual(self.run_driver(state), 2)
        self.assertFalse((state / "events.jsonl").exists())

    def test_U_second_driver_on_the_same_state_is_refused(self):
        state = self.tmp / "st"
        state.mkdir(mode=0o700)
        fd = os.open(state / "driver.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.run_driver(state), 3)
        self.assertFalse((state / "queue.json").exists())


@unittest.skipIf(_omega_missing() is not None, _omega_missing() or "")
class RealOmegaWithoutVmTests(Tmp):
    """[O] real Omega + real stage runner subprocesses, no VM backend."""

    def events(self, state: Path) -> list[dict]:
        return [json.loads(x) for x in (state / "events.jsonl").read_text().splitlines() if x.strip()]

    def test_O_missing_vm_backend_fails_truthfully_and_is_not_redispatched(self):
        state = self.tmp / "st"
        # a cancel left over from an earlier run must not cancel this one
        state.mkdir(mode=0o700)
        from noxx.vm.night_watch import request_cancel
        request_cancel(state, "operator", "left over")
        self.assertEqual(self.run_driver(state), 0)
        ev = self.events(state)
        names = [e["event"] for e in ev]
        self.assertIn("cancel_request_archived_at_start", names)
        self.assertEqual(names.count("omega_run_started"), 1)
        started = next(e for e in ev if e["event"] == "omega_run_started")
        fin = next(e for e in ev if e["event"] == "omega_run_finished")
        self.assertEqual(fin["status"], "failed")
        self.assertIn(("triage", "failed"), [tuple(s) for s in fin["steps"]])
        failed = next(e for e in ev if e["event"] == "issue_failed_before_outcome")
        self.assertIn("vm_start_failed", failed["reason"])
        done = ev[-1]
        self.assertEqual((done["event"], done["results"]), ("driver_finished", {"7": "failed"}))
        self.assertFalse(done["cancelled"])
        md = (state / "morning-report.md").read_text()
        self.assertIn("Stopped before an outcome", md)
        self.assertIn("real model inference **NO**", md)
        log = (state / "night-shift.log").read_text() + (state / "events.jsonl").read_text()
        for leak in (str(state), str(state.resolve())):            # the state dir is redacted to $STATE
            self.assertNotIn(leak, md)
            self.assertNotIn(leak, log)
        self.assertIn("$STATE/morning-report.md", log)
        rep = json.loads((state / "morning-report.json").read_text())
        self.assertEqual(rep["issues"][0]["summary"]["outcome"], "IN_PROGRESS")
        self.assertEqual(rep["issues"][0]["dispatches"][0]["omega_run_id"], started["omega_run_id"])
        self.assertFalse((state / "issues" / "7" / "report.json").exists())   # no outcome was invented

        # restart: the issue's Omega run already finished, so the driver must not dispatch it again
        self.assertEqual(self.run_driver(state), 0)
        ev2 = self.events(state)[len(ev):]
        self.assertTrue(next(e for e in ev2 if e["event"] == "driver_started")["resumed"])
        self.assertNotIn("omega_run_started", [e["event"] for e in ev2])
        self.assertEqual(len(json.loads((state / "morning-report.json").read_text())["issues"][0]["dispatches"]), 1)
        self.assertEqual(json.loads((state / "morning-report.json").read_text())["driver_restarts"], 1)

        # the status and report commands read the same durable state
        self.assertEqual(ns.main(["report", "--state-dir", str(state)]), 0)
        self.assertEqual(ns.main(["status", "--state-dir", str(state)]), 0)
        # Omega was stopped at the end of both runs
        pids = [e["pid"] for e in self.events(state) if e["event"] == "omega_started"]
        self.assertEqual(len(pids), 2)
        self.assertEqual([e["pid"] for e in self.events(state) if e["event"] == "omega_stopped"], pids)
        self.assertFalse((state / "omega" / "serve.pid.json").exists())
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
