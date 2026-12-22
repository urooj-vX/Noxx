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


class ProviderPacingTests(unittest.TestCase):
    """Phase 12: real providers can be paced below a free tier's per-minute limits; Gemini is paced by default."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="p12-")
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        (self.tmp / "harness").mkdir()

    def gemini_plan(self, **provider):
        p = {"v": 1, "queue_id": "pacing", "repo": {"github": "owner/name", "commit": "a" * 40},
             "watch": {"label": "noxx", "poll_seconds": 300, "duration_seconds": 21600,
                       "harness_dir": str(self.tmp / "harness")},
             "provider": {"mode": "gemini", "model": "gemini-helium", "key_file": "~/k", "quota_file": "~/q",
                          "free_tier_no_billing_confirmed": True, **provider},
             "budget": {"max_requests": 18}, "max_queue_seconds": 23400}
        f = self.tmp / "plan.json"
        f.write_text(json.dumps(p))
        return ns.load_plan(f)

    def test_U_min_interval_is_bounded_and_only_for_real_providers(self):
        self.assertEqual(self.gemini_plan(min_interval_seconds=30)["provider"]["min_interval_seconds"], 30)
        self.assertNotIn("min_interval_seconds", self.gemini_plan()["provider"])
        for bad in (0, 3.2, 11.9, 121, float("nan"), float("inf"), "20", True):
            with self.assertRaises(ns.PlanError, msg=bad):
                self.gemini_plan(min_interval_seconds=bad)
        timing = PlanTimingBoundsTests("test_U_the_shipped_values_and_a_six_hour_run_are_accepted")
        timing.setUp()
        try:
            with self.assertRaisesRegex(ns.PlanError, "real provider only"):
                timing.load(provider={"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free",
                                      "min_interval_seconds": 30})
        finally:
            timing.doCleanups()

    def test_U_the_stage_paces_gemini_at_three_requests_a_minute_unless_the_plan_says_otherwise(self):
        from unittest import mock
        from noxx.vm import provider_broker as pb
        from noxx.vm import stage_cli as sc
        store = mock.Mock()
        base = {"budget": {"max_requests": 18}, "repair_seconds": 1200}
        gem = {"mode": "gemini", "model": "gemini-helium", "key_file": "/k", "quota_file": "/q",
               "free_tier_no_billing_confirmed": True}
        orr = {"mode": "openrouter", "model": "prime-intellect/intellect-4:free", "key_file": "/k", "quota_file": "/q"}
        with mock.patch.object(pb.ProviderService, "real", return_value=mock.Mock()) as real:
            sc._provider({**base, "provider": gem}, store)
            sc._provider({**base, "provider": {**gem, "min_interval_seconds": 45}}, store)
            sc._provider({**base, "provider": orr}, store)
        self.assertEqual([c.args[1].min_interval for c in real.call_args_list], [20.0, 45.0, pb.Budget.min_interval])
        self.assertEqual([c.args[1].max_requests for c in real.call_args_list], [18, 18, 18])


class GeminiKeyFormatTests(unittest.TestCase):
    """Phase 12: Gemini accepts the classic API key and the newer two-letter-prefix auth key, nothing else."""

    def test_U_both_google_key_formats_are_accepted_and_header_breaking_content_is_refused(self):
        import re
        from noxx.vm import provider_broker as pb
        pat = pb.gemini_free("gemini-helium", None).key_pattern
        for good in ("AIza" + "A" * 35, "AQ." + "Ab0_-" * 10, "Xy." + "z" * 30, "AQ." + "a" * 200):
            self.assertTrue(re.fullmatch(pat, good), good[:8])
        for bad in ("AIza" + "A" * 34, "AQ." + "a" * 29, "AQ." + "a" * 201, "AQA." + "a" * 40, "A." + "a" * 40,
                    "AQ." + "a" * 40 + "\r\nX-Evil: 1", "AQ." + "a" * 40 + " ", "AQ.." + "a" * 40,
                    "AQ." + "a" * 20 + "." + "a" * 20, "sk-or-v1-" + "0" * 64, "AQ." + "a" * 40 + "\n"):
            self.assertIsNone(re.fullmatch(pat, bad), repr(bad[:12]))
        self.assertEqual(pb.openrouter_free("x/y:free", None).key_pattern, r"^sk-or-v1-[0-9a-f]{64}$")
