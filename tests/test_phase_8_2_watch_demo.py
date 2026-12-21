"""Phase 8.2: the watch-mode demonstration script end to end, on a machine without the VM backend.

[O] scripts/phase8_watch_fixture_demo.py with --kill-at idle: the REAL driver in watch mode, REAL `omega serve`,
a real SIGKILL of the driver's process group while idle, and a real restart. FIXTURE feed (not GitHub), no
provider, and an EMPTY VM directory, so issue 7's VM stage fails truthfully instead of booting a VM. About 70 s.
Skipped when node or the built Omega project is missing.
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

NODE = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
READY = NODE is not None and (ROOT / "omega" / "dist" / "workflow.js").is_file() and \
    (ROOT / "omega" / "node_modules" / ".bin" / "omega").exists()


@unittest.skipUnless(READY, "node or the built Omega project is missing")
class WatchDemoTests(unittest.TestCase):
    def test_O_watch_demo_survives_a_kill_while_idle_and_reports_truthfully(self):
        import phase8_watch_fixture_demo as demo
        with tempfile.TemporaryDirectory(prefix="p82wd-") as d:
            tmp = Path(d)
            (tmp / "novm").mkdir()
            out = tmp / "out"
            env = dict(demo.ENV, NOXX_VM_DIR=str(tmp / "novm"))
            buf = io.StringIO()
            with mock.patch.object(demo, "ENV", env), \
                    mock.patch.object(demo, "CMD", [sys.executable, *demo.CMD[1:]]), \
                    mock.patch.object(sys, "argv", ["demo", "--out", str(out), "--duration", "60", "--poll", "2",
                                                    "--kill-at", "idle"]), contextlib.redirect_stdout(buf):
                rc = demo.main()
            self.assertEqual(rc, 0)
            ev = json.loads((out / "evidence.json").read_text())
            notes = [n["what"] for n in ev["notes"]]
            self.assertIn("driver_sigkilled", notes)
            self.assertIn("driver_restarted", notes)
            self.assertEqual(ev["queued"], [7])                       # queued exactly once, across the kill
            counts = ev["event_counts"]
            self.assertEqual(counts["driver_started"], 2)
            self.assertGreaterEqual(counts["watch_poll"], 5)
            self.assertEqual(counts.get("omega_run_started", 0), 1)    # dispatched once, never again
            w = ev["morning_report"]["watch"]
            self.assertEqual(w["finished_reason"], "duration_reached")
            self.assertGreaterEqual(w["idle_periods_cut_by_crash"], 1)  # the SIGKILL cut an idle period
            self.assertIn("pull request", w["not_eligible"]["90"])
            self.assertIn("harness", w["not_eligible"]["91"])
            issue = ev["morning_report"]["issues"][0]
            self.assertEqual(issue["issue"], 7)
            self.assertFalse(issue["summary"]["real_inference"])
            self.assertNotEqual(issue["summary"]["product_outcome"], "reproduced and fixed")   # no VM: no fix claimed
            md = (out / "state" / "morning-report.md").read_text()
            state = out / "state"
            for leak in (str(Path.home()), str(state), str(state.resolve())):   # home -> ~, state -> $STATE
                self.assertNotIn(leak, md)
                self.assertNotIn(leak, (state / "night-shift.log").read_text())


if __name__ == "__main__":
    unittest.main()
