#!/usr/bin/env python3
"""Phase 7: durable Omega orchestration of the disposable-VM pipeline, with REAL process interruption.

Runs the real `omega serve` (Omega Studio server, @future-agi/omega, SQLite run store) for this repository's
Omega project and drives the `noxx-vm-issue-pipeline` workflow over its REST API (/studio/v1). Interrupts
the orchestrator by SIGKILL of the server's own process group (started by this script; nothing else is
signalled), restarts it on the same store, and resumes the run with Omega's own `continue`.

Inference comes from the DETERMINISTIC PROVIDER FIXTURE (noxx.vm.provider_fixture): real Omega, real VMs,
real Tirion, FAKE model. It is never evidence of real model inference.

  python3 -I -B scripts/phase7_omega_demo.py --out DIR --scenario kill-after-repair|kill-during-repair|happy
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx.vm.run_store import RunStore  # noqa: E402
from noxx.vm.supervisor import default_vm_dir  # noqa: E402

ENTRY = "noxx-vm-issue-pipeline"
PY = str(ROOT / ".venv" / "bin" / "python")


class OmegaServer:
    def __init__(self, out: Path, store: Path) -> None:
        self.out, self.store, self.proc, self.url, self.n = out, store, None, None, 0
        self.token_file = out / "omega.token"
        self.home = out / "omega-home"
        self.home.mkdir(mode=0o700, exist_ok=True)

    def start(self) -> None:
        self.n += 1
        log = self.out / f"omega-serve-{self.n}.log"
        env = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(self.home), "OMEGA_FI_TRACING": "off",
               "NOXX_ROOT": str(ROOT), "NOXX_PYTHON": PY, "PYTHONDONTWRITEBYTECODE": "1",
               "NOXX_VM_STAGE_TIMEOUT_MS": "600000", "NOXX_VM_REPAIR_TIMEOUT_MS": "900000"}
        args = [str(ROOT / "omega" / "node_modules" / ".bin" / "omega"), "serve", "--project",
                str(ROOT / "omega" / "omega.studio.json"), "--port", "0", "--store", str(self.store),
                "--token-file", str(self.token_file), "--no-studio", "--grace-ms", "2000"]
        if not self.token_file.exists():
            args.append("--create-token-file")
        self.proc = subprocess.Popen(args, cwd=ROOT / "omega", env=env, stdout=open(log, "wb"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 90
        while time.time() < deadline:
            m = re.search(r"URL\s+(http://127\.0\.0\.1:\d+)", log.read_text(errors="replace"))
            if m:
                self.url = m.group(1)
                try:
                    if urllib.request.urlopen(self.url + "/health", timeout=3).status == 200:
                        txt = log.read_text(errors="replace")
                        if f"{ENTRY}: " in txt and "is not a valid workflow graph" in txt.split(ENTRY, 1)[1][:200]:
                            raise SystemExit("VM workflow failed to load in Omega")
                        return
                except (urllib.error.URLError, OSError):
                    pass
            if self.proc.poll() is not None:
                raise SystemExit(f"omega serve exited {self.proc.returncode}; see {log}")
            time.sleep(0.5)
        raise SystemExit("omega serve did not become healthy")

    def kill_hard(self) -> dict:
        """SIGKILL our own server process group (server + Studio worker + stage child). Recorded."""
        pgid = self.proc.pid
        members = subprocess.run(["ps", "-o", "pid=,command=", "-g", str(pgid)], capture_output=True, text=True).stdout
        os.killpg(pgid, signal.SIGKILL)
        self.proc.wait(timeout=10)
        return {"signal": "SIGKILL", "pgid": pgid, "t": time.time(),
                "members": [ln.strip()[:120] for ln in members.splitlines() if ln.strip()]}

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=10)

    def api(self, method: str, path: str, body=None, headers=None, timeout=60):
        tok = self.token_file.read_text().strip()
        h = {"Authorization": "Bearer " + tok, "Content-Type": "application/json", **(headers or {})}
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + "/studio/v1" + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")


def prepare(out: Path, run_id: str, delay: float, fixture: str = "issue7-fix") -> tuple[RunStore, dict]:
    repo, base = make_repo(out / "work")
    spec = {"v": 1, "run_id": run_id, "repo": str(repo), "baseline": base, "vm_dir": str(default_vm_dir()),
            "issue": {"id": ISSUE.id, "title": ISSUE.title, "body": ISSUE.body, "reproducer": ISSUE.reproducer,
                      "tests": list(ISSUE.tests), "protected": list(ISSUE.protected)},
            "provider": {"mode": "fixture", "fixture": fixture, "model": "z-ai/glm-5.3:free", "delay_seconds": delay},
            "budget": {"max_requests": 10, "max_input_tokens": 400000, "max_output_tokens": 80000},
            "repair_seconds": 600, "max_repair_attempts": 1}
    store = RunStore.create(out / "state", spec)
    return store, {"issueNumber": ISSUE.id, "configPath": str(store.root / "spec.json"), "runId": run_id,
                   "stageTimeoutMs": 600000, "repairTimeoutMs": 900000}


def wait_run(srv: OmegaServer, run_id: str, until=("succeeded", "failed", "cancelled", "interrupted"), timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, run = srv.api("GET", f"/runs/{run_id}")
        status = (run or {}).get("status") if isinstance(run, dict) else None
        status = status or ((run or {}).get("run") or {}).get("status")
        if status in until:
            return status, run
        time.sleep(1)
    raise SystemExit(f"run {run_id} did not reach {until}")


def snapshot(srv: OmegaServer, run_id: str, store: RunStore, tag: str, ev: dict) -> None:
    _, run = srv.api("GET", f"/runs/{run_id}")
    _, cps = srv.api("GET", f"/runs/{run_id}/checkpoints")
    ev[tag] = {"omega_run": run, "omega_checkpoints": cps,
               "noxx_stages": {s: (r or {}).get("record_sha256") for s in ("triage", "reproduce", "repair", "verify")
                               for r in [store.load(s)]},
               "budget": store.budget(), "attempts": store.attempt_history(), "t": time.time()}


def vm_state() -> dict:
    vm = default_vm_dir()
    vz = subprocess.run(["pgrep", "-f", "com.apple.Virtualization.VirtualMachine"], capture_output=True, text=True).stdout.split()
    return {"runs": sorted(os.listdir(vm / "runs")), "ledger": sorted(x for x in os.listdir(vm / "ledger") if x != ".lock"),
            "vz_processes": len(vz)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--scenario", choices=("happy", "kill-after-repair", "kill-during-repair", "rate-limited",
                                           "cancel-during-repair"), required=True)
    a = ap.parse_args()
    a.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    run_id = f"p7-{a.scenario}-{int(time.time())}"
    store, inp = prepare(a.out, run_id, delay=6.0 if a.scenario in ("kill-during-repair", "cancel-during-repair") else 0.0,
                         fixture="rate-limited" if a.scenario == "rate-limited" else "issue7-fix")
    srv = OmegaServer(a.out, a.out / "omega-studio.sqlite")
    ev: dict = {"scenario": a.scenario, "noxx_run_id": run_id, "input": inp, "vm_before": vm_state(), "events": []}

    def note(what, **kw):
        ev["events"].append({"t": round(time.time(), 3), "what": what, **kw})
        print(f"[{time.strftime('%H:%M:%S')}] {what} {json.dumps(kw)[:300] if kw else ''}", flush=True)

    try:
        srv.start()
        note("omega_started", url=srv.url, pid=srv.proc.pid)
        st, entries = srv.api("GET", "/entries")
        ev["omega_entries"] = entries
        tid = f"noxx-{run_id}"
        st, th = srv.api("POST", "/threads", {"entryId": ENTRY, "threadId": tid, "ifExists": "do_nothing"})
        note("thread", status=st, thread=(th or {}).get("id") if isinstance(th, dict) else th)
        st, run = srv.api("POST", f"/threads/{tid}/runs", {"input": inp},
                          {"Prefer": "respond-async", "Idempotency-Key": f"{run_id}-d1"})
        rid = (run or {}).get("id") or ((run or {}).get("run") or {}).get("id")
        note("run_started", http=st, omega_run_id=rid)
        st2, dup = srv.api("POST", f"/threads/{tid}/runs", {"input": inp},
                           {"Prefer": "respond-async", "Idempotency-Key": f"{run_id}-d1"})
        dup_id = (dup or {}).get("id") or ((dup or {}).get("run") or {}).get("id")
        ev["duplicate_dispatch"] = {"http": st2, "omega_run_id": dup_id, "same_run": dup_id == rid}
        note("duplicate_dispatch_same_idempotency_key", http=st2, same_run=dup_id == rid)
        if not rid:
            print(json.dumps(run)[:2000])
            return 1
        ev["omega_run_id"] = rid

        if a.scenario in ("happy", "rate-limited"):
            status, _ = wait_run(srv, rid)
            note("run_finished", status=status, budget=store.budget())
            snapshot(srv, rid, store, "final", ev)
        elif a.scenario == "cancel-during-repair":
            while store.budget()["used"] < 1:
                time.sleep(0.2)
            snapshot(srv, rid, store, "before_cancel", ev)
            t0 = time.time()
            st, c = srv.api("POST", f"/runs/{rid}/cancel?wait=true", {"reason": "phase7 demo: operator cancel during repair"},
                            timeout=120)
            note("omega_cancel", http=st, seconds=round(time.time() - t0, 2))
            deadline = time.time() + 60   # the stage's own teardown (VM, broker) completes after Omega's cancel
            while time.time() < deadline and not any("finished" in h for h in store.attempt_history()):
                time.sleep(0.5)
            time.sleep(2)
            ev["vm_after_cancel"] = vm_state()
            snapshot(srv, rid, store, "after_cancel", ev)
            note("after_cancel", **ev["vm_after_cancel"], budget=store.budget(),
                 attempts=[(h["attempt"], (h.get("finished") or {}).get("status")) for h in store.attempt_history()])
        elif a.scenario == "kill-after-repair":
            while store.load("repair") is None:
                time.sleep(0.2)
            snapshot(srv, rid, store, "before_kill", ev)
            ev["kill"] = srv.kill_hard()
            note("orchestrator_killed", **{k: v for k, v in ev["kill"].items() if k != "members"})
        else:  # kill-during-repair: after the provider has served >= 1 request, while Tirion is still working
            while store.budget()["used"] < 2:
                time.sleep(0.2)
            snapshot(srv, rid, store, "before_kill", ev)
            ev["kill"] = srv.kill_hard()
            note("orchestrator_killed_mid_repair", budget_used=store.budget()["used"])

        if a.scenario in ("kill-after-repair", "kill-during-repair"):
            time.sleep(3)
            ev["vm_after_kill"] = vm_state()
            note("after_kill", **ev["vm_after_kill"])
            srv.start()
            note("omega_restarted", url=srv.url, pid=srv.proc.pid)
            status, run = wait_run(srv, rid, until=("interrupted", "failed", "succeeded", "cancelled"), timeout=60)
            note("run_status_after_restart", status=status)
            snapshot(srv, rid, store, "after_restart", ev)
            st, cont = srv.api("POST", f"/runs/{rid}/continue", {}, {"Prefer": "respond-async"})
            note("continue", http=st, body=json.dumps(cont)[:300])
            status, run = wait_run(srv, rid)
            note("run_finished_after_continue", status=status)
            snapshot(srv, rid, store, "after_continue", ev)
            if a.scenario == "kill-during-repair":
                ev["budget_after_refused_replay"] = store.budget()
                note("replay_refused?", budget=store.budget(), attempts=[(h["attempt"], "finished" in h) for h in store.attempt_history()])
                auth = subprocess.run([PY, "-I", "-B", "-m", "noxx.vm.stage_cli", "authorize-replay", "--state-dir",
                                       str(store.root), "--attempt", "1", "--by", "phase7-demo-operator",
                                       "--reason", "demonstration: replay the interrupted attempt with the remaining budget"],
                                      capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})
                note("replay_authorized", rc=auth.returncode, out=auth.stdout[:300], err=auth.stderr[-300:])
                st, rr = srv.api("POST", f"/runs/{rid}/rerun", {}, {"Prefer": "respond-async"})
                rid2 = (rr or {}).get("id") or ((rr or {}).get("run") or {}).get("id") or rid
                note("rerun", http=st, omega_run_id=rid2, body=json.dumps(rr)[:300])
                ev["omega_rerun_id"] = rid2
                status, run = wait_run(srv, rid2)
                note("rerun_finished", status=status)
                snapshot(srv, rid2, store, "after_rerun", ev)
        _, ev["omega_final_run"] = srv.api("GET", f"/runs/{ev.get('omega_rerun_id', rid)}")
        _, ev["omega_thread_history"] = srv.api("GET", f"/threads/{tid}/history")
    finally:
        srv.stop()
        time.sleep(1)
        ev["vm_after"] = vm_state()
        try:
            from noxx.vm.stage_cli import summarize
            ev["noxx_summary"] = summarize(store)
        except Exception as e:  # noqa: BLE001
            ev["noxx_summary_error"] = repr(e)
        (a.out / "evidence.json").write_text(json.dumps(ev, indent=1, sort_keys=True, default=str))
        print(json.dumps({"summary": ev.get("noxx_summary"), "vm_after": ev["vm_after"]}, indent=1, default=str)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
