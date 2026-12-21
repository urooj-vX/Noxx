#!/usr/bin/env python3
"""Phase 8: pull-the-plug test of the canonical `noxx night-shift run`.

Starts the real driver (real Omega, disposable VMs, real Tirion) on an EXPLICIT TEST-FIXTURE plan: a local
synthetic repository, and the DETERMINISTIC PROVIDER FIXTURE as the model (never real inference). It then
kills it mid-job and starts the same command again.

--kill driver  SIGKILL only the driver's process group, the way a crashed or force-quit driver dies. Its
               `omega serve` group is orphaned and must be found and stopped by the next driver.
--kill all     SIGKILL the driver group and the Omega group together (power loss). A VM may be orphaned and
               must be recovered by the supervisor.
--at repair    kill while Tirion is mid-conversation (after 2 provider requests).
--at verify    kill after the repair record is committed.

  .venv/bin/python -I -B scripts/phase8_pull_the_plug.py --out DIR --kill driver --at repair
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


def driver(args: list[str], log: Path) -> subprocess.Popen:
    return subprocess.Popen(CMD + args, stdout=open(log, "ab"), stderr=subprocess.STDOUT, start_new_session=True,
                            env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(Path.home())})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--kill", choices=("driver", "all"), required=True)
    ap.add_argument("--at", choices=("repair", "verify"), required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, mode=0o700)
    repo, base = make_repo(a.out / "fixture-repo")
    harness = a.out / "harness"
    harness.mkdir()
    (harness / "repro.py").write_bytes(subprocess.run(["git", "show", f"{base}:{ISSUE.reproducer}"], cwd=repo,
                                                      capture_output=True, check=True).stdout)
    plan = {"v": 1, "queue_id": f"ns-plug-{a.kill}-{a.at}", "fixture": True,
            "repo": {"local_fixture": str(repo), "commit": base},
            "issues": [{"number": ISSUE.id, "fixture_issue": {"title": ISSUE.title, "body": ISSUE.body},
                        "reproducer": "tests/test_noxx_issue_7.py", "expected_failure": "AssertionError",
                        "tests": list(ISSUE.tests), "protected": list(ISSUE.protected),
                        "harness_files": {"tests/test_noxx_issue_7.py": str(harness / "repro.py")}}],
            "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free",
                         "delay_seconds": 6.0 if a.at == "repair" else 0.0},
            "budget": {"max_requests": 10}, "repair_seconds": 600, "max_repair_attempts": 1}
    pf = a.out / "plan.json"
    pf.write_text(json.dumps(plan, indent=2))
    state = a.out / "state"
    log = a.out / "driver-console.log"
    ev: dict = {"plan": str(pf), "events": []}

    def note(what, **kw):
        ev["events"].append({"t": time.time(), "what": what, **kw})
        print(f"[{time.strftime('%H:%M:%S')}] {what} {json.dumps(kw)[:300]}", flush=True)

    p = driver(["run", "--plan", str(pf), "--state-dir", str(state)], log)
    note("driver_started", pid=p.pid)
    issue = state / "issues" / str(ISSUE.id)
    deadline = time.time() + 600
    while time.time() < deadline:
        if a.at == "repair" and (issue / "budget.json").exists() and json.loads((issue / "budget.json").read_text())["used"] >= 2:
            break
        if a.at == "verify" and (issue / "stages" / "repair.json").exists():
            break
        if p.poll() is not None:
            raise SystemExit(f"driver exited early rc={p.returncode}")
        time.sleep(0.2)
    rec = json.loads((state / "omega" / "serve.pid.json").read_text())
    members = subprocess.run(["/bin/ps", "-o", "pid=,pgid=,command=", "-g", f"{p.pid},{rec['pid']}"], capture_output=True,
                             text=True).stdout.splitlines()
    os.killpg(p.pid, signal.SIGKILL)
    if a.kill == "all":
        os.killpg(int(rec["pid"]), signal.SIGKILL)
    p.wait()
    note("plug_pulled", kill=a.kill, at=a.at, driver_pgid=p.pid, omega_pgid=rec["pid"],
         members=[m.strip()[:110] for m in members])
    time.sleep(3)
    alive = subprocess.run(["/bin/ps", "-o", "pid=,command=", "-g", str(rec["pid"])], capture_output=True, text=True).stdout
    note("after_plug", omega_group_alive=bool(alive.strip()), budget=json.loads((issue / "budget.json").read_text()))
    # same command again
    p2 = driver(["run", "--plan", str(pf), "--state-dir", str(state)], log)
    rc2 = p2.wait(timeout=1500)
    note("driver_restarted_and_finished", rc=rc2)
    st = subprocess.run(CMD + ["status", "--state-dir", str(state)], capture_output=True, text=True).stdout
    note("status_after_restart", status=st.strip())
    if '"disposition": "blocked"' in st:
        attempt = json.loads(st.splitlines()[0])
        z = subprocess.run(CMD + ["authorize-replay", "--state-dir", str(state), "--issue", str(ISSUE.id), "--attempt", "1",
                                  "--by", "phase8-demo-operator", "--reason", "replay the interrupted attempt (fixture model)"],
                           capture_output=True, text=True)
        note("replay_authorized", rc=z.returncode, out=z.stdout.strip()[:300], err=z.stderr.strip()[:300], status=attempt)
        p3 = driver(["run", "--plan", str(pf), "--state-dir", str(state)], log)
        note("driver_third_run_finished", rc=p3.wait(timeout=1500))
    ev["final_status"] = subprocess.run(CMD + ["status", "--state-dir", str(state)], capture_output=True, text=True).stdout
    vz = subprocess.run(["pgrep", "-f", "com.apple.Virtualization.VirtualMachine"], capture_output=True, text=True).stdout.split()
    ev["vz_processes_after"] = len(vz)
    (a.out / "evidence.json").write_text(json.dumps(ev, indent=2))
    print((state / "morning-report.md").read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
