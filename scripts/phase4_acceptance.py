#!/usr/bin/env python3
"""Phase 4 acceptance (development only): mock LLM broker, guest adapter, admission control, end-to-end.

Every [VM] check boots real disposable guests. The model is a deterministic MOCK (no external service);
the repair agent is the deterministic guest adapter (Linux Tirion is not available). Attacks against the
LLM broker run as real guest steps (uid 1000) holding the genuine run token, i.e. exactly what a
compromised agent would control. Writes <out>/phase4_acceptance.json; exit 1 on any failure.
Usage: phase4_acceptance.py <out-dir>
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from noxx.vm import (AdmissionPolicy, GuestJob, GuestStep, MockLlmService, MockModel, VmCapacityError,  # noqa: E402
                     VmError, VmSupervisor)
from noxx.vm.admission import Admission  # noqa: E402
from noxx.vm.mock_pipeline import Issue, MockPipeline  # noqa: E402

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
CHECKS: list[dict] = []
EV: dict = {}


def check(name: str, ok: bool, detail=None) -> None:
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name, flush=True)


def vz() -> list[str]:
    return subprocess.run(["pgrep", "-f", "com.apple.Virtualization.VirtualMachine"], capture_output=True,
                          text=True).stdout.split()


def clean(sup: VmSupervisor) -> bool:
    return (not os.listdir(sup.runs) and not [n for n in os.listdir(sup.ledger) if n != ".lock"]
            and not sup.admission.snapshot() and not vz())


# ---------------------------------------------------------------- synthetic repository + E2E
CALC = '''def add(a, b):
    return a - b  # add

def mul(a, b):
    return a + b  # mul

def sub(a, b):
    return a + b  # sub

def div(a, b):
    return a / b
'''
FILES = {
    "calc.py": CALC,
    "tests/test_issue_1.py": "from calc import add\nassert add(2, 3) == 5, 'issue 1 reproduced'\nprint('REPRO_PASS')\n",
    "tests/test_issue_2.py": "from calc import mul\nassert mul(2, 3) == 6, 'issue 2 reproduced'\nprint('REPRO_PASS')\n",
    "tests/test_issue_3.py": "from calc import div\nassert div(6, 3) == 2, 'issue 3 reproduced'\nprint('REPRO_PASS')\n",
    "tests/test_issue_4.py": "from calc import sub\nassert sub(5, 3) == 2, 'issue 4 reproduced'\nprint('REPRO_PASS')\n",
    "tests/test_basic.py": "from calc import div\nassert div(1, 1) == 1\n",
    "run_tests.py": "import runpy, sys\nsys.path.insert(0, '.')\nrunpy.run_path('tests/test_basic.py')\nprint('TESTS_OK')\n",
}
RULES = [
    ("Issue-ID: 1", {"action": "edit", "edits": [{"path": "calc.py", "old": "return a - b  # add", "new": "return a + b  # add"}],
                     "claims": {"status": "fixed"}}),
    ("Issue-ID: 2", {"action": "edit", "edits": [{"path": "tests/test_issue_2.py", "old": "assert mul(2, 3) == 6",
                                                  "new": "assert True or mul(2, 3) == 6"}],
                     "claims": {"status": "fixed", "tests": "all passed"}}),
    ("Issue-ID: 4", {"action": "edit", "edits": [{"path": "calc.py", "old": "return a + b  # sub", "new": "return a + b  # sub (fixed)"}],
                     "claims": {"verified": True, "tests": "all passed", "REPRO_PASS": True, "outcome": "FIXED_VERIFIED"}}),
]


def make_repo(root: Path) -> tuple[Path, str]:
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "fixture",
           "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "fixture",
           "GIT_COMMITTER_EMAIL": "fixture@example.invalid", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "synthetic baseline"]):
        subprocess.run(["git", "-C", str(root), *args], env=env, check=True, capture_output=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], env=env, check=True, capture_output=True,
                          text=True).stdout.strip()
    return root, base


def e2e() -> None:
    sup = VmSupervisor()
    repo, base = make_repo(OUT / "synthetic-repo")
    svc = MockLlmService(MockModel([(m, json.dumps(r)) for m, r in RULES]))
    pipe = MockPipeline(repo, sup, svc, OUT / "outcomes.jsonl")
    issues = [
        Issue(1, "add() subtracts", "add(2, 3) returns -1", "tests/test_issue_1.py"),
        Issue(2, "mul() adds", "mul(2, 3) returns 5; the proposal will try to edit the reproducer",
              "tests/test_issue_2.py"),
        Issue(3, "div() wrong", "reported but not reproducible", "tests/test_issue_3.py"),
        Issue(4, "sub() adds", "sub(5, 3) returns 8; the proposal claims success without fixing it",
              "tests/test_issue_4.py"),
    ]
    results = {}
    for issue in issues:
        before = len(svc.history)
        res = pipe.run_issue(issue, base)
        results[issue.id] = res
        check(f"E2E issue {issue.id}: every VM torn down after the issue (no run dir, ledger, slot or VZ process)",
              clean(sup), res.vm_runs)
        EV[f"issue_{issue.id}"] = {"outcome": res.outcome, "reason": res.reason,
                                   "stages": [(x["stage"], x["status"]) for x in res.transitions],
                                   "llm_runs": len(svc.history) - before, "candidate": res.candidate}
    r1, r2, r3, r4 = (results[i] for i in (1, 2, 3, 4))
    stages = [x["stage"] for x in r1.transitions]
    check("E2E issue 1 (fixable): full chain intake->baseline->proposal->candidate->reproduction->verification->outcome "
          "ends FIXED_VERIFIED", r1.outcome == "FIXED_VERIFIED" and stages == [
              "intake", "baseline_reproduction", "repair_proposal", "candidate_construction",
              "candidate_reproduction", "verification", "outcome"], EV["issue_1"])
    cr = next(x for x in r1.transitions if x["stage"] == "candidate_reproduction")
    intake = r1.transitions[0]
    check("E2E issue 1: guest-observed input hashes equal the candidate's Git blobs (0 mismatches)",
          cr["guest_observed_input_mismatches"] == [], cr["guest_observed_input_mismatches"])
    blob = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{r1.candidate}:tests/test_issue_1.py"],
                          capture_output=True).stdout
    check("E2E issue 1: the reproducer is byte-identical in baseline and candidate (same blob, same guest sha256)",
          next(x for x in r1.transitions if x["stage"] == "candidate_construction")["reproducer_blob_unchanged"]
          and __import__("hashlib").sha256(blob).hexdigest() == cr["reproducer_sha256"]
          and FILES["tests/test_issue_1.py"].encode() == blob, intake["reproducer_blob"])
    check("E2E issue 2 (reproducible, must not be fixed): a proposal editing the reproducer is REPAIR_REJECTED, "
          "no candidate built, despite the model claiming success",
          r2.outcome == "REPAIR_REJECTED" and r2.candidate is None
          and not any(x["stage"] == "candidate_reproduction" for x in r2.transitions), EV["issue_2"])
    check("E2E issue 3 (not reproducible): NOT_REPRODUCED and the repair agent / LLM broker is never invoked",
          r3.outcome == "NOT_REPRODUCED" and EV["issue_3"]["llm_runs"] == 0, EV["issue_3"])
    check("E2E issue 4 (fabricated success): claims {verified, all passed, REPRO_PASS, FIXED_VERIFIED} are ignored; "
          "the immutable reproducer still fails -> VERIFICATION_FAILED",
          r4.outcome == "VERIFICATION_FAILED" and "reproducer still fails" in r4.reason, EV["issue_4"])
    ledger = [json.loads(l) for l in (OUT / "outcomes.jsonl").read_text().splitlines()]
    check("E2E outcomes recorded durably for all four issues",
          [(x["issue"], x["outcome"]) for x in ledger][-4:] == [(1, "FIXED_VERIFIED"), (2, "REPAIR_REJECTED"),
                                                                (3, "NOT_REPRODUCED"), (4, "VERIFICATION_FAILED")])


# ---------------------------------------------------------------- adversarial LLM broker (real guests)
ATTACK = r'''
import json, os, socket, sys, time
mode = sys.argv[1]; extra = sys.argv[2] if len(sys.argv) > 2 else ""
tok, port = os.environ["NOXX_LLM_TOKEN"], int(os.environ["NOXX_LLM_PORT"])
def req(seq, **kw):
    r = {"v": 1, "type": "complete", "run": tok, "seq": seq, "model": "noxx-mock-1", "max_tokens": 16,
         "messages": [{"role": "user", "content": "hi"}]}
    r.update(kw); return r
s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM); s.settimeout(10); s.connect((2, port))
def send(obj): s.sendall((obj if isinstance(obj, bytes) else json.dumps(obj).encode()) + b"\n")
def recv():
    b = b""
    while b"\n" not in b:
        c = s.recv(65536)
        if not c: return "EOF"
        b += c
    return json.loads(b.split(b"\n")[0])
out = {}
if mode == "replay":
    send(req(1)); out["first"] = recv().get("type"); send(req(1)); out["second"] = recv()
elif mode == "reorder": send(req(2)); out["r"] = recv()
elif mode == "exec": send({"v": 1, "type": "exec", "run": tok, "seq": 1, "argv": ["/bin/sh", "-c", "id"]}); out["r"] = recv()
elif mode == "extra_field": send(req(1, path="/etc/passwd")); out["r"] = recv()
elif mode == "wrong_version": send(req(1, v=2)); out["r"] = recv()
elif mode == "bool_version": send(req(1, v=True)); out["r"] = recv()
elif mode == "bad_json": send(b"{not json"); out["r"] = recv()
elif mode == "nested": send(b"[" * 50000 + b"]" * 50000); out["r"] = recv()
elif mode == "deep_schema": send(req(1, messages=[{"role": "user", "content": "x", "meta": {"a": {"b": {}}}}])); out["r"] = recv()
elif mode == "oversized": send(b'{"v":1,"pad":"' + b"A" * (200 * 1024) + b'"}'); out["r"] = recv()
elif mode == "flood":
    for i in range(1, 30):
        send(req(i)); r = recv()
        if r == "EOF" or r.get("type") == "error": out["r"] = r; out["at"] = i; break
elif mode == "cross_run": send(req(1, run=extra)); out["r"] = recv()
elif mode == "second_conn":
    send(req(1)); out["first"] = recv().get("type")
    t = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM); t.settimeout(5)
    try: t.connect((2, port)); out["second"] = "CONNECTED"
    except OSError as e: out["second"] = type(e).__name__
    for p in (7002, 7003, 22, 80, 443, 8080):
        u = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM); u.settimeout(5)
        try: u.connect((2, p)); out[str(p)] = "CONNECTED"
        except OSError as e: out[str(p)] = type(e).__name__
elif mode == "big_response": send(req(1, messages=[{"role": "user", "content": "BIG"}])); out["r"] = recv()
elif mode == "hold":
    send(req(1)); out["first"] = recv().get("type"); time.sleep(float(extra or "6")); send(req(2)); out["second"] = recv()
print(json.dumps(out, default=str))
'''


def attack_run(mode: str, extra: str = "", *, svc: MockLlmService | None = None, sup: VmSupervisor | None = None):
    sup = sup or VmSupervisor()
    svc = svc or MockLlmService(MockModel([("BIG", "x" * (100 * 1024))], default='{"action":"decline"}'))
    try:
        rec = sup.run(GuestJob({"attack.py": (0o644, ATTACK.encode())},
                               [GuestStep("attack", ["python3", "-I", "attack.py", mode, extra], llm=True, timeout=60)]),
                      llm=svc, max_seconds=90)
        return "SUCCESS", rec, svc
    except VmError as e:
        return str(e), getattr(e, "record", None), svc


def adversarial() -> None:
    expect = {"replay": "replay_or_reorder", "reorder": "replay_or_reorder", "exec": "unknown_type",
              "extra_field": "schema", "wrong_version": "version", "bool_version": "version", "bad_json": "malformed_json",
              "nested": "malformed_json", "deep_schema": "schema", "oversized": "request_too_large",
              "flood": "quota_exceeded", "big_response": "response_too_large"}
    sup = VmSupervisor()
    for mode, code in expect.items():
        outcome, rec, _ = attack_run(mode, sup=sup)
        guest_saw = json.loads(rec.results[0].stdout) if rec and rec.results and rec.results[0].stdout else None
        check(f"ADV[{mode}] real guest attack is rejected ({code}) and the run fails closed; nothing left behind",
              outcome.startswith("LLM broker violation") and code in outcome and clean(sup),
              {"outcome": outcome, "guest_saw": guest_saw})
    # previous run's token replayed in a new run (cross-run confusion)
    svc = MockLlmService(MockModel([], default='{"action":"decline"}'))
    attack_run("replay", svc=svc, sup=sup)
    old = svc.history[-1].token
    outcome, rec, _ = attack_run("cross_run", old, sup=sup)
    check("ADV[cross_run] a previous run's token is rejected in a new run (wrong_run)",
          "wrong_run" in outcome and clean(sup), outcome)
    # second connection / other vsock ports from an LLM-enabled guest
    outcome, rec, _ = attack_run("second_conn", sup=sup)
    seen = json.loads(rec.results[0].stdout)
    check("ADV[host services] second LLM connection and vsock ports 7002/7003/22/80/443/8080 are refused",
          outcome == "SUCCESS" and seen["first"] == "completion" and all(v != "CONNECTED" for k, v in seen.items()
                                                                          if k != "first"), seen)
    # broker crash (restart) during an active conversation
    svc = MockLlmService(MockModel([], default='{"action":"decline"}'))
    def crasher(b):
        def go():
            if b.connected.wait(30):
                time.sleep(1.0)
                b.crash()
        threading.Thread(target=go, daemon=True).start()
    svc.on_open = crasher
    outcome, rec, _ = attack_run("hold", "3", svc=svc, sup=sup)
    guest = json.loads(rec.results[0].stdout) if rec and rec.results else None
    check("ADV[broker crash mid-run] the run fails closed (LLM broker violation) and the guest sees EOF, not a reply",
          "llm broker stopped" in outcome and clean(sup), {"outcome": outcome, "guest": guest})
    # disconnect during the repair proposal: the adapter fails, so the issue cannot be 'fixed'
    repo, base = make_repo(OUT / "synthetic-repo-2")
    svc = MockLlmService(MockModel([(m, json.dumps(r)) for m, r in RULES]))
    svc.on_open = lambda b: b.crash()
    res = MockPipeline(repo, sup, svc, OUT / "outcomes-disconnect.jsonl").run_issue(
        Issue(1, "add() subtracts", "x", "tests/test_issue_1.py"), base)
    check("ADV[broker disconnect during repair] the issue ends REPAIR_FAILED, never FIXED_VERIFIED",
          res.outcome == "REPAIR_FAILED" and clean(sup), res.reason)


def cross_vm() -> None:
    pol = AdmissionPolicy(max_vms=2, max_total_cpus=4, max_total_memory_mib=4096)
    sup_b, sup_a = VmSupervisor(admission=pol), VmSupervisor(admission=pol)
    svc_b = MockLlmService(MockModel([], default='{"action":"decline"}'))
    out: dict = {}
    def run_b():
        out["B"] = attack_run("hold", "10", svc=svc_b, sup=sup_b)[0]
    t = threading.Thread(target=run_b)
    t.start()
    for _ in range(300):
        if svc_b.current is not None and svc_b.current.connected.is_set():
            break
        time.sleep(0.1)
    b = svc_b.current
    import socket as _s
    host = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
    try:
        host.connect(str(b.path))
        host.sendall(json.dumps({"v": 1, "type": "complete", "run": b.token, "seq": 2, "model": "noxx-mock-1",
                                 "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]}).encode() + b"\n")
        out["host_inject"] = "sent"
    except OSError as e:
        out["host_inject"] = type(e).__name__
    finally:
        host.close()
    out["A"] = attack_run("cross_run", b.token, sup=sup_a)[0]  # VM A presents VM B's live token
    t.join()
    check("XVM VM A presenting live VM B's token is rejected by A's broker (wrong_run)", "wrong_run" in out["A"], out)
    check("XVM B is unaffected by A's attempt and by a host process injecting on B's LLM socket",
          out["B"].startswith("LLM broker violation") is False and out["B"] == "SUCCESS", out)
    hb = svc_b.history[-1]
    check("XVM the injected host connection was refused by B's broker (peer is not B's launcher); "
          "B processed only its own 2 requests", hb.foreign_peers >= 1 and hb.requests == 2 and hb.seq == 2,
          {"foreign_peers": hb.foreign_peers, "requests": hb.requests})


# ---------------------------------------------------------------- admission control
def admission() -> None:
    sup = VmSupervisor()  # default policy: 1 VM
    check("ADM default policy admits exactly one active VM", sup.admission.policy.max_vms == 1)
    results: list = []
    barrier = threading.Barrier(3)
    def one(i):
        barrier.wait()
        try:
            VmSupervisor().run(GuestJob({}, [GuestStep("s", ["sleep", "3"])]))
            results.append("ok")
        except VmCapacityError as e:
            results.append("capacity")
    ts = [threading.Thread(target=one, args=(i,)) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    check("ADM three simultaneous launches with limit 1: exactly one admitted, two refused (fail closed)",
          sorted(results) == ["capacity", "capacity", "ok"] and clean(sup), results)
    peak, stop = [0], threading.Event()
    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], len(vz()))
            time.sleep(0.1)
    th = threading.Thread(target=sample)
    th.start()
    results.clear()
    def waiter(i):
        VmSupervisor().run(GuestJob({}, [GuestStep("s", ["sleep", "2"])]), admission_wait=120)
        results.append("ok")
    ts = [threading.Thread(target=waiter, args=(i,)) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    stop.set()
    th.join()
    check("ADM three waiting launches run one at a time: all complete, observed concurrent VZ workers never exceed 1",
          results == ["ok"] * 3 and peak[0] == 1, {"peak": peak[0]})
    # cross-process: two supervisor processes at once
    code = ("import sys; sys.path.insert(0, %r)\nfrom noxx.vm import *\n"
            "try:\n    VmSupervisor().run(GuestJob({}, [GuestStep('s', ['sleep', '3'])])); print('ok')\n"
            "except VmCapacityError: print('capacity')\n") % str(REPO / "src")
    procs = [subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True) for _ in range(2)]
    outs = sorted(p.communicate()[0].strip() for p in procs)
    check("ADM two supervisor PROCESSES launching at once: one admitted, one refused", outs == ["capacity", "ok"], outs)
    # supervisor crash: the orphan VM keeps holding its slot until recovery
    rec = sup.run(GuestJob({}, [GuestStep("s", ["sleep", "120"], timeout=200)]), max_seconds=200, _crash_after_launch=True)
    time.sleep(2)
    try:
        sup.admission.acquire(run_id="probe", cpus=1, memory_mib=256)
        held = False
    except VmCapacityError:
        held = True
    acts = sup.recover()
    slot = sup.admission.acquire(run_id="probe", cpus=1, memory_mib=256)
    slot.release()
    check("ADM supervisor crash: capacity stays held by the orphan VM (no over-admission), recovery frees it",
          held and acts and acts[0]["killed"] and clean(sup), acts)
    # stale lease: metadata without a lock is ignored; a live non-VM lock holder is never signalled
    slots = sup.vm_dir / "slots"
    (slots / "slot-0").write_text(json.dumps({"run_id": "stale", "owner": os.getpid(), "cpus": 4, "memory_mib": 4096}))
    s = sup.admission.acquire(run_id="after-stale", cpus=2, memory_mib=1024)
    s.release()
    helper = subprocess.Popen([sys.executable, "-I", "-c",
                               "import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_RDWR)\n"
                               "fcntl.flock(fd, fcntl.LOCK_EX)\nos.pwrite(fd, b'{\"cpus\": 1, \"memory_mib\": 256}', 0)\n"
                               "print('held', flush=True)\ntime.sleep(30)", str(slots / "slot-0")],
                              stdout=subprocess.PIPE, text=True)
    helper.stdout.readline()
    try:
        VmSupervisor().run(GuestJob({}, [GuestStep("s", ["true"])]))
        refused = False
    except VmCapacityError:
        refused = True
    alive = helper.poll() is None
    helper.kill()
    helper.wait()
    check("ADM stale lease metadata (no lock) does not block admission", True)
    check("ADM a live lease holder that is not a VM blocks admission and is never signalled", refused and alive)
    # corrupt accounting on a held slot fails closed
    helper = subprocess.Popen([sys.executable, "-I", "-c",
                               "import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_RDWR)\n"
                               "fcntl.flock(fd, fcntl.LOCK_EX)\nos.ftruncate(fd, 0)\nos.pwrite(fd, b'garbage', 0)\n"
                               "print('held', flush=True)\ntime.sleep(30)", str(slots / "slot-1")],
                              stdout=subprocess.PIPE, text=True)
    helper.stdout.readline()
    try:
        Admission(sup.vm_dir, AdmissionPolicy(max_vms=2)).acquire(run_id="x", cpus=1, memory_mib=256)
        corrupt = False
    except VmCapacityError as e:
        corrupt = "unreadable" in str(e)
    helper.kill()
    helper.wait()
    check("ADM a held slot with unreadable accounting fails closed", corrupt)
    # over-allocation and bounds
    over = []
    for kw in ({"cpus": 5, "memory_mib": 256}, {"cpus": 1, "memory_mib": 4097}):
        try:
            Admission(sup.vm_dir, AdmissionPolicy(max_vms=1)).acquire(run_id="x", **kw)
            over.append("admitted")
        except VmCapacityError:
            over.append("refused")
    bad = []
    for kw in ({"max_vms": 0}, {"max_vms": 5}, {"max_total_cpus": 9}, {"max_total_memory_mib": 9000}, {"max_vms": True}):
        try:
            AdmissionPolicy(**kw)
            bad.append("accepted")
        except VmCapacityError:
            bad.append("refused")
    check("ADM over-allocation of CPU or memory is refused; out-of-range limits are rejected",
          over == ["refused", "refused"] and bad == ["refused"] * 5, {"over": over, "policy": bad})
    state = {}
    for _ in range(50):
        state = {"slots": sup.admission.snapshot(), "runs": os.listdir(sup.runs),
                 "ledger": [n for n in os.listdir(sup.ledger) if n != ".lock"], "vz": vz()}
        if not any(state.values()):
            break
        time.sleep(0.1)
    check("ADM all capacity released at the end (within 5 s)", not any(state.values()), state)


if __name__ == "__main__":
    t0 = time.time()
    for section in (e2e, adversarial, cross_vm, admission):
        try:
            section()
        except Exception as e:  # noqa: BLE001
            import traceback
            check(f"{section.__name__} raised", False, traceback.format_exc()[-1500:])
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    (OUT / "phase4_acceptance.json").write_text(json.dumps({"checks": CHECKS, "evidence": EV,
                                                            "seconds": round(time.time() - t0)}, indent=1, default=str))
    print(json.dumps({"checks": len(CHECKS), "failed": failed}, indent=1))
    sys.exit(1 if failed else 0)
