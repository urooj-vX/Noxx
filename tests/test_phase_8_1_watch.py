"""Phase 8.1: watch mode of `noxx night-shift run`, and the real-server hardening of the candidate Sonar gate.

[U] in-process: a fake clock, a fake GitHub listing and a fake Omega (the real dispatch code path, drive_issue,
    runs against it). No VM, no network.
[S] needs a real local SonarQube server: set NOXX_TEST_SONAR_URL and NOXX_TEST_SONAR_TOKEN_FILE, otherwise skipped.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx.git_ops import build_candidate_commit  # noqa: E402
from noxx.models import SonarResult  # noqa: E402
from noxx.vm import night_shift as ns  # noqa: E402
from noxx.vm import night_watch as nw  # noqa: E402
from noxx.vm import sonar_gate as sg  # noqa: E402
from noxx.vm.run_store import RunStore, StoreCorrupt  # noqa: E402


class FakeOmega:
    def __init__(self, status="failed"):
        self.calls, self.status, self.n = [], status, 0

    def api(self, method, path, body=None, headers=None, timeout=60):
        self.calls.append((method, path, (headers or {}).get("Idempotency-Key")))
        if path.endswith("/runs") and method == "POST":
            self.n += 1
            return 202, {"id": f"workflow_run_{self.n}"}
        if path.endswith("/cancel"):
            self.status = "cancelled"
        return 200, {}

    def run_status(self, run_id):
        return self.status, {"steps": []}


class Clock:
    """Fake time that starts at the real time (drive_issue compares against wall-clock deadlines)."""
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.001)


def item(n, label="noxx", **kw):
    return {"number": n, "title": f"issue {n}", "body": f"body {n}", "state": "open", "labels": [{"name": label}], **kw}


class Lister:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, repo, label, etag):
        self.calls.append(etag)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return dict(r)


def ok(items, **h):
    return {"status": 200, "headers": {"etag": '"e1"', "x-ratelimit-remaining": "4000", **h}, "items": items}


class WatchBase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="p81-")
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.repo, self.base = make_repo(self.tmp / "w")
        self.hdir = self.tmp / "harness"
        self.hdir.mkdir()
        (self.hdir / "repro.py").write_text("raise SystemExit(1)\n")
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.log = ns.EventLog(self.state)

    def harness(self, n):
        (self.hdir / f"{n}.json").write_text(json.dumps({
            "reproducer": f"tests/test_noxx_issue_{n}.py", "tests": ["python3", "-m", "unittest"],
            "harness_files": {f"tests/test_noxx_issue_{n}.py": "repro.py"}}))

    def plan(self, **kw):
        p = {"v": 1, "queue_id": "ns-watch-test", "fixture": True,
             "repo": {"local_fixture": str(self.repo), "commit": self.base},
             "watch": {"label": "noxx", "poll_seconds": 60, "duration_seconds": 600, "harness_dir": str(self.hdir),
                       "fixture_feed": str(self.tmp / "feed.json")},
             "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free"},
             "budget": {"max_requests": 10}}
        for k, v in kw.items():
            if isinstance(v, dict) and isinstance(p.get(k), dict):
                p[k] = {**p[k], **v}
            else:
                p[k] = v
        f = self.tmp / "plan.json"
        f.write_text(json.dumps(p))
        return ns.load_plan(f)

    def watch(self, plan, lister, clock, omega=None, stop=lambda: False, resumed=False):
        return nw.run_watch(plan, "p" * 64, self.state, self.log, omega or FakeOmega(), 1000, 1000, stop,
                            lister=lister, clock=clock, sleep=clock.sleep, resumed=resumed)

    def events(self):
        return [json.loads(x) for x in (self.state / "events.jsonl").read_text().splitlines()]


# ---- dedup and the persistent queue -------------------------------------------------------------------------------
class DedupAndRecoveryTests(WatchBase):
    def test_U_an_issue_is_queued_and_dispatched_once_across_polls_and_restarts(self):
        self.harness(5)
        plan = self.plan()
        om = FakeOmega()
        c = Clock()
        self.watch(plan, Lister(ok([item(5)])), c, om)                 # 10 polls see #5 every time
        segs = nw.segments(self.state)
        self.assertEqual([s["issue"] for s in segs], [5])
        posts = [x for x in om.calls if x[0] == "POST" and x[1].endswith("/runs")]
        self.assertEqual(len(posts), 1)
        self.assertGreaterEqual(sum(1 for e in self.events() if e["event"] == "watch_poll"), 9)
        om2 = FakeOmega()
        c2 = Clock()
        self.watch(plan, Lister(ok([item(5)])), c2, om2, resumed=True)  # restart: nothing new, no re-dispatch
        self.assertEqual(len(nw.segments(self.state)), 1)
        self.assertFalse([x for x in om2.calls if x[0] == "POST" and x[1].endswith("/runs")])
        self.assertEqual(sum(1 for e in self.events() if e["event"] == "issue_queued"), 1)

    def test_U_queue_segments_are_sealed_and_harness_is_snapshotted(self):
        self.harness(5)
        plan = self.plan()
        self.watch(plan, Lister(ok([item(5)])), Clock())
        seg = json.loads((self.state / "queue.d" / "5.json").read_text())
        self.assertTrue(all(str(self.state) in p for p in seg["entry"]["harness_files"].values()))
        (self.hdir / "repro.py").write_text("changed after queueing\n")       # cannot change the queued harness
        self.assertEqual(Path(next(iter(seg["entry"]["harness_files"].values()))).read_text(), "raise SystemExit(1)\n")
        seg["title"] = "tampered"
        (self.state / "queue.d" / "5.json").write_text(json.dumps(seg))
        with self.assertRaises(StoreCorrupt):
            nw.segments(self.state)

    def test_U_ineligible_issues_are_recorded_once_and_never_dispatched(self):
        self.harness(6)
        om = FakeOmega()
        feed = [item(1, pull_request={}), item(2), item(3, state="closed"), item(4, label="other"), item(6)]
        self.watch(self.plan(), Lister(ok(feed)), Clock(), om)
        ev = [e for e in self.events() if e["event"] == "issue_not_eligible"]
        self.assertEqual(sorted(e["issue"] for e in ev), [1, 2, 3, 4])            # logged once each, not per poll
        self.assertIn("reproducer harness", next(e["reason"] for e in ev if e["issue"] == 2))
        self.assertEqual([s["issue"] for s in nw.segments(self.state)], [6])

    def test_U_max_issues_bounds_the_queue(self):
        for n in (1, 2, 3):
            self.harness(n)
        self.watch(self.plan(watch={"max_issues": 2}), Lister(ok([item(1), item(2), item(3)])), Clock())
        self.assertEqual([s["issue"] for s in nw.segments(self.state)], [1, 2])


# ---- polling and rate limits ----------------------------------------------------------------------------------------
class PollingTests(WatchBase):
    def test_U_gh_output_parsing_treats_the_status_line_as_authoritative(self):
        r = nw.parse_gh_http("HTTP/2.0 304 Not Modified\r\nX-Ratelimit-Remaining: 4999\r\n\r\n", 1, "")
        self.assertEqual((r["status"], r["items"], r["headers"]["x-ratelimit-remaining"]), (304, None, "4999"))
        r = nw.parse_gh_http('HTTP/2.0 200 OK\nEtag: "x"\n\n[{"number": 1}]', 0, "")
        self.assertEqual((r["status"], r["items"]), (200, [{"number": 1}]))
        self.assertIsNone(nw.parse_gh_http("HTTP/2.0 200 OK\n\n{}", 0, "")["status"])   # not an array
        self.assertIsNone(nw.parse_gh_http("", 1, "gh: not logged in")["status"])

    def test_U_listing_is_a_read_only_conditional_get(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 1, "HTTP/2.0 304 Not Modified\n\n", "")
        nw.gh_list_labeled("o/r", "noxx", '"e1"', runner=run)
        argv = seen[0]
        self.assertEqual(argv[:6], ["gh", "api", "-i", "-X", "GET", "repos/o/r/issues"])
        self.assertIn("If-None-Match: \"e1\"", argv)
        self.assertNotIn("POST", argv)

    def test_U_etag_is_reused_and_polls_are_bounded_by_the_interval(self):
        lst = Lister(ok([]), {"status": 304, "headers": {"x-ratelimit-remaining": "4000"}})
        self.watch(self.plan(), lst, Clock())
        self.assertEqual(lst.calls[0], "")
        self.assertTrue(all(e == '"e1"' for e in lst.calls[1:]))
        self.assertLessEqual(len(lst.calls), 600 // 60 + 1)

    def test_U_retry_after_rate_limit_reset_and_reserve_delay_the_next_poll(self):
        c = Clock()
        t0 = c.t
        lst = Lister({"status": 403, "headers": {"retry-after": "300"}}, ok([]))
        self.watch(self.plan(watch={"duration_seconds": 350}), lst, c)
        polls = [e for e in self.events() if e["event"] in ("watch_poll", "watch_rate_limited")]
        self.assertEqual(polls[0]["event"], "watch_rate_limited")
        self.assertEqual(len(lst.calls), 2)                        # t0 and t0+300; never in between
        c2 = Clock()
        reset = int(c2.t) + 500
        lst2 = Lister({"status": 403, "headers": {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}})
        (self.state / "watch-cursor.json").unlink()
        st = self.tmp / "s2"
        st.mkdir(mode=0o700)
        self.state, self.log = st, ns.EventLog(st)
        self.watch(self.plan(watch={"duration_seconds": 400}), lst2, c2)
        self.assertEqual(len(lst2.calls), 1)                       # reset is beyond the deadline: no second poll
        st3 = self.tmp / "s3"
        st3.mkdir(mode=0o700)
        self.state, self.log = st3, ns.EventLog(st3)
        self.harness(5)
        lst3 = Lister(ok([item(5)], **{"x-ratelimit-remaining": "50", "x-ratelimit-reset": str(int(Clock().t) + 9999)}))
        self.watch(self.plan(watch={"rate_limit_reserve": 100}), lst3, Clock())
        self.assertEqual(nw.segments(st3), [])                     # within the reserve: nothing fetched or queued
        self.assertTrue(any(e["event"] == "watch_rate_limit_reserve" for e in self.events()))
        del t0

    def test_U_errors_back_off_exponentially_with_a_cap(self):
        lst = Lister({"status": None, "headers": {}, "items": None, "error": "network down"})
        self.watch(self.plan(watch={"duration_seconds": 4000}), lst, Clock())
        fails = [e for e in self.events() if e["event"] == "watch_poll_failed"]
        self.assertEqual([f["consecutive"] for f in fails][:3], [1, 2, 3])
        self.assertLessEqual(len(lst.calls), 6)                    # 60*2, *4, *8, *16, 1800 cap...

    def test_U_plan_validation_bounds_polling_and_requires_a_duration(self):
        for bad in ({"poll_seconds": 5}, {"duration_seconds": 10 ** 6}, {"label": "x;rm"}, {"max_issues": 0}):
            p = {"v": 1, "queue_id": "ns-x", "repo": {"github": "o/r", "commit": "a" * 40},
                 "watch": {"label": "noxx", "poll_seconds": 60, "duration_seconds": 600, "harness_dir": str(self.hdir),
                           **bad}, "provider": {"mode": "disabled"}}
            f = self.tmp / "bad.json"
            f.write_text(json.dumps(p))
            with self.assertRaises(ns.PlanError, msg=bad):
                ns.load_plan(f)
        p["watch"] = {"label": "noxx", "poll_seconds": 60, "harness_dir": str(self.hdir)}
        f.write_text(json.dumps(p))
        with self.assertRaises(ns.PlanError):
            ns.load_plan(f)
        p["watch"] = {"label": "noxx", "poll_seconds": 60, "duration_seconds": 600, "harness_dir": str(self.hdir),
                      "fixture_feed": "feed.json"}
        f.write_text(json.dumps(p))
        with self.assertRaises(ns.PlanError):                      # a fixture feed in a real (GitHub) plan
            ns.load_plan(f)


# ---- cancellation and the fixed duration ----------------------------------------------------------------------------
class DurationAndCancelTests(WatchBase):
    def test_U_the_deadline_is_fixed_at_first_start_and_never_extended(self):
        plan = self.plan()
        c = Clock()
        w1 = nw.open_watch(self.state, plan, "p" * 64, c.t)
        w2 = nw.open_watch(self.state, plan, "p" * 64, c.t + 5000)
        self.assertEqual(w1["deadline_at"], w2["deadline_at"])
        with self.assertRaises(ns.PlanError):
            nw.open_watch(self.state, plan, "q" * 64, c.t)
        c.t = w1["deadline_at"] - 30
        self.watch(plan, Lister(ok([])), c, resumed=True)
        self.assertGreaterEqual(c.t, w1["deadline_at"])
        self.assertLess(c.t, w1["deadline_at"] + 2)
        fin = [e for e in self.events() if e["event"] == "watch_finished"][-1]
        self.assertEqual(fin["reason"], "duration_reached")

    def test_U_cancel_request_stops_the_watch_and_the_in_flight_run(self):
        self.harness(5)
        plan = self.plan()
        om = FakeOmega(status="running")
        flag = {"n": 0}

        def stop():
            flag["n"] += 1
            return flag["n"] > 3                                  # becomes true while the run is in flight
        with mock.patch("noxx.vm.night_shift.time.sleep"):
            r = self.watch(plan, Lister(ok([item(5)])), Clock(), om, stop=stop)
        self.assertEqual(r["reason"], "cancelled")
        self.assertIn(("POST", "/runs/workflow_run_1/cancel", None), om.calls)
        nw.request_cancel(self.state, "op", "going home")
        self.assertIn("already pending", nw.request_cancel(self.state, "op", "again").get("note", ""))
        nw.consume_stale_cancel(self.state, self.log)             # a new start archives the old request
        self.assertFalse((self.state / "cancel.request").exists())


# ---- request budget across issues and restarts ---------------------------------------------------------------------
class BudgetTests(WatchBase):
    def test_U_queue_budget_caps_each_admitted_issue_and_survives_restarts(self):
        for n in (1, 2, 3):
            self.harness(n)
        plan = self.plan(budget={"max_requests": 10, "queue_max_requests": 15})
        self.watch(plan, Lister(ok([item(1), item(2), item(3)])), Clock())
        caps = {n: RunStore(self.state / "issues" / str(n)).spec()[0]["budget"]["max_requests"]
                for n in (1, 2) if (self.state / "issues" / str(n) / "spec.json").exists()}
        self.assertEqual(caps, {1: 10, 2: 5})                     # unfinished issue 1 reserves its full cap
        self.assertFalse((self.state / "issues" / "3" / "spec.json").exists())
        self.assertTrue(any(e["event"] == "queue_budget_exhausted" and e["issue"] == 3 for e in self.events()))
        q = nw.watch_queue(self.state)
        self.assertEqual([x["issue"] for x in q["not_admitted"]], [3])
        # restart: issue 1 finished having used 2 requests -> 15 - 2 - 5 = 8 left for issue 3
        st1 = RunStore(self.state / "issues" / "1")
        (st1.root / "budget.json").write_text(json.dumps({**json.loads((st1.root / "budget.json").read_text()), "used": 2})
                                              if (st1.root / "budget.json").exists() else json.dumps({"used": 2}))
        from noxx.vm import stage_cli as sc
        st1.commit("triage", {"actionable": False, "reason": "x"}, {})
        sc.write_report(st1)
        self.watch(plan, Lister(ok([item(1), item(2), item(3)])), Clock(), resumed=True)
        self.assertEqual(RunStore(self.state / "issues" / "3").spec()[0]["budget"]["max_requests"], 8)


# ---- morning report --------------------------------------------------------------------------------------------------
class MorningReportTests(WatchBase):
    def test_U_report_states_polls_idle_ineligible_and_unadmitted_truthfully(self):
        self.harness(1)
        self.harness(2)
        plan = self.plan(budget={"max_requests": 10, "queue_max_requests": 10})
        self.watch(plan, Lister(ok([item(1), item(2), item(9)])), Clock())
        # a driver killed while idle leaves an idle_started with no idle_ended
        self.log("driver_started", resumed=True)
        self.log("idle_started", next_poll="x")
        self.log("driver_started", resumed=True)
        m, j = ns.morning_report(self.state, nw.watch_queue(self.state))
        doc = json.loads(j.read_text())
        w = doc["watch"]
        self.assertEqual(w["polls"], sum(1 for e in self.events() if e["event"] == "watch_poll"))
        self.assertEqual(w["idle_periods_cut_by_crash"], 1)
        self.assertEqual(w["not_eligible"], {"9": "needs a reproducer harness (none supplied at harness_dir)"})
        self.assertEqual([x["issue"] for x in doc["not_admitted"]], [2])
        text = m.read_text()
        self.assertIn("#9: labelled, but has no operator reproducer harness", text)
        self.assertIn("#2: queued, not dispatched", text)
        self.assertIn("1 idle period(s) ended without a record", text)
        self.assertIn("real model inference **NO**", text)

    def test_U_logs_and_reports_carry_no_machine_path(self):
        self.harness(1)
        self.log("probe", path=str(self.state / "x"), home=str(Path(os.path.expanduser("~")) / ".noxx-secrets"))
        self.watch(self.plan(), Lister(ok([item(1)])), Clock())
        ns.morning_report(self.state, nw.watch_queue(self.state))
        from noxx.vm.supervisor import real_home
        for f in ("events.jsonl", "night-shift.log", "morning-report.md", "morning-report.json"):
            data = (self.state / f).read_text()
            self.assertNotIn(str(self.state), data, f)
            self.assertNotIn(str(self.state.resolve()), data, f)
            self.assertNotIn(str(real_home()) + "/", data, f)
        self.assertIn("$STATE/x", (self.state / "events.jsonl").read_text())


# ---- operator paths and the Sonar hardening -------------------------------------------------------------------------
class PathAndSonarHardeningTests(WatchBase):
    def test_U_home_paths_resolve_to_the_real_home_not_the_stage_home(self):
        with mock.patch.dict(os.environ, {"HOME": "/nonexistent/omega-home"}), \
                mock.patch("noxx.vm.supervisor.real_home", return_value=Path("/Users/someone")):
            out = ns._resolve_home({"token_file": "~/.noxx-secrets/t", "other": "~/x"}, ("token_file",))
        self.assertEqual(out, {"token_file": "/Users/someone/.noxx-secrets/t", "other": "~/x"})

    def test_U_scanner_jvm_prefers_ipv4_so_the_loopback_rule_matches(self):
        from noxx.sonarqube import _with_jvm_user_home
        o = _with_jvm_user_home("-Xmx1g -Djava.net.preferIPv4Stack=false", Path("/h"))
        self.assertEqual(o.split(), ["-Xmx1g", "-Duser.home=/h", "-Djava.net.preferIPv4Stack=true"])

    def _gate_with(self, results, conditions=True):
        cand = build_candidate_commit(self.repo, self.base, {"inventory/x.py": ("100644", b"X = 1\n")})
        conds = [{"metricKey": "new_violations", "status": "OK"}] if conditions else []
        it = iter(results)

        class C:
            calls = []

            def check_quality_gate(self, **kw):
                C.calls.append(kw)
                rev = next(it)
                return SonarResult(executed=True, passed=rev[1] == "OK", status=rev[1], analysis_id="AN",
                                   ce_task_id="CE", revision=cand if rev[0] == "cand" else self.base_rev,
                                   conditions=conds)
        c = C()
        c.base_rev = self.base
        spec = {"baseline": self.base, "sonar": {"enabled": True, "host_url": "http://localhost:9000", "project_key": "k"}}
        return sg.run_candidate_gate(spec, self.repo, cand, client=c), C.calls, cand

    def test_U_baseline_is_analysed_first_and_must_bind(self):
        g, calls, cand = self._gate_with([("base", "OK"), ("cand", "OK")])
        self.assertEqual([k["scm_revision"] for k in calls], [self.base, cand])
        self.assertEqual(g["status"], "OK")
        self.assertEqual(g["baseline_analysis"]["revision"], self.base)
        g, calls, cand = self._gate_with([("cand", "OK"), ("cand", "OK")])   # baseline came back mis-bound
        self.assertEqual(g["status"], "INCOMPLETE")
        self.assertEqual(len(calls), 1)

    def test_U_a_gate_with_no_evaluated_conditions_is_not_ok(self):
        g, _, _ = self._gate_with([("base", "OK"), ("cand", "OK")], conditions=False)
        self.assertEqual(g["status"], "INCOMPLETE")
        self.assertIn("no conditions", g["reason"])

    def test_U_failed_gate_keeps_its_analysis_identity(self):
        g, _, cand = self._gate_with([("base", "OK"), ("cand", "ERROR")])
        self.assertEqual((g["status"], g["analysis_id"], g["analysis_revision"]), ("FAILED", "AN", cand))

    def test_U_every_real_gate_uses_a_fresh_project(self):
        src = (ROOT / "src" / "noxx" / "vm" / "sonar_gate.py").read_text()
        self.assertIn('project_key=f"{sonar[\'project_key\']}-{candidate[:12]}-{secrets.token_hex(4)}"', src)


# ---- Gemini free tier: prepared, never exercised here (no network) -------------------------------------------------
class GeminiProfileTests(unittest.TestCase):
    def test_U_profile_targets_the_openai_compatible_endpoint_with_one_fixed_model(self):
        from noxx.vm.provider_broker import ProviderError, gemini_free
        p = gemini_free("gemini-3.8-flash", None)
        self.assertEqual((p.host, p.base_path, p.paths, p.extra_body), ("generativelanguage.googleapis.com",
                                                                       "/v1beta/openai", ("/chat/completions",), ()))
        for bad in ("gemini-flash-latest", "gpt-5", "", "gemini-3.8-flash; x"):
            with self.assertRaises(ProviderError, msg=bad):
                gemini_free(bad, None)

    def test_U_gemini_mode_requires_the_operator_no_billing_confirmation(self):
        d = tempfile.mkdtemp(prefix="p81g-")
        self.addCleanup(__import__("shutil").rmtree, d)
        h = Path(d) / "h"
        h.mkdir()
        (h / "r.py").write_text("x")
        plan = {"v": 1, "queue_id": "ns-g", "repo": {"github": "o/r", "commit": "a" * 40},
                "issues": [{"number": 1, "reproducer": "tests/t.py", "tests": ["python3"],
                            "harness_files": {"tests/t.py": "h/r.py"}}],
                "provider": {"mode": "gemini", "model": "gemini-3.8-flash", "key_file": "~/k", "quota_file": "~/q"}}
        f = Path(d) / "plan.json"
        f.write_text(json.dumps(plan))
        with self.assertRaises(ns.PlanError):
            ns.load_plan(f)
        ex = json.loads((ROOT / "examples" / "night-shift" / "semver-161" / "plan.gemini.example.json").read_text())
        self.assertIs(ex["provider"]["free_tier_no_billing_confirmed"], False)   # the shipped example cannot run
        from noxx.vm import stage_cli as sc
        with self.assertRaises(sc.StageFailure):
            sc._provider({"provider": {"mode": "gemini", "model": "gemini-3.8-flash", "key_file": "/k",
                                       "quota_file": "/q"}, "budget": {"max_requests": 1}}, None)


@unittest.skipUnless(os.environ.get("NOXX_TEST_SONAR_URL") and os.environ.get("NOXX_TEST_SONAR_TOKEN_FILE"),
                     "[S] needs a real local SonarQube server")
class RealSonarServerTests(unittest.TestCase):
    def test_S_real_server_binds_ok_to_the_exact_candidate_and_fails_a_real_defect(self):
        with tempfile.TemporaryDirectory(prefix="p81s-") as d:
            repo, base = make_repo(Path(d) / "w")
            good = build_candidate_commit(repo, base, {"inventory/notes.py": ("100644", b"NOTE = 'ok'\n")})
            bad = build_candidate_commit(repo, base, {"inventory/audit.py": (
                "100644", b"def consistent(count):\n    return count == count\n")})
            sonar = {"enabled": True, "host_url": os.environ["NOXX_TEST_SONAR_URL"], "project_key": "noxx-test",
                     "token_file": os.environ["NOXX_TEST_SONAR_TOKEN_FILE"], "accept_best_effort_scanner_forking": True}
            g = sg.run_candidate_gate({"baseline": base, "sonar": sonar}, repo, good)
            self.assertEqual((g["status"], g["analysis_revision"]), ("OK", good), g)
            self.assertTrue(g["analysis_id"] and g["conditions"])
            b = sg.run_candidate_gate({"baseline": base, "sonar": sonar}, repo, bad)
            self.assertEqual((b["status"], b["analysis_revision"]), ("FAILED", bad), b)


if __name__ == "__main__":
    unittest.main()
