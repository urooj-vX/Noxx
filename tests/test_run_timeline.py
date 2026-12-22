"""scripts/noxx_run_timeline.py: a read-only summary of a run's own records, with nothing inferred or padded."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("noxx_run_timeline", ROOT / "scripts" / "noxx_run_timeline.py")
timeline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(timeline)  # type: ignore[union-attr]

T0 = 1_797_904_800.0  # 2026-12-22T02:00:00Z


def ev(dt: float, event: str, **kw: object) -> dict:
    return {"t": T0 + dt, "event": event, **kw}


def write(state: Path, events: list[object], extra_lines: tuple[str, ...] = ()) -> None:
    with (state / "events.jsonl").open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
        for line in extra_lines:
            f.write(line + "\n")


def run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = timeline.main(argv)
    return rc, out.getvalue(), err.getvalue()


class SessionTests(unittest.TestCase):
    def test_a_driver_with_no_end_record_is_counted_only_until_it_was_last_seen(self) -> None:
        s = timeline.summarize([
            ev(0, "driver_started", pid=1, resumed=False, provider_mode="disabled", real_inference=False),
            ev(10, "issue_ingested", issue=1),
            ev(600, "driver_started", pid=2, resumed=True, provider_mode="disabled", real_inference=False),
            ev(660, "driver_finished"),
        ], gap_minutes=15)
        crashed, resumed = s["sessions"]
        self.assertEqual((crashed["pid"], crashed["end"], crashed["last_seen"], crashed["length"]),
                         (1, None, "2026-12-22T02:00:10Z", "0h00m10s"))
        self.assertIn("no end record", crashed["ended"])
        self.assertEqual((resumed["pid"], resumed["resumed"], resumed["ended"]), (2, True, "finished"))
        # 10 s + 60 s alive out of a 660 s span: the 590 s without a driver are reported, not hidden.
        self.assertEqual((s["span"], s["driver_alive_at_least"], s["no_driver_recorded"]),
                         ("0h11m00s", "0h01m10s", "0h09m50s"))

    def test_an_interrupted_driver_records_its_signal(self) -> None:
        s = timeline.summarize([ev(0, "driver_started", pid=7), ev(30, "driver_interrupted", signal="SIGTERM")], 15)
        self.assertEqual(s["sessions"][0]["ended"], "interrupted (SIGTERM)")
        self.assertEqual(s["sessions"][0]["end"], "2026-12-22T02:00:30Z")

    def test_a_driver_still_running_at_the_last_record_is_open(self) -> None:
        s = timeline.summarize([ev(0, "driver_started", pid=3), ev(120, "watch_poll")], 15)
        self.assertEqual(s["sessions"][0]["end"], None)
        self.assertIn("still running, killed or crashed", s["sessions"][0]["ended"])
        self.assertEqual(s["driver_alive_at_least"], "0h02m00s")

    def test_provider_mode_and_real_inference_are_reported_as_each_session_declared_them(self) -> None:
        s = timeline.summarize([
            ev(0, "driver_started", provider_mode="fixture", real_inference=False), ev(1, "driver_finished"),
            ev(2, "driver_started", provider_mode="gemini", real_inference=True), ev(3, "driver_finished")], 15)
        self.assertEqual(s["provider_modes"], ["fixture", "gemini"])
        self.assertEqual(s["real_inference_declared"], ["False", "True"])


class ActivityTests(unittest.TestCase):
    def test_idle_time_counts_only_closed_idle_periods(self) -> None:
        s = timeline.summarize([ev(0, "driver_started"), ev(10, "idle_started"), ev(310, "idle_ended"),
                                ev(400, "idle_started"), ev(500, "driver_finished")], 15)
        self.assertEqual(s["idle"], "0h05m00s")

    def test_silences_are_listed_with_whether_a_driver_was_alive(self) -> None:
        s = timeline.summarize([
            ev(0, "driver_started"), ev(1200, "watch_poll"), ev(1201, "driver_finished"),
            ev(3000, "driver_started"), ev(3001, "driver_finished")], gap_minutes=15)
        self.assertEqual([(g["length"], g["after"], g["before"], g["driver_alive"]) for g in s["silences"]],
                         [("0h20m00s", "driver_started", "watch_poll", True),
                          ("0h29m59s", "driver_finished", "driver_started", False)])

    def test_counts_cancels_replays_and_per_issue_events(self) -> None:
        s = timeline.summarize([
            ev(0, "driver_started"), ev(1, "watch_poll"), ev(2, "watch_poll_failed"), ev(3, "watch_rate_limited"),
            ev(4, "issue_ingested", issue=5), ev(5, "issue_admitted", issue=5), ev(6, "issue_not_eligible", issue=6),
            ev(7, "omega_run_started", issue=5), ev(8, "omega_run_finished", issue=5),
            ev(9, "cancel_requested", ts="2026-12-22T02:00:09Z", by="op", reason="stop"),
            ev(10, "replay_authorized", ts="2026-12-22T02:00:10Z", issue=5, attempt=1, by="op", reason="retry"),
            ev(11, "issue_failed", issue="5"),  # a non-integer issue is not attributed to an issue
            ev(12, "driver_finished")], 15)
        self.assertEqual((s["polls"], s["poll_failures"], s["rate_limited"]), (1, 1, 1))
        self.assertEqual((s["issues_ingested"], s["issues_admitted"], s["issues_not_eligible"]), (1, 1, 1))
        self.assertEqual((s["omega_runs_started"], s["omega_runs_finished"]), (1, 1))
        self.assertEqual(s["cancels"], [{"ts": "2026-12-22T02:00:09Z", "by": "op", "reason": "stop"}])
        self.assertEqual(s["replays_authorized"],
                         [{"ts": "2026-12-22T02:00:10Z", "issue": 5, "attempt": 1, "by": "op", "reason": "retry"}])
        self.assertEqual(s["per_issue_events"], {"5": 5, "6": 1})


class FileAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_unreadable_and_malformed_lines_are_counted_and_events_sorted_by_time(self) -> None:
        write(self.state, [ev(5, "driver_finished"), ev(0, "driver_started"), ["not", "an", "event"],
                           {"t": "soon", "event": "x"}], extra_lines=("{broken",))
        events, bad = timeline.load(self.state)
        self.assertEqual([e["event"] for e in events], ["driver_started", "driver_finished"])
        self.assertEqual(bad, 3)
        rc, out, _ = run([str(self.state), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["unreadable_lines"], 3)

    def test_a_directory_without_events_is_refused(self) -> None:
        rc, out, err = run([str(self.state)])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("no events.jsonl", err)

    def test_an_empty_log_reports_no_events(self) -> None:
        write(self.state, [])
        self.assertEqual(run([str(self.state)])[1], "no events recorded\n")
        self.assertEqual(json.loads(run([str(self.state), "--json"])[1]), {"events": 0, "unreadable_lines": 0})

    def test_text_report_names_sessions_cancels_replays_and_silences(self) -> None:
        write(self.state, [
            ev(0, "driver_started", pid=11, resumed=False, provider_mode="disabled", real_inference=False),
            ev(1, "cancel_requested", ts="2026-12-22T02:00:01Z", by="op", reason="stop now"),
            ev(2, "replay_authorized", ts="2026-12-22T02:00:02Z", issue=1, attempt=1, by="op", reason="again"),
            ev(1802, "driver_finished")], extra_lines=("garbage",))
        rc, out, _ = run([str(self.state), "--gap-minutes", "10"])
        self.assertEqual(rc, 0)
        self.assertIn("driver pid 11 2026-12-22T02:00:00Z → 2026-12-22T02:30:02Z (0h30m02s) resumed=False "
                      "provider=disabled real_inference=False: finished", out)
        self.assertIn("cancel 2026-12-22T02:00:01Z by op: stop now", out)
        self.assertIn("replay authorized 2026-12-22T02:00:02Z issue 1 attempt 1 by op: again", out)
        self.assertIn("silence 2026-12-22T02:00:02Z → 2026-12-22T02:30:02Z (0h30m00s) after replay_authorized, "
                      "driver alive: True", out)
        self.assertIn("1 unreadable line(s) in events.jsonl", out)


class RecordedEvidenceTests(unittest.TestCase):
    """The crash-recovery bundle shipped with the workspace: the deliberately killed driver has no end record."""

    def test_crash_recovery_bundle(self) -> None:
        rc, out, _ = run([str(ROOT / "web" / "evidence" / "inventory-crash-recovery"), "--json"])
        self.assertEqual(rc, 0)
        s = json.loads(out)
        self.assertEqual([(x["pid"], x["ended"].split(" (")[0]) for x in s["sessions"]],
                         [(48265, "no end record"), (48317, "finished"), (48346, "finished")])
        self.assertEqual(s["provider_modes"], ["fixture"])
        self.assertEqual(s["real_inference_declared"], ["False"])
        self.assertEqual([(r["by"], r["issue"]) for r in s["replays_authorized"]], [("phase8-demo-operator", 7)])
        self.assertEqual(s["unreadable_lines"], 0)


if __name__ == "__main__":
    unittest.main()
