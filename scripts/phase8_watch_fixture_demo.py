#!/usr/bin/env python3
"""Phase 8.1: watch mode of the canonical `noxx night-shift run`, on a FIXTURE feed.

FIXTURE-DRIVEN: a local JSON feed stands in for the GitHub issue listing, a local synthetic repository for the
upstream, and the deterministic provider fixture for the model (no real inference). Everything else is real:
the driver, `omega serve`, the disposable VMs, and (optionally) a real local SonarQube server.

Timeline (wall clock, no artificial work):
  t=0     driver starts on an EMPTY feed: it polls and records idle time.
  t~25s   the feed gains a pull request, a labelled issue with no harness, and issue 7 (which has a harness).
  ...     issue 7 is queued once and dispatched through Omega; the driver is SIGKILLed once while running
          (--kill-at repair|idle), then restarted with the same command; the deadline does not move and
          nothing is queued twice.
  end     the watch runs to its fixed deadline; the consolidated morning report is written.

  .venv/bin/python -I -B scripts/phase8_watch_fixture_demo.py --out DIR --duration 240 [--sonar-token-file F]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402

PY = str(ROOT / ".venv" / "bin" / "python")
CMD = [PY, "-I", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from noxx.cli import main; "
       "raise SystemExit(main(sys.argv[2:]))", str(ROOT / "src"), "night-shift"]
ENV = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(Path.home())}


def driver(args: list[str], log: Path) -> subprocess.Popen:
    return subprocess.Popen(CMD + args, stdout=open(log, "ab"), stderr=subprocess.STDOUT, start_new_session=True,
                            env=ENV)


def events(state: Path) -> list[dict]:
    f = state / "events.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--duration", type=int, default=240)
    ap.add_argument("--poll", type=int, default=5)
    ap.add_argument("--kill-at", choices=("repair", "idle", "none"), default="repair")
    ap.add_argument("--sonar-token-file", default="")
    ap.add_argument("--sonar-project-key", default="noxx-fixture-candidates")
    a = ap.parse_args()
    a.out.mkdir(parents=True, mode=0o700)
    repo, base = make_repo(a.out / "fixture-repo")
    hdir = a.out / "harness"
    hdir.mkdir()
    (hdir / "repro-7.py").write_bytes(subprocess.run(["git", "show", f"{base}:{ISSUE.reproducer}"], cwd=repo,
                                                     capture_output=True, check=True).stdout)
    (hdir / f"{ISSUE.id}.json").write_text(json.dumps({
        "reproducer": "tests/test_noxx_issue_7.py", "expected_failure": "AssertionError", "tests": list(ISSUE.tests),
        "protected": list(ISSUE.protected), "harness_files": {"tests/test_noxx_issue_7.py": "repro-7.py"}}))
    feed = a.out / "feed.json"
    feed.write_text(json.dumps({"items": []}))
    plan = {"v": 1, "queue_id": "ns-watch-fixture", "fixture": True,
            "repo": {"local_fixture": str(repo), "commit": base},
            "watch": {"label": "noxx", "poll_seconds": a.poll, "duration_seconds": a.duration, "max_issues": 5,
                      "harness_dir": str(hdir), "fixture_feed": str(feed)},
            "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free",
                         "delay_seconds": 6.0 if a.kill_at == "repair" else 0.0},
            "budget": {"max_requests": 10, "queue_max_requests": 15}, "repair_seconds": 600, "max_repair_attempts": 1}
    if a.sonar_token_file:
        plan["sonar"] = {"enabled": True, "host_url": "http://localhost:9000", "project_key": a.sonar_project_key,
                         "token_file": a.sonar_token_file, "accept_best_effort_scanner_forking": True}
    pf = a.out / "plan.json"
    pf.write_text(json.dumps(plan, indent=2))
    state = a.out / "state"
    log = a.out / "driver-console.log"
    run = ["run", "--plan", str(pf), "--state-dir", str(state)]
    ev: dict = {"label": "FIXTURE-DRIVEN watch (feed, repository and model are fixtures)", "notes": []}

    def note(what, **kw):
        ev["notes"].append({"t": round(time.time(), 1), "what": what, **kw})
        print(f"[{time.strftime('%H:%M:%S')}] {what} {json.dumps(kw)[:240]}", flush=True)

    p = driver(run, log)
    note("driver_started", pid=p.pid)
    time.sleep(25)
    feed.write_text(json.dumps({"items": [
        {"number": 90, "title": "PR, not an issue", "state": "open", "labels": [{"name": "noxx"}], "pull_request": {}},
        {"number": 91, "title": "Labelled, but nobody supplied a reproducer", "body": "x", "state": "open",
         "labels": [{"name": "noxx"}]},
        {"number": ISSUE.id, "title": ISSUE.title, "body": ISSUE.body, "state": "open", "labels": [{"name": "noxx"}]},
    ]}))
    note("feed_updated", items=[90, 91, ISSUE.id])
    killed = False
    t_end = time.time() + a.duration + 900
    while time.time() < t_end:
        if p.poll() is not None:
            break
        e = events(state)
        names = [x["event"] for x in e]
        if not killed and a.kill_at == "repair":
            bf = state / "issues" / str(ISSUE.id) / "budget.json"
            if bf.exists() and json.loads(bf.read_text()).get("used", 0) >= 2:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                killed = True
                note("driver_sigkilled", at="repair (2 provider requests used)")
        elif not killed and a.kill_at == "idle" and names.count("idle_started") >= 2:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            killed = True
            note("driver_sigkilled", at="idle")
        if killed and p.returncode is not None:
            p = driver(run, log)
            note("driver_restarted", pid=p.pid)
            killed = "restarted"
            if any(x["event"] == "issue_blocked_needs_operator" for x in events(state)):
                pass
        if killed == "restarted":
            e = events(state)
            if any(x["event"] == "issue_blocked_needs_operator" for x in e) and not ev.get("authorized"):
                p.wait(timeout=a.duration + 600)
                hist = json.loads(subprocess.run(CMD + ["status", "--state-dir", str(state)], env=ENV,
                                                 capture_output=True, text=True).stdout.splitlines()[0])
                ev["status_before_authorization"] = hist
                break
        time.sleep(1)
    p.wait(timeout=a.duration + 900)
    note("driver_exited", rc=p.returncode)
    ev["driver_rc_final"] = p.returncode
    ev["morning_report"] = json.loads((state / "morning-report.json").read_text())
    ev["event_counts"] = {}
    for x in events(state):
        ev["event_counts"][x["event"]] = ev["event_counts"].get(x["event"], 0) + 1
    w = json.loads((state / "watch.json").read_text())
    ev["deadline_fixed"] = {"started_at": w["started_at"], "deadline_at": w["deadline_at"]}
    ev["queued"] = sorted(int(f.stem) for f in (state / "queue.d").glob("*.json"))
    (a.out / "evidence.json").write_text(json.dumps(ev, indent=2))
    print(json.dumps({k: ev[k] for k in ("driver_rc_final", "event_counts", "queued", "deadline_fixed")}, indent=1))
    print(json.dumps(ev["morning_report"].get("watch"), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
