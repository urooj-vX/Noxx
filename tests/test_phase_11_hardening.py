"""Phase 11: bounds on the plan's timing fields, and only plain path segments in Omega API URLs."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from noxx.vm import night_shift as ns
from tests._phase6_fixture import make_repo


class PlanTimingBoundsTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="p11-")
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.repo, self.base = make_repo(self.tmp / "w")
        hdir = self.tmp / "harness"
        hdir.mkdir()
        self.hdir = hdir

    def load(self, **kw):
        p = {"v": 1, "queue_id": "ns-bounds", "fixture": True,
             "repo": {"local_fixture": str(self.repo), "commit": self.base},
             "watch": {"label": "noxx", "poll_seconds": 60, "duration_seconds": 600, "harness_dir": str(self.hdir),
                       "fixture_feed": str(self.tmp / "feed.json")},
             "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free"}, **kw}
        f = self.tmp / "plan.json"
        f.write_text(json.dumps(p))   # json writes inf and nan as Infinity and NaN, which json.loads accepts
        return ns.load_plan(f)

    def test_U_out_of_range_or_non_numeric_timing_fields_are_refused(self):
        for bad in ({"max_queue_seconds": float("inf")}, {"max_queue_seconds": float("nan")},
                    {"max_queue_seconds": -1}, {"max_queue_seconds": 10 ** 9}, {"max_queue_seconds": "21600"},
                    {"max_queue_seconds": True}, {"stage_timeout_ms": 0}, {"repair_timeout_ms": 10 ** 12},
                    {"repair_seconds": 1}, {"max_repair_attempts": 0}, {"max_repair_attempts": 100}):
            with self.assertRaises(ns.PlanError, msg=bad):
                self.load(**bad)

    def test_U_the_shipped_values_and_a_six_hour_run_are_accepted(self):
        plan = self.load(max_queue_seconds=6 * 3600 + 1800, stage_timeout_ms=900_000, repair_timeout_ms=1_800_000,
                         repair_seconds=1200, max_repair_attempts=1)
        self.assertEqual(plan["max_queue_seconds"], 6 * 3600 + 1800)


class PlanPatternTests(unittest.TestCase):
    def test_U_commit_and_repository_patterns_do_not_accept_a_trailing_newline(self):
        self.assertIsNone(ns._HEX40.match("a" * 40 + "\n"))
        self.assertIsNone(ns._GH_REPO.match("owner/name\n"))
        self.assertIsNotNone(ns._HEX40.match("a" * 40))
        self.assertIsNotNone(ns._GH_REPO.match("rbarrois/python-semanticversion"))


class OmegaApiPathTests(unittest.TestCase):
    def test_U_only_plain_path_segments_reach_the_omega_url(self):
        omega = object.__new__(ns.Omega)   # the check runs before any connection or token read
        for bad in ("/runs/../admin", "/runs/a/../../x", "runs/x", "/runs/x y", "/runs/%2e%2e/x", "//evil",
                    "/runs/x#frag", "/runs/" + "a" * 300):
            with self.assertRaises(RuntimeError, msg=bad):
                omega.api("GET", bad)

    def test_U_the_paths_the_driver_uses_pass_the_check(self):
        for ok in ("/entries", "/threads", "/runs/workflow_run_9bcf407c-e9a9-415d-ab32-5b1a92fbe644",
                   "/threads/ns-x-issue-7/runs", "/runs/r1/cancel", "/runs/r1/cancel?wait=true", "/runs/r1/continue"):
            self.assertTrue(ns._API_PATH.fullmatch(ok) and ".." not in ok, ok)


if __name__ == "__main__":
    unittest.main()
